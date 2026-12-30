"""Task updates for a single shopping task."""

import re
from decimal import Decimal

from app.commerce_browsing import reconcile_concerns
from app.commerce_concerns import SKIN_CONCERN, SKIN_PROFILE, vague_preference
from app.commerce_discovery import question, wants_recommendations
from app.commerce_errors import PreferenceConflict
from app.commerce_models import Change
from app.commerce_preferences import apply_changes
from app.commerce_ratings import rating_requirements
from app.commerce_text import (
    DOLLAR_RANGE,
    FOREIGN_CURRENCY,
    PRICE_RANGE,
    budget_overrides,
    bundle_request,
    evidence_ok,
    matching_families,
    negated,
    normalized,
)


def update_task(state, plan, message, old_pending):
    task = state.active()
    personal_skin_context = old_pending == "skin_profile" or bool(
        re.search(SKIN_PROFILE, message, re.I)
    )
    if personal_skin_context and not re.search(
        r"\b(?:only|must|require|required)\b", message, re.I
    ):
        for change in plan.changes:
            if (
                change.field == "attribute.skin_type"
                and isinstance(change.value, str)
                and evidence_ok(change.value, change.evidence)
            ):
                change.field, change.value = "need", change.evidence
        profile = (
            re.search(r"\b(?:oily|dry|combination|sensitive|normal)(?:\s+skin)?\b", message, re.I)
            if old_pending == "skin_profile"
            else re.search(SKIN_PROFILE, message, re.I)
        )
        if (
            profile
            and not negated(profile.group(), message)
            and not any(
                change.field == "need"
                and isinstance(change.value, str)
                and profile.group().casefold() in change.value.casefold()
                for change in plan.changes
            )
        ):
            plan.changes.append(
                Change(field="need", value=profile.group(), evidence=profile.group())
            )
    proposed = task.model_copy(deep=True)
    # Older conversations persisted calculated price comparisons as hard limits.
    if (
        state.storefront_id
        and proposed.sources.get("max_price", {}).get("source") == "computed_from_displayed_price"
        and plan.intent in {"refine", "search", "cheaper", "new_task"}
    ):
        proposed.filters.max_price = None
        proposed.sources.pop("max_price")
    # A reversed range needs a correction, but the other parts of a new
    # request (such as the product and department) remain usable.
    span = PRICE_RANGE.search(message) or DOLLAR_RANGE.search(message)
    bounds = budget_overrides(message) if span else {}
    if (
        state.storefront_id
        and span
        and len(bounds) == 2
        and Decimal(bounds["min_price"]) > Decimal(bounds["max_price"])
        and not re.search(FOREIGN_CURRENCY, message, re.I)
    ):
        if not task.query:
            brief = message[: span.start()] + message[span.end() :]
            nonprice = plan.model_copy(deep=True)
            nonprice.changes = [
                c for c in nonprice.changes if c.field not in {"min_price", "max_price"}
            ]
            if (
                any(c.field == "query" for c in nonprice.changes)
                and all(evidence_ok(c.evidence, brief) for c in nonprice.changes)
                and not budget_overrides(brief)
            ):
                try:
                    apply_changes(proposed, nonprice, brief, storefront_id=state.storefront_id)
                except PreferenceConflict as exc:
                    return state, question(state, str(exc), "budget_conflict")
                state.tasks[state.tasks.index(task)] = proposed
        return state, question(
            state,
            f"The minimum (${span[1]}) is higher than the maximum (${span[2]}). What price range should I use?",
            "budget_conflict",
        )
    try:
        apply_changes(proposed, plan, message, storefront_id=state.storefront_id)
    except PreferenceConflict as exc:
        return state, question(state, str(exc), "budget_conflict")
    reconcile_concerns(proposed, plan, message)
    # Keep the requested order across refinements even when the planner
    # reduces "top rated moisturizers" to the category alone.
    if state.storefront_id:
        ranking = re.search(r"\b(?:top|highest|best)[ -]rated\b", message, re.I)
        if ranking and not negated(ranking[0], message):
            proposed.sources["top_rated"] = {
                "value": True,
                "evidence": ranking[0],
                "source": "user",
            }
        elif (
            ranking
            or proposed.query != task.query
            or plan.intent in {"search", "new_task"}
            or any(c.field == "min_rating" and c.value is None for c in plan.changes)
        ):
            proposed.sources.pop("top_rated", None)
    bundle = bundle_request(message)
    if bundle and normalized(bundle[0]) == normalized(proposed.query):
        proposed.sources["bundle_contents"] = {
            "goal": bundle[0],
            "value": bundle[1],
            "items": bundle[2],
            "evidence": message,
        }
    elif proposed.query != task.query:
        proposed.sources.pop("bundle_contents", None)
    if (
        old_pending == "preference_detail"
        and proposed.filters.attributes.get("fragrance_free") is True
        and re.search(r"\bfragrance[ -]free\b", message, re.I)
        and not negated("fragrance free", message)
    ):
        resolved = [item for item in proposed.needs if vague_preference(item.value)]
        proposed.needs = [
            item
            for item in proposed.needs
            if item not in resolved and normalized(item.value).replace("-", " ") != "fragrance free"
        ]
        proposed.need = "; ".join(item.value for item in proposed.needs)
        if resolved:
            proposed.sources["need"] = {
                "value": proposed.need,
                "items": [item.model_dump() for item in proposed.needs],
                "evidence": message,
                "source": "explicit_user_definition",
            }
            proposed.sources["resolved_preference"] = {
                "previous": [item.model_dump() for item in resolved],
                "value": "fragrance_free",
                "evidence": message,
                "source": "explicit_user_definition",
            }
    state.tasks[state.tasks.index(task)] = proposed
    task = proposed
    if (
        vague_preference(message)
        and not wants_recommendations(plan)
        and not any(change.field == "need" and change.value is None for change in plan.changes)
        and plan.intent not in {"details", "compare", "preferences", "smalltalk"}
    ):
        return state, question(
            state,
            f"I've saved your preference: {task.need}. Which ingredient or property do you want to avoid "
            "(for example, added fragrance)? I won't assume what 'less chemical' or 'gentler' means. "
            "You can also ask me for products now; I'll use this preference as context without claiming the listings verify it.",
            "preference_detail",
        )
    # Requirements not represented by this historical catalog never become implicit matches.
    ratings, rating_evidence, reviews = rating_requirements(message)
    if "min_rating_count" in ratings and not reviews:
        task.unsupported = [text for text in task.unsupported if not any(rating_requirements(text))]
    if not reviews:
        reviews = next(
            (needed for text in task.unsupported if (needed := rating_requirements(text)[2])),
            None,
        )
        if reviews and old_pending == "review_count":
            short = normalized(message).strip(" .!?")
            if re.fullmatch(
                r"(?:yes(?:[, ]+(?:please|use ratings(?: instead)?|go ahead|do that))?"
                r"|yeah|yep|sure(?: thing)?|okay|ok|go ahead|use ratings(?: instead)?"
                r"|that works|sounds good|do that)",
                short,
            ):
                count = int(reviews["count"])
                task.filters.min_rating_count = count
                task.sources["min_rating_count"] = {
                    "value": str(count),
                    "evidence": message,
                    "source": "explicit_answer_to_review_count_question",
                }
                task.unsupported = [
                    text for text in task.unsupported if not rating_requirements(text)[2]
                ]
                reviews = None
            elif re.fullmatch(
                r"(?:no(?:[, ]+thanks)?|nope|never ?mind|cancel|forget it|skip it)",
                short,
            ):
                task.unsupported = [
                    text for text in task.unsupported if not rating_requirements(text)[2]
                ]
                return state, question(
                    state,
                    "Okay, I won’t filter by review count. What would you like to look for or change instead?",
                    "general",
                )
    if reviews:
        if reviews[0] not in task.unsupported:
            task.unsupported.append(reviews[0])
        return state, question(
            state,
            "The catalog counts customer ratings, including ratings without written reviews. "
            f"I can use at least {reviews['count']} ratings instead. Say “at least "
            f"{reviews['count']} ratings” to apply that requirement.",
            "review_count",
        )
    unsupported_patterns = [
        FOREIGN_CURRENCY,
        r"\bin stock\b|deliver(?:ed|y)? by|arrive by|current price|live price",
        r"\ballerg(?:y|ies|ic)|pregnancy.safe|safe during pregnancy|treat (?:eczema|psoriasis)",
        r"\b(?:at least|at most|over|above|under|below|more than|less than)\s+\d+(?:\.\d+)?\s+(?:customer\s+)?(?:ratings?|reviews?|stars?)\b",
        r"\b(?:ratings?|review count)\s+(?:of|above|over|under|below|at least|at most)\s+\d+(?:\.\d+)?\b",
        r"\b\d+(?:\.\d+)?[ -]stars?\b|\b(?:top|highest|best)[ -]rated\b",
    ]
    for pattern in unsupported_patterns:
        match = re.search(pattern, message, re.I)
        if (
            match
            and not (
                state.storefront_id
                and re.fullmatch(r"(?:top|highest|best)[ -]rated", match[0], re.I)
                and not negated(match[0], message)
            )
            and not (match[0].casefold() == "in stock" and task.filters.demo_in_stock)
            and not any(evidence_ok(match[0], evidence) for evidence in rating_evidence)
            and not any(evidence_ok(match[0], saved) for saved in task.unsupported)
        ):
            task.unsupported.append(match.group())
    if old_pending == "unsupported":
        short = normalized(message).strip(" .!?")
        if re.fullmatch(
            r"(?:yes(?:[, ]+(?:please|continue|proceed|go ahead|without (?:that|those|it|them)))?"
            r"|yeah|yep|sure(?: thing)?|okay|ok|go ahead|continue|proceed"
            r"|(?:proceed|continue) without (?:that|those|it|them)(?: requirements?)?"
            r"|(?:skip|drop) (?:that|those)(?: requirements?)?)",
            short,
        ):
            task.sources["unsupported"] = {
                "value": [],
                "evidence": message,
                "source": "explicit_answer_to_removal_question",
            }
            task.unsupported = []
        elif re.fullmatch(
            r"(?:no(?:[, ]+thanks)?|nope|never ?mind|cancel|forget it|don['’]t continue|do not continue)",
            short,
        ):
            task.sources["unsupported"] = {
                "value": [],
                "evidence": message,
                "source": "declined_unsupported_requirement",
            }
            task.unsupported = []
            return state, question(
                state,
                "Okay, I won’t search without that requirement. What would you like to look for or change instead?",
                "general",
            )
    if task.unsupported:
        quoted = ", ".join(task.unsupported)
        return state, question(
            state,
            f"This catalog cannot verify the requirement(s): {quoted}. It contains historical USD listing claims. Would you like to continue without those unverified requirements?",
            "unsupported",
        )
    if plan.question_kind == "multiple" and not matching_families(message):
        plan.question_kind = (
            "skin_profile" if re.search(SKIN_CONCERN, task.need, re.I) else "product_type"
        )
    if plan.intent == "clarify" and plan.question_kind == "multiple":
        return state, question(
            state,
            "Which product should we start with? We can keep separate shopping tasks for the others.",
            "multiple",
        )
    if plan.intent == "preferences":
        return state, {
            "action": "preferences",
            "reply": f"Current goal: {task.query or 'not specified'}. Concern: {task.need or 'not specified'}. Saved requirements: {task.filters.model_dump_json(exclude_none=True)}",
            "products": [],
            "search": None,
        }
