"""Real password hashing and HTTP authorization without model or catalog network calls."""

from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import Settings, Store, create_app
from app.operations import OperationsSettings

PASSWORD = "test-only-long-passphrase-123"


@pytest.fixture
def portal(tmp_path):
    settings = replace(Settings(), database=str(tmp_path / "portal.sqlite3"))
    store = Store(settings.database)
    _, service = store.issue_token("worker", scopes="portal")
    first = store.portal_create("bootstrap", "admin", "admin", ["beauty"], bootstrap=True)
    admin = first["user"]["id"]
    store.portal_change_password(admin, first["temporary_password"], PASSWORD)
    ops = replace(
        OperationsSettings(),
        monitor_interval=0,
        request_burst=1000,
        requests_per_minute=10000,
        model_burst=30,
    )
    with TestClient(create_app(settings, operations=ops)) as client:
        yield client, store, {"Authorization": "Bearer " + service}, admin


def sign_in(client, service, name="admin", password=PASSWORD):
    result = client.post(
        "/portal/login", headers=service, json={"username": name, "password": password}
    )
    assert result.status_code == 200, result.text
    return {"Authorization": "Bearer " + result.json()["token"]}


def make_tester(portal, name="alice", grants=None):
    client, store, service, admin = portal
    result = store.portal_create(admin, name, "user", ["beauty"] if grants is None else grants)
    uid = result["user"]["id"]
    store.portal_change_password(uid, result["temporary_password"], PASSWORD)
    return uid, sign_in(client, service, name)


def conversation(client, headers, storefront="beauty"):
    return client.post(
        "/conversations",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"mode": "commerce", "storefront_id": storefront},
    )


def test_login_password_change_and_scoped_worker(portal):
    client, store, service, admin = portal
    assert (
        client.post("/portal/login", json={"username": "admin", "password": PASSWORD}).status_code
        == 401
    )
    assert client.get("/conversations", headers=service).status_code == 403
    assert client.get("/portal/users", headers=service).status_code == 403
    result = store.portal_create(admin, "tester", "user", ["beauty"])
    headers = sign_in(client, service, "tester", result["temporary_password"])
    assert client.get("/portal/me", headers=headers).json()["user"]["must_change_password"] == 1
    assert conversation(client, headers).status_code == 403
    assert client.get("/portal/users", headers=headers).status_code == 403
    assert (
        client.post(
            "/portal/password",
            headers=headers,
            json={"current_password": result["temporary_password"], "new_password": PASSWORD},
        ).status_code
        == 200
    )
    assert client.get("/portal/me", headers=headers).status_code == 401
    headers = sign_in(client, service, "tester")
    assert conversation(client, headers).status_code == 201
    with store.connect() as db:
        hashed = db.execute(
            "SELECT password_hash FROM portal_accounts WHERE user_id=?", (result["user"]["id"],)
        ).fetchone()[0]
    assert hashed.startswith("$argon2id$") and PASSWORD not in hashed
    assert client.post("/portal/logout", headers=headers).status_code == 200
    assert client.get("/portal/me", headers=headers).status_code == 401


def test_categories_history_ownership_replays_and_revocation(portal):
    client, store, service, admin = portal
    uid, alice = make_tester(portal)
    _, bob = make_tester(portal, "bob")
    cid = conversation(client, alice).json()["id"]
    assert conversation(client, alice, "footwear").status_code == 403
    assert conversation(client, alice, None).status_code == 403
    assert (
        client.post(
            "/products/search",
            headers=alice,
            json={"query": "shoes", "filters": {"storefront_id": "footwear"}},
        ).status_code
        == 403
    )
    assert (
        client.post("/products/search", headers=alice, json={"query": "shoes"}).status_code == 403
    )
    assert (
        client.post(
            "/products/search",
            headers=alice,
            json={"query": "shoes", "filters": {"storefront_id": "beauty", "family": "footwear"}},
        ).status_code
        == 403
    )
    assert client.get(f"/conversations/{cid}/messages", headers=bob).status_code == 404
    assert client.get("/portal/users", headers=alice).status_code == 403
    assert client.get("/conversations", headers=alice).json()["conversations"][0]["id"] == cid
    store.portal_update(admin, uid, "user", True, ["footwear"])
    assert client.get("/conversations", headers=alice).json()["conversations"] == []
    for suffix in ("", "/messages", "/preferences"):
        assert client.get(f"/conversations/{cid}{suffix}", headers=alice).status_code == 403
    assert (
        client.post(
            f"/conversations/{cid}/messages", headers=alice, json={"message": "hello"}
        ).status_code
        == 403
    )
    assert client.delete(f"/conversations/{cid}", headers=alice).status_code == 403
    assert conversation(client, alice, "footwear").status_code == 201
    store.portal_update(admin, uid, "user", False, ["footwear"])
    assert client.get("/portal/me", headers=alice).status_code == 401
    assert (
        client.post(
            "/portal/login", headers=service, json={"username": "alice", "password": PASSWORD}
        ).status_code
        == 401
    )


