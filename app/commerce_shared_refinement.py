"""Resolve a shared refinement against saved searches and preserve its evidence."""

import re

from app.commerce_browsing import browsing_paused
from app.commerce_models import Change, IntentPlan
from app.commerce_text import evidence_ok, negated, normalized, product_mentions, task_matches

SHARED = re.compile(
    r"\bboth\b|\b(?:all (?:of )?(?:these|those|the) (?:products|items|searches)|all of them)\b"
)
AMBIGUOUS = re.compile(
    r"\b(?:total|combined|together|between them|respectively|each|either|instead|actually|only|not|avoid|exclude)\b|\$"
)
NATURAL = re.compile(
    r"\bnatural(?:ly derived)?(?:[ -]+(?:ingredients?|incredients?|formula))?\b",
    re.I,
)
SHAREABLE = {
    "require_listing",
    "exclude_listing",
    "need",
    "attribute.color",
    "attribute.size",
    "attribute.material",
    "attribute.fragrance_free",
}


def scoped_attributes(state, message):
    """Bind complete instructions to the displayed tasks. Permission is not a negative filter."""
    if len(message) > 300 or state.browsing_paused or len(state.displayed_task_ids) < 2:
        return {}
    shown = [t for t in state.tasks if t.id in state.displayed_task_ids]
    text = normalized(message).strip(" .!?")
    if not shown or len(shown) != len(state.displayed_task_ids):
        return {}
    if state.storefront_id == "beauty":
        attribute = r"fragrance[ -]free"
    elif state.storefront_id in {"clothing", "footwear"}:
        from app.commerce_text import CLOTHING_COLOR

        attribute = CLOTHING_COLOR
    else:
        return {}
    common = re.fullmatch(
        rf"(?:please )?(?:(?:make |keep |show me )?(both|all)(?: of them)? (?:must be |should be |only )?({attribute})|(?:only |just )?({attribute}) for (both|all)(?: of them)?)(?: please)?",
        text,
    )

    def field(value):
        return ("fragrance_free", True) if state.storefront_id == "beauty" else ("color", value)

    if common and ((common[1] or common[4]) == "all" or len(shown) == 2):
        return {task.id: field(common[2] or common[3]) for task in shown}
    edits = {}
    for clause in re.split(
        r"(?:[.,;]\s*| (?:and|but) )", text.removeprefix("actually ").removeprefix("actually, ")
    ):
        match = re.fullmatch(
            rf"(?:(?:keep|make) )?(?:the )?([\w -]+?) (?:must be |should be |has to be |is )?({attribute}|can have fragrance|doesn.t need to be fragrance[ -]free)",
            clause,
        )
        if not match or not re.fullmatch(attribute, match[2]) and state.storefront_id != "beauty":
            return {}
        matches = [t for t in shown if task_matches(t, match[1])]
        if (
            len(matches) != 1
            or matches[0].id in edits
            or not (
                match[1] == normalized(matches[0].query)
                or any(m[3] == match[1] for m in product_mentions(match[1]))
            )
        ):
            return {}
        edits[matches[0].id] = (
            field(match[2]) if re.fullmatch(attribute, match[2]) else ("fragrance_free", None)
        )
    return edits


def shared_targets(state, message):
    text = normalized(message)
    if AMBIGUOUS.search(text) or browsing_paused(message) or "amazon:" in text:
        return []
    explicit = SHARED.search(text)
    if not explicit and state.pending_kind != "shared_scope":
        return []
    displayed = [
        task for task_id in state.displayed_task_ids for task in state.tasks if task.id == task_id
    ]
    if product_mentions(message):
        if not explicit:
            return []
        named = [task for task in state.tasks if task_matches(task, message)]
        if len(named) != 2 or any(
            not any(task_matches(task, mention[3]) for task in named)
            for mention in product_mentions(message)
        ):
            return []
        return named
    if len(displayed) == 2 or explicit and "both" not in explicit[0] and len(displayed) > 2:
        return [task for task in displayed if task.query]
    return []


def natural_preference(message):
    if (
        AMBIGUOUS.search(normalized(message))
        or browsing_paused(message)
        or message.rstrip().endswith("?")
    ):
        return None
    match = NATURAL.search(message)
    if not match or negated(match[0], message):
        return None
    before = normalized(message[: match.start()]).strip(" ,")
    after = normalized(message[match.end() :]).strip(" .!?,")
    if not re.fullmatch(
        r"(?:(?:i (?:need|want)|make|use|that|they|both|(?:the )?products|to|that is|"
        r"must|should|shoudl|have|with|be|please)\s*)*",
        before,
    ) or not re.fullmatch(
        r"(?:for (?:the )?both(?: of them| products| items| searches)?|please)?", after
    ):
        return None
    return Change(field="need", value=match[0], evidence=match[0])


def scope_confirmation(state, message):
    if not shared_targets(state, message):
        return False
    text = normalized(message).strip(".! ")
    if re.fullmatch(
        r"(?:yes[ ,]+)?(?:both(?: (?:of them|products|items|searches))?|all of them)", text
    ):
        return True
    if text.startswith("both "):
        suffix = text.removeprefix("both ")
        # Use this only for two product clauses, with no extra instructions.
        mentions = product_mentions(suffix)
        return bool(
            len(mentions) == 2
            and mentions[0][0] == 0
            and mentions[1][1] == len(suffix)
            and suffix[mentions[0][1] : mentions[1][0]].strip() in {"and", "&"}
        )
    return False


def pending_target(state, message):
    if not state.pending_shared_refinement or len(state.displayed_task_ids) < 2:
        return None
    text = normalized(message).strip(".! ")
    text = re.sub(r"^(?:only |just |for |the )+", "", text)
    matches = product_mentions(text)
    if not (len(matches) == 1 and matches[0][0] == 0 and matches[0][1] == len(text)):
        return None
    tasks = [
        task
        for task in state.tasks
        if task.id in state.displayed_task_ids and task_matches(task, text)
    ]
    return tasks[0] if len(tasks) == 1 else None


def shareable_changes(plan, message):
    if (
        AMBIGUOUS.search(normalized(message))
        or browsing_paused(message)
        or plan.intent not in {"search", "refine", "clarify"}
        or plan.feedback
        or plan.requests
        or plan.positions
    ):
        return []
    if plan.changes and all(
        change.field in SHAREABLE
        and change.value is not None
        and evidence_ok(change.evidence, message)
        and (not isinstance(change.value, str) or not negated(change.value, message))
        for change in plan.changes
    ):
        return plan.changes
    natural = natural_preference(message)
    return [natural] if natural and not plan.changes else []


def shared_refinement_plan(state, message):
    if len(message) > 500 or (
        not shared_targets(state, message) and len(state.displayed_task_ids) < 2
    ):
        return None
    if (
        scoped_attributes(state, message)
        or pending_target(state, message)
        or scope_confirmation(state, message)
    ):
        return IntentPlan(intent="refine", evidence=message, recommendation_requested=True)
    natural = natural_preference(message)
    if natural and (not product_mentions(message) or shared_targets(state, message)):
        return IntentPlan(
            intent="refine", evidence=message, changes=[natural], recommendation_requested=True
        )
    return None
