"""Exercise both equivalent phrasings and the actions that must remain different."""

from decimal import Decimal
from unittest.mock import Mock

import pytest
from support.portal import conversation, make_tester, send_portal_message
from test_dec11_shopping_regressions import tee

from app.commerce_brief import literal_brief
from app.commerce_intent import direct_plan
from app.commerce_models import ShoppingState, ShoppingTask
from app.demo_inventory import seeded_inventory
from app.product_search import ProductSearch
from app.reranker import VoyageFailure
from app.reranker_fallback import RerankerWithFallback
from app.sales_journey import work_outfit


@pytest.mark.parametrize(
    "lead", ["Anything", "Something", "Can you show me more", "Do you have anything", "Others"]
)
@pytest.mark.parametrize("link", ["like that", "like that one", "similar to it", "like option 2"])
@pytest.mark.parametrize(
    "price",
    [
        "but cheaper",
        ", but less expensive",
        "a bit cheaper",
        "at a lower price",
        "only cheaper please",
    ],
)
def test_relative_price_paraphrases(lead, link, price):
    plan = direct_plan(f"{lead} {link} {price}?")
    assert plan and plan.intent == "similar" and plan.cheaper_than_reference


@pytest.mark.parametrize(
    "phrase",
    [
        "not like that but cheaper",
        "Anything like that but cheaper and waterproof?",
        "Can you show me anything like that but not cheaper?",
    ],
)
def test_no_partial_relative_edits(phrase):
    plan = direct_plan(phrase)
    assert not plan or not plan.cheaper_than_reference


@pytest.mark.parametrize(
    "phrase",
    [
        "not US 8",
        "only black ones in US 8 or US 9",
        "Under $30 but not cotton",
        "in US 8 without zippers",
        "keep it under $30 and add option 1 to cart",
    ],
)
def test_no_partial_filter_edits(phrase):
    state = ShoppingState(
        storefront_id="footwear",
        active_task_id=1,
        tasks=[ShoppingTask(id=1, query="walking shoes")],
    )
    assert literal_brief(state, phrase) is None


def test_outfit_budget_parsing():
    assert work_outfit("i need an outfit for my first day at work under $80")[2:] == ("under", "80")
    assert (
        work_outfit("i need an outfit for my first day at work under $80 with black shoes") is None
    )
    assert work_outfit("i need an outfit for my first day at work under $80 each") is None


@pytest.fixture
def shop(monkeypatch, request):
    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client = portal[0]
    _, user = make_tester(portal, grants=["clothing", "footwear", "fashion", "beauty"])
    calls = []

    def search(self, q):
        calls.append(q)
        rows = []
        family = q.filters.family or "apparel"
        for i, price in enumerate([21, 30, 20, 15, 11], 1):
            if q.filters.max_price and price > q.filters.max_price:
                continue
            row = tee(i, price, 4 if i == 2 else 3)
            row["title"] = {
                "footwear": "Women's walking shoes",
                "apparel": ("Short sleeve shirt" if i == 1 else "Long sleeve office shirt"),
                "skin_care": "Fragrance-free moisturizer",
                "watches": [
                    "Iced men's watch",
                    "Men's sport watch",
                    "Women's classic watch",
                    "Slim watch",
                    "Chunky watch",
                ][i - 1],
            }[family]
            row["category"] = {
                "family": family,
                "domain": "beauty" if family == "skin_care" else "fashion",
            }
            row["demo_inventory"]["quantity"] = 6
            if row["product_id"] not in q.filters.exclude_product_ids:
                rows.append(row)
        return {
            "results": rows,
            "build_id": "one",
            "query": q.query,
            "filters_applied": q.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)

    def start(section):
        cid = conversation(client, user, section).json()["id"]

        def send(text):
            response = send_portal_message(client, cid, user, text)
            assert response.status_code == 200, response.text
            return response.json()["commerce"]

        return send

    return start, calls


def test_price_composition_and_choice(shop):
    start, calls = shop
    send = start("clothing")
    first = send("Show me men's office shirts under $40")
    assert len(first["products"]) == 5 and "Budget pick" not in first["reply"]
    assert calls[-1].filters.max_price == Decimal("39.99")
    answer = send("Which of the first two would you pick for a hot commute and why?")
    assert "short sleeve" in answer["reply"].lower() and "cooler" in answer["reply"]
    assert len(calls) == 1
    send("I like option 2")
    assert send("Anything like that but cheaper?")["action"] == "recommend"
    assert calls[-1].filters.max_price == Decimal("29.99")
    send("Actually, only 100% cotton. Keep it under $30.")
    assert calls[-1].filters.attributes["material"] == "100% cotton"
    assert calls[-1].filters.max_price == Decimal("29.99")


def test_variant_refinement(shop):
    start, calls = shop
    send = start("footwear")
    send("I need women's walking shoes under $60")
    send("Only black ones in US 8 please")
    assert calls[-1].filters.attributes == {
        "size": "US 8",
        "color": "black",
        "department": "womens",
    }
    assert calls[-1].filters.demo_in_stock and calls[-1].filters.max_price == Decimal("59.99")


def test_concern_kept_when_lowering_budget(shop):
    start, calls = shop
    send = start("beauty")
    send("I want a fragrance-free moisturizer under $25")
    send("can we do under $15 instead?")
    assert calls[-1].filters.attributes["fragrance_free"]
    assert calls[-1].filters.max_price == Decimal("14.99")


