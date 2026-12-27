"""Flow for validated shopping conversations."""

import re

from app.commerce_discovery import question
from app.commerce_errors import IntentError, PreferenceConflict
from app.commerce_feedback import named_product_ids, products_by_id
from app.commerce_goals import snow_results_correction
from app.commerce_intent_rules import archive_task_number, filter_edit_plan, return_task_name
from app.commerce_models import ACTIVE_TASK_LIMIT, IntentPlan, PendingSearch, ShoppingState
from app.commerce_recommendations import recommend_or_inspect
from app.commerce_refinements import linked
from app.commerce_requests import EACH_BUDGET, multi_requests
from app.commerce_shared_refinement import (
    pending_target,
    scope_confirmation,
    scoped_attributes,
    shareable_changes,
    shared_targets,
)
from app.commerce_single_turn import _handle_single_turn
from app.commerce_task_history import (
    archive_task,
    make_search_room,
    restore_archived_task,
    task_limit_reply,
)
from app.commerce_task_updates import update_task
from app.commerce_text import (
    evidence_ok,
    product_keys,
    product_mentions,
    referenced_product_ids,
    task_matches,
)
from app.search_models import ProductFilters


def grouped_results(state, groups):
    state.displayed_task_ids = [group["task_id"] for group in groups]
    reply = "\n\n".join(
        f"Task {group['task_id']} — {group['query'] or 'Product request'}\n{group['reply']}"
        for group in groups
    )
    reply += "\n\nName the product or task number when asking for changes, more options, or product details."
    if state.storefront_id:
        reply = "\n\n".join(f"{group['query']} — {group['reply']}" for group in groups)
    return state, {
        "action": "multi",
        "reply": reply,
        "products": [row for group in groups for row in group["products"]],
        "groups": groups,
        "search": None,
    }


def refine_shared_searches(state, plan, message, search):
    pending = state.pending_shared_refinement
    single_target = pending_target(state, message)
    state.pending_shared_refinement = None
    targets = [single_target] if single_target else shared_targets(state, message)
    confirmation = scope_confirmation(state, message)
    changes = shareable_changes(plan, message)
    if (confirmation or single_target) and pending:
        message = pending.message
        changes = shareable_changes(pending.plan, message)
    attributes = scoped_attributes(state, message)
    if attributes:
        targets = [task for task in state.tasks if task.id in attributes]
        single_target = targets[0] if len(targets) == 1 else None
    if targets and (attributes or changes):
        active_id = state.active_task_id
        state.turns += 1
        groups = []
        for task in targets:
            state.active_task_id = task.id
            old_pending = task.pending_kind
            state.pending_kind = state.pending_question = ""
            subplan = IntentPlan(
                intent="refine",
                evidence=message[:500],
                changes=[change.model_copy() for change in changes],
                recommendation_requested=True,
            )
            if attributes:
                key, value = attributes[task.id]
                if value is None:
                    task.filters.attributes.pop(key, None)
                else:
                    task.filters.attributes[key] = value
                task.sources["attribute." + key] = {
                    "source": "user",
                    "value": value,
                    "evidence": message,
                }
                task.sources.pop("retrieval_interpretation", None)
                updated = None
            else:
                updated = update_task(state, subplan, message, old_pending)
            state, result = updated or recommend_or_inspect(
                state, subplan, message, old_pending, search
            )
            active = state.active()
            active.pending_kind, active.pending_question = (
                state.pending_kind,
                state.pending_question,
            )
            groups.append(
                dict(
                    result,
                    task_id=active.id,
                    query=active.query,
                    products=[dict(row, task_id=active.id) for row in result["products"]],
                )
            )
        state.active_task_id = (
            active_id if active_id in [task.id for task in targets] else targets[-1].id
        )
        if single_target:
            state.displayed_task_ids = [single_target.id]
            return state, result
        state.pending_kind, state.pending_question = "shared_scope", ""
        return grouped_results(state, groups)
    if confirmation:
        state.turns += 1
        state.displayed_task_ids = [task.id for task in targets]
        names = " and ".join(task.query for task in targets)
        state.pending_kind, state.pending_question = "shared_scope", ""
        return state, {
            "action": "preferences",
            "reply": f"I’ll apply your next preference to {names}.",
            "products": [],
            "search": None,
        }
    if (
        changes
        and not targets
        and not product_mentions(message)
        and len(state.displayed_task_ids) > 1
    ):
        state.turns += 1
        state.pending_shared_refinement = PendingSearch(
            message=message, plan=plan.model_copy(update={"changes": changes})
        )
        return state, question(
            state,
            "Should I apply that preference to all shown searches, or to one product? You can say “both” or name the product.",
            "task_selection",
        )
    return None


