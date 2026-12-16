"""Ordered validation and state transitions for a single shopping task."""

from app.commerce_feedback import record_feedback
from app.commerce_models import ShoppingState
from app.commerce_recommendations import recommend_or_inspect
from app.commerce_refinements import BUDGET, carry_budget, explicit_budget
from app.commerce_task_selection import normalize_plan, select_task
from app.commerce_task_updates import update_task
from app.commerce_text import normalized


def _handle_single_turn(saved, plan, message, search):
    state = ShoppingState.model_validate(saved or {}).model_copy(deep=True)
    result = normalize_plan(state, plan, message)
    if result is not None:
        return result
    old_pending = state.pending_kind
    state.pending_question, state.pending_kind = "", ""
    state.turns += 1
    previous = state.active()
    reuse = (
        state.storefront_id
        and plan.intent in {"refine", "new_task", "search"}
        and BUDGET.search(normalized(message))
    )
    if reuse and explicit_budget(state, message) is None:
        return ShoppingState.model_validate(saved), {
            "action": "clarify",
            "reply": "Which price range should I use?",
            "products": [],
            "search": None,
        }
    result = select_task(state, plan, message)
    if result is not None:
        return result
    if reuse and state.active() is not previous:
        carry_budget(previous, state.active())
    if plan.intent == "answer":
        return recommend_or_inspect(state, plan, message, old_pending, search)
    result = update_task(state, plan, message, old_pending)
    if result is not None:
        return result
    result = record_feedback(state, plan, message, old_pending)
    if result is not None:
        return state, result
    return recommend_or_inspect(state, plan, message, old_pending, search)
