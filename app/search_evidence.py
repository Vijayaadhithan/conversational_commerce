"""Fuse ranked candidates and evaluate listing, bundle and fallback evidence."""

import re

from app.search_filters import filter_sql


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
