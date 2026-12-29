"""Browse the catalog, correct a request and reset it without a planner."""

from decimal import Decimal

import pytest
from support.storefront import SectionSearch

from app.commerce import handle_turn
from app.commerce_brief import browse_plan
from app.commerce_intent import direct_plan
from app.commerce_models import ShoppingState
from app.commerce_preparation import prepare_turn
from app.commerce_storefront import handle_storefront_turn
from app.commerce_text import budget_overrides
from app.demo_inventory import normalize_demo_size


@pytest.fixture
def session():
    state = ShoppingState(storefront_id="clothing")
    catalog = SectionSearch(title="Men's striped shirt")

    def send(message):
        nonlocal state
        turn = prepare_turn(
            {},
            state,
            [],
            message,
            original_message=None,
            validated_plan=None,
            service_turn=False,
            fast_path=True,
        )
        plan = turn.plan or direct_plan(turn.message)
        assert plan, message

        def search(request):
            return {**catalog.search(request), "guided_selection": True}

        state, response = handle_storefront_turn(
            turn.state.model_dump(), plan, turn.message, search, handle_turn, resolved=turn.resolved
        )
        return state.active(), response, catalog.calls[-1]

    return send


def test_shirt_correction_and_linked_shorts(session):
    for prompt in [
        "i plan to buy some shirts..fro men..L size..",
        'not shoes.. shirt size "Large"',
    ]:
        task, page, request = session(prompt)
        assert task.id == 1 and task.query in {"shirt", "shirts"} and not task.need
        assert normalize_demo_size(request.filters.attributes["size"]) == "L"
        assert request.filters.attributes["department"] == "mens"
        assert len(page["products"]) == 15 and "shoes" not in page["reply"]
    _, more, _ = session("More options for task 1")
    assert len(more["products"]) == 15
    assert {p["product_id"] for p in page["products"]}.isdisjoint(
        p["product_id"] for p in more["products"]
    )
    task, page, request = session("can you show me 15 shorts in similar pattern?")
    assert task.id == 2 and task.query == "shorts"
    assert request.filters.attributes == {"department": "mens"}
    assert "striped" in request.query and not request.filters.listing_terms
    assert len(page["products"]) == 15
    _, more, request = session("More options for task 2")
    assert len(more["products"]) == 15 and request.product_goal == "shorts"
    _, _, request = session("Cheaper options for task 2")
    assert request.filters.attributes == {"department": "mens"}
    assert request.filters.max_price == Decimal("29.98")


def test_price_is_temporary_reset_and_remove_bounds(session):
    task, _, _ = session("show me men's shirts size L under $60")
    for i, p in enumerate(task.shown):
        p["price"]["amount"] = str(20 + i)
    task, _, request = session("Cheaper options for task 1")
    assert request.filters.max_price == Decimal("26.99")
    assert task.filters.max_price == Decimal("59.99")
    task, _, request = session('ignore all.. show me only "Men Shirts" for office purpose..')
    assert request.filters.max_price is None and request.filters.attributes == {
        "department": "mens"
    }
    assert "office" in request.product_goal
    task, _, request = session("show all from 10usd to 100usd shirts..")
    assert (request.filters.min_price, request.filters.max_price) == (10, 100)
    assert not request.rerank
    task, _, request = session("i dont have any price constraints.. show me all…")
    assert request.filters.min_price is request.filters.max_price is None
    assert "office" in request.product_goal
    task, _, request = session("shirt...")
    assert not request.rerank
    task, page, request = session("up to $40.99")
    assert request.filters.max_price == Decimal("40.99")
    assert len(page["products"]) == 15 and "office" in request.product_goal
    assert session("ignore all")[0] is None


def test_cheaper_pagination_preserves_only_the_comparison(session):
    task, _, _ = session("show me 10 shirts")
    for p in task.shown:
        p["price"]["amount"] = "45.00"
    task, page, request = session("Cheaper options for task 1")
    assert len(page["products"]) == 15 and task.filters.max_price is None
    task, page, request = session("More options for task 1")
    assert request.filters.max_price == Decimal("44.99") and task.filters.max_price is None
    assert session("show me all")[2].filters.max_price is None


@pytest.mark.parametrize(
    "message",
    ["from 10 to 100 reviews", "size from 8 to 10", "from 10 to 20 ml", "from 10 EUR to 100 EUR"],
)
def test_non_price_ranges_are_not_budgets(message):
    assert not budget_overrides(message)


