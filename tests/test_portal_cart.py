"""Portal cart persistence, pinned results, and atomic cart corrections."""

from uuid import uuid4

from support.portal import conversation, make_tester, send_portal_message, sign_in


def test_portal_shop_persists_and_validates_account_cart(portal, monkeypatch):
    client, _, service, _ = portal
    _, alice = make_tester(portal, grants=["beauty", "clothing"])
    _, bob = make_tester(portal, "bob", ["beauty"])
    product_id = "amazon:B000000001"
    sku = "DEMO-B000000001-0123456789ABCDEF"
    sold_out = "DEMO-B000000001-0000000000000000"
    qty = 2
    product = {
        "title": "Fixture shirt",
        "product_id": product_id,
        "image_urls": ["https://example.com/front.jpg", "https://example.com/back.jpg"],
        "price": {"amount": "15.50", "currency": "USD"},
        "attributes": {},
        "demo_inventory": {
            "variants": [
                {"sku": sku, "options": {"size": "M"}, "quantity": qty},
                {"sku": sold_out, "options": {"size": "L"}, "quantity": 0},
            ]
        },
    }

    def load_products(_, ids, *, image_limit=1):
        if product_id not in ids:
            return {}
        return {
            product_id: ("clothing", {**product, "image_urls": product["image_urls"][:image_limit]})
        }

    monkeypatch.setattr("app.portal_shop.load_shop_products", load_products)

    def change(action, headers=alice, operation_id=None, **fields):
        return client.post(
            "/portal/shop",
            headers=headers,
            json={
                **({"product_id": product_id} if action != "empty_cart" else {}),
                "action": action,
                "operation_id": operation_id or str(uuid4()),
                **fields,
            },
        )

    assert client.get("/portal/shop", headers=service).status_code == 403
    listing = client.get("/portal/shop/product", headers=alice, params={"product_id": product_id})
    assert listing.status_code == 200
    assert listing.json()["image_urls"] == product["image_urls"]
    assert (
        client.get(
            "/portal/shop/product", headers=bob, params={"product_id": product_id}
        ).status_code
        == 404
    )
    assert change("save", headers=bob).status_code == 404
    assert change("save").json()["wishlist"][0]["product"]["title"] == "Fixture shirt"
    assert change("move").status_code == 409
    assert change("move", sku=sold_out).status_code == 409
    assert len(client.get("/portal/shop", headers=alice).json()["wishlist"]) == 1
    moved = change("move", sku=sku).json()
    assert moved["wishlist"] == []
    assert moved["subtotal"] == "15.50"
    key = str(uuid4())
    assert change("add", operation_id=key, sku=sku).json()["cart_count"] == 2
    assert change("add", operation_id=key, sku=sku).json()["cart_count"] == 2
    assert change("add", operation_id=key, sku=sold_out).status_code == 409
    assert change("add", sku=sku).status_code == 409
    assert change("quantity", sku=sku, quantity=3).status_code == 409

    alice = sign_in(client, service, "alice")
    restored = client.get("/portal/shop", headers=alice).json()
    assert restored["cart_count"] == 2
    assert restored["cart"][0]["options"] == {"size": "M"}
    assert restored["subtotal"] == "31.00"
    assert client.get("/portal/shop", headers=bob).json()["cart"] == []
    assert change("remove", headers=bob, sku=sku).json()["cart"] == []
    assert client.get("/portal/shop", headers=alice).json()["cart_count"] == 2

    product["demo_inventory"]["variants"][0]["quantity"] = 1
    stale = client.get("/portal/shop", headers=alice).json()
    assert stale["cart"][0]["line_total"] is None
    assert stale["subtotal"] == "0.00"
    changed = change("quantity", headers=alice, sku=sku, quantity=1).json()
    assert changed["cart"][0]["line_total"] == "15.50"
    assert change("remove", headers=alice, sku=sku).json()["cart"] == []

    assert change("save").status_code == 200
    product["demo_inventory"]["variants"][1]["quantity"] = 2
    assert change("add", sku=sku).status_code == 200
    assert change("add", sku=sold_out).json()["cart_count"] == 2
    assert change("empty_cart", headers=bob).status_code == 200
    assert client.get("/portal/shop", headers=alice).json()["cart_count"] == 2
    clear_key = str(uuid4())
    cleared = change("empty_cart", operation_id=clear_key).json()
    assert cleared["cart"] == []
    assert cleared["cart_count"] == 0
    assert cleared["subtotal"] == "0.00"
    assert [item["product_id"] for item in cleared["wishlist"]] == [product_id]
    assert change("add", sku=sku).json()["cart_count"] == 1
    assert change("empty_cart", operation_id=clear_key).json()["cart_count"] == 1


