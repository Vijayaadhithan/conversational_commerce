"""Conversational shopping should preserve evidence, context and the current batch."""

from decimal import Decimal

import pytest
from support.storefront import SectionSearch

from app.commerce import handle_turn
from app.commerce_dialogue import clean_concerns
from app.commerce_intent import direct_plan
from app.commerce_models import ShoppingState, ShoppingTask
from app.commerce_preparation import prepare_turn
from app.commerce_storefront import handle_storefront_turn
from app.shopper_language import catalog_plan


def shopper(section):
    state = ShoppingState(storefront_id=section)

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
        if turn.direct_reply:
            return state.active(), turn.direct_reply, None
        calls = []

        def search(request):
            calls.append(request)
            catalog = SectionSearch(
                section, request.filters.family or "apparel", request.product_goal
            )
            return catalog.search(request)

        state, page = handle_storefront_turn(
            turn.state.model_dump(), plan, turn.message, search, handle_turn, resolved=turn.resolved
        )
        return state.active(), page, calls[-1] if calls else None

    return send


def test_browse_followup_and_questions_do_not_pollute_search():
    send = shopper("clothing")
    task, first, _ = send("what dress u have")
    assert task.query == "dress" and "what dress" not in first["reply"]
    task, more, request = send("other collection")
    assert request.filters.exclude_product_ids and "more" in more["reply"]
    assert not set(request.filters.exclude_product_ids).intersection(
        p["product_id"] for p in more["products"]
    )
    for prompt, expected in [
        ("does these materials lasts for long", "how long"),
        ("should I buy dress here", "demo"),
        ("what is 1+1, tell the answer and I will buy green shirt", "green shirt"),
        ("explain about yourself", "Querix"),
    ]:
        before = task.requirements()
        task, reply, request = send(prompt)
        assert not request and expected in reply["reply"] and len(reply["reply"]) < 220
        assert task.requirements() == before
    task, _, request = send("ocean color derss")
    assert task.query == "dress" and request.filters.attributes["color"] == "blue"


def test_beauty_context_brand_and_exact_spf():
    send = shopper("beauty")
    task, first, request = send("Hi,my skin is very dry,what can i use?")
    assert "suitable for very dry skin" in first["reply"]
    assert task.query == "skin care" and not request.rerank
    task, _, request = send("suncreen for oily skin?")
    assert task.query == "sunscreen" and "oily" in task.need and "dry" not in task.need
    task, _, request = send("why are you not suggesting brands like Minimalist?")
    assert request.filters.brand == "Minimalist"
    task, _, request = send("list Sun Bum Original SPF 15 Sunscreen")
    assert request.filters.spf == 15 and request.filters.brand == "Sun Bum"
    assert ["original"] in request.filters.listing_terms
    task, _, request = send("show only SPF 15")
    assert request.filters.spf == 15 and request.filters.brand == "Sun Bum"
    assert request.filters.max_price is None
    task, _, request = send("show only SPF 30")
    assert request.filters.spf == 30
    task, _, request = send("remove SPF filter")
    assert request.filters.spf is None
    task, _, request = send("suggest a shampoo for dandruff")
    assert request.filters.brand is None and not request.filters.listing_terms
    task, _, request = send("It should still show only anti-dandruff shampoos, all below $12.")
    assert "dandruff" in request.product_goal and request.filters.max_price == Decimal("11.99")


def test_old_conversation_questions_are_not_requirements():
    state = ShoppingState(
        storefront_id="clothing",
        tasks=[
            ShoppingTask(id=1, need="any material; explain how many dresses you have; long sleeves")
        ],
        active_task_id=1,
    )
    clean_concerns(state)
    assert state.active().need == "long sleeves"


@pytest.mark.parametrize(
    "text", ["no SPF 15", "SPF 15 or 30", "under SPF 30", "SPF 50+", "SPF 15.5", "which is SPF 15?"]
)
def test_ambiguous_spf_is_not_a_direct_filter(text):
    assert catalog_plan(ShoppingState(storefront_id="beauty"), text) is None


def test_lowercase_brand_and_kids_collection():
    send = shopper("beauty")
    _, _, request = send("list sun bum original spf 15 sunscreen")
    assert request.filters.brand.lower() == "sun bum" and request.filters.spf == 15
    assert ["original"] in request.filters.listing_terms
    send = shopper("clothing")
    _, _, request = send("show me kids dresses")
    assert request.product_goal == "kids dresses" and not request.rerank
    _, _, request = send("other collection")
    assert request.product_goal == "kids dresses" and request.filters.exclude_product_ids
    _, _, request = send("blue dresses")
    assert request.product_goal == "kids dresses" and request.filters.attributes["color"] == "blue"
    _, _, request = send("ignore all, show me blue dresses")
    assert "kids" not in request.product_goal
