"""Sales decisions, multi-department totals and simulated fulfillment."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from support.portal import conversation, make_tester, send_portal_message
from test_dec11_shopping_regressions import tee

from app.demo_orders import DAY, quote, status
from app.operations import Admission
from app.portal_shop import put_item
from app.product_search import ProductSearch
from app.sales_journey import choose, parse_combination, work_options
from app.search_cache import RecentValues, SearchCache
from app.search_filters import product_goal_sql
from app.search_models import ProductSearchRequest
from app.shopper_profile import apply_defaults, profile_command
from scripts.expand_catalog import basic


@pytest.fixture
def retail(portal, monkeypatch):
    client, store, _, _ = portal
    uid, user = make_tester(portal, grants=["clothing", "footwear"])
    cid = conversation(client, user, "clothing").json()["id"]
    items = {}
    for n, name, price in [
        (1, "shirt", 36),
        (2, "shirt", 24),
        (3, "trousers", 39),
        (4, "shoes", 38),
    ]:
        row = tee(n, price, 4.5 if n == 1 else 4)
        row["title"] = name
        row["demo_inventory"]["quantity"] = 6
        if n == 4:
            row["category"]["family"] = "footwear"
        items[row["product_id"]] = ("footwear" if n == 4 else "clothing", row)

    def search(self, req):
        hits = [
            row
            for scope, row in items.values()
            if scope == req.filters.storefront_id
            and req.product_goal.rstrip("s") == row["title"].rstrip("s")
        ]
        return {
            "build_id": "one",
            "results": hits,
            "filters_applied": req.filters.model_dump(mode="json"),
            "query": req.query,
        }

    monkeypatch.setattr(ProductSearch, "search", search)
    for mod in ["portal_shop", "sales_journey"]:
        monkeypatch.setattr(
            "app." + mod + ".load_shop_products",
            lambda url, ids: {k: v for k, v in items.items() if k in ids},
        )

    def send(message, **kwargs):
        r = send_portal_message(client, cid, user, message, **kwargs)
        assert r.status_code == 200, r.text
        return r.json()["commerce"]

    def add(n, qty=1):
        pid = f"amazon:B{n:09d}"
        scope, row = items[pid]
        with store.connect() as db:
            put_item(
                db, uid, pid, scope, row["title"], row["demo_inventory"]["variants"][0]["sku"], qty
            )

    return send, add, uid, items


def test_budget_journey(retail, portal):
    send, _, uid, _ = retail
    assert send("I have an interview tomorrow")["journey_stage"] == "discovery"
    assert "spend" in send("shirt and trousers")["reply"]
    assert send("under $75")["outfit"]["total"] == "63.00"
    assert send("make it $75")["outfit"]["total"] == "75.00"
    assert "$0.00" in send("how much is left?")["reply"]
    value = send("I need a shirt, trousers and shoes for my interview. My total budget is $120")
    assert value["outfit"]["total"] == "113.00" and not value["products"]
    assert send("save this combination")["saved_bundle"]
    with portal[1].connect() as db:
        assert (
            db.execute(
                "select count(*) from portal_shop_items where user_id=? and sku=''", (uid,)
            ).fetchone()[0]
            == 3
        )
    assert send("Find a necklace and a bag under $100 total")["action"] == "clarify"


def test_work_outfit_prefers_office_clothes():
    pool = [
        {"title": t}
        for t in [
            "Tactical dress shirt",
            "Tuxedo pants",
            "Cotton shirt",
            "Tailored dress shirt",
            "Cotton dress pants",
        ]
    ]
    assert work_options(pool) == [pool[4], pool[3], pool[2]]


def test_event_and_cart_promotions(retail):
    send, add, _, _ = retail
    assert send("What should I wear to a job interview?")["shopping_occasion"] == "interview"
    assert send("a dress and jacket")["pieces"] == "a dress and jacket"
    assert "10% off" in send("Do you have any offers today?")["reply"]
    add(1, 2)
    deal = send("Can I get a discount on my cart?")
    assert "$3.00 away" in deal["reply"] and "demo_quote" not in deal
    assert "review" in send("confirm demo order")["reply"]
    add(2)
    assert "$9.60 off" in send("Any deals?")["reply"]
    assert "demo_quote" in send("checkout")
    oid = send("confirm demo order")["demo_order_id"]
    assert send("Can you track my order?")["demo_order_id"] == oid


def test_recommendation_no_new_search(retail):
    send, _, _, _ = retail
    send("show me shirts")
    value = send("Which one should I buy?", sales_result_sort="price-asc")
    assert "option 2" in value["reply"] and "$12.00" in value["reply"]
    assert value["sales_focus_id"] == "amazon:B000000001"
    assert "no live agent" in send("can I talk to a person?")["reply"]


def test_demo_orders_recheck_replay_and_isolation(retail, portal):
    send, add, uid, items = retail
    assert "empty" in send("checkout")["reply"]
    add(1, 2)
    assert send("checkout")["demo_quote"]["total"] == "72.00"
    add(3)
    assert "review" in send("confirm demo order")["reply"]
    assert send("checkout")["demo_quote"]["total"] == "99.90"
    key = str(uuid4())
    result = send("confirm demo order", key=key)
    oid = result["demo_order_id"]
    assert result == send("confirm demo order", key=key)
    assert send("track my order")["order_status"] == "processing"
    client, store, _, _ = portal
    _, bob = make_tester(portal, name="bob", grants=["clothing"])
    cid = conversation(client, bob, "clothing").json()["id"]
    response = send_portal_message(client, cid, bob, f"cancel order #{oid}")
    assert oid not in response.json()["reply"]
    assert send(f"cancel demo order #{oid}")["order_status"] == "cancelled"
    assert "Simulated refund" not in send(f"cancel order #{oid}")["reply"]
    add(2)
    assert send("checkout")["demo_quote"]["total"] == "29.00"
    order = send("confirm demo order")["demo_order_id"]
    with store.connect() as db:
        db.execute(
            "update portal_demo_orders set created_at=created_at-? where id=?", (4 * DAY, order)
        )
    assert send(f"track demo order #{order}")["order_status"] == "delivered"
    assert send(f"return order #{order}")["order_status"] == "returned"
    add(2)
    send("checkout")
    items["amazon:B000000002"][1]["demo_inventory"]["variants"][0]["quantity"] = 0
    assert "unavailable" in send("confirm demo order")["reply"]
    with store.connect() as db:
        assert (
            db.execute(
                "select count(*) from portal_demo_orders where user_id=?", (uid,)
            ).fetchone()[0]
            == 2
        )


def test_coverage_and_recipient():
    assert basic("ESTAMICO Baby Girls Princess Frilly Lace Ruffle Socks") == "baby_socks"
    assert basic("Women's Hanky Hem Maxi Dress") is None
    for goal in ["earrings", "blazers", "wallets", "hoodies", "socks", "handkerchiefs"]:
        assert product_goal_sql(goal)[0]
    assert profile_command("remember my father's size is XL") == ("save", {"father_size": "XL"})
    req = ProductSearchRequest(
        query="shirt", product_goal="shirt", filters={"storefront_id": "clothing"}
    )
    profile = {"size": "M", "father_size": "XL"}
    assert apply_defaults(req, profile, "shirts for my father", None).filters.attributes == {
        "size": "XL"
    }
    assert apply_defaults(req, profile, "shirts for my mother", None).filters.attributes == {}
    assert apply_defaults(req, profile, "show shirts", None).filters.attributes == {"size": "M"}


def test_budgets_and_grants_fail_closed():
    for message in (
        "shirt and pants under $50 each",
        "shirt and pants under $50",
        "not a shirt and pants under $50 total",
        "blue shirt and trousers under $50 total",
        "shirt and pants under ₹500 total",
    ):
        assert not parse_combination(message)
    assert choose([[tee(1, 10, 4)], [tee(1, 10, 4)]], Decimal(20)) is None
    assert status({"status": "placed", "created_at": 0}, DAY) == "in transit"
    assert quote([])["discount"] == "0.00"


def test_caches_bounded(monkeypatch):
    recent = RecentValues(1, 30)
    recent.put("a", 1)
    recent.put("b", 2)
    assert recent.get("a") is None and recent.get("b") == 2
    monkeypatch.setenv("COMMERCE_LOCAL_CACHE", "1")
    cache = SearchCache()
    cache.put("key", {"results": [{"a": 1}]})
    cache.get("key")[0]["results"].clear()
    assert cache.get("key")[0]["results"] == [{"a": 1}]


def test_quick_admission_preserves_conversation_lock():
    async def check():
        cfg = SimpleNamespace(model_concurrency=1, user_workloads=4, queue_size=8, queue_timeout=2)
        m = SimpleNamespace(increment=lambda *a: None, observe_duration=lambda *a: None)
        admission = Admission(cfg, m)
        async with admission.workload("a", conversation_key="one"):
            async with admission.workload("b", conversation_key="two", lightweight=True):
                assert admission.active == 2
            assert admission.conversations["one"][0].locked()
        assert not admission.conversations

    asyncio.run(check())


def test_five_hundred_combination_budgets():
    # Generated boundary checks, separate from human recommendation review.
    for left, right in [
        ("shirt", "trousers"),
        ("shirt", "shoes"),
        ("shampoo", "conditioner"),
        ("necklace", "earrings"),
        ("a dress", "a jacket"),
    ]:
        for limit in range(1, 101):
            message = f"find me {left} and {right} under ${limit} total"
            spec = parse_combination(message)
            assert spec and spec["strict"] and Decimal(spec["budget"]) == limit
            a = [tee(1, 20, 4), tee(2, 10, 3)]
            b = [tee(3, 30, 4), tee(4, 15, 3)]
            selection = choose([a, b], Decimal(limit) - Decimal("0.01"))
            if limit <= 25:
                assert selection is None
            else:
                assert selection and selection[1] < limit


def test_free_form_outfit_discovery(retail):
    send, *_ = retail
    assert (
        "dress code"
        in send(
            "I'm starting a new job and need an outfit for my first day. I can spend $150 in total."
        )["reply"]
    )
    assert "trousers" in send("smart casual")["reply"]
    bundle = send("a shirt, trousers and shoes")["outfit"]
    assert bundle["total"] == "113.00" and bundle["spec"]["budget"] == "150"
    swapped = send("I like the shirt and trousers. Can we just change the shoes to black?")
    assert swapped["outfit"]["ids"][:2] == bundle["ids"][:2]
