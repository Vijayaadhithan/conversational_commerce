"""Scoped hybrid retrieval with PostgreSQL hydration and shared ranking/evidence."""

import os
import re
import time

from app.catalog import CatalogError, connect_database
from app.catalog_enrichment import apparel_claims
from app.catalog_pdp import pdp_presentation
from app.commerce_goals import snow_footwear
from app.commerce_text import bundle_request
from app.demo_inventory import VERSION as DEMO_INVENTORY_VERSION
from app.demo_inventory import inventory_payload
from app.embedding_text import contract
from app.embeddings import EmbeddingSettings, create_embedder, query_vector
from app.listing_explanations import concern_evidence, footwear_weather_evidence
from app.listing_quality import listing_quality, prioritize_listing_evidence
from app.product_reranking import rerank_candidates as apply_reranking
from app.product_reranking import rerank_document
from app.qdrant_client import QdrantClient, QdrantSettings
from app.qdrant_index import pin_qdrant_index
from app.reranker import create_reranker
from app.search_cache import RecentValues, SearchCache
from app.search_filters import filter_sql, product_goal_sql
from app.search_models import AttributeName as AttributeName
from app.search_models import AttributeValue as AttributeValue
from app.search_models import ProductFilters as ProductFilters
from app.search_models import ProductID as ProductID
from app.search_models import ProductSearchRequest as ProductSearchRequest
from app.search_normalization import normalize_search
from app.storefronts import category_allowed


def pin_search_build(db):
    row = db.execute("""SELECT b.build_id,b.import_id,b.config,b.expected_count,i.run_id
        FROM commerce.search_active a JOIN commerce.search_builds b USING(build_id)
        JOIN commerce.catalog_active c ON c.import_id=b.import_id
        JOIN commerce.catalog_imports i ON i.import_id=b.import_id
        WHERE a.singleton AND c.singleton AND b.status='ready'""").fetchone()
    if not row:
        raise CatalogError(
            "No complete search build for the active catalog; run scripts/build_search_index.py"
        )
    if row[2]["input_contract"] != contract():
        raise CatalogError("Search input contract changed; rebuild the search catalog")
    return {
        "build_id": row[0],
        "import_id": row[1],
        "config": row[2],
        "catalog_products": row[3],
        "run_id": row[4],
    }


def reciprocal_rank_fusion(keyword, semantic):
    result = {}
    for kind, rows in (("keyword", keyword), ("vector", semantic)):
        for rank, (product_id, score) in enumerate(rows, 1):
            entry = result.setdefault(
                product_id,
                {
                    "rrf_score": 0.0,
                    "keyword_rank": None,
                    "vector_rank": None,
                    "cosine_similarity": None,
                },
            )
            entry["rrf_score"] += 1 / (60 + rank)
            entry[kind + "_rank"] = rank
            if kind == "vector":
                entry["cosine_similarity"] = 1 - score
    return sorted(result.items(), key=lambda item: (-item[1]["rrf_score"], item[0]))


def listing_evidence(record, query):
    terms = set(re.findall(r"[^\W_]{3,}", query.lower())) - {
        "the",
        "for",
        "with",
        "and",
        "that",
        "under",
        "want",
    }
    evidence = []
    fields = [("/title", record["title"])]
    for name in ("color", "material", "product_type", "department"):
        claim = record.get("attributes", {}).get(name)
        if claim and isinstance(claim["value"], str):
            fields.append((claim["field"], claim["value"]))
    for name in ("features", "description"):
        fields.extend(
            zip(record["content_source_fields"][name], record["content"][name], strict=True)
        )
    for field, text in fields:
        matched = sorted(terms & set(re.findall(r"[^\W_]{3,}", text.lower())))
        if matched:
            # Return an actual contiguous listing excerpt around the first matched term.
            lower = text.lower()
            position = min(lower.find(term) for term in matched)
            start = max(0, position - 60)
            excerpt = text[start : start + 300]
            excerpt_terms = set(re.findall(r"[^\W_]{3,}", excerpt.lower()))
            evidence.append(
                {
                    "field": field,
                    "text": excerpt,
                    "matching_terms": sorted(terms & excerpt_terms),
                    "status": "listing_excerpt",
                }
            )
        if len(evidence) == 2:
            break
    return evidence


