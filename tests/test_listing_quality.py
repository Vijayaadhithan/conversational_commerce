"""Regression checks for partial matches, source evidence, and metadata recovery."""

import pytest
from support.catalog import listing

from app.catalog_enrichment import enrich_record
from app.listing_explanations import concern_evidence, concern_reasons
from app.listing_quality import listing_quality, prioritize_listing_evidence, title_product_type
from app.product_search import ProductSearchRequest


def test_duplicate_titles_do_not_fill_the_recommendation_list():
    from copy import deepcopy

    request = ProductSearchRequest(query="jacket", product_goal="jacket", limit=3)
    first = {
        "product_id": "one",
        "title": "Acme Soft Jacket",
        "brand": {"value": "Acme"},
        "ranking": {},
        "listing_quality": {"supported_concerns": 1},
    }
    duplicate = {**deepcopy(first), "product_id": "two", "title": "ACME soft jacket!"}
    other = {**deepcopy(first), "product_id": "three", "title": "Acme Hooded Coat"}
    response = prioritize_listing_evidence(
        {"method": "test", "results": [first, duplicate, other]}, request
    )
    assert [row["product_id"] for row in response["results"]] == ["one", "three"]
    assert response["selection"]["near_duplicates_skipped"] == 1


def test_more_complete_matches_are_not_padded_with_weaker_options():
    request = ProductSearchRequest(
        query="soft office jacket", product_goal="jacket", concerns=["comfy for office", "soft"]
    )
    rows = [
        {"product_id": str(i), "ranking": {}, "listing_quality": {"supported_concerns": count}}
        for i, count in enumerate([1, 2, 1])
    ]
    result = prioritize_listing_evidence({"method": "test", "results": rows}, request)
    assert [row["product_id"] for row in result["results"]] == ["1"]


def test_negative_style_feedback_ranks_away_from_the_property_without_changing_filters():
    request = ProductSearchRequest(
        query="less floral perfume", product_goal="perfume", avoid_terms=["floral", "flower"]
    )
    records = []
    for i, title in enumerate(
        ["Soft Floral Flower Perfume", "Woody Musk Perfume", "Non-floral Perfume"]
    ):
        row = listing()
        row.update(product_id=str(i), title=title, ranking={})
        row["listing_quality"] = listing_quality(row, request, [])
        records.append(row)
    result = prioritize_listing_evidence({"method": "test", "results": records}, request)
    assert [row["product_id"] for row in result["results"]] == ["1", "2"]
    assert records[0]["listing_quality"]["feedback_conflicts"] == ["floral", "flower"]
    assert request.filters.model_dump(exclude_defaults=True) == {}
    only = prioritize_listing_evidence({"method": "test", "results": [records[0]]}, request)
    assert only["results"] and only["results"][0]["listing_quality"]["cautions"]


def test_style_similarity_keeps_different_model_numbers_and_brands():
    from app.listing_quality import same_listing_style

    def row(title, brand="Acme"):
        return {"title": title, "brand": {"value": brand}}

    title = "Acme Casual Soft Lightweight Long Sleeve Cotton Button Down Office Shirt Breathable Everyday"
    assert same_listing_style(row(title), row(title + " Blue"))
    assert not same_listing_style(row(title + " Model 20"), row(title + " Model 30"))
    assert not same_listing_style(row(title), row(title, "Another"))


@pytest.mark.parametrize("title", ["Soft Christmas Sweater", "Comfortable Cycling Jersey"])
def test_unrequested_holiday_or_sports_uniform_is_not_an_office_match(title):
    row = listing("Comfortable fit for office workwear.")
    row["title"] = title
    row["category"]["family"] = "apparel"
    request = ProductSearchRequest(
        query="comfortable office clothing", product_goal="clothing", concerns=["comfy for office"]
    )
    assert "unrequested_format" in {
        item["code"] for item in listing_quality(row, request, [])["cautions"]
    }
    request.product_goal = title
    assert not listing_quality(row, request, [])["cautions"]


