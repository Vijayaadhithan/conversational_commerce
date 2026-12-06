"""Model protocol and PostgreSQL search generation behavior without model weights."""

import json

import httpx
import pytest
from test_catalog import make_source, product

from app.catalog import CatalogError, connect_database, import_catalog, validated_source
from app.embedding_text import DOCUMENT_BYTES, document_text
from app.embeddings import DIMENSIONS, EmbeddingSettings, OllamaEmbedder, validate_vectors
from app.product_search import (
    ProductFilters,
    ProductSearchRequest,
    pin_search_build,
    reciprocal_rank_fusion,
    search_catalog,
)
from app.search_index import build_index, verify_build


class FakeEmbedder:
    def __init__(self, batch_size=1, fail_after=None):
        self.settings = EmbeddingSettings(batch_size=batch_size)
        self.digest = "a" * 64
        self.calls = 0
        self.fail_after = fail_after

    def verify_identity(self, expected=None):
        if expected and self.digest != expected:
            raise CatalogError("Digest changed")
        return self.digest

    def embed(self, texts):
        if self.fail_after is not None and self.calls >= self.fail_after:
            raise CatalogError("Injected model failure")
        self.calls += 1
        return [[1.0] + [0.0] * (DIMENSIONS - 1) for _ in texts]


def test_document_contract_bounds_unicode_and_preserves_original():
    record = product()
    record["content"]["description"] = ["💄" * 5000]
    result = document_text(record)
    assert len(result["input"].encode()) <= DOCUMENT_BYTES
    assert result["input"].startswith("title: Example moisturizer | text: ")
    assert result["clipped"] is True
    assert len(record["content"]["description"][0]) == 5000
    assert "fragrance free" not in result["input"]


@pytest.mark.parametrize(
    "vectors", [None, [], [[0.0] * 768], [[1.0] * 767], [[float("nan")] * 768], [[True] * 768]]
)
def test_invalid_vectors_rejected(vectors):
    with pytest.raises(CatalogError):
        validate_vectors(vectors, 1)


def test_embed_protocol_checks_digest_and_disables_silent_truncation():
    seen = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": "embeddinggemma:latest", "digest": "a" * 64}]}
            )
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"embeddings": [[2.0] + [0.0] * 767]})

    with OllamaEmbedder(EmbeddingSettings(), httpx.MockTransport(handler)) as model:
        assert model.embed(["test"])[0][0] == 1.0
        with pytest.raises(CatalogError, match="digest changed"):
            model.verify_identity("b" * 64)
    assert seen[0]["truncate"] is False


def test_build_resumes_failed_batch_and_reuses_ready_generation(pg, scratch_database, tmp_path):
    make_source(tmp_path, [product(), product("B000000002")])
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()

    def quiet(*args, **kwargs):
        pass

    with connect_database(scratch_database, autocommit=True) as db:
        with pytest.raises(CatalogError, match="Injected"):
            build_index(db, FakeEmbedder(fail_after=1), quiet)
        assert db.execute("SELECT count(*) FROM commerce.search_documents").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM commerce.search_active").fetchone() == (0,)
        model = FakeEmbedder()
        result = build_index(db, model, quiet)
        assert result["products"] == 2 and model.calls == 1
        model = FakeEmbedder(fail_after=0)
        assert build_index(db, model, quiet)["status"] == "reused"
        with db.transaction():
            assert verify_build(db, result["build_id"])["products"] == 2


def test_index_verification_detects_changed_catalog(pg, scratch_database, tmp_path):
    make_source(tmp_path)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        build = build_index(db, FakeEmbedder(), lambda *args, **kwargs: None)
        db.execute(
            "UPDATE commerce.catalog_products SET document=jsonb_set(document,'{title}','\"Changed title\"')"
        )
        with db.transaction(), pytest.raises(CatalogError, match="differs"):
            verify_build(db, build["build_id"])


def test_rank_fusion_combines_independent_ranks_deterministically():
    fused = reciprocal_rank_fusion([("b", 10), ("a", 5)], [("a", 0.1), ("c", 0.2)])
    assert [item[0] for item in fused] == ["a", "b", "c"]
    assert fused[0][1]["keyword_rank"] == 2 and fused[0][1]["vector_rank"] == 1