def bundle_evidence(record, components):
    """Require a listing statement that names every requested included item."""
    fields = [("/title", record["title"])]
    for name in ("features", "description"):
        fields.extend(
            zip(record["content_source_fields"][name], record["content"][name], strict=True)
        )
    for field, text in fields:
        for clause in re.split(r"[!;?\n]|\.(?=\s|$)", text):
            contents = re.search(
                r"\b(?:includes?|contains?|comes with|consists of)\s*:?\s*(.{1,280})$", clause, re.I
            )
            if (
                contents
                and not re.search(
                    r"\b(?:not|no|never|without|except|sold separately|or|free of|may|might|could|does|whether|compatible with|pairs with)\b",
                    clause,
                    re.I,
                )
                and all(
                    re.search(r"\b" + re.escape(component) + r"(?:s|es)?\b", contents[1], re.I)
                    for component in components
                )
            ):
                return {
                    "field": field,
                    "text": contents.group(),
                    "matching_terms": components,
                    "status": "listing_excerpt",
                }
    return None


def available_relaxation(db, import_id, filters, goal_sql, goal_params):
    """Only suggest changes supported by a same-snapshot eligibility check."""
    if not filters.storefront_id:
        return None
    options = []
    if filters.demo_in_stock:
        options.append(("availability", {"demo_in_stock": None}))
    for name in ("color", "size", "style"):
        if name in filters.attributes:
            remaining = {k: v for k, v in filters.attributes.items() if k != name}
            options.append((name, {"attributes": remaining}))
    if filters.min_rating is not None:
        options.append(("minimum rating", {"min_rating": None}))
    for label, patch in options[:2]:
        sql, params = filter_sql(filters.model_copy(update=patch))
        if db.execute(
            "SELECT 1 FROM commerce.catalog_products p WHERE p.import_id=%s"
            + sql
            + goal_sql
            + " LIMIT 1",
            [import_id, *params, *goal_params],
        ).fetchone():
            return label
    return None


