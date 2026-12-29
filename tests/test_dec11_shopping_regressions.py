"""Regressions for state, display order, and cart actions in the clothing QA."""

from support.portal import conversation, make_tester, send_portal_message

from app.commerce_models import ShoppingState, ShoppingTask, preference_view
from app.commerce_text import budget_overrides
from app.product_search import ProductSearch


def tee(number, price, rating):
    asin = f"B{number:09d}"
    return {
        "product_id": f"amazon:{asin}",
        "title": f"Men’s cotton T-shirt {number}",
        "category": {"domain": "fashion", "family": "apparel"},
        "attributes": {},
        "price": {"amount": str(price), "currency": "USD"},
        "rating": {"average": rating, "count": 20},
        "demo_inventory": {
            "variants": [
                {
                    "sku": f"DEMO-{asin}-{1:016X}",
                    "options": {"size": "M"},
                    "quantity": 6,
                }
            ]
        },
    }


def portal_clothing(monkeypatch, request):
    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    monkeypatch.setenv("COMMERCE_NATURAL", "0")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    _, shopper = make_tester(portal, grants=["clothing"])
    cid = conversation(client, shopper, "clothing").json()["id"]

    def turn(message):
        response = send_portal_message(client, cid, shopper, message)
        assert response.status_code == 200, response.text
        return response.json()["commerce"]

    return store, cid, turn


def seed(store, cid, rows, *, tasks=None):
    task = ShoppingTask(id=1, query="Men’s cotton T-shirts", shown=rows)
    state = ShoppingState(
        storefront_id="clothing",
        tasks=[task, *(tasks or [])],
        active_task_id=1,
        displayed_task_ids=[1],
    )
    store.commit_commerce_turn(
        cid,
        "Show me men's cotton T-shirts",
        state,
        {
            "action": "recommend",
            "products": rows,
            "preferences": preference_view(state),
            "reply": "Here are four T-shirts.",
        },
        0,
    )


def test_rating_sort_and_price_choices_use_the_displayed_products(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(1, 20, 4.1), tee(2, 15, 4.9), tee(3, 17, 4.5), tee(4, 23, 4.8)]
    seed(store, cid, rows)

    def unexpected_search(*_args):
        raise AssertionError("A displayed-batch operation must not search the catalog")

    monkeypatch.setattr(ProductSearch, "search", unexpected_search)
    sorted_result = turn("Sort them by highest customer rating.")
    assert [p["product_id"] for p in sorted_result["products"]] == [
        rows[i]["product_id"] for i in (1, 3, 2, 0)
    ]
    assert [p["display_position"] for p in sorted_result["products"]] == [1, 2, 3, 4]
    assert (
        turn("from the last batch of displayed products")["products"] == sorted_result["products"]
    )
    cheapest = turn("Show me the three cheapest options..")
    assert [p["price"]["amount"] for p in cheapest["products"]] == ["15", "17", "20"]
    assert store.get(cid)["shopping_state"]["tasks"][0]["filters"]["max_price"] is None


def test_add_fourth_after_a_comparison_keeps_the_original_position(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(number, 12 + number, 4.0) for number in range(1, 5)]
    seed(store, cid, rows)

    def load(_, ids):
        return {row["product_id"]: ("clothing", row) for row in rows if row["product_id"] in ids}

    monkeypatch.setattr("app.sales_cart.load_shop_products", load)
    comparison = turn("Can you compare the 1st and 4th t shirt?")
    assert comparison["action"] == "compare"
    assert [p["product_id"] for p in comparison["products"]] == [
        rows[0]["product_id"],
        rows[3]["product_id"],
    ]
    added = turn("Fine.. Can you add the 4 th one into my cart?")
    assert added["action"] == "basket"
    assert added["basket_target"]["product_id"] == rows[3]["product_id"]
    added_again = turn(
        "From the last batch of displayed products, can you add the 4th t shirt into cart?"
    )
    assert added_again["basket_target"]["product_id"] == rows[3]["product_id"]


