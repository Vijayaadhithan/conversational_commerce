"""Shopper coaching and opt-in cross-chat preferences."""

from decimal import Decimal
from uuid import uuid4

import pytest
from support.portal import conversation, make_tester, send_portal_message
from test_dec11_shopping_regressions import tee

from app.choice_memory import prepare_choices, read_choices, remember
from app.product_search import ProductSearch
from app.search_models import ProductSearchRequest


@pytest.fixture
def choices(portal, monkeypatch):
    client, store, *_ = portal
    uid, user = make_tester(portal, grants=["clothing", "footwear"])
    products = {}
    calls = []
    for n, (name, color, price) in enumerate(
        [
            ("shirt", "red", 36),
            ("shirt", "blue", 24),
            ("shirt", "blue", 22),
            ("shirt", "blue", 14),
            ("trousers", "black", 35),
            ("shoes", "black", 45),
        ],
        1,
    ):
        row = tee(n, price, 4.5 if n < 4 else 3)
        row["title"] = color + " " + name + " " + str(n)
        row["attributes"] = {
            "color": {"value": color, "status": "listing_claim", "field": "/color"}
        }
        row["demo_inventory"]["quantity"] = 6
        if name == "shoes":
            row["category"]["family"] = "footwear"
        products[row["product_id"]] = ("footwear" if name == "shoes" else "clothing", row)

    def search(self, req):
        calls.append(req)
        rows = [
            row
            for pid, (scope, row) in products.items()
            if scope == req.filters.storefront_id
            and req.product_goal.rstrip("s") in row["title"]
            and pid not in req.filters.exclude_product_ids
            and (
                req.filters.max_price is None
                or Decimal(row["price"]["amount"]) <= req.filters.max_price
            )
        ]
        return {
            "query": req.query,
            "build_id": "demo",
            "results": rows,
            "filters_applied": req.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)
    for mod in ("portal_shop", "choice_memory", "sales_journey"):
        monkeypatch.setattr(
            "app." + mod + ".load_shop_products",
            lambda url, ids, **kw: {k: v for k, v in products.items() if k in ids},
        )

    def chat(headers=user, section="clothing"):
        cid = conversation(client, headers, section).json()["id"]

        def send(text, **kw):
            res = send_portal_message(client, cid, headers, text, **kw)
            assert res.status_code == 200, res.text
            return res.json()["commerce"]

        return send

    def change(n, action):
        pid = f"amazon:B{n:09d}"
        sku = products[pid][1]["demo_inventory"]["variants"][0]["sku"]
        data = {"action": action, "operation_id": str(uuid4()), "product_id": pid}
        if action == "add":
            data["sku"] = sku
        r = client.post("/portal/shop", headers=user, json=data)
        assert r.status_code == 200, r.text

    return chat, change, calls, uid


def test_hesitation_price_and_context(choices):
    chat, _, calls, _ = choices
    send = chat()
    send("show me shirts")
    assert send("Hmm, it's nice but I don't know.")["guidance_topic"] == "hesitation"
    assert "most" in send("The price")["reply"]
    assert len(calls) == 1
    result = send("Under $22")
    assert result["action"] == "recommend"
    assert calls[-1].filters.max_price == Decimal("21.99")
    assert not result["preferences"]["tasks"][0]["feedback"]
    assert send("That's too expensive!")["guidance_topic"] == "price"
    send("$13")
    assert calls[-1].filters.max_price == 13


def test_fit_value_and_pause(choices):
    chat, _, calls, _ = choices
    send = chat()
    send("show me shirts")
    assert "Demo stock" in send("Will it fit me?")["reply"]
    assert (
        "option 2" in send("Which one is the best value?", sales_result_sort="price-asc")["reply"]
    )
    assert "red" in send("Not my style")["reply"]
    paused = send("I'm just looking")
    assert (
        paused["preferences"]["browsing_paused"]
        and not paused["products"]
        and "?" not in paused["reply"]
    )
    assert len(calls) == 1


