"""Quantities and rating requirements must not become shopping budgets."""

from decimal import Decimal

import pytest
from support.commerce import Search

from app.commerce_errors import IntentError
from app.commerce_flow import handle_turn
from app.commerce_models import Change, IntentPlan, ShoppingState, ShoppingTask
from app.commerce_preferences import apply_changes
from app.commerce_text import budget_overrides


@pytest.mark.parametrize(
    "message,expected",
    [
        ("Shampoo with at least 20 customer ratings under $30", {"max_price": "29.99"}),
        ("Jackets under $50 with a rating above 4", {"max_price": "49.99"}),
        ("At least 4 stars and under $25", {"max_price": "24.99"}),
        ("Shampoo over 200 ml under $20", {"max_price": "19.99"}),
        ("A necklace under 20 inches and under $40", {"max_price": "39.99"}),
        ("Shoes size under 10", {}),
        ("Between 4 and 5 stars", {}),
        ("Between 3 and 4-star shirts", {}),
        ("Under 4-star", {}),
        ("At least 4.5+ stars under $30", {"max_price": "29.99"}),
        ("At least 20 reviews", {}),
        ("Under $20 products", {"max_price": "19.99"}),
        ("At least $ 20 products", {"min_price": "20"}),
        ("Under thirty", {"max_price": "29.99"}),
        ("Between $10 and $25", {"min_price": "10", "max_price": "25"}),
        ("At least $20 and under $50", {"min_price": "20", "max_price": "49.99"}),
    ],
)
def test_numeric_budget_only_uses_price_quantities(message, expected):
    assert budget_overrides(message) == expected


def test_model_cannot_relabel_review_count_as_a_minimum_price():
    message = "Find products with at least 20 customer ratings."
    proposal = IntentPlan(
        intent="refine",
        evidence=message,
        changes=[Change(field="min_price", value="20", evidence="at least 20 customer ratings")],
    )
    with pytest.raises(IntentError, match="USD amount"):
        apply_changes(ShoppingTask(id=1, query="shampoo"), proposal, message)


@pytest.mark.parametrize("goal", ["shampoo", "shirts", "running shoes", "necklace"])
def test_rating_followup_keeps_budget_and_requires_explicit_relaxation(goal):
    task = ShoppingTask(id=1, query=goal)
    task.filters.max_price = Decimal("29.99")
    state = ShoppingState(tasks=[task], active_task_id=1, pending_kind="unsupported")
    message = "Find products with a rating of 4.5 or higher and at least 20 reviews."
    proposal = IntentPlan(intent="clarify", evidence=message, recommendation_requested=True)
    search = Search()
    state, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "clarify"
    assert "including ratings without written reviews" in result["reply"]
    assert "at least 20 ratings" in result["reply"]
    assert state.active().filters.min_price is None
    assert state.active().filters.max_price == Decimal("29.99")
    assert not search.calls
    confirmed = "at least 20 customer ratings"
    state, result = handle_turn(
        state.model_dump(),
        IntentPlan(intent="refine", evidence=confirmed, recommendation_requested=True),
        confirmed,
        search.search,
    )
    assert state.active().unsupported == []
    assert search.calls[-1].filters.min_price is None
    assert search.calls[-1].filters.max_price == Decimal("29.99")
    assert search.calls[-1].filters.min_rating == Decimal("4.5")
    assert search.calls[-1].filters.min_rating_count == 20