@pytest.mark.parametrize(
    "message",
    [
        "don't show me shirts",
        "shirts except blue",
        "shirts and shorts",
        "no shirts",
        "shirts from 10 to 20 years",
        "shirts without sleeves",
    ],
)
def test_unparsed_qualifiers_are_not_dropped(message):
    assert browse_plan(ShoppingState(storefront_id="clothing"), message) is None


def test_pre_update_language(session):
    task, _, _ = session("just thought of buying some pants for me..")
    assert not task.need and task.query == "pants"
    task, _, request = session("only cotton preferred…")
    assert request.filters.attributes["material"] == "cotton"
    assert not request.filters.listing_terms
    task, _, request = session("shwo me some baby dress items..")
    assert request.filters.audience == "baby" and not task.need
    assert session("i dont have any price restriction.. show me all")[2].filters.audience == "baby"


def test_recipient_change_does_not_carry_a_childs_age_to_an_infant(session):
    task, page, request = session("ignore all.. show me girls tops.. for 10 year old girl…")
    assert request.filters.attributes == {"department": "girls"}
    assert request.product_goal == "tops" and "10-year-old" in page["reply"]
    task, page, request = session("shwo me some baby dress items..")
    assert request.product_goal == "dress" and request.filters.audience == "baby"
    assert not request.filters.attributes and not task.need


def test_formal_trousers_keep_color_and_material(session):
    session("just thought of buying some pants for me..")
    _, _, request = session(
        "just show me only the formal pants.. and all should be in blue or black.."
    )
    assert request.product_goal == "formal pants"
    task, _, request = session("only cotton preferred…")
    assert request.product_goal == "formal pants"
    assert request.filters.attributes == {"color": "blue or black", "material": "cotton"}
    assert not task.need and not request.filters.listing_terms


def test_plain_size_color_count_and_change_of_mind(session):
    _, page, request = session("Can I get 6 men's shirts in medium below $35?")
    assert len(page["products"]) == 6
    assert request.filters.attributes == {"department": "mens", "size": "medium"}
    _, _, request = session("Actually make that XL")
    assert request.filters.attributes["size"] == "XL"
    assert request.filters.max_price == Decimal("34.99")
    _, _, request = session("only blue or white")
    assert request.filters.attributes["color"] == "blue or white"
    _, _, request = session("any color is fine")
    assert request.filters.attributes == {"department": "mens", "size": "XL"}
    assert session("cheaper please")[2].filters.max_price == Decimal("29.98")
    assert session("never mind, start over")[0] is None


def test_color_is_separate_from_product_and_size(session):
    _, _, request = session("show me 5 black jeans for women")
    assert request.product_goal == "jeans"
    assert request.filters.attributes == {"color": "black", "department": "womens"}
    _, _, request = session("same in blue")
    assert request.product_goal == "jeans" and request.filters.attributes["color"] == "blue"
    _, _, request = session("start over, girls dresses")
    assert request.filters.attributes == {"department": "girls"}


def test_misspelling_and_shorthand(session):
    task, _, request = session("need a shrit for men")
    assert task.query == "shirt" and request.filters.attributes == {"department": "mens"}
    assert session("under 30 bucks")[2].filters.max_price == Decimal("29.99")


def test_reversed_range_keeps_the_new_subject_for_a_correction(session):
    session("show me shorts")
    task, page, _ = session("men's shirts, between $60 and $20")
    assert page["action"] == "clarify" and task.query == "shirts"
    assert task.filters.max_price is task.filters.min_price is None
    task, page, request = session("$20 to $60")
    assert request.product_goal == "shirts"
    assert request.filters.attributes == {"department": "mens"}
    assert (request.filters.min_price, request.filters.max_price) == (20, 60)


def test_bare_size_does_not_consume_part_of_another_word(session):
    session("men's shirts")
    _, _, request = session("actually make that L")
    assert request.filters.attributes == {"size": "L", "department": "mens"}
    assert session("women's shirts instead")[2].filters.attributes["size"] == "L"
    assert session("only blue")[2].filters.attributes["color"] == "blue"
    assert "color" not in session("any colour is fine")[2].filters.attributes


def test_invalid_range_does_not_change_an_existing_budget(session):
    session("shirts under $35")
    task, page, _ = session("from $80 to $40")
    assert page["action"] == "clarify"
    assert task.filters.min_price is None
    assert task.filters.max_price == Decimal("34.99")