def search_catalog(
    db,
    request,
    embedder,
    pinned=None,
    *,
    candidate_limit=None,
    candidate_texts=None,
    qdrant=None,
    collection=None,
    phase_timings=None,
    vectors=None,
):
    phase_timings = phase_timings if phase_timings is not None else {}
    if qdrant is None:
        with QdrantClient(QdrantSettings.from_env()) as client:
            return search_catalog(
                db,
                request,
                embedder,
                pinned,
                candidate_limit=candidate_limit,
                candidate_texts=candidate_texts,
                qdrant=client,
                collection=collection,
                phase_timings=phase_timings,
                vectors=vectors,
            )
    pinned = pinned or pin_search_build(db)
    config = pinned["config"]
    if embedder.settings.model != config["model"]:
        raise CatalogError(
            "Configured embedding model differs from the search build; rebuild first"
        )
    suffix, params = filter_sql(request.filters)
    goal_sql, goal_params = product_goal_sql(request.product_goal)
    suffix += goal_sql
    params.extend(goal_params)
    eligible_sql = (
        "SELECT p.product_id FROM commerce.catalog_products p WHERE p.import_id=%s" + suffix
    )
    collection = collection or pin_qdrant_index(db, pinned, qdrant)
    phase_started = time.perf_counter()
    eligible_ids = [
        row[0]
        for row in db.execute(
            eligible_sql + " ORDER BY p.product_id LIMIT %s",
            [pinned["import_id"], *params, qdrant.settings.max_eligible + 1],
        ).fetchall()
    ]
    phase_timings["eligibility_seconds"] = time.perf_counter() - phase_started
    if len(eligible_ids) > qdrant.settings.max_eligible:
        raise CatalogError("Qdrant eligibility limit exceeded; narrow the search filters")
    eligible_count = len(eligible_ids)
    base = {
        "query": request.query,
        "run_id": pinned["run_id"],
        "build_id": pinned["build_id"],
        "model": config["model"],
        "model_digest": config["model_digest"],
        "filters_applied": request.filters.model_dump(mode="json", exclude_none=True),
        "eligible_products": eligible_count,
        "method": (
            "qdrant_bm25+" + ("exact_cosine" if qdrant.settings.exact else "hnsw_cosine") + "+rrf"
        ),
        "constraints_source": "structured_filters",
        "product_goal": request.product_goal,
        "price_context": "historical USD",
        "results": [],
    }
    if not eligible_count:
        if alternative := available_relaxation(
            db, pinned["import_id"], request.filters, goal_sql, goal_params
        ):
            base["available_relaxation"] = alternative
        elif request.filters.storefront_id and goal_sql and not request.filters.exclude_product_ids:
            bare = ProductFilters(
                storefront_id=request.filters.storefront_id, family=request.filters.family
            )
            scope, values = filter_sql(bare)
            if not db.execute(
                "SELECT 1 FROM commerce.catalog_products p WHERE p.import_id=%s"
                + scope
                + goal_sql
                + " LIMIT 1",
                [pinned["import_id"], *values, *goal_params],
            ).fetchone():
                base["no_match_reason"] = "goal_unavailable"
            elif request.filters.max_price is not None:
                rest, values = filter_sql(request.filters.model_copy(update={"max_price": None}))
                price = db.execute(
                    "SELECT min(p.historical_price) FROM commerce.catalog_products p WHERE p.import_id=%s"
                    + rest
                    + goal_sql,
                    [pinned["import_id"], *values, *goal_params],
                ).fetchone()[0]
                if price is not None and price > request.filters.max_price:
                    base.update(no_match_reason="above_budget", lowest_matching_price=str(price))
        return base
    phase_started = time.perf_counter()
    embedder.verify_identity(config["model_digest"])
    retrieval_query = normalize_search(request.query)
    vector_key = (pinned["build_id"], config["model_digest"], retrieval_query)
    vector = vectors.get(vector_key) if vectors is not None else None
    base["embedding_cache_hit"] = vector is not None
    if vector is None:
        vector = query_vector(embedder, retrieval_query)
        if vectors is not None:
            vectors.put(vector_key, tuple(vector))
    else:
        vector = list(vector)
    phase_timings["embedding_seconds"] = time.perf_counter() - phase_started
    phase_started = time.perf_counter()
    from app.request_runtime import check_deadline

    check_deadline()
    keyword, semantic = qdrant.branches(
        collection,
        pinned,
        request.model_copy(update={"query": retrieval_query}),
        vector,
        eligible_ids,
    )
    phase_timings["branches_seconds"] = time.perf_counter() - phase_started
    phase_started = time.perf_counter()
    base["retrieval_collection"] = collection
    fused = reciprocal_rank_fusion(keyword, semantic)[: candidate_limit or request.limit]
    scoped = bool(request.filters.storefront_id)
    records = {
        product_id: (record, quantity, variants, pdp_profile)
        for product_id, record, quantity, variants, pdp_profile in db.execute(
            """SELECT p.product_id, p.document, d.quantity, d.variants, pdp.profile
            FROM commerce.catalog_products p
            LEFT JOIN commerce.demo_inventory d
              ON %s AND d.import_id=p.import_id AND d.product_id=p.product_id
            LEFT JOIN commerce.catalog_pdp_profiles pdp
              ON %s AND pdp.import_id=p.import_id AND pdp.product_id=p.product_id
            WHERE p.import_id=%s AND p.product_id=ANY(%s)""",
            (scoped, scoped, pinned["import_id"], [item[0] for item in fused]),
        ).fetchall()
    }
    bundle = bundle_request(request.product_goal)
    snow_use = snow_footwear(request.product_goal)
    for product_id, ranking in fused:
        record, quantity, variants, pdp_profile = records[product_id]
        if not category_allowed(record.get("category"), request.filters.storefront_id):
            raise CatalogError("Catalog category does not match the requested storefront")
        if request.filters.storefront_id == "clothing":
            record = {**record, "attributes": apparel_claims(record)}
        contents = bundle_evidence(record, bundle[2]) if bundle else None
        if bundle and not contents:
            continue
        weather = footwear_weather_evidence(record) if snow_use else None
        if weather is not None and not weather["snow"]:
            continue
        evidence = concern_evidence(record, request.concerns)
        if candidate_texts is not None:
            candidate_texts[product_id] = rerank_document(record)
        base["results"].append(
            {
                "product_id": product_id,
                "title": record["title"],
                "category": record["category"],
                "brand": record["brand"],
                "price": record["price"],
                "attributes": record["attributes"],
                "availability": record["availability"],
                "image_urls": record["image_urls"][:3],
                "selected_observation": record["selected_observation"],
                **(
                    {
                        **pdp_presentation(record, pdp_profile),
                        "demo_inventory": inventory_payload(quantity, variants),
                    }
                    if scoped
                    else {}
                ),
                "ranking": ranking,
                "listing_evidence": ([contents] if contents else [])
                + listing_evidence(record, request.query),
                "concern_evidence": evidence,
                **({"footwear_weather": weather} if weather is not None else {}),
                "listing_quality": listing_quality(record, request, evidence),
                "variant_metadata": {
                    "selected": {
                        name: record["attributes"][name]
                        for name in ("size", "color", "scent", "style", "volume")
                        if record["attributes"].get(name)
                    },
                    "listed_options": {
                        name: record["attributes"][name]
                        for name in ("size_options", "color_options")
                        if record["attributes"].get(name)
                    },
                    "purchasable_variants": None,
                    "availability": None,
                },
            }
        )
    phase_timings["hydration_seconds"] = time.perf_counter() - phase_started
    return base


