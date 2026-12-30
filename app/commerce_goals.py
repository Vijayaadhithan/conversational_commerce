"""Keep product evidence literal while accepting scoped semantic classification."""

import re

from app.commerce_text import evidence_ok, matching_families, negated, normalized
from app.storefronts import STOREFRONTS

OFFICE_USE = r"(?:business|official|professional|prfessional|office)(?:\s+office)?\s+meeting|office (?:wear|purpose)"
OFFICE_GARMENT = r"\b(?:pants|trousers|slacks|chinos|skirts?|dress(?:es)?(?! pants\b)|blazers?|jackets?|suits?)\b"
OFFICE_CONFLICTS = r"tactical|uniform|military|aloha|hawaiian|bowling|rockabilly|fishing|novelty|costume|beach|pajamas?|gym|sportswear"
PARTY_USE = r"\b(?:a |an )?(?:rich |fancy |formal |big |birthday )?(?:party|special occasion)\b"
TOP_RATED_CLOTHING = "Show me top-rated clothing options"
DROP_MOISTURIZING = "Would you like to drop the moisturizing requirement?"

CONTEXT_WORDS = set(
    "a an the some something anything item items product products thing things stuff nice good "
    "winter summer spring autumn fall season seasonal warm cold weather rainy monsoon "
    "men man male women woman female adult adults child children boy boys girl girls "
    "for my me i need want please help hiking running dry skin oily sensitive".split()
)
SNOW = r"\b(?:snow|snowy)\b"
CLOSED_FOOTWEAR = r"\b(?:footwear|shoes?|sneakers?|trainers?|boots?)\b"


def snow_footwear(goal, need=""):
    """Recognize a shopper's stated snow use independently of a model rewrite."""
    context = f"{goal} {need}"
    return bool(
        re.search(CLOSED_FOOTWEAR, goal, re.I)
        and re.search(SNOW, re.sub(r"\bsnow white\b", "", context, flags=re.I), re.I)
        and not negated("snow", context)
        and not re.search(r"\b(?:not for|no need for) (?:the )?snow\b", context, re.I)
    )


def snow_results_correction(state, message):
    task = state.active()
    if (
        not task
        or not task.shown
        or len(state.displayed_task_ids) > 1
        or not snow_footwear(task.query, task.need)
        or len(message) > 500
        or re.search(
            r"\$|\b(?:instead|new search|start over|size\s+\w+|only|under|over)\b"
            r"|\b(?:also|please|could you|can you) (?:show|find|suggest|recommend|compare|add|save)\b",
            message,
            re.I,
        )
    ):
        return False
    return bool(
        re.search(r"\b(?:results?|options?|recommendations?|list|these|those)\b", message, re.I)
        and (
            re.search(
                r"\b(?:unrelated|irrelevant|off[- ]topic|not (?:related|suitable|right|for snow)|wrong items?)\b",
                message,
                re.I,
            )
            or (
                re.search(r"\b(?:included?|show(?:ed|ing)?|why are|why did)\b", message, re.I)
                and re.search(r"\b(?:socks?|loafers?|slippers?|sandals?)\b", message, re.I)
            )
        )
    )


def semantic_product_scope(plan, message, *, storefront_id=None):
    """Classify an explicit unfamiliar product within its planner-selected section.

    The model classifies the user's literal goal, not catalog facts or new requirements.
    Known product mappings stay authoritative; a concern alone is never a product.
    """
    if plan.scope != "shopping" or plan.recommendation_requested is not True:
        return None
    scope = plan.requested_storefront or storefront_id
    section = STOREFRONTS.get(scope, {})
    families = section.get("families", ())
    if not families:
        return None
    goals = [change for change in plan.changes if change.field == "query" and change.value]
    if len(goals) != 1:
        return None
    goal = goals[0]
    if (
        not isinstance(goal.value, str)
        or not evidence_ok(goal.evidence, message)
        or not evidence_ok(goal.value, goal.evidence)
        or negated(goal.value, message)
        or matching_families(goal.value)
        or matching_families(goal.evidence)
        or not (set(re.findall(r"\w+", normalized(goal.value))) - CONTEXT_WORDS)
    ):
        return None
    classified = {
        change.value
        for change in plan.changes
        if change.field == "family"
        and isinstance(change.value, str)
        and change.value in families
        and evidence_ok(change.evidence, message)
        and evidence_ok(goal.value, change.evidence)
    }
    family = (
        families[0] if len(families) == 1 else classified.pop() if len(classified) == 1 else None
    )
    return {"storefront_id": scope, "domain": section["domain"], "family": family}


def semantic_product_family(plan, message, *, storefront_id=None):
    scope = semantic_product_scope(plan, message, storefront_id=storefront_id)
    return scope["family"] if scope else None
