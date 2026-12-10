"""Explicit command routing and boundaries for free-form shopping requests."""

from decimal import Decimal

import pytest
from support.commerce import Search

from app.commerce import direct_plan, handle_turn
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.product_search import ProductFilters


@pytest.mark.parametrize(
    "message",
    ["Make the budget $20", "Set it to twenty dollars", "Please change my budget to 20 USD"],
)
def test_explicit_budget_commands_refresh_results_after_no_match(message):
    state = ShoppingState(
        tasks=[ShoppingTask(id=1, query="moisturizer", filters=ProductFilters(max_price="0"))],
        active_task_id=1,
    )
    proposal = direct_plan(message)
    assert proposal and proposal.recommendation_requested
    state, result = handle_turn(state.model_dump(), proposal, message, Search().search)
    assert result["products"] and state.active().filters.max_price == Decimal("20")


def test_frontend_task_actions_preserve_scope_and_skip_seen_products():
    search = Search()
    message = "moisturizer under $20"
    state, first = handle_turn(
        {}, IntentPlan(intent="search", evidence=message), message, search.search
    )
    state.tasks.append(ShoppingTask(id=2, query="shampoo"))
    state.active_task_id = 2
    state.displayed_task_ids = [1, 2]
    message = "More options for task 1"
    proposal = direct_plan(message)
    assert proposal.intent == "more" and proposal.task_id == 1
    state, more = handle_turn(state.model_dump(), proposal, message, search.search)
    assert more["products"] and state.active_task_id == 1
    assert not {p["product_id"] for p in first["products"]} & {
        p["product_id"] for p in more["products"]
    }
    assert state.tasks[1].filters.max_price is None
    message = "Compare the first two in task 1"
    state, compared = handle_turn(state.model_dump(), direct_plan(message), message, search.search)
    assert compared["action"] == "compare" and len(compared["products"]) == 2
    product_id = compared["products"][0]["product_id"]
    message = f"Details about {product_id} in task 1"
    state, detail = handle_turn(state.model_dump(), direct_plan(message), message, search.search)
    assert detail["action"] == "details" and detail["products"][0]["product_id"] == product_id
    message = "Cheaper options for task 1"
    state, _ = handle_turn(state.model_dump(), direct_plan(message), message, search.search)
    assert state.active().filters.max_price < Decimal(more["products"][0]["price"]["amount"])


@pytest.mark.parametrize(
    "message",
    [
        "What does set my budget to $20 mean?",
        "Set my budget to $20 but don't show products yet",
        "More expensive products",
        "No more choices",
        "Show me more details",
        "More options but don't show products yet",
        "More expensive products for task 1",
        "No more choices for task 1",
        "More options but don't show products yet for task 1",
        "More options for task 1 and task 2",
        "More options for task 1 for task 2",
        "shampoo and moisturizer under $25",
        "shampoo under $15 and moisturizer under $25 total",
        "shampoo under $15 and fragrance-free moisturizer under $25",
        "shampoo under $15 and moisturizer under $25; explain why",
        "shampoo under $15 and moisturizer under €25",
        "shampoo under $15 and moisturizer under $25 for dry skin",
    ],
)
def test_free_form_and_negated_requests_bypass_direct_routing(message):
    assert direct_plan(message) is None
