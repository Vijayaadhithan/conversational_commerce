"""Catalog filter and product identity eligibility regressions."""

import pytest
from support.catalog import make_source, product
from support.search import FakeEmbedder

from app.catalog import connect_database, import_catalog, validated_source
from app.product_search import (
    ProductFilters,
    ProductSearch,
    ProductSearchRequest,
    search_catalog,
)
from app.search_index import build_index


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
    search = ProductSearch(database_url=scratch_database)
    assert search.has_skincare_brand("aCmE")
    assert not search.has_skincare_brand("hydrating")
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
        ("office shirts", "Tactical Dress Shirt", "", False),
        ("office shirts", "Retro Bowling Button Down Shirt", "", False),
        ("office shirts", "Tailored Button-Down Shirt", "", True),
        ("shirts", "Bowling Button Down Shirt", "", True),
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
        ("shoes", "Thorlos Lite Running Crew 3-Pair Pack (Men's Shoe 10.5-11.5)", "", False),
        ("shoes for snow", "Dacomfy Men's Fur-Lined Snow Boots", "", True),
        ("shoes for snow", "Men's Arch Support Slip-On Shoes", "", False),
        ("shoes for snow", "Insulated Cold Weather Boots", "Designed for snowy conditions", True),
        ("snow boots", "Snow Boots Accessory Charms", "", False),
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
        ("clothing for a big party", "Men’s casual sweatpants", "", False),
        ("party clothing", "Boys Formal Dinner Jacket", "", False),
        ("party clothing", "Men’s Tuxedo Shirt", "", True),
        ("handkerchiefs", "Jessica London Hanky Hem Maxi Dress", "", False),
        ("handkerchiefs", "Cotton handkerchiefs", "", True),
        ("earrings", "Earring holders for silver earrings", "", False),
        ("earrings", "Stud earrings", "", True),
        ("blazers", "Plain cotton shirts", "", False),
        ("dress", "Kimono robe dressing gown", "", False),
        ("kids dresses", "Women's blue dress", "", False),
        ("kids dresses", "Girls cotton sundress", "", True),
        ("shirt", "Classic woven cufflinks for a French cuff shirt", "", False),
        ("shirt", "Collar stays for your dress shirt", "", False),
        ("shirts", "Men's Hoodies Workout Tank Tops Sweatshirt Loose T-Shirt", "", False),
        ("shirt", "Men's Hawaiian Cotton Shirt", "", True),
        ("blazers", "Navy business blazer", "", True),
        ("socks", "Heel cup inserts for socks", "", False),
        ("socks", "Cotton ankle socks", "", True),
        ("full sleeve shirt", "Long-sleeve dress shirt", "", True),
        ("long sleeve shirt", "Short sleeve shirt", "long sleeve", False),
        ("full sleeve shirt", "Sleeveless tank shirt", "", False),
        ("full sleeve shirt", "Full sleeve shirt or short sleeve shirt", "", False),
        ("handkerchiefs", "Dress shirt with tie and handkerchief", "", False),
        ("blanket", "Cloak Blanket Hoodie", "", False),
        ("girls saree", "Padded blouse for saree", "", False),
        ("sari", "Wrap Around Sari Magic Skirts", "", False),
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


@pytest.mark.parametrize(
    "values,title,valid",
    [
        ({"audience": "newborn"}, "Soft infant socks 0-3 months", True),
        ({"audience": "newborn"}, "Adult socks", False),
        ({"audience": "newborn"}, "Baby socks 6-12 months", False),
        ({"audience": "baby"}, "Men's baby blue crew socks", False),
        ({"audience": "baby"}, "Baby ruffled socks 1-8Years", False),
        ({"audience": "adult"}, "Toddler Girl Sundress", False),
        ({"designs_any": ["floral", "frill"]}, "Baby socks with ruffles", True),
        ({"designs_any": ["floral", "frill"]}, "Flower print cotton socks", True),
        ({"designs_any": ["floral"]}, "Non-floral socks", False),
        ({"designs_any": ["floral"]}, "Plain cotton socks", False),
        ({"exclude_types": ["dresses"]}, "Girls summer dress", False),
        ({"exclude_types": ["dresses"]}, "Men's cotton jacket", True),
        ({}, "Korean beauty foot masks and socks", False),
    ],
)
def test_context_sql(scratch_database, values, title, valid):
    from app.search_filters import filter_sql

    suffix, params = filter_sql(ProductFilters(storefront_id="clothing", **values))
    with connect_database(scratch_database) as db:
        n = db.execute(
            "SELECT count(*) FROM (SELECT %s::text title, 'apparel' family, 'fashion' domain, '{}'::jsonb attributes) p WHERE true"
            + suffix,
            [title, *params],
        ).fetchone()[0]
    assert bool(n) == valid