class ProductSearch:
    def __init__(
        self, database_url=None, settings=None, reranker=None, rerank_candidates=None, cache=None
    ):
        self.vectors = RecentValues(256, 300)
        self.qdrant_settings = QdrantSettings.from_env()
        self.database_url = database_url or os.getenv(
            "CATALOG_DATABASE_URL", "postgresql:///conversational_commerce"
        )
        self.settings = settings or EmbeddingSettings.from_env()
        self.reranker = reranker if reranker is not None else create_reranker()
        self.cache = cache if cache is not None else SearchCache.from_env()
        self.rerank_candidates = (
            rerank_candidates
            if rerank_candidates is not None
            else int(os.getenv("PRODUCT_RERANK_CANDIDATES", "20"))
        )
        if not 20 <= self.rerank_candidates <= 50:
            raise CatalogError("PRODUCT_RERANK_CANDIDATES must be between 20 and 50")

    def search(self, request):
        from app.request_runtime import check_deadline

        check_deadline()
        started = time.perf_counter()
        phases = dict.fromkeys(
            [
                "eligibility_seconds",
                "embedding_seconds",
                "branches_seconds",
                "hydration_seconds",
                "reranking_seconds",
                "postprocess_seconds",
            ],
            0.0,
        )
        texts = {} if request.rerank else None
        with (
            connect_database(
                self.database_url, options="-c statement_timeout=10000 -c lock_timeout=3000"
            ) as db,
            QdrantClient(self.qdrant_settings) as qdrant,
        ):
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            pinned = pin_search_build(db)
            collection = pin_qdrant_index(db, pinned, qdrant)
            with create_embedder(self.settings) as embedder:
                if self.settings.model != pinned["config"]["model"]:
                    raise CatalogError(
                        "Configured embedding model differs from the search build; rebuild first"
                    )
                embedder.verify_identity(pinned["config"]["model_digest"])
                runtime = {
                    "search_backend": "qdrant",
                    "qdrant_collection": collection,
                    "qdrant_exact": self.qdrant_settings.exact,
                    "rerank_provider": os.getenv("RERANK_PROVIDER", "local"),
                    "rerank_model": os.getenv("VOYAGE_RERANK_MODEL", "rerank-2.5"),
                    "candidates": self.rerank_candidates,
                    "rerank_batch": getattr(self.reranker, "batch_size", None),
                    "rerank_length": getattr(self.reranker, "max_length", None),
                    "rerank_device": os.getenv("RERANK_DEVICE", "auto"),
                    "rerank_path": os.getenv("RERANK_MODEL_PATH", "default"),
                }
                if request.filters.storefront_id:
                    runtime["demo_inventory_version"] = (
                        DEMO_INVENTORY_VERSION,
                        "fixed-title-size-v1",
                    )
                key = self.cache.key(request, pinned, runtime)
                cached, cache_status = self.cache.get(key)
                phases["setup_cache_seconds"] = time.perf_counter() - started
                if (
                    cached is not None
                    and cached.get("build_id") == pinned["build_id"]
                    and cached.get("query") == request.query
                    and cached.get("filters_applied")
                    == request.filters.model_dump(mode="json", exclude_none=True)
                    and len(cached["results"]) <= request.limit
                    and all(
                        all(
                            name in row
                            for name in ("product_id", "title", "price", "attributes", "category")
                        )
                        and category_allowed(row.get("category"), request.filters.storefront_id)
                        for row in cached["results"]
                    )
                ):
                    cached["cache"] = {"status": "hit"}
                    cached["timings"] = {
                        **phases,
                        "retrieval_seconds": 0.0,
                        "total_seconds": time.perf_counter() - started,
                    }
                    return cached
                if cached is not None:
                    cache_status = "invalid"
                retrieved = time.perf_counter()
                result = search_catalog(
                    db,
                    request,
                    embedder,
                    pinned,
                    candidate_limit=max(self.rerank_candidates, request.limit)
                    if request.rerank or request.product_goal or request.concerns
                    else request.limit,
                    candidate_texts=texts,
                    qdrant=qdrant,
                    collection=collection,
                    phase_timings=phases,
                    vectors=self.vectors,
                )
        # All product data was hydrated from one pinned snapshot; release PostgreSQL
        # before potentially slow cold model loading/scoring.
        retrieval_seconds = time.perf_counter() - retrieved
        rerank_started = time.perf_counter()
        if request.rerank:
            check_deadline()
            result = apply_reranking(
                result,
                texts,
                request.model_copy(update={"query": normalize_search(request.query)}),
                self.reranker,
                defer_limit=True,
            )
            phases["reranking_seconds"] = time.perf_counter() - rerank_started
        else:
            result["reranking"] = {
                "requested": False,
                "applied": False,
                "reason": "disabled",
                "candidate_count": 0,
            }
        postprocess_started = time.perf_counter()
        result = prioritize_listing_evidence(result, request)
        if any(
            not category_allowed(row.get("category"), request.filters.storefront_id)
            for row in result["results"]
        ):
            raise CatalogError("Search results do not match the requested storefront")
        self.cache.put(key, result)
        result["cache"] = {"status": cache_status}
        phases["postprocess_seconds"] = time.perf_counter() - postprocess_started
        result["timings"] = {
            **phases,
            "retrieval_seconds": retrieval_seconds,
            "total_seconds": time.perf_counter() - started,
        }
        return result

    def warmup(self):
        started = time.perf_counter()
        with (
            connect_database(
                self.database_url, options="-c statement_timeout=10000 -c lock_timeout=3000"
            ) as db,
            create_embedder(self.settings) as embedder,
        ):
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            pinned = pin_search_build(db)
            with QdrantClient(self.qdrant_settings) as client:
                pin_qdrant_index(db, pinned, client)
            if self.settings.model != pinned["config"]["model"]:
                raise CatalogError(
                    "Configured embedding model differs from the search build; rebuild first"
                )
            embedder.verify_identity(pinned["config"]["model_digest"])
            query_vector(embedder, "moisturizer")
        self.reranker.rank("moisturizer", ["A moisturizer listing."], 1, preserve_query=True)
        return {
            "status": "ready",
            "seconds": time.perf_counter() - started,
            "build_id": pinned["build_id"],
        }