def test_staged_enrichment_keeps_serving_build_until_both_snapshots_are_ready(
    pg, scratch_database, tmp_path
):
    make_source(tmp_path, [product()])
    with validated_source(tmp_path) as source:
        original = import_catalog(pg, source)["import_id"]
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        old = build_index(db, FakeEmbedder(), lambda *a, **kw: None)
    enriched = product()
    enriched["attributes"]["volume"] = {
        "value": "50 ml",
        "field": "/details/Item Volume",
        "status": "listing_claim",
    }
    enriched["content"]["features"] = ["Brightening lotion.", "For dry skin."]
    enriched["content_source_fields"]["features"] = ["/features/0", "/features/1"]
    make_source(tmp_path, [enriched])
    with validated_source(tmp_path) as source:
        staged = import_catalog(pg, source, activate=False)["import_id"]
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        with pytest.raises(CatalogError, match="Injected"):
            build_index(
                db, FakeEmbedder(fail_after=0), lambda *a, **kw: None, catalog_import_id=staged
            )
        assert pin_search_build(db)["import_id"] == original
        assert pin_search_build(db)["build_id"] == old["build_id"]
        build_index(db, FakeEmbedder(), lambda *a, **kw: None, catalog_import_id=staged)
        assert pin_search_build(db)["import_id"] == staged
        response = search_catalog(
            db,
            ProductSearchRequest(
                query="moisturizer",
                concerns=["dry skin", "brighten my face"],
                filters={"attributes": {"volume": "50 ml"}},
            ),
            FakeEmbedder(),
        )
        row = response["results"][0]
        assert len(row["concern_evidence"]) == 2
        assert all(item["status"] == "listing_mention" for item in row["concern_evidence"])
        assert row["variant_metadata"]["selected"]["volume"]["value"] == "50 ml"
        assert row["variant_metadata"]["purchasable_variants"] is None


def test_brand_exclusions_are_sql_constraints_and_unknown_brands_do_not_match(
    pg, scratch_database, tmp_path
):
    rows = [product(), product("B000000002"), product("B000000003")]
    rows[1]["brand"] = {"value": "Acme", "field": "/details/Brand", "status": "listing_claim"}
    rows[2]["brand"] = {"value": "Other", "field": "/details/Brand", "status": "listing_claim"}
    make_source(tmp_path, rows)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        build_index(db, FakeEmbedder(), lambda *args, **kwargs: None)
    request = ProductSearchRequest(query="moisturizer", filters={"exclude_brands": ["aCmE"]})
    result = search_catalog(pg, request, FakeEmbedder())
    assert result["eligible_products"] == 1
    assert [row["product_id"] for row in result["results"]] == ["amazon:B000000003"]


def test_filtered_search_excludes_unknowns_wrong_categories_and_over_budget(
    pg, scratch_database, tmp_path
):
    rows = [
        product(),
        product("B000000002"),
        product("B000000003", "100.00"),
        product("B000000004", "8.00"),
    ]
    rows[1]["title"] = "Fragrance free moisturizer"
    rows[1]["brand"] = {"value": "O'Reilly", "field": "/details/Brand", "status": "listing_claim"}
    for row in rows[1:3]:
        row["attributes"]["fragrance_free"] = {
            "value": True,
            "field": "/details/Scent",
            "status": "listing_claim",
        }
    rows[3]["title"] = "Cotton shirt"
    rows[3]["category"].update(domain="fashion", family="apparel")
    make_source(tmp_path, rows)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        build_index(db, FakeEmbedder(), lambda *args, **kwargs: None)
    filters = {"domain": "beauty", "max_price": "30.00", "attributes": {"fragrance_free": True}}
    result = search_catalog(
        pg, ProductSearchRequest(query="moisturizer", filters=filters), FakeEmbedder()
    )
    assert [row["product_id"] for row in result["results"]] == ["amazon:B000000002"]
    assert result["eligible_products"] == 1
    assert result["results"][0]["listing_evidence"][0]["field"] == "/title"
    filters["exclude_product_ids"] = ["amazon:B000000002"]
    model = FakeEmbedder(fail_after=0)
    assert (
        search_catalog(pg, ProductSearchRequest(query="moisturizer", filters=filters), model)[
            "results"
        ]
        == []
    )
    assert model.calls == 0
    result = search_catalog(pg, ProductSearchRequest(query="cotton shirt"), FakeEmbedder())
    assert result["results"][0]["product_id"] == "amazon:B000000004"
    for brand, expected in [("o'reilly", 1), ("' OR true --", 0)]:
        result = search_catalog(
            pg, ProductSearchRequest(query="moisturizer", filters={"brand": brand}), FakeEmbedder()
        )
        assert result["eligible_products"] == expected