@pytest.mark.parametrize(
    "title,family,expected",
    [
        ("Face Moisturizer Face Cream", "skin_care", "Moisturizer"),
        ("Sterling Silver Necklace Pendant", "jewelry", "Necklace"),
        ("Leather Crossbody Shoulder Bag Handbag", "bags", "Crossbody"),
        ("Shampoo and Conditioner Kit", "hair_care", None),
        ("Shoe Charm", "footwear", "Shoe Charm"),
        ("Handbag Organizer Insert", "bags", "Handbag Organizer"),
    ],
)
def test_product_identity_aliases_and_accessories(title, family, expected):
    assert title_product_type(title, family) == expected


def test_metadata_recovers_recipient_and_coordinated_types_with_source():
    row = listing(
        "Suitable for dry, sensitive and normal skin.", "Hair type: Curly & Wavy.", "100% Cotton"
    )
    row["title"] = "Women's Running Shoes"
    row["category"].update(domain="fashion", family="footwear")
    result = enrich_record(row, {})
    attrs = result["attributes"]
    assert attrs["department"]["value"] == "Women's"
    assert attrs["department"]["field"] == "/title"
    assert attrs["skin_type"]["value"] == "dry, sensitive and normal"
    assert attrs["hair_type"]["value"] == "Curly & Wavy"
    assert attrs["material"]["value"] == "100% Cotton"
    assert result["availability"] is None
    assert concern_evidence(result, ["dry skin"])[0]["support"] == "positive"


def test_conflicting_material_is_not_invented_or_silently_accepted():
    row = enrich_record(listing("100% Cotton", "Soft 60% cotton, 40% polyester blend."), {})
    assert not row["attributes"].get("material")
    assert "conflicting_material_composition" in row["quality"]["warnings"]
    quality = listing_quality(
        row, ProductSearchRequest(query="cotton shirt", product_goal="cotton shirt"), []
    )
    assert quality["cautions"][0]["code"] == "conflicting_material"


def test_missing_and_ambiguous_recipient_stays_unknown():
    row = listing()
    row["category"].update(domain="fashion", family="jewelry")
    row["title"] = "Necklace gift for women"
    assert not enrich_record(row, {})["attributes"].get("department")
    row["title"] = "Men and Women Necklace"
    assert not enrich_record(row, {})["attributes"].get("department")


def test_explanation_finds_missed_brightness_but_not_ingredient_inference():
    row = listing("Reveals radiance and brightness.", "Contains niacinamide.")
    item = concern_evidence(row, ["lightens my face"])[0]
    assert item["support"] == "positive"
    assert item["evidence"][0]["text"] == "Reveals radiance and brightness."
    assert (
        concern_evidence(listing("Contains niacinamide."), ["lightens my face"])[0]["status"]
        == "not_stated"
    )


def test_selected_color_evidence_is_visible_in_product_reasons():
    from app.commerce import explain_products
    from app.commerce_models import ShoppingTask
    from app.product_search import listing_evidence

    row = listing()
    row["title"] = "Lipstick shade 106"
    row["attributes"]["color"] = {
        "value": "Red, Lovely Rouge",
        "field": "/details/Color",
        "status": "listing_claim",
    }
    row["listing_evidence"] = listing_evidence(row, "red lipstick")
    explained = explain_products([row], ShoppingTask(id=1, query="red lipstick"))[0]
    assert any(
        "Red, Lovely Rouge" in reason and "/details/Color" in reason
        for reason in explained["why_recommended"]
    )


def test_negative_and_conflicting_mentions_are_not_positive_reasons():
    row = listing("Suitable for sensitive skin.", "Not suitable for sensitive skin.")
    item = concern_evidence(row, ["sensitive skin"])[0]
    assert item["support"] == "mixed"
    assert any(e["text"] == "Not suitable for sensitive skin." for e in item["evidence"])
    assert "conflicting wording" in concern_reasons([item])[0]
    item = concern_evidence(listing("Not a brightening product."), ["brighten my face"])[0]
    assert item["support"] == "negated"
    assert "negates this requirement" in concern_reasons([item])[0]
    item = concern_evidence(
        listing("Suitable for sensitive skin. Not suitable for sensitive skin."), ["sensitive skin"]
    )[0]
    assert item["support"] == "mixed"
    item = concern_evidence(
        listing("No added fragrance, suitable for sensitive skin."), ["sensitive skin"]
    )[0]
    assert item["support"] == "positive"