def test_fit_and_style_answers(choices):
    chat, _, calls, _ = choices
    send = chat()
    send("show me shirts")
    send("not sure")
    send("the fit")
    send("M")
    assert calls[-1].filters.attributes["size"] == "M"
    send("Not my style")
    send("blue please")
    assert calls[-1].filters.attributes == {"size": "M", "color": "blue"}


def test_work_discovery(choices):
    chat, _, calls, _ = choices
    send = chat()
    assert "dress code" in send("I have $150. I need everything for my first day at work.")["reply"]
    assert "shirt" in send("Smart casual")["reply"]
    assert not calls
    result = send("shirt and trousers with shoes")
    assert Decimal(result["outfit"]["total"]) <= 150 and len(result["outfit"]["ids"]) == 3
    assert all("smart casual" in r.query for r in calls)


def test_cross_chat_and_account_isolation(choices, portal):
    chat, change, calls, uid = choices
    send = chat()
    change(3, "save")
    assert not send("show my shopping memory")["memory_enabled"]
    assert send("turn on shopping memory")["memory_enabled"]
    assert "blue" not in send("show my shopping memory")["reply"]
    send("show me shirts")
    send("I like option 2")
    send("I dislike option 1")
    with portal[1].connect() as db:
        assert [e["signal"] for e in read_choices(db, uid, "clothing")["rows"]] == [
            "dislike",
            "like",
        ]
    again = chat()
    assert "Liked" in again("show my shopping memory")["reply"]
    response = again("show me shirts")
    assert response["products"][0]["title"] == "blue shirt 2"
    assert "red shirt 1" not in str(response["products"])
    assert "past choices" in response["reply"]
    assert "blue shirt 2" not in chat(section="footwear")("show my shopping memory")["reply"]
    _, other = make_tester(portal, name="betty", grants=["clothing"])
    assert not chat(other)("show my shopping memory")["memory_enabled"]
    assert chat(other)("show me shirts")["products"][0]["title"] == "red shirt 1"
    similar = chat()("show me something like what I liked")
    assert similar["action"] == "recommend"
    assert {r["title"] for r in similar["products"]} == {"blue shirt 3", "blue shirt 4"}
    assert not again("clear shopping memory")["memory_enabled"]
    with portal[1].connect() as db:
        assert (
            db.execute(
                "select count(*) from portal_choice_memory where user_id=?", (uid,)
            ).fetchone()[0]
            == 0
        )
    assert chat()("show me shirts")["products"][0]["title"] == "red shirt 1"


def test_purchase_recall_and_cancellation(choices, portal):
    chat, change, calls, uid = choices
    send = chat()
    send("enable shopping memory")
    change(2, "add")
    send("checkout")
    oid = send("confirm demo order")["demo_order_id"]
    assert "couldn’t identify" in chat()("something like what I bought last month")["reply"]
    match = chat()("Something like my last purchase")
    assert "blue shirt 2" in match["reply"] and match["products"][0]["title"] == "blue shirt 3"
    send("cancel demo order #" + oid)
    assert "couldn’t identify" in chat()("something like my last purchase")["reply"]


def test_save_unsave_expiry_and_gifts(choices, portal):
    chat, change, calls, uid = choices
    send = chat()
    send("enable shopping memory")
    change(2, "save")
    change(3, "save")
    assert chat()("show me shirts")["products"][0]["title"] == "blue shirt 2"
    change(2, "unsave")
    with portal[1].connect() as db:
        memory = read_choices(db, uid, "clothing")
        assert len(memory["rows"]) == 1
        req = ProductSearchRequest(
            query="shirt", product_goal="shirt", filters={"storefront_id": "clothing"}
        )
        assert (
            prepare_choices(
                {"memory": memory, "storefront_id": "clothing"}, req, "a gift for my dad", None
            )
            is None
        )
        for i in range(67):
            remember(db, uid, "clothing", str(i), "like")
        assert len(read_choices(db, uid, "clothing")["rows"]) == 60
        db.execute("update portal_choice_memory set created_at=1")
        assert not read_choices(db, uid, "clothing")["rows"]