def test_catalog_switch_requires_a_matching_complete_search_build(pg, scratch_database, tmp_path):
    make_source(tmp_path)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        old = build_index(db, FakeEmbedder(), lambda *args, **kwargs: None)
    changed = product("B000000002")
    changed["title"] = "A completely different listing"
    make_source(tmp_path, [changed])
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with pytest.raises(CatalogError, match="No complete search"):
        pin_search_build(pg)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        with pytest.raises(CatalogError):
            build_index(db, FakeEmbedder(fail_after=0), lambda *args, **kwargs: None)
        assert db.execute("SELECT build_id FROM commerce.search_active").fetchone() == (
            old["build_id"],
        )


@pytest.mark.parametrize(
    "filters",
    [
        {"min_price": "30", "max_price": "10"},
        {"max_price": "NaN"},
        {"attributes": {"fragrance_free": "true"}},
        {"attributes": {"skin_type": True}},
        {"attributes": {"unsupported": "value"}},
        {"brand": "\x00"},
        {"attributes": {"color": "\x00"}},
    ],
)
def test_bad_filters_rejected(filters):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProductFilters(**filters)


def test_product_identity_gates_both_retrieval_paths_and_department_aliases(
    pg, scratch_database, tmp_path
):
    titles = [
        "Face moisturizer for dry skin",
        "Body and hand lotion",
        "Curly shampoo",
        "Crochet braid",
        "Women's running shoes",
        "Men's running shoes",
    ]
    rows = [product(f"B{i:09d}") for i in range(1, 7)]
    for row, title in zip(rows, titles):
        row["title"] = title
    rows[4]["attributes"]["department"] = {
        "value": "Women's",
        "field": "/details/Department",
        "status": "listing_claim",
    }
    rows[5]["attributes"]["department"] = {
        "value": "Mens",
        "field": "/details/Department",
        "status": "listing_claim",
    }
    make_source(tmp_path, rows)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        build_index(db, FakeEmbedder(), lambda *a, **kw: None)
        for goal, expected in [
            ("face moisturizer", "amazon:B000000001"),
            ("shampoo", "amazon:B000000003"),
        ]:
            result = search_catalog(
                db, ProductSearchRequest(query=goal, product_goal=goal), FakeEmbedder()
            )
            assert result["eligible_products"] == 1
            assert [row["product_id"] for row in result["results"]] == [expected]
        result = search_catalog(
            db,
            ProductSearchRequest(
                query="shoes",
                product_goal="shoes",
                filters={"attributes": {"department": "womens"}},
            ),
            FakeEmbedder(),
        )
        assert [row["product_id"] for row in result["results"]] == ["amazon:B000000005"]