def test_gift_and_hesitation(shop):
    start, calls = shop
    send = start("fashion")
    a = send("I need a gift for my sister. A watch, nothing too flashy, under $50.")
    assert a["preferences"]["tasks"][0]["recipient"] == "my sister"
    assert [r["title"] for r in a["products"]] == ["Women's classic watch", "Slim watch"]
    assert "quality" == send("I'm worried about quality")["guidance_topic"]
    assert send("I like it but it's a bit pricey")["guidance_topic"] == "price"
    send("under $20")
    assert calls[-1].filters.max_price == Decimal("19.99")
    assert send("which one would you pick?")["action"] == "answer"


@pytest.mark.parametrize(
    ("family", "title", "expected"),
    [
        ("apparel", "Haggar dress pants Black 44W x 29L US", "W44 L29"),
        ("footwear", "Women's walking shoes,Black/White,8.5 M US", "US 8.5"),
    ],
)
def test_size_evidence_overrides_simulation(family, title, expected):
    r = tee(1, 20, 4)
    r.update(title=title, category={"domain": "fashion", "family": family})
    total, variants = seeded_inventory(r)
    assert {v["options"]["size"] for v in variants} == {expected}
    assert sum(v["quantity"] for v in variants) == total


def test_reranking_respects_retry_after(monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr("app.reranker_fallback.time.monotonic", clock)
    remote = Mock(model="voyage")
    remote.rank.side_effect = [VoyageFailure("rate_limit", "90"), {}]
    local = Mock()
    wrapper = RerankerWithFallback(remote, local)
    wrapper.rank("a", ["doc"], 1)
    clock.return_value = 189
    wrapper.rank("b", ["other"], 1)
    assert remote.rank.call_count == 1 and local.rank.call_count == 2
    clock.return_value = 190
    assert wrapper.rank("c", ["doc"], 1) == {}


def test_repairs_only_unmodified_seeded_sizes(scratch_database, tmp_path):
    from psycopg.types.json import Jsonb
    from support.catalog import make_source, product

    from app import catalog
    from scripts.repair_demo_sizes import repair

    entries = []
    for i in (1, 2):
        row = product(f"B0000000{i}1")
        row.update(
            title="Haggar dress pants, Black, 44W x 29L US",
            category={**row["category"], "domain": "fashion", "family": "apparel"},
            attributes={},
        )
        entries.append(row)
    make_source(tmp_path, entries)
    with (
        catalog.connect_database(scratch_database, autocommit=True) as db,
        catalog.validated_source(tmp_path) as source,
    ):
        # Isolated scratch DB, like the other catalog fixtures.
        db.execute("DROP SCHEMA IF EXISTS commerce CASCADE")
        catalog.apply_migrations(db)
        catalog.import_catalog(db, source)
        for index, row in enumerate(entries):
            _, variants = seeded_inventory(row, legacy=True)
            if index:
                variants[0]["options"]["size"] = "custom"
            db.execute(
                "UPDATE commerce.demo_inventory SET variants=%s WHERE product_id=%s",
                (Jsonb(variants), row["product_id"]),
            )
        assert repair(db) == {"changed": 1, "applied": False, "custom_rows_skipped": 1}
        assert repair(db, True)["changed"] == 1
        assert repair(db)["changed"] == 0
        assert db.execute(
            "SELECT variants #>> '{0,options,size}' FROM commerce.demo_inventory ORDER BY product_id"
        ).fetchall() == [("W44 L29",), ("custom",)]


def test_context_takes_precedence_over_cheapest_price():
    from app.sales_selection import shortlist

    for query, bad, good in [
        ("office shirts", "Men's retro button-down bowling shirt", "Men's office dress shirt"),
        ("moisturizer", "Ultra moisturizing lip balm", "Daily face moisturizer"),
    ]:
        task = ShoppingTask(id=1, query=query)
        rows = [tee(1, 4, 5) | {"title": bad}, tee(2, 25, 4) | {"title": good}]
        picks = shortlist(rows, task)
        assert [p["title"] for p in picks] == [good]
        assert picks[0]["selection"]["roles"] == ["My pick"]


def test_shortlist_combined_pick_uses_one_label():
    from app.sales_selection import shortlist, summary

    rows = [tee(1, 11, 5), tee(2, 25, 4)]
    picks = shortlist(rows, ShoppingTask(id=1, query="shirts"))
    assert "Budget pick" in picks[0]["selection"]["roles"]
    assert "My pick #1" in summary(picks)
    assert "lowest listed price" in summary(picks)
    assert " / " not in summary(picks)


def test_material_advice_is_qualified(shop, monkeypatch):
    start, _ = shop
    original = ProductSearch.search

    def fabric(self, request):
        result = original(self, request)
        for i, item in enumerate(result["results"]):
            item["title"] = "Office shirt"
            item["attributes"] = {
                "material": {
                    "field": "/details/Material",
                    "status": "listing_claim",
                    "value": "100% cotton" if not i else "cotton blend",
                }
            }
        return result

    monkeypatch.setattr(ProductSearch, "search", fabric)
    send = start("clothing")
    send("Show me men's office shirts under $40")
    reply = send("Which of the first two would you pick for a hot commute and why?")["reply"]
    assert "100% cotton" in reply and "can’t confirm" in reply
