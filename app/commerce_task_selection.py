"""Task selection for a single shopping task."""

import re

from app.commerce_browsing import continue_browsing
from app.commerce_concerns import (
    SKIN_CONCERN,
    preserve_literal_preferences,
    preserve_unextracted_concerns,
)
from app.commerce_discovery import question, wants_recommendations
from app.commerce_errors import IntentError
from app.commerce_feedback import recover_reaction
from app.commerce_goals import semantic_product_family
from app.commerce_intent import direct_plan
from app.commerce_intent_rules import fill_explicit_goal, short_product_goal
from app.commerce_models import (
    ACTIVE_TASK_LIMIT,
    ShoppingState,
)
from app.commerce_refinements import linked
from app.commerce_task_history import make_search_room, task_limit_reply
from app.commerce_text import (
    evidence_ok,
    matching_families,
    normalized,
    product_keys,
    product_mentions,
    task_matches,
)


def normalize_plan(state, plan, message):
    if not evidence_ok(plan.evidence, message):
        raise IntentError("Intent lacks current-message evidence")
    if plan.intent == "answer":
        # Product questions inspect evidence; concern recovery must not turn
        # "does it help with dry skin?" into a new preference or search.
        return None
    # Only repair an inconsistent relative-price proposal when both operations
    # have literal evidence. The normal reference checks still choose the item.
    if (
        plan.cheaper_than_reference
        and plan.intent in {"refine", "cheaper", "search"}
        and not plan.changes
        and not plan.feedback
        and re.search(r"\b(?:similar to|like) (?:that|it|this|option \d+)\b", message, re.I)
        and re.search(r"\b(?:cheaper|less expensive|lower price)\b", message, re.I)
        and not re.search(r"\b(?:not|no|don.t|without|instead of)\b", message, re.I)
    ):
        plan.intent = "similar"
    recover_reaction(state, plan, message)
    continue_browsing(state, plan, message)
    if (
        plan.intent in {"clarify", "new_task"}
        and plan.scope == "shopping"
        and not plan.feedback
        and short_product_goal(message)
    ):
        plan.recommendation_requested = True
        if plan.intent == "clarify":
            plan.intent = "search"
    active = state.active()
    if (
        plan.intent == "similar"
        and plan.cheaper_than_reference
        and active
        and len(active.shown) > 1
        and not active.focused_positions
        and not re.search(
            r"\b(?:it|this|that|one|first|second|third|fourth|fifth|option|product|number)\b|\d|amazon:",
            message,
            re.I,
        )
    ):
        # 'Same vibe but cheaper' can refer to the whole current selection.
        # Keep its brief and use the established lower-than-shown price policy.
        plan.intent, plan.cheaper_than_reference = "cheaper", False
    if wants_recommendations(plan) and plan.intent in {"clarify", "smalltalk"}:
        plan.intent = "refine" if state.active() else "search"
    preserve_literal_preferences(plan, message, storefront_id=state.storefront_id)
    # A facial concern can be mislabelled as a product goal by the model.
    # Keep that literal concern without pretending a concrete product type was chosen.
    for change in plan.changes:
        if (
            change.field == "query"
            and isinstance(change.value, str)
            and not matching_families(change.evidence)
            and re.search(SKIN_CONCERN, change.evidence, re.I)
            and evidence_ok(change.evidence, message)
        ):
            literal = (
                change.value
                if evidence_ok(change.value, change.evidence)
                and not matching_families(change.value)
                else change.evidence
            )
            change.field, change.value = "need", literal
    preserve_unextracted_concerns(state, plan, message)
    if plan.intent == "reset" and not re.search(
        r"start over|start fresh|reset|forget|new search|clear (?:all )?(?:filters|preferences|my search|search)",
        normalized(message),
    ):
        existing = state.active()
        repeated = existing and any(evidence_ok(item.value, message) for item in existing.needs)
        if existing and not existing.needs and existing.need:
            repeated = evidence_ok(existing.need, message)
        current_concerns = any(
            change.field == "need"
            and isinstance(change.value, str)
            and evidence_ok(change.value, message)
            for change in plan.changes
        )
        if repeated or current_concerns:
            plan.intent = "refine" if existing else "clarify"
    fill_explicit_goal(plan, message)
    for change in plan.changes:
        if (
            change.field == "query"
            and isinstance(change.value, str)
            and re.fullmatch(r"moisturi\w*", change.value, re.I)
        ):
            face = re.search(
                r"\b(?:face|facial)\s+" + re.escape(change.value) + r"\b", message, re.I
            )
            if face:
                change.value = change.evidence = face.group()
    active = state.active()
    goals = [
        change
        for change in plan.changes
        if change.field == "query" and isinstance(change.value, str)
    ]
    returning = bool(re.search(r"\bback\b|\breturn\b", normalized(message)))
    if returning:
        targets = [task for task in state.tasks if task_matches(task, message)]
        if len(targets) == 1:
            plan.intent, plan.task_id = "switch_task", targets[0].id
    if (
        goals
        and not returning
        and plan.intent
        not in {
            "reset",
            "smalltalk",
            "preferences",
            "details",
            "compare",
            "similar",
            "answer",
            "feedback",
        }
    ):
        families = matching_families(goals[0].value)
        semantic_family = semantic_product_family(plan, message, storefront_id=state.storefront_id)
        if not families and semantic_family:
            families = [semantic_family]
        if len(families) > 1:
            state.turns += 1
            return state, question(
                state,
                "Which product should we start with? We can keep separate shopping tasks for the others.",
                "multiple",
            )
        if not active or not active.query:
            plan.intent = "search"
        elif len(families) == 1 and active.filters.family and families[0] != active.filters.family:
            plan.intent = "new_task"
        elif (
            len(families) == 1
            and product_mentions(active.query)
            and active.query != "skin care"
            and normalized(goals[0].value) != normalized(active.query)
            and not (
                product_keys(goals[0].value, storefront_id=state.storefront_id)
                & product_keys(active.query, storefront_id=state.storefront_id)
            )
            and not re.search(r"\binstead\b", message, re.I)
        ):
            if state.storefront_id and plan.intent == "refine" and linked(state, message):
                return None
            plan.intent = "new_task"
        elif plan.intent == "switch_task":
            plan.intent = "refine"