def test_ingredient_heading_and_single_ingredient_recovery_stays_literal():
    row = enrich_record(listing("Ingredients:", "Water, Glycerin, Alcohol Denat."), {})
    assert row["attributes"]["ingredients"]["value"] == "Water, Glycerin, Alcohol Denat"
    assert row["attributes"]["ingredients"]["field"] == "/features/1"
    row = enrich_record(
        listing("Ingredients: Petrolatum.", "Inactive Ingredients: Water, Glycerin."), {}
    )
    assert row["attributes"]["ingredients"]["value"] == "Petrolatum"
    assert row["attributes"]["inactive_ingredients"]["value"] == "Water, Glycerin"
    assert not enrich_record(listing("Ingredients:", "Apply twice daily."), {})["attributes"].get(
        "ingredients"
    )
    for text in ["All-day Colorcoat -", "Formulated by Dr.", ">", "Heart Bath Ball 1.77oz (50g)"]:
        assert not enrich_record(listing("Ingredients:", text), {})["attributes"].get("ingredients")


def test_keyword_inventory_is_weak_not_supporting_evidence():
    text = "shirts short sleeve shirts long sleeve shirts on sale shirts blue shirts black shirts red shirts white shirts large shirts small shirts pocket shirts fashion shirts slim shirts cheap shirts warm shirts cool"
    item = concern_evidence(listing(text), ["pocket"])[0]
    assert item["support"] == "weak"
    text = "mens shirts short sleeve casual long button down clearance polo big and tall under with pocket wrinkle free blue slim fit pockets flannel blacktshirt work price style dress shirt red sale prime medium small warm cotton pullover"
    assert concern_evidence(listing(text), ["with pockets"])[0]["support"] == "weak"


def test_quality_returns_fewer_supported_matches_and_uses_partial_matches_as_fallback():
    request = ProductSearchRequest(
        query="brightening skin care",
        product_goal="skin care",
        concerns=["lightens my face", "less chemical"],
    )
    records = [listing("No benefit stated."), listing("Brightening."), listing("Brightening.")]
    records[2]["title"] = "Facial Chemical Peel"
    rows = []
    for i, row in enumerate(records):
        evidence = concern_evidence(row, request.concerns)
        rows.append(
            {
                "product_id": str(i),
                "ranking": {},
                "listing_quality": listing_quality(row, request, evidence),
            }
        )
    result = prioritize_listing_evidence({"method": "test", "results": rows}, request)
    assert [r["product_id"] for r in result["results"]] == ["1"]
    partial = prioritize_listing_evidence({"method": "test", "results": [rows[0]]}, request)
    assert partial["results"] == [rows[0]]
    assert rows[1]["listing_quality"]["unverified_concerns"] == 1
    assert rows[2]["listing_quality"]["cautions"][0]["code"] == "unrequested_format"


@pytest.mark.parametrize(
    "goal,title,code",
    [
        ("handbag", "Girls Mini Handbag", "child_sizing"),
        ("lipstick", "Lipstick Gift Set with Ring", "bundle"),
        ("necklace", "Personalized Nameplate Necklace", "personalization"),
    ],
)
def test_unrequested_special_cases_rank_lower_but_explicit_requests_are_respected(
    goal, title, code
):
    row = listing()
    row["title"] = title
    request = ProductSearchRequest(query=goal, product_goal=goal)
    assert code in {c["code"] for c in listing_quality(row, request, [])["cautions"]}
    request.product_goal = title
    assert not listing_quality(row, request, [])["cautions"]


@pytest.mark.parametrize(
    "title",
    [
        "ABUCIYO 2 Piece Yoga Set Gym Fitness Clothes Floral Print Bra Long Pants Running Tights Jogging Leggings",
        "Comfortable Sports Bra",
    ],
)
def test_exercise_outfits_are_not_promoted_for_an_office_goal(title):
    row = listing("Soft comfortable fabric for office, yoga, running and any occasion.")
    row["title"] = title
    row["category"]["family"] = "apparel"
    request = ProductSearchRequest(
        query="office clothing", product_goal="clothing", concerns=["comfy for office"]
    )
    assert "unrequested_format" in {
        c["code"] for c in listing_quality(row, request, [])["cautions"]
    }
    request.concerns = ["office and gym"]
    assert not listing_quality(row, request, [])["cautions"] or all(
        c["text"] != "This is exercise clothing; the title does not establish an office outfit."
        for c in listing_quality(row, request, [])["cautions"]
    )