def test_cart_chat_pins_results_and_recalls_previous_chat_actions(portal, monkeypatch):
    from app.commerce_models import ShoppingState

    client, store, service, _ = portal
    _, alice = make_tester(portal)
    _, bob = make_tester(portal, "bob")
    first = conversation(client, alice).json()["id"]
    other = conversation(client, bob).json()["id"]

    def listing(number, quantities):
        asin = f"B{number:09d}"
        return {
            "product_id": f"amazon:{asin}",
            "title": f"Fixture listing {number}",
            "attributes": {"material": {"value": "Cotton"}},
            "price": {"amount": "20.00", "currency": "USD"},
            "demo_inventory": {
                "variants": [
                    {
                        "sku": f"DEMO-{asin}-{i + 1:016X}",
                        "options": {"size": size},
                        "quantity": quantity,
                        "status": "in_stock" if quantity else "sold_out",
                    }
                    for i, (size, quantity) in enumerate(quantities)
                ],
            },
        }

    a, b, blocked = listing(1, [("S", 4)]), listing(2, [("S", 3), ("M", 2)]), listing(3, [("M", 0)])
    catalog = {product["product_id"]: ("beauty", product) for product in (a, b, blocked)}
    monkeypatch.setattr(
        "app.portal_shop.load_shop_products",
        lambda _, ids: {key: catalog[key] for key in ids if key in catalog},
    )
    from app import portal_shop_chat

    monkeypatch.setattr(
        portal_shop_chat,
        "load_shop_products",
        lambda _, ids: {key: catalog[key] for key in ids if key in catalog},
    )
    latest = store.commit_commerce_turn(
        first,
        "Show me options",
        ShoppingState(),
        {
            "action": "recommend",
            "products": [a, b, blocked],
            "reply": "Three products.",
        },
        0,
    )

    def turn(cid=first, headers=alice, key=None, **body):
        return client.post(
            "/portal/shop/chat",
            headers=headers,
            json={
                "message": "Shopping command",
                "conversation_id": cid,
                "operation_id": key or str(uuid4()),
                **body,
            },
        )

    def add(product, **fields):
        return {"action": "add", "product_id": product["product_id"], **fields}

    assert turn(cid=other, changes=[add(a)]).status_code == 404
    assert turn(headers=bob, changes=[add(a)]).status_code == 404
    assert turn(result_id=latest + 1000, changes=[add(a)]).status_code == 409
    assert turn(result_id=latest, changes=[add(a), add(blocked)]).status_code == 409
    assert client.get("/portal/shop", headers=alice).json()["cart"] == []
    selected = b["demo_inventory"]["variants"][1]["sku"]
    key = str(uuid4())
    picker = turn(key=key, result_id=latest, changes=[add(a), add(b)]).json()
    assert [choice["product"]["product_id"] for choice in picker["needs_variants"]] == [
        b["product_id"]
    ]
    assert client.get("/portal/shop", headers=alice).json()["cart"] == []
    updates = [add(a), add(b, sku=selected)]
    reply = turn(key=key, result_id=latest, changes=updates).json()
    assert "Fixture listing 1" in reply["reply"] and "Fixture listing 2 (size M)" in reply["reply"]
    assert turn(key=key, result_id=latest, changes=updates).json() == reply
    compare_added = turn(source="cart", source_turn_id=reply["message_id"], compare=True).json()
    assert len(compare_added["commerce"]["basket_comparison"]) == 2
    assert client.get("/portal/shop", headers=alice).json()["cart_count"] == 2
    assert store.get(first)["state_version"] == 1
    direct = client.post(
        "/portal/shop",
        headers=alice,
        json={
            "conversation_id": first,
            "operation_id": str(uuid4()),
            "action": "add",
            "product_id": a["product_id"],
        },
    )
    assert direct.json()["cart_count"] == 3
    assert (
        client.post(
            "/portal/shop",
            headers=alice,
            json={
                "conversation_id": first,
                "operation_id": str(uuid4()),
                "action": "remove",
                "product_id": b["product_id"],
                "sku": selected,
            },
        ).json()["cart_count"]
        == 2
    )
    next_chat = conversation(client, alice).json()["id"]
    previous = turn(cid=next_chat, source="cart", when="previous_chat", compare=True).json()
    assert "previous chat" in previous["reply"] and "Fixture listing 2" in previous["reply"]
    assert [p["title"] for p in previous["commerce"]["basket_comparison"]] == [
        "Fixture listing 1 (size S) × 2",
        "Fixture listing 2 (size M)",
    ]
    current = turn(cid=next_chat, source="cart").json()
    assert "Fixture listing 2" not in current["reply"]
    repeated = turn(
        cid=next_chat, source="cart", source_turn_id=previous["message_id"], compare=True
    ).json()
    assert repeated["commerce"]["basket_items"] == previous["commerce"]["basket_items"]
    assert (
        turn(
            cid=other, headers=bob, source="cart", source_turn_id=previous["message_id"]
        ).status_code
        == 409
    )
    assert client.get("/portal/shop", headers=bob).json()["cart"] == []
    assert turn(cid=first, headers=bob, empty_cart=True).status_code == 404
    assert turn(cid=next_chat, empty_cart=True, source="cart").status_code == 422
    clear_key = str(uuid4())
    cleared = turn(cid=next_chat, key=clear_key, empty_cart=True).json()
    assert cleared["reply"] == "Your cart is empty."
    assert client.get("/portal/shop", headers=alice).json()["cart"] == []
    assert turn(cid=next_chat, changes=[add(a)]).status_code == 200
    assert turn(cid=next_chat, key=clear_key, empty_cart=True).json() == cleared
    assert client.get("/portal/shop", headers=alice).json()["cart_count"] == 1