@pytest.mark.parametrize(
    "goal,title,valid",
    [
        ("socks", "Infant Anti-Skid Socks and Mittens", False),
        ("socks", "Newborn Socks 6 Pairs", True),
        ("moisturizers for men", "Men’s Lip Moisturizer Balm", False),
        ("moisturizers for men", "Men’s Moisturizing Bar Soap", False),
        ("moisturizers for men", "Men’s Face Wash and Moisturizer Set", False),
        ("moisturizers for men", "Men’s Daily Moisturizer Lotion", True),
    ],
)
def test_product_only_search(scratch_database, goal, title, valid):
    from app.search_filters import product_goal_sql

    suffix, params = product_goal_sql(goal)
    with connect_database(scratch_database) as db:
        value = db.execute(
            "SELECT count(*) FROM (SELECT %s::text title, '{}'::jsonb attributes, '{}'::jsonb document) p WHERE true"
            + suffix,
            [title, *params],
        ).fetchone()[0]
    assert bool(value) == valid


def test_spf_strength_matches_only_a_single_labelled_value(pg):
    from app.search_filters import filter_sql

    clause, values = filter_sql(ProductFilters(spf=15))
    allowed = [
        "SPF 15",
        "spf-15 spray",
        "SPF15",
        "SPF 15-1.5 Oz",
        "SPF 15-30 ml, 22 Beige Rose",
        "SPF 15 / 5 fl. oz.",
        "SPF 15 - 45 g",
        "SPF 15-2 pack",
        "SPF 15 / 2 count",
        "SPF 15-2 ct",
        "SPF 15-30ml",
    ]
    titles = allowed + [
        "SPF 15 and SPF 15+",
        "SPF 15 and SPF 30 ml",
        "SPF 15-30",
        "SPF 15 to 30",
        "SPF 150",
        "SPF 15.5",
        "SPF 15+",
        "SPF 15/30",
        "SPF 15 - 50",
        "SPF 15 and SPF 30",
        "15 oz",
        "SPF 30",
    ]
    rows = pg.execute(
        "SELECT title FROM unnest(%s::text[]) AS p(title) WHERE true " + clause, [titles, *values]
    )
    assert [row[0] for row in rows] == allowed


def test_office_non_shirt_garments_match_tailored_items(pg):
    from app.search_goals import product_goal_sql

    clause, values = product_goal_sql("pants for office wear")
    titles = [
        "Haggar Men's Pleat-Front Dress Pants",
        "Dockers Men's Relaxed Fit Comfort Khaki Pants",
        "Men's Fleece Athletic Sweatpants",
        "Women's Yoga Lounge Pants",
        "Boys Slim Navy Blue Dress Pants",
        "Slim Ski Trousers",
        "Ladies Pants Belt Casual Dress Belt",
        "Industrial Work Pants",
        "Cycling Suit with Pants",
        "Eagle Men's Non Iron Dress Shirt",
    ]
    rows = pg.execute(
        "SELECT title FROM (SELECT t AS title, '{}'::jsonb AS attributes, '{}'::jsonb AS document FROM unnest(%s::text[]) AS t) p WHERE true "
        + clause,
        [titles, *values],
    )
    assert [row[0] for row in rows] == titles[:2]


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("dress", "Office Sheath Dress"),
        ("suits", "Formal Suit"),
        ("chinos", "Tailored Chinos"),
        ("slacks", "Formal Slacks"),
    ],
)
def test_office_garment_identity(pg, goal, expected):
    from app.search_goals import product_goal_sql

    clause, values = product_goal_sql(goal + " for office wear")
    titles = [
        "Office Sheath Dress",
        "Formal Suit",
        "Tailored Chinos",
        "Formal Slacks",
        "Formal Shirt",
        "Cocktail Wedding Dress",
        "Toddler Formal Suit",
        "Suit, Dress and Gown Garment Travel Bags",
        "Formal Business Suit Vest",
        "Jacquard Suit Gold Vest for Men",
        "Quick Dry Swim Suit",
    ]
    rows = pg.execute(
        "SELECT title FROM (SELECT t AS title, '{}'::jsonb AS attributes, '{}'::jsonb AS document FROM unnest(%s::text[]) AS t) p WHERE true "
        + clause,
        [titles, *values],
    )
    hits = [r[0] for r in rows]
    assert expected in hits
    assert set(hits) <= ({expected, "Tailored Chinos"} if goal == "slacks" else {expected})