def test_informal_hesitation_and_reasons_follow_sorted_pick(choices):
    chat, _, calls, _ = choices
    send = chat()
    assert send("hey! just looking around")["preferences"]["browsing_paused"]
    send("show me shirts")
    assert send("hmm idk, they're nice but I'm not sure")["guidance_topic"] == "hesitation"
    assert send("the price")["guidance_topic"] == "price"
    send("under $35 please")
    assert calls[-1].filters.max_price == Decimal("34.99")
    assert "option 2" in send("Which is the best value?", sales_result_sort="price-asc")["reply"]
    send("thanks")
    why = send("why that one over the first one?", sales_result_sort="price-asc")
    assert why["guidance_topic"] == "comparison"
    assert "$22.00" in why["reply"] and "$14.00" in why["reply"]
    assert "4 stars" in why["reply"] and len(calls) == 2


def test_context_recall_likes_and_summary_without_new_search(choices):
    chat, _, calls, _ = choices
    send = chat()
    send("show me shirts")
    send("I like option 2")
    for _ in range(4):
        send("thanks")
    assert "blue shirt 2" in send("Which shirt did I like earlier?")["reply"]
    send("show me more like that one, but cheaper")
    assert calls[-1].filters.max_price == Decimal("23.99")
    assert len(calls) == 2


def test_bundle_preserves_budget_ignores_thanks_and_pins_items(choices):
    chat, _, calls, _ = choices
    send = chat()
    send("show me shirts")
    send("under $25")
    original = send("show me shirt and trousers under $100 total")["outfit"]
    assert calls[-2].filters.max_price == Decimal("24.99")
    assert Decimal(original["prices"][0]) < 25
    first = send("what's left?")["reply"]
    send("thanks")
    assert first == send("how much do I have left?")["reply"]
    swapped = send("swap just the shirt for blue ones")["outfit"]
    assert swapped["ids"][1] == original["ids"][1] and swapped["ids"][0] != original["ids"][0]
    assert calls[-1].filters.attributes["color"] == "blue"
    assert calls[-1].filters.max_price == Decimal("24.99")
    assert Decimal(swapped["total"]) < 100
    failed = send("replace the trousers with black ones")
    assert failed["action"] == "clarify" and failed["outfit"] == swapped
    assert "leaving" in send("what's left?")["reply"]


def test_combination_keeps_coherent_departments():
    from app.sales_journey import choose, parse_combination

    def item(i, title):
        row = tee(i, 10, 4)
        row["title"] = title
        return row

    a = item(1, "Men's shirt")
    b = item(2, "Women's trousers")
    c = item(3, "Men's chinos")
    assert choose([[a], [b]], 50) is None
    assert choose([[a], [item(4, "Dress shoes for Women & Girls")]], 50) is None
    assert choose([[a], [b, c]], 50)[2] == [a, c]
    assert parse_combination("which shampoo and conditioner together are under $30")["strict"]


def test_long_dialogue_switches_tasks_without_guessing(choices):
    chat, _, calls, _ = choices
    send = chat()
    send("show me shirts")
    send("under $40")
    send("compare options 1 and 2")
    send("I like option 2")
    send("show me socks under $15")
    send("only black ones")
    send("I'm just looking")
    send("thanks")
    send("back to the shirts")
    assert "blue shirt 2" in send("which shirt did I like earlier?")["reply"]
    send("show me more like that one, but cheaper")
    assert calls[-1].filters.max_price == Decimal("23.99")
    send("go back to the socks")
    summary = send("what budget and color did I ask for?")
    assert "14.99" in summary["reply"] and "black" in summary["reply"]
    assert not summary["products"]
