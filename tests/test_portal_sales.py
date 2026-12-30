"""Storefront sales, variant selection, and grounded service answers."""

from uuid import uuid4

import pytest
from support.portal import conversation, make_tester, send_portal_message


@pytest.mark.parametrize(
    "shortlist_request",
    [
        "Could you show me one shampoo and two moisturizers please?",
        "Could you pick 1 product from shampoo and 2 from moisturizer?",
    ],
)
def test_sales_shortlist_comparison_cart_and_idempotent_variant_resume(
    monkeypatch, request, shortlist_request
):
    from app import sales_cart
    from app.commerce_models import ShoppingState, ShoppingTask, preference_view
    from app.product_search import ProductSearch

    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    _, shopper = make_tester(portal)
    cid = conversation(client, shopper).json()["id"]

    def listing(number, title, price, sizes):
        asin = f"B{number:09d}"
        return {
            "product_id": f"amazon:{asin}",
            "title": title,
            "category": {"domain": "beauty", "family": "skin_care"},
            "attributes": {},
            "price": {"amount": str(price), "currency": "USD"},
            "demo_inventory": {
                "variants": [
                    {
                        "sku": f"DEMO-{asin}-{i:016X}",
                        "options": {"size": size},
                        "quantity": 4,
                    }
                    for i, size in enumerate(sizes, 1)
                ]
            },
        }

    shampoo = listing(1, "Shampoo A", 12, ["S"])
    other_shampoo = listing(2, "Shampoo B", 14, ["S"])
    moisturizer = listing(3, "Moisturizer A", 21, ["S", "M"])
    cheaper = listing(4, "Moisturizer B", 18, ["S"])
    other_shampoo["demo_inventory"]["variants"][0]["quantity"] = 0
    rows = [other_shampoo, shampoo, moisturizer, cheaper]
    catalog = {row["product_id"]: ("beauty", row) for row in rows}

    def load(_, ids):
        return {key: catalog[key] for key in ids if key in catalog}

    monkeypatch.setattr(sales_cart, "load_shop_products", load)
    monkeypatch.setattr("app.portal_shop.load_shop_products", load)
    state = ShoppingState(
        storefront_id="beauty",
        tasks=[ShoppingTask(id=1, query="shampoo"), ShoppingTask(id=2, query="moisturizer")],
        active_task_id=2,
    )
    store.commit_commerce_turn(
        cid,
        "Find shampoo under $15 and moisturizer under $25",
        state,
        {
            "action": "multi",
            "products": rows,
            "groups": [
                {"task_id": 1, "query": "Shampoo", "products": rows[:2]},
                {"task_id": 2, "query": "Moisturizer", "products": rows[2:]},
            ],
            "reply": "Found options for both requests.",
        },
        0,
    )

    def turn(message, *, key=None, headers=None, **body):
        return send_portal_message(
            client, cid, shopper if headers is None else headers, message, key=key, **body
        )

    def result(message, **kwargs):
        response = turn(message, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    assert client.get("/portal/me", headers=shopper).json()["sales_shortlists"] is True
    ambiguous = result("Compare options 1 and 2 and save the cheaper one.")
    assert "include the product group" in ambiguous["reply"]
    priced = result("Compare options 1 and 2 for moisturizer and save the cheaper one.")
    assert [item["product_id"] for item in priced["commerce"]["basket_items"]] == [
        cheaper["product_id"]
    ]
    assert "Saved to your wishlist" in priced["reply"]
    chosen = result(shortlist_request)
    assert chosen["commerce"]["sales_shortlist"] is True
    expected = [row["product_id"] for row in (shampoo, moisturizer, cheaper)]
    assert [row["product_id"] for row in chosen["commerce"]["products"]] == expected
    comparison = result("Compare the two moisturizers.")
    assert comparison["commerce"]["action"] == "compare"
    assert [row["product_id"] for row in comparison["commerce"]["products"]] == expected[1:]
    assert "lowest historical price" in comparison["reply"]

    combined = result("Compare the moisturizers and add the cheaper one.")
    assert [row["product_id"] for row in combined["commerce"]["basket_items"]] == [expected[-1]]
    variants = moisturizer["demo_inventory"]["variants"]
    for variant in variants:
        variant["quantity"] = 0
    blocked_cart = result("Add all three from my shortlist.")
    assert "unavailable" in blocked_cart["reply"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 1
    for variant in variants:
        variant["quantity"] = 4
    picker = result("Add all three from my shortlist.")
    assert [
        row["product"]["product_id"] for row in picker["commerce"]["sales_variants"]
    ] == expected[1:2]
    cart_before = client.get("/portal/shop", headers=shopper).json()["cart_count"]
    assert cart_before == 1
    chosen_variant = moisturizer["demo_inventory"]["variants"][1]["sku"]
    payload = {
        "turn_id": picker["message_id"],
        "choices": {moisturizer["product_id"]: chosen_variant},
    }
    _, other = make_tester(portal, "other-sales-user")
    assert turn("Use these variants", headers=other, cart_variants=payload).status_code == 404
    key = str(uuid4())
    if "2 from" in shortlist_request:
        response_message, response_fields = "Medium", {}
    else:
        response_message, response_fields = "Use these variants", {"cart_variants": payload}
    added = result(response_message, key=key, **response_fields)
    assert [row["product_id"] for row in added["commerce"]["basket_items"]] == expected
    assert added["commerce"]["basket_items"][1]["sku"] == chosen_variant
    assert result(response_message, key=key, **response_fields) == added
    stale = result("Use these variants", cart_variants=payload)
    assert "no longer active" in stale["reply"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 4

    cart_key = str(uuid4())
    cart_message = "Actually, remove the expensive one from my cart."
    removed = result(cart_message, key=cart_key)
    assert removed["commerce"]["basket_items"][0]["sku"] == chosen_variant
    assert result(cart_message, key=cart_key) == removed
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 3
    shampoo["price"] = cheaper["price"]
    assert "single highest-priced item" in result(cart_message)["reply"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 3

    state.active().shown = [moisturizer, cheaper]
    store.commit_commerce_turn(
        cid,
        "Show me these two moisturizers",
        state,
        {
            "action": "recommend",
            "products": [moisturizer, cheaper],
            "preferences": preference_view(state),
            "reply": "Here are two moisturizers.",
        },
        store.get(cid)["state_version"],
    )
    candidate = listing(5, "Moisturizer C", 16, ["S"])
    candidate["attributes"]["fragrance_free"] = {"value": True, "field": "/details/Fragrance"}
    catalog[candidate["product_id"]] = ("beauty", candidate)
    searches = []

    def find(self, request):
        searches.append(request)
        return {"results": [candidate], "filters_applied": request.filters.model_dump(mode="json")}

    monkeypatch.setattr(ProductSearch, "search", find)
    sort = {"sales_result_sort": "price-asc"} if "2 from" in shortlist_request else {}
    comparison_reference = moisturizer if sort else cheaper
    combined_search = result(
        "Show me a cheaper moisturizer, compare it with the second one, and save whichever is gentler.",
        **sort,
    )
    assert combined_search["commerce"]["action"] == "compare"
    assert [item["product_id"] for item in combined_search["commerce"]["products"]] == [
        candidate["product_id"],
        comparison_reference["product_id"],
    ]
    assert searches and str(searches[0].filters.max_price) == ("20.99" if sort else "17.99")
    assert "fragrance-free" in combined_search["reply"]
    assert "can’t verify which is gentler" in combined_search["reply"]
    assert len(client.get("/portal/shop", headers=shopper).json()["wishlist"]) == 1
    saved = result("Save option 1.")
    assert "Saved to your wishlist" in saved["reply"]
    assert saved["commerce"]["basket_items"][0]["product_id"] == candidate["product_id"]
    assert len(client.get("/portal/shop", headers=shopper).json()["wishlist"]) == 2


@pytest.mark.parametrize(
    "comparison, purchase, sort",
    [
        ("Compare it with the first", "Add the cheaper one in size 9", None),
        (
            "What's the difference between that one and option 1?",
            "Could you put whichever costs less in size 9 in my cart?",
            "price-desc",
        ),
    ],
)
def test_sales_stock_followup_comparison_and_sized_cart(
    request, monkeypatch, comparison, purchase, sort
):
    from app.commerce_models import ShoppingState, ShoppingTask, preference_view
    from app.search_models import ProductFilters

    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    _, shopper = make_tester(portal, "footwear-shopper", ["footwear"])
    cid = conversation(client, shopper, "footwear").json()["id"]

    def shoe(number, price, before):
        asin = f"B{number:09d}"
        return {
            "product_id": f"amazon:{asin}",
            "title": f"Walking Shoe {number}",
            "display_position": number,
            "category": {"domain": "fashion", "family": "footwear"},
            "attributes": {},
            "price": {"amount": str(price), "currency": "USD"},
            "demo_inventory": {
                "quantity": before + 3,
                "variants": [
                    {
                        "sku": f"DEMO-{asin}-0000000000000001",
                        "options": {"size": "8"},
                        "quantity": 3,
                    },
                    {
                        "sku": f"DEMO-{asin}-0000000000000002",
                        "options": {"size": "9"},
                        "quantity": before,
                    },
                ],
            },
        }

    expensive, cheaper = shoe(1, 49, 2), shoe(2, 39, 1)
    expensive["rating"] = {"average": 4.6, "count": 91}
    cheaper["rating"] = {"average": 4.1, "count": 230}
    rows = [expensive, cheaper]
    catalog = {row["product_id"]: ("footwear", row) for row in rows}

    def load(_, ids):
        return {key: catalog[key] for key in ids if key in catalog}

    for module in ("sales_cart", "commerce_store_help", "portal_shop"):
        monkeypatch.setattr(f"app.{module}.load_shop_products", load)
    state = ShoppingState(
        storefront_id="footwear",
        active_task_id=1,
        tasks=[
            ShoppingTask(
                id=1,
                query="walking shoes",
                need="for long shifts",
                filters=ProductFilters(max_price=60, attributes={"size": "9"}),
                shown=rows,
            ),
        ],
    )
    store.commit_commerce_turn(
        cid,
        "Those look too sporty. Show me other options.",
        state,
        {
            "action": "recommend",
            "reply": "Here are two walking shoes.",
            "products": rows,
            "preferences": preference_view(state),
        },
        0,
    )

    def turn(message, key=None):
        response = send_portal_message(
            client,
            cid,
            shopper,
            message,
            key=key,
            **({"sales_result_sort": sort} if sort else {}),
        )
        assert response.status_code == 200, response.text
        return response.json()

    stock = turn("Is the second pair available in my size?")
    assert "Walking Shoe 2 in size 9 · 1 available" in stock["reply"]
    compared = turn(comparison)
    assert [item["product_id"] for item in compared["commerce"]["products"]] == [
        cheaper["product_id"],
        expensive["product_id"],
    ]
    assert "lowest historical price" in compared["reply"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 0
    key = str(uuid4())
    added = turn(purchase, key)
    assert "Added to your cart" in added["reply"]
    assert added["commerce"]["basket_items"][0]["product_id"] == cheaper["product_id"]
    assert added["commerce"]["basket_items"][0]["options"] == {"size": "9"}
    assert turn(purchase, key) == added
    rejected = turn("Compare the first and second and add whichever costs less in size 10.")
    assert "size 10 available" in rejected["reply"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 1
    rated = turn("Tell me which of the first two has the higher rating, then save it.")
    assert rated["commerce"]["basket_items"][0]["product_id"] == expensive["product_id"]
    assert "4.6/5" in rated["reply"] and "4.1/5" in rated["reply"]
    assert rated["commerce"]["basket_source"] == "wishlist"
    conditional = turn(
        "Between the first and second, which costs less? Then add it in size 9 if in stock."
    )
    assert "available" in conditional["reply"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 1
    cheaper["demo_inventory"]["variants"][1]["quantity"] = 2
    conditional = turn(
        "Between the first and second, which costs less? Then add it in size 9 if in stock."
    )
    assert conditional["commerce"]["basket_items"][0]["product_id"] == cheaper["product_id"]
    assert client.get("/portal/shop", headers=shopper).json()["cart_count"] == 2
    policy = turn("Is option 2 in stock and can I return it?")
    assert set(policy["commerce"]["service_topics"]) == {"demo_stock", "returns"}
    assert "simulated demo inventory" in policy["reply"].casefold()
    assert "return and exchange policies" in policy["reply"]

    from app.chat_service import ChatService
    from app.commerce_models import Change, IntentPlan
    from app.product_search import ProductSearch

    affordable = shoe(3, 26, 2)
    alternative = shoe(4, 31, 2)
    both_variants = affordable["demo_inventory"]["variants"]
    both_variants[-1]["options"]["color"] = "Black"
    both_variants.append(
        {
            "sku": "DEMO-B000000003-0000000000000003",
            "options": {"size": "9", "color": "Navy"},
            "quantity": 2,
        }
    )
    catalog.update({item["product_id"]: ("footwear", item) for item in (affordable, alternative)})
    monkeypatch.setattr("app.sales_sequence.load_shop_products", load)

    async def plan_search(self, state, message, *args, **kwargs):
        assert message == "Show me two walking shoes under $60"
        return IntentPlan(
            intent="search",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="query", value="walking shoes", evidence="walking shoes")],
        ), {}

    def search_options(self, request):
        return {
            "results": [affordable, alternative],
            "filters_applied": request.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ChatService, "shopping_plan", plan_search)
    monkeypatch.setattr(ProductSearch, "search", search_options)
    phrase = (
        "What is the return policy, and Show me two walking shoes under $60, "
        "compare them and add the cheaper one in size 9 if it's in stock."
    )
    key = str(uuid4())
    pending = turn(phrase, key)
    assert pending["commerce"]["service_topics"] == ["returns"]
    assert "return and exchange policies" in pending["reply"]
    assert pending["commerce"]["sales_pending"]["ids"] == [affordable["product_id"]]
    assert turn(phrase, key) == pending
    assert store.messages(cid)[-2]["content"] == phrase
    result = send_portal_message(
        client,
        cid,
        shopper,
        "Choose navy",
        cart_variants={
            "turn_id": pending["message_id"],
            "choices": {affordable["product_id"]: both_variants[-1]["sku"]},
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["commerce"]["basket_items"][0]["sku"] == both_variants[-1]["sku"]

    relative = shoe(5, 16, 2)
    catalog[relative["product_id"]] = ("footwear", relative)

    def search_relative(self, request):
        assert request.filters.max_price < Decimal("32")
        return {"results": [relative], "filters_applied": request.filters.model_dump(mode="json")}

    from decimal import Decimal

    monkeypatch.setattr(ProductSearch, "search", search_relative)
    phrase = "Find me a cheaper pair, compare it with option two and add it in size 9 if available."
    key = str(uuid4())
    result = turn(phrase, key)
    assert result["commerce"]["basket_items"][0]["product_id"] == relative["product_id"]
    assert turn(phrase, key) == result


def test_store_service_matches_verified_demo_capabilities_and_refreshes_stock(portal, monkeypatch):
    from app.commerce_models import ShoppingState, ShoppingTask
    from app.commerce_store_help import store_question

    client, store, _, _ = portal
    _, shopper = make_tester(portal)
    cid = conversation(client, shopper).json()["id"]
    assert not store_question("Show me waterproof boots and return five options.")
    assert not store_question("Return to my last shopping search")
    assert not store_question("Show me size 7 running shoes in stock")
    assert not store_question("Which moisturizers are in stock under $25?")
    assert not store_question("What are the best sandals to wear for a delivery job?")
    saved = {
        "product_id": "amazon:B000000001",
        "title": "Sun cream",
        "demo_inventory": {"quantity": 15, "variants": []},
    }
    store.commit_commerce_turn(
        cid,
        "Find sun cream",
        ShoppingState(
            storefront_id="beauty",
            active_task_id=1,
            tasks=[ShoppingTask(id=1, query="sun cream", shown=[saved])],
        ),
        {"action": "recommend", "reply": "Sun cream.", "products": [saved]},
        0,
    )
    reads = []

    def stock(_, ids):
        reads.append(ids)
        return {
            saved["product_id"]: (
                "beauty",
                {
                    **saved,
                    "demo_inventory": {
                        "quantity": 2,
                        "variants": [{"options": {"size": "M"}, "quantity": 2}],
                    },
                },
            ),
        }

    monkeypatch.setattr("app.commerce_store_help.load_shop_products", stock)

    def turn(message):
        response = send_portal_message(client, cid, shopper, message)
        assert response.status_code == 200, response.text
        return response.json()

    policy = turn("Can you track my order and tell me about delivery, returns, and refunds?")
    assert set(policy["commerce"]["service_topics"]) == {"orders", "shipping", "returns", "refunds"}
    assert "outside the demo" in policy["reply"]
    assert "Check with the seller" in policy["reply"]
    live = turn("Is it actually in stock right now?")
    assert live["commerce"]["service_topics"] == ["live_stock"]
    assert "real seller stock" in live["reply"]
    unknown = turn("Is Golden Radiance Sunscreen in stock?")
    assert "Which listing" in unknown["reply"]
    assert not reads
    demo = turn("Is option 1 in stock in the demo?")
    assert demo["commerce"]["answer_source"] == "active_demo_inventory"
    assert "Simulated demo inventory" in demo["reply"] and "2 available" in demo["reply"]
    assert "15 available" not in demo["reply"]
    assert reads == [{saved["product_id"]}]
    definition = turn("What do you mean by fragrance-free? Don't suggest more products yet.")
    assert definition["commerce"]["action"] == "answer"
    assert "no added fragrance" in definition["reply"]
    assert not definition["commerce"]["products"]
    assert store.get(cid)["state_version"] == 1


def test_direct_wishlist_cart_variant_feedback_checkout_and_guidance_range(request, monkeypatch):
    from app.commerce_models import ShoppingState, ShoppingTask
    from app.product_search import ProductSearch
    from app.search_models import ProductFilters

    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    _, shopper = make_tester(portal, name="tier3", grants=["clothing"])
    cid = conversation(client, shopper, storefront="clothing").json()["id"]

    p1 = {
        "product_id": "amazon:B000000011",
        "title": "Men's Classic Cotton Shirt",
        "category": {"domain": "fashion", "family": "apparel"},
        "price": {"amount": "24.99", "currency": "USD", "status": "historical"},
        "rating": {"average": 4.6, "count": 90},
        "attributes": {
            "color": {"value": "blue", "field": "/attributes/color"},
            "material": {"value": "cotton", "field": "/attributes/material"},
        },
        "demo_inventory": {
            "quantity": 6,
            "variants": [
                {
                    "sku": "DEMO-B000000011-0000000000000001",
                    "quantity": 3,
                    "options": {"size": "M", "color": "Blue"},
                },
                {
                    "sku": "DEMO-B000000011-0000000000000002",
                    "quantity": 3,
                    "options": {"size": "L", "color": "Blue"},
                },
            ],
        },
        "display_position": 1,
    }
    p2 = {
        "product_id": "amazon:B000000012",
        "title": "Men's Oxford Button Shirt",
        "category": {"domain": "fashion", "family": "apparel"},
        "price": {"amount": "34.99", "currency": "USD", "status": "historical"},
        "rating": {"average": 4.4, "count": 40},
        "attributes": {
            "color": {"value": "white", "field": "/attributes/color"},
            "material": {"value": "cotton", "field": "/attributes/material"},
        },
        "demo_inventory": {
            "quantity": 4,
            "variants": [
                {
                    "sku": "DEMO-B000000012-0000000000000001",
                    "quantity": 4,
                    "options": {"size": "L", "color": "White"},
                },
            ],
        },
        "display_position": 2,
    }
    catalog = {p["product_id"]: ("clothing", p) for p in (p1, p2)}
    monkeypatch.setattr(
        "app.sales_cart.load_shop_products",
        lambda _, ids: {k: v for k, v in catalog.items() if k in ids},
    )
    monkeypatch.setattr(
        "app.portal_shop.load_shop_products",
        lambda _, ids: {k: v for k, v in catalog.items() if k in ids},
    )
    searches = []

    def fake_search(self, query):
        searches.append(query)
        return {
            "results": [p1, p2],
            "query": query.query,
            "filters_applied": query.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", fake_search)

    store.commit_commerce_turn(
        cid,
        "show me shirts",
        ShoppingState(
            storefront_id="clothing",
            active_task_id=1,
            displayed_task_ids=[1],
            tasks=[
                ShoppingTask(
                    id=1,
                    query="shirts",
                    shown=[p1, p2],
                    filters=ProductFilters(
                        storefront_id="clothing", domain="fashion", family="apparel"
                    ),
                )
            ],
        ),
        {"action": "recommend", "reply": "I found 2 shirts.", "products": [p1, p2]},
        0,
    )

    def send(message):
        response = send_portal_message(client, cid, shopper, message)
        assert response.status_code == 200, response.text
        return response.json()

    for command in ("save option 1", "add option 2"):
        stale = send_portal_message(
            client, cid, shopper, command, result_context={"turn_id": 99999}
        )
        assert stale.status_code == 200
        assert stale.json()["commerce"]["action"] == "clarify"
        assert "current results" in stale.json()["reply"]

    # 1. Direct wishlist save from normal search results (without comparing first)
    saved = send("save option 2 to my wishlist")
    assert saved["commerce"]["action"] == "basket"
    assert "Saved to your wishlist" in saved["reply"] and "Oxford" in saved["reply"]
    saved_short = send("save option 1")
    assert saved_short["commerce"]["action"] == "basket"
    assert "Classic Cotton Shirt" in saved_short["reply"]

    # 2. Natural cart wording ("add option 2 to my bag", "add option 1") + helpful variant feedback
    bagged = send("add option 2 to my bag")
    assert bagged["commerce"]["action"] == "basket" and "Added to your cart" in bagged["reply"]

    pending = send("add option 1")
    assert pending["commerce"].get("sales_pending") and "M, L" in pending["reply"]
    assert "isn’t available" in send("XL")["reply"]
    unavailable = send("size XL")
    assert "isn’t available" in unavailable["reply"] and "M, L" in unavailable["reply"]
    ambiguous = send("Blue")
    assert "Multiple variants match" in ambiguous["reply"] and "M, L" in ambiguous["reply"]
    added = send("M")
    assert added["commerce"]["action"] == "basket" and "Added to your cart" in added["reply"]

    # 3. Natural checkout, confirm, and cancel wording
    quoted = send("proceed to checkout")
    assert quoted["commerce"].get("demo_quote")
    placed = send("yes, confirm my demo order")
    oid = placed["commerce"].get("demo_order_id")
    assert oid and "placed" in placed["reply"]
    cancelled = send(f"cancel #{oid}")
    assert cancelled["commerce"].get("order_status") == "cancelled"

    from app.demo_orders import CONFIRM
    from app.sales_requests import sales_action

    assert not CONFIRM.fullmatch("yes")
    assert CONFIRM.fullmatch("please confirm demo order")
    assert sales_action("add option 1 to basket", False).kind == "add"
    assert sales_action("add the first one", False).kind == "add"

    # 4. Guidance price-range follow-up ("I'm not sure" -> "price" -> "20-40")
    cid2 = conversation(client, shopper, storefront="clothing").json()["id"]
    store.commit_commerce_turn(
        cid2,
        "show me shirts",
        ShoppingState(
            storefront_id="clothing",
            active_task_id=1,
            displayed_task_ids=[1],
            tasks=[
                ShoppingTask(
                    id=1,
                    query="shirts",
                    shown=[p1, p2],
                    filters=ProductFilters(
                        storefront_id="clothing", domain="fashion", family="apparel"
                    ),
                )
            ],
        ),
        {"action": "recommend", "reply": "I found 2 shirts.", "products": [p1, p2]},
        0,
    )

    def send2(message):
        response = send_portal_message(client, cid2, shopper, message)
        assert response.status_code == 200, response.text
        return response.json()

    assert send2("I'm not sure")["commerce"]["guidance_topic"] == "hesitation"
    assert send2("price")["commerce"]["guidance_topic"] == "price"
    rev = send2("40-20")
    assert "higher than the maximum" in rev["reply"]
    refined = send2("20-40")
    assert refined["commerce"]["action"] == "recommend"
    assert (searches[-1].filters.min_price, searches[-1].filters.max_price) == (20, 40)


@pytest.mark.parametrize(
    "command", ["add item 2", "add product 2", "add option #2", "put #2", "add the last one"]
)
def test_short_cart_requests_resolve_visible_positions(command):
    from app.sales_requests import sales_action
    from app.sales_results import select_from_results

    items = [
        {"title": "Shirt", "product_id": pid, "price": {"amount": price, "currency": "USD"}}
        for pid, price in [("x", "5.00"), ("y", "8.00")]
    ]
    action = sales_action(command, False)
    assert action.kind == "add"
    for order, expected in [(None, "y"), ("price-desc", "x")]:
        selected = select_from_results({"products": items}, action.subject, order)
        assert [product["product_id"] for product in selected] == [expected]


def test_stale_batch_guard_preserves_comparison_saves_and_non_product_phrases(request, monkeypatch):
    from app.commerce import handle_turn
    from app.commerce_models import ShoppingState, ShoppingTask
    from app.portal_shop_chat import store_reply
    from app.sales_assistant import sales_turn
    from app.sales_requests import ResultContext, SalesMessage
    from app.search_models import ProductFilters

    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    uid, shopper = make_tester(portal, name="stale_guard", grants=["clothing"])

    p1 = {
        "product_id": "amazon:B000000021",
        "title": "Men's Classic Shirt",
        "category": {"domain": "fashion", "family": "apparel"},
        "price": {"amount": "24.99", "currency": "USD", "status": "historical"},
        "attributes": {},
        "demo_inventory": {"quantity": 3, "variants": []},
        "display_position": 1,
    }
    p2 = {
        "product_id": "amazon:B000000022",
        "title": "Men's Linen Shirt",
        "category": {"domain": "fashion", "family": "apparel"},
        "price": {"amount": "34.99", "currency": "USD", "status": "historical"},
        "attributes": {},
        "demo_inventory": {"quantity": 3, "variants": []},
        "display_position": 2,
    }
    catalog = {p["product_id"]: ("clothing", p) for p in (p1, p2)}
    monkeypatch.setattr(
        "app.sales_cart.load_shop_products",
        lambda _, ids: {k: v for k, v in catalog.items() if k in ids},
    )

    # 1. After an empty search, non-product "save money" passes through while "save option 1" asks.
    cid = conversation(client, shopper, storefront="clothing").json()["id"]
    st = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="shirts",
                shown=[p1, p2],
                filters=ProductFilters(
                    storefront_id="clothing", domain="fashion", family="apparel"
                ),
            )
        ],
    )
    store.commit_commerce_turn(
        cid,
        "show me shirts",
        st,
        {"action": "recommend", "reply": "2 shirts", "products": [p1, p2]},
        0,
    )
    store.commit_commerce_turn(
        cid, "under $5", st, {"action": "recommend", "reply": "none", "products": []}, 1
    )
    rec = store.check_owner(cid, uid)
    ident, _ = store.claim_request(uid, "msg", str(uuid4()), {"m": "save money"})
    assert (
        sales_turn(
            store, "", uid, rec, SalesMessage(message="save money"), ident, None, handle_turn
        )
        is None
    )
    store.release_request(ident)
    ident2, _ = store.claim_request(uid, "msg", str(uuid4()), {"m": "save option 1"})
    stale = sales_turn(
        store, "", uid, rec, SalesMessage(message="save option 1"), ident2, None, handle_turn
    )
    store.release_request(ident2)
    assert "current results" in stale["reply"]

    # 2. After comparison selection, result_context pointing to the comparison turn still saves,
    # while a mismatched turn_id is rejected.
    cid2 = conversation(client, shopper, storefront="clothing").json()["id"]
    store.commit_commerce_turn(
        cid2,
        "show me shirts",
        st,
        {"action": "recommend", "reply": "2 shirts", "products": [p1, p2]},
        0,
    )
    with store.connect() as db:
        rec2 = store.check_owner(cid2, uid)
        ic, _ = store.claim_request(uid, "msg", str(uuid4()), {"m": "compare"})
        store_reply(
            store,
            db,
            rec2,
            SalesMessage(message="compare"),
            ic,
            "Compared",
            {"action": "compare", "products": [p1, p2], "sales_comparison_selection": True},
        )
    rec2 = store.check_owner(cid2, uid)
    i_bad, _ = store.claim_request(uid, "msg", str(uuid4()), {"m": "bad"})
    bad = sales_turn(
        store,
        "",
        uid,
        rec2,
        SalesMessage(message="save option 1", result_context=ResultContext(turn_id=99999)),
        i_bad,
        None,
        handle_turn,
    )
    store.release_request(i_bad)
    assert "current results" in bad["reply"]

    # Restore comparison as latest turn and save with result_context.turn_id == comp_id
    with store.connect() as db:
        rec2 = store.check_owner(cid2, uid)
        ic2, _ = store.claim_request(uid, "msg", str(uuid4()), {"m": "compare2"})
        comp2 = store_reply(
            store,
            db,
            rec2,
            SalesMessage(message="compare"),
            ic2,
            "Compared",
            {"action": "compare", "products": [p1, p2], "sales_comparison_selection": True},
        )
        comp2_id = comp2["message_id"]
    rec2 = store.check_owner(cid2, uid)
    i_ok, _ = store.claim_request(uid, "msg", str(uuid4()), {"m": "ok"})
    saved = sales_turn(
        store,
        "",
        uid,
        rec2,
        SalesMessage(message="save option 1", result_context=ResultContext(turn_id=comp2_id)),
        i_ok,
        None,
        handle_turn,
    )
    store.release_request(i_ok)
    assert saved["commerce"]["action"] == "basket"
    assert "Saved to your wishlist" in saved["reply"]