def test_remove_and_find_lighter_uses_one_cart_line_and_replays_atomically(request, monkeypatch):
    from decimal import Decimal

    from app.catalog import CatalogError
    from app.commerce_models import ShoppingState, ShoppingTask, preference_view
    from app.portal_shop import put_item
    from app.product_search import ProductSearch
    from app.search_models import ProductFilters

    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    owner, shopper = make_tester(portal)
    cid = conversation(client, shopper).json()["id"]

    def listing(number, title):
        asin = f"B{number:09d}"
        return {
            "product_id": f"amazon:{asin}",
            "title": title,
            "category": {"domain": "beauty", "family": "skin_care"},
            "attributes": {},
            "price": {"amount": "18.00", "currency": "USD"},
            "fixture_sku": f"DEMO-{asin}-{'A' * 16}",
        }

    first = listing(1, "Rich cream moisturizer")
    second = listing(2, "Daily cream moisturizer")
    light = listing(3, "Lightweight gel moisturizer")
    misleading = listing(4, "Moisturizer in a lightweight bottle")
    negated = listing(5, "Moisturizer with a finish that is not lightweight")
    state = ShoppingState(
        storefront_id="beauty",
        tasks=[
            ShoppingTask(
                id=1,
                query="moisturizer",
                filters=ProductFilters(max_price=25),
                shown=[first, second],
            )
        ],
        active_task_id=1,
    )
    store.commit_commerce_turn(
        cid,
        "Find moisturizers under $25",
        state,
        {
            "action": "recommend",
            "products": [first, second],
            "reply": "Two moisturizers.",
            "preferences": preference_view(state),
        },
        0,
    )
    with store.connect() as db:
        for product in [first, second]:
            put_item(
                db, owner, product["product_id"], "beauty", product["title"], product["fixture_sku"]
            )

    fail = True
    change_during_search = False
    searches = []

    def search(self, query):
        searches.append(query)
        if fail:
            raise CatalogError("Temporary failure")
        if change_during_search:
            with store.connect() as db:
                put_item(
                    db, owner, light["product_id"], "beauty", light["title"], light["fixture_sku"]
                )
        return {
            "results": [first, second, light, misleading, negated],
            "filters_applied": query.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)

    def turn(message, key=None):
        return send_portal_message(client, cid, shopper, message, key=key)

    def cart():
        with store.connect() as db:
            return db.execute(
                "SELECT product_id FROM portal_shop_items WHERE user_id=? AND sku != ''",
                (owner,),
            ).fetchall()

    pending = turn("Actually, remove it and show me something lighter.").json()
    assert "Which cart item" in pending["reply"]
    assert pending["commerce"]["sales_cart_correction"]
    assert len(cart()) == 2
    assert not searches

    key = str(uuid4())
    assert turn("Cart item 2", key).status_code == 503
    assert len(cart()) == 2
    assert store.get(cid)["state_version"] == 1

    fail = False
    corrected = turn("Cart item 2", key)
    assert corrected.status_code == 200, corrected.text
    result = corrected.json()
    assert turn("Cart item 2", key).json() == result
    assert "Removed from your cart" in result["reply"]
    assert result["commerce"]["cart_updated"]
    assert result["commerce"]["action"] == "recommend"
    assert [item["product_id"] for item in result["commerce"]["products"]] == [light["product_id"]]
    assert len(cart()) == 1
    assert searches[-1].filters.max_price == Decimal("25")
    assert (
        store.get(cid)["shopping_state"]["tasks"][0]["shown"][0]["product_id"]
        == light["product_id"]
    )

    change_during_search = True
    blocked = turn("Remove item 1 from my cart and find a lightweight option.")
    assert blocked.status_code == 409
    assert len(cart()) == 2
    assert store.get(cid)["state_version"] == 2