def test_wedding_accessories_do_not_promote_a_glasses_storage_case():
    row = listing("Minimalist understated design for any occasion.")
    row["title"] = "MANUOQI Sunglasses Case, Portable Zipper Glasses Case"
    request = ProductSearchRequest(
        query="understated wedding accessories",
        product_goal="fashion accessories",
        concerns=["understated for a wedding"],
    )
    evidence = concern_evidence(row, request.concerns)
    assert evidence[0]["support"] != "positive"
    assert {item["concern"] for item in evidence[0]["components"]} == {"understated", "wedding"}
    assert "unrequested_format" in {
        c["code"] for c in listing_quality(row, request, evidence)["cautions"]
    }
    request.product_goal = "sunglasses case"
    assert not listing_quality(row, request, evidence)["cautions"]


@pytest.mark.parametrize(
    "title",
    [
        "Mr and Mrs Hats, Bride and Groom Caps, Newlywed Honeymoon Gift, Matching Wedding Baseball Caps and Can Coolers",
        "NECARSIN Bachelorette Sunglasses Heart Shaped Sunglasses Party Decorations",
    ],
)
def test_novelty_wedding_items_are_not_promoted_for_understated_accessories(title):
    row = listing("Understated wedding style.")
    row["title"] = title
    request = ProductSearchRequest(
        query="understated wedding accessories", product_goal="fashion accessories"
    )
    assert "unrequested_format" in {
        c["code"] for c in listing_quality(row, request, [])["cautions"]
    }
    request.product_goal = title
    assert "unrequested_format" not in {
        c["code"] for c in listing_quality(row, request, [])["cautions"]
    }


def test_generic_walking_search_does_not_promote_unrequested_rubber_knee_boots():
    row = listing("Comfortable for walking all day.")
    row["title"] = "TINGLEY Rubber 31144 15-Inch Knee Boot, Size 13, Black"
    row["category"]["family"] = "footwear"
    request = ProductSearchRequest(
        query="walking footwear", product_goal="footwear", concerns=["walking all day"]
    )
    assert "unrequested_format" in {
        c["code"] for c in listing_quality(row, request, [])["cautions"]
    }
    request.product_goal = "rubber knee boots"
    assert not listing_quality(row, request, [])["cautions"]


@pytest.mark.parametrize(
    "title",
    [
        "Pillow Slides Slippers, Massage Shower Bathroom Slipper",
        "Massage Bubble Slides Spa Slippers for Women Men",
        "House Shoes Indoor Outdoor, Cotton Bedroom Slippers",
    ],
)
def test_walking_goal_cautions_indoor_footwear_but_honors_explicit_slipper_request(title):
    row = listing("Comfortable for walking all day.")
    row["title"] = title
    row["category"]["family"] = "footwear"
    request = ProductSearchRequest(
        query="walking footwear", product_goal="footwear", concerns=["walking all day"]
    )
    assert "unrequested_format" in {
        c["code"] for c in listing_quality(row, request, [])["cautions"]
    }
    request.product_goal = "slippers"
    assert not listing_quality(row, request, [])["cautions"]


def test_walking_sandals_do_not_get_an_indoor_footwear_caution():
    row = listing("Cushioned footbed.")
    row["title"] = "Women's Walking Sandals with Arch Support"
    row["category"]["family"] = "footwear"
    request = ProductSearchRequest(
        query="walking footwear", product_goal="footwear", concerns=["walking all day"]
    )
    assert not listing_quality(row, request, [])["cautions"]


def test_infant_recipient_means_child_sizing_is_expected():
    req = ProductSearchRequest(
        query="newborn socks", product_goal="socks", filters={"audience": "newborn"}
    )
    item = listing()
    item["title"] = "Newborn Baby Girls Socks"
    assert "child_sizing" not in {x["code"] for x in listing_quality(item, req, [])["cautions"]}