def test_admin_crud_reset_delete_and_audit(portal):
    client, store, service, admin = portal
    headers = sign_in(client, service)
    result = client.post(
        "/portal/users", headers=headers, json={"username": "new-user", "storefronts": ["beauty"]}
    )
    assert result.status_code == 201
    uid = result.json()["user"]["id"]
    temporary = result.json()["temporary_password"]
    store.portal_change_password(uid, temporary, PASSWORD)
    user = sign_in(client, service, "new-user")
    cid = conversation(client, user).json()["id"]
    listing = client.get("/portal/users", headers=headers)
    assert "password_hash" not in listing.text and temporary not in listing.text
    reset = client.post(f"/portal/users/{uid}/password", headers=headers)
    assert reset.status_code == 200 and reset.json()["temporary_password"] != temporary
    assert client.get("/portal/me", headers=user).status_code == 401
    assert (
        client.post(f"/portal/users/{admin}", headers=headers, json={"enabled": False}).status_code
        == 409
    )
    assert client.delete(f"/portal/users/{admin}", headers=headers).status_code == 409
    assert (
        client.delete(f"/portal/users/{uid}?purge_history=true", headers=headers).status_code == 200
    )
    with pytest.raises(HTTPException):
        store.get(cid)
    with store.connect() as db:
        assert not db.execute(
            "SELECT 1 FROM api_requests WHERE owner=? AND response IS NOT NULL", (uid,)
        ).fetchone()
    audit = client.get("/portal/audit", headers=headers)
    assert "password_reset" in audit.text and temporary not in audit.text
    assert len(client.get("/portal/users", headers=headers).json()["users"]) == 1


def test_login_rate_and_invalid_body_do_not_echo_password(portal):
    client, _, service, _ = portal
    for _ in range(5):
        assert (
            client.post(
                "/portal/login", headers=service, json={"username": "unknown", "password": "wrong"}
            ).status_code
            == 401
        )
    response = client.post(
        "/portal/login", headers=service, json={"username": "unknown", "password": "wrong"}
    )
    assert response.status_code == 429 and response.headers["retry-after"] == "900"
    secret = "do-not-echo-this-password" * 10
    response = client.post(
        "/portal/login", headers=service, json={"username": "admin", "password": secret}
    )
    assert response.status_code == 422 and secret not in response.text


def test_password_accounts_cannot_bypass_revocation_with_legacy_tokens(portal):
    client, store, _, _ = portal
    _, user = make_tester(portal)
    _, legacy = store.issue_token("alice")
    assert store.authenticate(legacy) is None
    assert client.get("/portal/me", headers=user).status_code == 200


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
        "price": {"amount": "15.50", "currency": "USD"},
        "attributes": {},
        "demo_inventory": {
            "variants": [
                {"sku": sku, "options": {"size": "M"}, "quantity": qty},
                {"sku": sold_out, "options": {"size": "L"}, "quantity": 0},
            ]
        },
    }
    monkeypatch.setattr(
        "app.portal_shop.load_shop_products",
        lambda _, ids: {product_id: ("clothing", product)} if product_id in ids else {},
    )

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
    from app import sales_assistant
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

    monkeypatch.setattr(sales_assistant, "load_shop_products", load)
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
        result = client.post(
            f"/conversations/{cid}/messages",
            headers=(shopper if headers is None else headers)
            | {"Idempotency-Key": key or str(uuid4())},
            json={"message": message, **body},
        )
        return result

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

    for module in ("sales_assistant", "commerce_store_help", "portal_shop"):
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
        response = client.post(
            f"/conversations/{cid}/messages",
            headers=shopper | {"Idempotency-Key": key or str(uuid4())},
            json={"message": message} | ({"sales_result_sort": sort} if sort else {}),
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
    result = client.post(
        f"/conversations/{cid}/messages",
        headers=shopper | {"Idempotency-Key": str(uuid4())},
        json={
            "message": "Choose navy",
            "cart_variants": {
                "turn_id": pending["message_id"],
                "choices": {affordable["product_id"]: both_variants[-1]["sku"]},
            },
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
        return client.post(
            f"/conversations/{cid}/messages",
            headers=shopper | {"Idempotency-Key": key or str(uuid4())},
            json={"message": message},
        )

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
        response = client.post(
            f"/conversations/{cid}/messages",
            headers=shopper | {"Idempotency-Key": str(uuid4())},
            json={"message": message},
        )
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
