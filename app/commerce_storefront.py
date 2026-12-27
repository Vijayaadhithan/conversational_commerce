"""Route explicit requests and enforce conversation scope around the existing flow."""

import re
from collections.abc import Callable

from app.catalog import CatalogError
from app.commerce_errors import IntentError, PreferenceConflict, ScopeConflict
from app.commerce_goals import snow_results_correction
from app.commerce_intent_rules import filter_edit_plan
from app.commerce_models import IntentPlan, ShoppingState
from app.commerce_refinements import explicit_budget
from app.commerce_requests import multi_requests
from app.commerce_shared_refinement import (
    pending_target,
    scope_confirmation,
    scoped_attributes,
    shareable_changes,
    shared_targets,
)
from app.commerce_text import bundle_request, evidence_ok, negated, product_mentions
from app.search_models import ProductSearchRequest
from app.search_normalization import normalize_search
from app.shopping_context import run_resolved
from app.storefronts import FAMILY_STOREFRONT, STOREFRONTS, category_allowed, filters_allowed

Search = Callable[[ProductSearchRequest], dict]
TurnHandler = Callable[[dict, IntentPlan, str, Search], tuple[ShoppingState, dict]]


def clarification(state: ShoppingState, message: str) -> tuple[ShoppingState, dict]:
    # Do not overwrite the active task's pending question or any saved preferences.
    return state, {"action": "clarify", "reply": message, "products": [], "search": None}


def request_sections(text: str) -> list[str]:
    bundle = bundle_request(text)
    if bundle:
        text = bundle[0]
    mentions = product_mentions(text)
    apparel = any(family == "apparel" for _, _, family, _ in mentions)
    return list(
        dict.fromkeys(
            FAMILY_STOREFRONT[family]
            for _, _, family, term in mentions
            if not negated(term, text)
            and not (apparel and re.fullmatch(r"moisturi[sz]ing", term, re.I))
        )
    )


def route_request(
    state: ShoppingState, plan: IntentPlan, message: str
) -> tuple[ShoppingState, dict] | None:
    """A handoff is an offer to open a scoped request, never a state transfer."""
    if not evidence_ok(plan.evidence, message):
        raise IntentError("Intent lacks current-message evidence")
    if filter_edit_plan(message):
        return None
    if plan.intent == "refine" and not plan.changes and snow_results_correction(state, message):
        return None
    if (
        scoped_attributes(state, message)
        or pending_target(state, message)
        or shared_targets(state, message)
        and (scope_confirmation(state, message) or shareable_changes(plan, message))
    ):
        return None
    if plan.intent in {
        "details",
        "compare",
        "more",
        "cheaper",
        "different_brand",
        "similar",
        "reset",
        "preferences",
        "smalltalk",
        "answer",
        "feedback",
        "switch_task",
    }:
        return None
    if plan.recommendation_requested is False and plan.requested_storefront is None:
        return None
    try:
        requests = multi_requests(plan, message)
    except PreferenceConflict as exc:
        return clarification(state, str(exc))
    clauses = [request.evidence for request in requests] or [message]
    targets = []
    for clause in clauses:
        sections = request_sections(clause)
        if len(sections) > 1:
            return clarification(
                state,
                "Which item would you like first? Please give each product its own request and budget.",
            )
        if sections:
            targets.append({"storefront_id": sections[0], "message": clause})
    # Semantic routing is a proposal, shown visibly for the user to choose.
    if not targets and plan.requested_storefront:
        targets.append({"storefront_id": plan.requested_storefront, "message": message})
    if not any(target["storefront_id"] != state.storefront_id for target in targets):
        return None
    for target in targets:
        request = explicit_budget(state, target["message"])
        if request is None:
            return clarification(state, "Which price range should I use in the new section?")
        target["message"] = request
        section = STOREFRONTS[target["storefront_id"]]
        target.update(label=section["label"], href="/" + target["storefront_id"])
    return state, {
        "action": "handoff",
        "products": [],
        "search": None,
        "reply": (
            "These items belong in separate shopping sections. Open each request below; each section keeps its own requirements."
            if len(targets) > 1
            else f"Let’s open {targets[0]['label']} for this. Your current search will stay here."
        ),
        "handoff": {"targets": targets},
    }


def handle_storefront_turn(
    saved: dict,
    plan: IntentPlan,
    message: str,
    search: Search,
    handler: TurnHandler,
    *,
    resolved=None,
) -> tuple[ShoppingState, dict]:
    state = ShoppingState.model_validate(saved)
    scope = state.storefront_id
    if scope is None:
        return handler(saved, plan, message, search)
    if any(
        not filters_allowed(task.filters, scope)
        or any(
            not category_allowed(row.get("category"), scope)
            for row in [*task.shown, *task.recently_shown]
        )
        for task in [*state.tasks, *state.archived_tasks]
    ):
        raise CatalogError("Saved shopping state does not match its storefront")
    routed = route_request(state, plan, message)
    if routed is not None:
        return routed

    def scoped_search(request):
        if not filters_allowed(request.filters, scope):
            raise ScopeConflict()
        payload = request.model_dump(mode="json")
        payload["filters"]["storefront_id"] = scope
        payload["query"] = normalize_search(request.query, storefront_id=scope)
        payload["product_goal"] = normalize_search(request.product_goal, storefront_id=scope)
        result = search(ProductSearchRequest.model_validate(payload))
        if any(not category_allowed(row.get("category"), scope) for row in result["results"]):
            raise CatalogError("Product search returned a different storefront")
        # Saved literal concerns remain the basis of evidence, even with search aliases.
        return dict(result, original_query=request.query, normalized_query=payload["query"])

    try:
        if resolved and (not resolved.section or resolved.section == scope):
            next_state, result = run_resolved(state, plan, message, scoped_search, resolved)
        else:
            next_state, result = handler(saved, plan, message, scoped_search)
        for task in next_state.tasks:
            if not filters_allowed(task.filters, scope):
                raise ScopeConflict()
            task.filters.storefront_id = scope
        next_state.storefront_id = scope
        return next_state, result
    except ScopeConflict:
        return clarification(
            state,
            f"You're shopping in {STOREFRONTS[scope]['label']}. Which item in this section would you like, or would you like to open another section?",
        )
