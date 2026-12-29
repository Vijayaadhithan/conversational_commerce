"""Discovery for validated shopping conversations."""

import re

from app.commerce_concerns import SKIN_CONCERN, SKIN_PROFILE
from app.commerce_models import ShoppingState
from app.search_normalization import display_goal


def question(state, text, kind="general"):
    state.pending_question, state.pending_kind = text, kind
    return {"action": "clarify", "reply": text, "products": [], "search": None}


def intent_clarification(saved, message):
    """Reject the proposal, but keep the conversation usable and its state intact."""
    state = ShoppingState.model_validate(saved or {}).model_copy(deep=True)
    state.turns += 1
    active = state.active()
    if state.storefront_id:
        displayed = [t.query for t in state.tasks if t.query and t.id in state.displayed_task_ids]
        if len(displayed) > 1:
            reply = (
                "I’ve kept your current filters. Which item should I update, "
                + " or ".join(displayed)
                + "?"
            )
        elif active and active.query:
            features = [" or ".join(group) for group in active.filters.listing_terms]
            if features:
                reply = (
                    f"I still have {active.query} with "
                    + " and ".join(features)
                    + ". Which requirement should I change?"
                )
            elif active.filters.max_price is not None:
                reply = f"I’ve kept your ${active.filters.max_price:.2f} limit for {active.query}. What would you like me to change?"
            else:
                reply = (
                    f"I still have your search for {active.query}. What should I change about it?"
                )
        else:
            reply = "I’m not sure what you’re looking for yet. Which item should we start with?"
        if active and len(displayed) <= 1 and active.shown:
            if re.search(r"\b(?:cheaper|similar|less expensive|like that)\b", message, re.I):
                reply = "Which option should I use as the starting point? Give me its number and I’ll keep your other requirements."
            elif re.search(r"\b(?:which|compare|pick|better|difference)\b", message, re.I):
                reply = "Which two option numbers should I compare, and what matters most to you?"
            elif re.search(r"\b(?:size|us|uk|eu)\b", message, re.I):
                reply = (
                    f"Which shoe size should I use for {active.query} (US, UK or EU)?"
                    if state.storefront_id == "footwear"
                    else "Which item and size would you like?"
                )
            elif state.pending_kind == "intent_repair" and reply == state.pending_question:
                reply = f"Let’s change one detail at a time for {active.query}. What’s the most important requirement?"
        if state.pending_kind == "intent_repair" and not displayed:
            reply = "Let’s start with one detail. What would you like to see instead?"
        result = question(state, reply, "intent_repair")
        result["validation_recovered"] = True
        return state, result
    context = (
        f" for {active.query or active.need}" if active and (active.query or active.need) else ""
    )
    result = question(
        state,
        f"I couldn't reliably interpret that change{context}. Your saved requirements are unchanged. "
        "Please name the product and the preference you want to add, change, or remove.",
        "intent_repair",
    )
    result["validation_recovered"] = True
    return state, result


def wants_recommendations(plan):
    # The semantic decision takes precedence over action labels. Legacy callers
    # can still supply a search intent without the newer explicit decision.
    if plan.recommendation_requested is not None:
        return plan.recommendation_requested
    return plan.intent in {"search", "more", "cheaper", "different_brand", "similar"}