@pytest.mark.parametrize(
    "goal,title,content,expected",
    [
        ("red lipstick", "Empty Lipstick Tubes", "", False),
        ("lipstick", "Lipstick Brooch Lapel Pin", "", False),
        ("lipstick", "Red lipstick", "", True),
        (
            "red lipstick",
            "Pink lipstick",
            "Find your perfect red lipstick among our other shades",
            False,
        ),
        (
            "silver necklace",
            "Alloy Necklace",
            "silver necklace gold necklace cheap necklace",
            False,
        ),
        ("handbag", "Handbag Organizer Insert", "", False),
        ("handbag", "Cosmetic Toiletry Handbag", "", False),
        ("handbag", "Leather Shoulder Handbag", "", True),
        ("handbag", "Foldable Handbag Holder Purse Hook", "", False),
        ("handbag", "Purse Strap Replacement for Handbags", "", False),
        ("handbag with a shoulder strap", "Leather Handbag with Shoulder Strap", "", True),
        ("handbag holder", "Foldable Handbag Holder Purse Hook", "", True),
        ("razor blades", "Single Edge Razor Blades", "Fits scrapers for removing paint", False),
        ("razor blades", "Double Edge Razor Blades", "For shaving", True),
        ("razor blades", "Single Edge Razor Blades", "For scraping, trimming and cutting", False),
        ("razor blades", "Single Edge Razor Blades", "", False),
        ("razor blades", "40 Box Razor Blades Disposable Shavers", "", False),
        ("razor blades", "Mens Shaver Replacement Blades", "", True),
        ("running shoes", "Running Shoe Charm", "", False),
        ("running shoes", "Winter Ankle Shoes Boots", "", False),
        ("running shoes", "Women's Running Shoes", "", True),
        ("running shoes", "Women's Running Shorts Black Tap Shoe", "", False),
        ("running shoes", "Running Shoe Socks", "", False),
        ("sneakers for women", "Women's Platform Wedge Booties Casual Shoes", "", False),
        ("sneakers for women", "Women's Casual Sandal Shoes", "", False),
        ("sneakers for women", "Women's Canvas Low Top Sneaker", "", True),
        ("sneakers for women", "Women's Athletic Sneakers", "", True),
        ("sneakers for women", "Shoe Charms for Sneakers", "", False),
        ("shoes for women", "Women's Platform Wedge Booties Casual Shoes", "", True),
        (
            "running shoes",
            "Thorlos Lite Running Crew 3-Pair Pack (Men's Shoe 10.5-11.5)",
            "",
            False,
        ),
        ("running shoes", "Reflective Shoelaces with Metallic Tips for Running Shoes", "", False),
        ("running shoes", "Girls Kawa Slide (GS/PS) Running Shoe", "", False),
        ("running shoes", "Slide-resistant Running Shoes with Reflective Shoelaces", "", True),
        ("maternity clothing", "Women's Maternity Dress", "", True),
        ("maternity clothing", "Pregnancy Bra Extender with Four Hooks", "", False),
        ("maternity clothing", "Compression Socks for Running, Travel and Pregnancy", "", False),
        ("maternity socks", "Maternity Compression Socks", "", True),
        ("shoes", "Adjustable Shoe Tree Stretcher Boot Holder", "", False),
        ("shoes", "Foam Shoe Trees for Pointed Toed Shoes", "", False),
        ("shoe tree", "Adjustable Shoe Tree Stretcher Boot Holder", "", True),
        ("shoes", "Shoe Goo Footwear Adhesive Coating", "", False),
        ("shoes", "Decorative Rhinestone Ribbon Bow Shoe Clip", "", False),
        ("shoe glue", "Shoe Glue Footwear Adhesive Coating", "", True),
        ("perfume", "Perfume Fixative for Cosmetics Supplies", "", False),
        ("perfume", "Empty Perfume Bottle", "", False),
        ("perfume", "Floral Eau de Parfum Perfume", "", True),
        ("perfume fixative", "Perfume Fixative for Cosmetics Supplies", "", True),
        ("necklace", "Silver Necklace", "", True),
        ("necklace", "Necklace Display Holder", "", False),
        ("sunglasses", "Retro UV400 Sunglasses", "", True),
        ("sunglasses", "Men's Italian Leather Belt", "", False),
        ("sunglasses", "Hard Shell Sunglasses Case", "", False),
        ("sunglasses case", "Hard Shell Sunglasses Case", "", True),
        ("shampoos", "Leave-in Hair Conditioner", "", False),
        ("dandruff shampoo", "Sensitive Scalp Shampoo", "", False),
        ("dandruff shampoo", "Shampoo for dry scalp", "Formulated for dandruff", True),
        ("dandruff shampoo", "Shampoo and Scalp Toning Brush", "For dandruff", False),
        (
            "dandruff shampoo",
            "Scalp Oil Applicator, Head Scrubber Brush, Shower Shampoo Comb",
            "For dandruff",
            False,
        ),
        ("dandruff shampoo", "Hair Darkening Shampoo Bar", "Helps with dandruff", False),
        ("dandruff shampoo", "Daily Shampoo", "This formula is not for dandruff", False),
        ("dandruff shampoo", "Organic Nettle Shampoo ( Dandruff)", "", True),
        ("black crossbody bag", "Black Crossbody Phone Case and Wallet", "", False),
        ("black crossbody bag", "Black Crossbody Leather Shoulder Strap for Small Bags", "", False),
        ("black crossbody bag", "Black Cross-Body Handbag with Adjustable Strap", "", True),
        (
            "black cross-body bag",
            "Clear Stadium Approved Crossbody Purse With Black Trim",
            "",
            False,
        ),
        ("moisturizer", "Moisturizing Clay Mask", "", False),
        ("shirt with pockets", "Cotton shirt", "No pockets", False),
        ("shirt with pockets", "Cotton shirt", "Two chest pockets", True),
    ],
)
def test_misleading_product_name_gate(scratch_database, goal, title, content, expected):
    from psycopg.types.json import Jsonb

    from app.product_search import product_goal_sql

    suffix, values = product_goal_sql(goal)
    document = {"title": title, "content": {"features": [content], "description": []}}
    with connect_database(scratch_database) as db:
        result = db.execute(
            "SELECT count(*) FROM (SELECT %s::text AS title, %s::jsonb AS document, '{}'::jsonb AS attributes) p WHERE true"
            + suffix,
            [title, Jsonb(document), *values],
        ).fetchone()[0]
    assert bool(result) == expected