def select_task(state, plan, message):
    if plan.feedback and plan.intent == "new_task":
        return state, question(
            state,
            "Which previously shown product should I save that reaction for before starting a new task?",
            "task_selection",
        )
    if plan.intent in {"details", "compare", "answer"} and plan.changes:
        return state, question(
            state,
            "Would you like to inspect the previously shown products, or search with changed requirements first?",
            "reference",
        )
    if plan.intent == "reset":
        reset = direct_plan(message)
        explicit = re.search(
            r"start over|start fresh|reset (?:all|(?:my )?search)|forget everything|"
            r"forget (?:all )?my preferences|new search|"
            r"clear (?:all )?(?:filters|preferences|my search|search)",
            normalized(message),
        )
        if (not (reset and reset.intent == "reset") and not explicit) or re.search(
            r"don.t|do not|never", normalized(message)
        ):
            raise IntentError("A full reset was not requested")
        scope = state.storefront_id
        state = ShoppingState(turns=state.turns, storefront_id=scope)
        if scope:
            return state, {
                "action": "reset",
                "shopping_reset": True,
                "products": [],
                "search": None,
                "reply": "Let’s start fresh. What would you like to see?",
            }
        result = question(
            state,
            "What beauty or fashion product are you looking for, and what should it help with?",
            "product_type",
        )
        return state, result
    if plan.intent == "smalltalk":
        return state, {
            "action": "smalltalk",
            "reply": "I'm here to help with beauty and fashion products. Tell me what you need, or what you'd like to change.",
            "products": [],
            "search": None,
        }
    if plan.intent == "switch_task":
        target = next((task for task in state.tasks if task.id == plan.task_id), None)
        terms = (
            set(re.findall(r"\w+", normalized(target.query))) - {"a", "an", "the", "for", "me"}
            if target
            else set()
        )
        if not target or not (
            terms & set(re.findall(r"\w+", normalized(message)))
            or re.search(r"\btask\s*" + str(plan.task_id) + r"\b", normalized(message))
        ):
            return state, question(
                state, "Which saved shopping task would you like to return to?", "reference"
            )
        state.active_task_id = plan.task_id
    if plan.intent == "new_task" and state.active():
        goals = [
            change
            for change in plan.changes
            if change.field == "query" and isinstance(change.value, str)
        ]
        if (
            not state.active().query
            and not goals
            or (
                goals
                and normalized(goals[0].value) == normalized(state.active().query)
                and not re.search(
                    r"new|another|also|now|instead|different|switch", normalized(message)
                )
            )
        ):
            plan.intent = "refine"
    if not state.active() or plan.intent == "new_task":
        if (
            plan.intent == "new_task"
            and state.tasks
            and not any(change.field == "query" and change.value for change in plan.changes)
        ):
            return state, question(
                state, "Which new product type would you like to look for?", "product_type"
            )
        if len(state.tasks) >= ACTIVE_TASK_LIMIT and not make_search_room(state, 1):
            return task_limit_reply(state, message, plan)
        task = state.add_task()
        state.active_task_id = task.id