def handle_turn(saved, plan, message, search):
    state = ShoppingState.model_validate(saved or {}).model_copy(deep=True)
    if not evidence_ok(plan.evidence, message):
        raise IntentError("Intent lacks current-message evidence")
    archive = archive_task_number(message)
    if archive is not None:
        return archive_task(state, archive, search, handle_turn)
    state.pending_request = None
    if plan.intent == "refine" and not plan.changes and snow_results_correction(state, message):
        task = state.active()
        state.displayed_task_ids = [task.id]
        state.turns += 1
        task.pending_question = state.pending_question = ""
        task.pending_kind = state.pending_kind = ""
        return recommend_or_inspect(state, plan, message, "", search, correction=True)
    returning = return_task_name(message)
    if returning:
        restored = restore_archived_task(state, returning, message, plan)
        if restored is not None:
            return restored
    edit = filter_edit_plan(message)
    if edit:
        task = next((item for item in state.tasks if item.id == edit.task_id), None)
        if not task:
            return state, question(
                state, "Which saved item would you like to change?", "task_selection"
            )
        change = edit.changes[0]
        filters = task.filters.model_dump()
        field = change.field.removeprefix("attribute.")
        if change.field.startswith("attribute."):
            previous = filters["attributes"].pop(field, None)
            if change.value is not None:
                filters["attributes"][field] = change.value
            # A copied modifier in the saved product name would otherwise keep
            # enforcing the old color or material during catalog eligibility.
            if (
                field in {"color", "material"}
                and isinstance(previous, str)
                and previous != change.value
            ):
                stripped = re.sub(
                    r"(?<!\w)" + re.escape(previous) + r"(?!\w)", "", task.query, flags=re.I
                )
                stripped = " ".join(stripped.split())
                if stripped != task.query and product_mentions(stripped):
                    task.query = stripped
                    task.sources["query"] = {
                        "source": "preference_edit",
                        "value": stripped,
                        "evidence": message,
                    }
        elif field == "demo_in_stock":
            if not state.storefront_id:
                return state, question(
                    state,
                    "Availability filtering is available in the demo storefronts.",
                    "unsupported",
                )
            filters[field] = change.value
        else:
            filters[field] = change.value.lstrip("$") if change.value else None
        task.filters = ProductFilters.model_validate(filters)
        task.sources[change.field] = {"source": "user", "value": change.value, "evidence": message}
        state.active_task_id = task.id
        state.displayed_task_ids = [task.id]
        state.turns += 1
        task.pending_question = state.pending_question = ""
        task.pending_kind = state.pending_kind = ""
        return recommend_or_inspect(state, edit, message, "", search)
    if (
        state.active()
        and re.search(r"\ballerg(?:y|ies|ic)\b", message, re.I)
        and re.search(r"\b(?:would|are|is|can|guarantee|guaranteed)\b", message, re.I)
        and not re.search(r"\b(?:only|must|require|need|want)\b", message, re.I)
    ):
        state.turns += 1
        return state, question(
            state,
            "These listings cannot guarantee allergy safety. Fragrance-free or sensitive-skin wording does not establish that a product is safe for your allergies. Ingredient lists may be incomplete or outdated. Which ingredient are you concerned about? I can show what the listings explicitly state and flag missing information; your saved requirements are unchanged.",
            "evidence_limit",
        )
    if shared := refine_shared_searches(state, plan, message, search):
        return shared
    try:
        if plan.intent in {"answer", "feedback", "details", "compare"}:
            if plan.requests:
                raise IntentError("Inspection and feedback cannot create product tasks")
            requests = []
        else:
            requests = multi_requests(plan, message)
    except PreferenceConflict as exc:
        state.turns += 1
        return state, question(state, str(exc), "multiple")
    if requests:
        if plan.feedback or plan.cheaper_than_reference:
            state.turns += 1
            return state, question(
                state,
                "Which saved product should that reaction or relative price apply to? Please handle it before adding multiple products.",
                "task_selection",
            )
        targets = []
        for request in requests:
            matches = [task for task in state.tasks if task_matches(task, request.evidence)]
            fresh = re.search(r"\b(?:new|another|also|separate)\b", request.evidence, re.I)
            if len(matches) > 1 and not fresh:
                state.turns += 1
                return state, question(
                    state,
                    "Several saved tasks have that product type. Please specify the task numbers to change.",
                    "task_selection",
                )
            targets.append(matches[0].id if len(matches) == 1 and not fresh else None)
        slots = len(state.tasks) + targets.count(None) - ACTIVE_TASK_LIMIT
        if slots > 0 and not make_search_room(state, slots, targets):
            state.turns += 1
            return task_limit_reply(state, message, plan, slots)
        groups = []
        per_item = EACH_BUDGET.search(message)
        for request, target in zip(requests, targets):
            subplan = IntentPlan(
                intent="new_task",
                evidence=request.evidence[:500],
                changes=request.changes,
                recommendation_requested=plan.recommendation_requested,
            )
            # Separate tasks even for two products in the same family; restore named tasks.
            task = next((task for task in state.tasks if task.id == target), None)
            if task is None:
                task = state.add_task()
            state.active_task_id = task.id
            state.pending_kind, state.pending_question = task.pending_kind, task.pending_question
            subplan.intent = "search"
            state, result = _handle_single_turn(
                state.model_dump(mode="json"), subplan, request.evidence, search
            )
            active = state.active()
            price_source = active.sources.get("max_price", {})
            if per_item and price_source.get("source") == "user_numeric_comparator":
                price_source["evidence"] = per_item.group().strip()
            active.pending_kind, active.pending_question = (
                state.pending_kind,
                state.pending_question,
            )
            products = [dict(row, task_id=active.id) for row in result["products"]]
            groups.append(dict(result, products=products, task_id=active.id, query=active.query))
        state.turns = ShoppingState.model_validate(saved or {}).turns + 1
        state.pending_question, state.pending_kind = (
            "Name the product you want to refine or inspect.",
            "task_selection",
        )
        return grouped_results(state, groups)
    mentions = product_mentions(message)
    targets = [task for task in state.tasks if task_matches(task, message)]
    explicit_task = re.search(r"\btask\s+([1-9]\d{0,2})\b", message, re.I)
    if explicit_task:
        targets = [task for task in state.tasks if task.id == int(explicit_task.group(1))]
    elif plan.intent in {"answer", "compare", "details", "feedback", "similar"}:
        ids = referenced_product_ids(message)
        identified = [
            task
            for task in state.tasks
            if (products_by_id(task, ids) if ids else named_product_ids(task, message))
        ]
        targets = identified or targets
    fresh = (
        not explicit_task
        and plan.intent in {"search", "refine", "new_task", "clarify"}
        and bool(
            re.search(r"\b(?:new|another|also|separate)\b", message, re.I)
            or plan.intent == "new_task"
            and state.storefront_id
            and (
                re.search(r"\bignore that\b", message, re.I)
                or any(
                    change.field == "demo_in_stock" and change.value is True
                    for change in plan.changes
                )
                and re.search(r"\ball\b", message, re.I)
            )
        )
    )
    if (
        not fresh
        and state.storefront_id
        and state.active()
        and len(state.displayed_task_ids) <= 1
        and not explicit_task
        and not (plan.intent == "refine" and linked(state, message))
        and plan.intent in {"search", "refine", "new_task"}
        and re.match(
            r"\s*(?:(?:please|okay|ok|now|just)[\s,.!]+)*(?:show me|find(?: me)?|give me)\b",
            message,
            re.I,
        )
        and not re.search(r"\b(?:back to|return to|earlier|previous|last batch)\b", message, re.I)
    ):
        requested = product_keys(message, storefront_id=state.storefront_id)
        current = product_keys(state.active().query, storefront_id=state.storefront_id)
        fresh = len(requested) == 1 and bool(current) and not requested & current
        if fresh:
            plan.intent = "new_task"
    if len(targets) > 1 and not fresh:
        state.turns += 1
        return state, question(
            state,
            "Several saved tasks have that product type. Which task number do you mean?",
            "task_selection",
        )
    if len(targets) == 1 and not fresh and plan.intent not in {"reset", "smalltalk", "preferences"}:
        if re.search(r"\b(?:back|return)\b", message, re.I):
            plan.changes = [c for c in plan.changes if c.field != "query"]
        state.active_task_id = targets[0].id
        state.pending_kind, state.pending_question = (
            targets[0].pending_kind,
            targets[0].pending_question,
        )
        if plan.intent in {"new_task", "switch_task", "search"}:
            plan.intent = "refine"
    elif (
        explicit_task or len(state.displayed_task_ids) > 1 and not fresh and not mentions
    ) and plan.intent not in {"reset", "smalltalk", "preferences"}:
        state.turns += 1
        return state, question(
            state,
            "Which product or task number do you mean? Each product has its own saved requirements and numbered options.",
            "task_selection",
        )
    state, result = _handle_single_turn(state.model_dump(mode="json"), plan, message, search)
    if state.active() and state.pending_kind != "task_limit":
        state.active().pending_kind, state.active().pending_question = (
            state.pending_kind,
            state.pending_question,
        )
        if result["action"] not in {"smalltalk", "preferences"}:
            state.displayed_task_ids = [state.active_task_id]
    return state, result