def test_reset_and_search_discards_previous_filters_and_keeps_the_new_batch(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(1, 21, 4.0)]
    seed(
        store,
        cid,
        rows,
        tasks=[
            ShoppingTask(id=index, query=query, filters={"min_rating": "4.0", "max_price": "25"})
            for index, query in enumerate(["skirts", "jackets", "dresses", "jeans"], 2)
        ],
    )
    fresh = {**tee(2, 22, 3.5), "title": "Women’s evening dress"}

    def search(self, request):
        assert request.filters.min_rating is None
        assert request.filters.max_price is None
        return {
            "results": [fresh],
            "query": request.query,
            "filters_applied": request.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)
    result = turn("Forget all.. Show me women's dresses")
    assert result["shopping_reset"] is True
    assert len(result["preferences"]["tasks"]) == 1
    assert [p["product_id"] for p in result["products"]] == [fresh["product_id"]]
    assert len(store.shopping_dialogue(cid)) == 2
    assert (
        turn("Sort them by highest customer rating.")["products"][0]["product_id"]
        == fresh["product_id"]
    )


def test_rating_threshold_never_becomes_a_price_floor():
    prompt = "Find men's T-shirts priced below $25, with a rating of at least 4.0."
    assert budget_overrides(prompt) == {"max_price": "24.99"}


def test_accepting_price_alternative_ranks_original_batch(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(n, price, 4) for n, price in enumerate([20, 9, 12, 8], 1)]
    seed(store, cid, rows)
    assert turn("Which has the best discount today?")["offered_price_sort"]
    cheapest = turn("Yes, please.")
    assert [r["product_id"] for r in cheapest["products"]] == [
        rows[i]["product_id"] for i in (3, 1, 2)
    ]


def test_like_a_garment_after_dresses_is_a_new_search(monkeypatch, request):
    from app.commerce_literal_search import focused_catalog_request

    store, cid, turn = portal_clothing(monkeypatch, request)
    seed(store, cid, [tee(1, 12, 4.2)])

    def search(self, query):
        assert query.product_goal.lower() == "tube tops"
        assert "like" not in query.query.lower()
        return {
            "results": [{**tee(2, 15, 4.3), "title": "Women's tube top"}],
            "filters_applied": query.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)
    result = turn("ok.. Show me something like tube tops")
    assert result["action"] == "recommend" and result["products"]
    state = ShoppingState(storefront_id="clothing")
    assert focused_catalog_request(state, "show me something like the fourth one") is None
    assert focused_catalog_request(state, "show me something like Acme Special Shirt") is None
    assert (
        focused_catalog_request(state, "show me something like dresses under $20")
        == "show me dresses under $20"
    )


def test_repeated_discount_question_offers_a_real_price_without_inventing_a_discount(
    monkeypatch, request
):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(1, 7, 4), tee(2, 14, 5), tee(3, 9, 3)]
    rows[0]["demo_inventory"]["quantity"] = 0
    seed(store, cid, rows)
    first = turn("Which has the best discount today?")
    again = turn("Which has the best discount today?")
    assert first["reply"] != again["reply"]
    assert "option 3" in again["reply"] and "$9.00" in again["reply"]
    assert "historical" in again["reply"] and again["offered_price_sort"]