@pytest.mark.parametrize(
    "storefront,family,goal,title,attributes,expected",
    [
        (
            "footwear",
            "footwear",
            "running shoes for boys",
            "Nike Girl's Star Runner Running Shoes",
            {"department": "Boys"},
            False,
        ),
        (
            "footwear",
            "footwear",
            "running shoes for boys",
            "Running Shoes for Boys and Girls",
            {"department": "Boys"},
            True,
        ),
        (
            "clothing",
            "apparel",
            "cotton shirt",
            "Men's Cotton Workout Shirt",
            {"material": "100% Spandex"},
            False,
        ),
        (
            "clothing",
            "apparel",
            "cotton shirt",
            "Men's Cotton Blend Shirt",
            {"material": "95% cotton, 5% spandex"},
            True,
        ),
    ],
)
def test_search_rejects_explicit_listing_conflicts(
    scratch_database, storefront, family, goal, title, attributes, expected
):
    from psycopg.types.json import Jsonb

    from app.search_filters import filter_sql, product_goal_sql

    filters = ProductFilters(
        storefront_id=storefront,
        attributes={"department": "boys"} if storefront == "footwear" else {},
    )
    scope, scope_params = filter_sql(filters)
    identity, identity_params = product_goal_sql(goal)
    with connect_database(scratch_database) as db:
        result = db.execute(
            """SELECT count(*) FROM (
                SELECT %s::text AS title, %s::text AS family, 'fashion' AS domain,
                       '{}'::jsonb AS document, %s::jsonb AS attributes
            ) p WHERE true"""
            + scope
            + identity,
            [
                title,
                family,
                Jsonb({k: {"value": v} for k, v in attributes.items()}),
                *scope_params,
                *identity_params,
            ],
        ).fetchone()[0]
    assert bool(result) == expected


def test_material_conflicts_and_wrong_selected_color_cannot_satisfy_filters(pg):
    from psycopg.types.json import Jsonb

    from app.product_search import filter_sql, product_goal_sql

    suffix, params = filter_sql(ProductFilters(attributes={"material": "Cotton"}))
    document = {"quality": {"warnings": ["conflicting_material_composition"]}}
    attributes = {"material": {"value": "Cotton"}}
    assert (
        pg.execute(
            "SELECT count(*) FROM (SELECT %s::jsonb AS document, %s::jsonb AS attributes) p WHERE true"
            + suffix,
            [Jsonb(document), Jsonb(attributes), *params],
        ).fetchone()[0]
        == 0
    )
    suffix, params = product_goal_sql("red lipstick")
    document = {"title": "Red and pink lipstick", "content": {"features": [], "description": []}}
    attributes = {"color": {"value": "Pink"}}
    assert (
        pg.execute(
            "SELECT count(*) FROM (SELECT %s::text AS title, %s::jsonb AS document, %s::jsonb AS attributes) p WHERE true"
            + suffix,
            [document["title"], Jsonb(document), Jsonb(attributes), *params],
        ).fetchone()[0]
        == 0
    )