def skin_discovery(state, task, message, old_pending, plan):
    """A concern can guide broad discovery without inventing a specific product type."""
    if task.query or not re.search(SKIN_CONCERN, task.need, re.I):
        return None
    requested = plan.recommendation_requested is True or (
        plan.recommendation_requested is None and bool(old_pending) and wants_recommendations(plan)
    )
    answered = bool(
        old_pending in {"skin_profile", "preference_detail", "intent_repair"}
        and (
            re.search(SKIN_PROFILE, task.need, re.I)
            or re.search(r"\b(?:oily|dry|combination|sensitive|normal)\b", message, re.I)
        )
    )
    if requested or (answered and plan.recommendation_requested is None):
        task.query = "skin care"
        task.filters.domain, task.filters.family = "beauty", "skin_care"
        task.sources["query"] = {
            "value": task.query,
            "source": "concern_guided_discovery",
            "evidence": message,
            "basis": task.need,
            "specific_product_type_selected": False,
        }
        for name, value in (("domain", "beauty"), ("family", "skin_care")):
            task.sources[name] = {
                "value": value,
                "source": "concern_guided_discovery",
                "basis": task.need,
            }
        return None
    if not re.search(SKIN_PROFILE, task.need, re.I) and not task.filters.attributes.get(
        "skin_type"
    ):
        missing = "What is your skin type (oily, dry, combination, sensitive, or unsure)?"
    elif task.filters.max_price is None:
        missing = "Do you have a maximum budget in USD, or would you prefer to browse without one?"
    else:
        missing = "Would you like to browse skin-care options with these preferences?"
    return question(
        state,
        f"I've saved your concerns: {task.need}. {missing}"
        + (" You can also ask to browse now." if task.filters.max_price is None else ""),
        "skin_profile",
    )


def preference_question(task):
    """Ask about one useful missing preference without turning it into a requirement."""
    if task.shown:
        return "What would you like to change about these options?"
    if (
        not task.recipient
        and task.filters.family in {"apparel", "footwear"}
        and not any(name in task.filters.attributes for name in ("department", "age_range"))
    ):
        return "Who are these for (for example adult men, adult women, or children)?"
    if task.filters.max_price is None:
        return "Do you have a maximum budget in USD, or would you prefer to browse without one?"
    return "Would you like to see matching products, or change a preference first?"


def no_results_reply(task, more=False, *, message=""):
    """Offer an explicit next step using the actual constraints; never relax them."""
    bundle = task.sources.get("bundle_contents")
    if bundle:
        return (
            f"I couldn't verify {'another' if more else 'a'} {task.query} that lists "
            f"{bundle['value']} and meets your requirements. Would you like me to look for the items separately?"
        )
    named_reference = task.sources.get("query", {}).get("similar_to")
    if task.filters.storefront_id == "clothing" and not more and not named_reference:
        goal = display_goal(task)
        material = task.filters.attributes.get("material")
        if material and len(task.filters.attributes) > 1 and not task.filters.max_price:
            return f"I couldn’t find {task.query} in {material} with your other filters. Would you like to try another fabric?"
        if re.fullmatch(
            r"(?:blankets?|handkerchiefs?|(?:cotton )?towels?|(?:girls’ )?sarees?|saris?)",
            goal,
            re.I,
        ):
            if goal.lower() in {
                "blanket",
                "handkerchief",
                "towel",
                "saree",
                "sari",
                "cotton towel",
                "girls’ saree",
            }:
                goal += "s"
            return f"Sorry, I couldn’t find any matching {goal} in our clothing collection."
    listings = (
        f"listings similar to {named_reference}" if named_reference else f"{task.query} listings"
    )
    prefix = (
        f"I found no {'unseen ' if more else ''}{listings} matching all your saved requirements. "
    )
    if more:
        return (
            prefix + "Your requirements are unchanged. Would you like to revisit a previous option?"
        )
    size = task.filters.attributes.get("size")
    if size and task.filters.max_price is not None and re.search(r"\bsame size\b", message, re.I):
        return (
            f"I found no {task.query} in size {size} up to ${task.filters.max_price:.2f}. "
            f"Would you like to try a higher budget and keep size {size}?"
        )
    choices = []
    if task.filters.max_price is not None or task.filters.min_price is not None:
        choices.append("budget")
    if task.filters.brand or task.filters.exclude_brands:
        choices.append("brand")
    if task.filters.min_rating is not None or task.filters.min_rating_count is not None:
        choices.append("ratings")
    choices.extend(name.replace("_", " ") for name in task.filters.attributes)
    followup = (
        "Which requirement would you like to change: " + ", ".join(choices[:3]) + "?"
        if choices
        else "Would you like to try a different product type or description?"
    )
    return prefix + "Your requirements are unchanged. " + followup