def test_only_remove_the_offered_filter_after_confirmation(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    seed(store, cid, [tee(1, 15, 4.6)])

    def search(self, query):
        assert str(query.filters.min_rating) == "4.5"
        empty = bool(query.filters.attributes.get("color"))
        return {
            "results": [] if empty else [tee(1, 15, 4.6)],
            "eligible_products": 0 if empty else 1,
            "filters_applied": query.filters.model_dump(mode="json"),
            **({"available_relaxation": "color"} if empty else {}),
        }

    monkeypatch.setattr(ProductSearch, "search", search)
    turn("For task 1, set minimum rating to 4.5")
    result = turn("For task 1, set color to red")
    assert result["offered_filter_removal"] == {"task_id": 1, "field": "color"}
    assert result["preferences"]["tasks"][0]["filters"]["attributes"]["color"] == "red"
    assert turn("yes, please")["products"][0]["product_id"] == tee(1, 15, 4.6)["product_id"]


def test_storefront_rating_order_keeps_stable_positions():
    from app.sales_results import displayed_products

    rows = [tee(1, 10, 3.1), tee(2, 13, 4.9), tee(3, 9, 4.9), tee(4, 30, None)]
    sorted_rows = displayed_products(rows, "rating-desc")
    assert [row["price"]["amount"] for row in sorted_rows] == ["13", "9", "10", "30"]
    assert sorted_rows[3]["display_position"] == 4


def test_title_enrichment_does_not_fill_conflicting_or_negated_claims():
    from app.catalog_enrichment import apparel_claims

    row = tee(1, 10, 4)
    row["title"] = "Regular fit floral party dress size M"
    attrs = apparel_claims(row)
    assert {k: v["value"] for k, v in attrs.items()} == {
        "fit": "Regular fit",
        "pattern": "floral",
        "occasion": "party",
        "size": "M",
    }
    row["title"] = "Floral or striped shirt"
    assert "pattern" not in apparel_claims(row)
    row["title"] = "Not floral"
    assert not apparel_claims(row)


def test_flower_pattern_restatement_preserves_additional_instructions():
    from app.commerce_literal_search import clothing_refinement_plan

    state = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        tasks=[
            ShoppingTask(
                id=1, query="women's dresses", filters={"attributes": {"department": "womens"}}
            )
        ],
    )
    plan = clothing_refinement_plan(
        state, "Show me the women dresses which has only floral style designs in it"
    )
    assert [(c.field, c.value) for c in plan.changes] == [("attribute.style", "floral")]
    assert clothing_refinement_plan(state, "Show me red dresses with only floral designs") is None


def test_quick_decisions_use_the_visible_results(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(1, 20, 4.1), tee(2, 18, 4.9), tee(3, 17, 4.5), tee(4, 12, 4.8)]
    seed(store, cid, rows)

    def unexpected_search(*_args):
        raise AssertionError("Choosing among shown items should not re-run the search")

    monkeypatch.setattr(ProductSearch, "search", unexpected_search)
    picks = turn("pick the best three")
    assert picks["sales_shortlist"] and len(picks["products"]) == 3
    assert all(p["selection"]["roles"] for p in picks["products"])
    assert rows[3]["product_id"] in [p["product_id"] for p in picks["products"]]
    cheapest = turn("which one is cheapest?")
    assert [p["product_id"] for p in cheapest["products"]] == [rows[3]["product_id"]]
    assert "$12.00" in cheapest["reply"]


def test_aggregate_questions_and_cart_do_not_search(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(1, 20, 4.1), tee(2, 18, 4.9), tee(3, 17, 4.9)]
    rows[0]["rating"]["count"] = 320
    seed(store, cid, rows)
    best = turn("which one has the best rating?")
    assert "4.9" in best["reply"] and [p["display_position"] for p in best["products"]] == [2, 3]
    most = turn("which one has the most reviews?")
    assert "320" in most["reply"] and most["products"][0]["product_id"] == rows[0]["product_id"]
    assert "empty" in turn("My cart total")["reply"]
    monkeypatch.setattr(
        "app.sales_assistant.get_shop",
        lambda *_: {"cart_count": 2, "subtotal": "40.00", "cart": [{"line_total": "40.00"}]},
    )
    assert "$40.00" in turn("what is my cart total?")["reply"]
    assert len(store.get(cid)["shopping_state"]["tasks"][0]["shown"]) == 3


def test_comparison_does_not_treat_unreported_counts_as_ratings(monkeypatch, request):
    store, cid, turn = portal_clothing(monkeypatch, request)
    rows = [tee(1, 20, 4.1), tee(2, 18, 4.9)]
    rows[0]["rating"] = None
    rows[1]["rating"]["count"] = None
    seed(store, cid, rows)
    most = turn("which one has the most reviews?")
    assert not most["products"] and "don’t include" in most["reply"]
    best = turn("which one has the best rating?")
    assert "among the options with rating data" in best["reply"]
    assert [p["display_position"] for p in best["products"]] == [2]
