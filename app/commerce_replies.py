"""Replies for validated shopping conversations."""

import re

from app.commerce_cards import (
    FORMAL_STYLE,
    card_reply,
    price_alternative,
    recommendation_highlight,
    task_concerns,
)
from app.commerce_cards import concise_reasons as concise_reasons
from app.commerce_cards import explain_products as explain_products
from app.commerce_cards import fragrance_reply as fragrance_reply
from app.commerce_cards import single_product_evaluation as single_product_evaluation
from app.commerce_concerns import SKIN_PROFILE
from app.commerce_goals import OFFICE_USE, TOP_RATED_CLOTHING
from app.commerce_text import budget_overrides, negated
from app.demo_inventory import available
from app.portal_shop import price_in_usd
from app.search_normalization import display_goal


def _apparel_summary(task, count, intent, office):
    garment = (
        "office shirts"
        if office
        else "shirts"
        if task.query.lower() in {"shirt", "shirts"}
        else "shorts"
    )
    if count == 1 and garment.endswith("shirts"):
        garment = garment[:-1]
    department = task.filters.attributes.get("department")
    who = {"mens": "men’s ", "womens": "women’s ", "boys": "boys’ ", "girls": "girls’ "}.get(
        department, ""
    )
    more = "more " if intent == "more" else ""
    label = f"{who}{garment}"
    if garment == "shorts":
        label = ("pair of " if count == 1 else "pairs of ") + label
    size = task.filters.attributes.get("size")
    if size:
        label += f" in size {str(size).upper() if len(str(size)) <= 3 else str(size).title()}"
    lo, hi = task.filters.min_price, task.filters.max_price
    if (relative := task.last_search.get("relative_price")) and intent in {"more", "cheaper"}:
        label += f" at ${relative} or less"
    elif lo is not None and hi is not None:
        label += f" from ${lo:.2f} to ${hi:.2f}"
    elif hi is not None:
        label += f" up to ${hi:.2f}"
    elif lo is not None:
        label += f" from ${lo:.2f}"
    return f"I found {count} {more}{label}."


def listing_label(goal, filters):
    parts = []
    if filters.brand and filters.brand.casefold() not in goal.casefold():
        parts.append(filters.brand)
    if filters.spf and not re.search(rf"\bspf[ -]*{filters.spf}\b", goal, re.I):
        parts.append(f"SPF {filters.spf}")
    return " ".join([*parts, goal]).strip()


def recommendation_reply(task, products, plan, *, cards_in_ui=False, message="", highlight=None):
    """Useful grounded wording remains available even when model writing fails."""
    count = len(products)
    snow_match = (
        cards_in_ui
        and plan.intent != "similar"
        and bool(products)
        and all(row.get("footwear_weather", {}).get("snow") for row in products)
    )
    department = task.filters.attributes.get("department")
    recipient = {
        "mens": "adult men",
        "womens": "adult women",
        "boys": "boys",
        "girls": "girls",
    }.get(department)
    named_reference = task.sources.get("query", {}).get("similar_to")
    goal = display_goal(task)
    subject = (
        f"similar to {named_reference}"
        if named_reference and plan.intent != "similar"
        else f"for {goal}"
    )
    opening = f"Here {'is' if count == 1 else 'are'} {count} {'option' if count == 1 else 'options'} {subject}"
    opening += "."
    if cards_in_ui and task.filters.spf and plan.intent in {"search", "new_task", "refine"}:
        # A planner's free-text goal can include preferences such as "gentle".
        # Only describe a literal category and the filters verified by search.
        category = (
            goal if re.fullmatch(r"sunscreens?|moisturi[sz]ers?|lotions?", goal, re.I) else ""
        )
        label = listing_label(category, task.filters)
        opening = f"I found {count} {label} {'listing' if count == 1 else 'listings'}."
        if not category and not task.need:
            opening += " I couldn’t verify every other detail."
    if cards_in_ui and plan.intent == "similar":
        opening = f"I found {count} other {'option' if count == 1 else 'options'} similar to the item you picked."
    if cards_in_ui and plan.intent not in {"more", "similar"}:
        if task.filters.audience in {"baby", "newborn"}:
            label = "newborn" if task.filters.audience == "newborn" else "baby"
            opening = (
                f"I found {count} {'listing' if count == 1 else 'listings'} for {label} {goal}."
            )
        elif task.filters.audience == "adult" and department in {"mens", "womens"}:
            opening = f"I found {count} {'option' if count == 1 else 'options'} in the {department[:-1]}’s collection."
            recipient = None
        if task.filters.designs_any:
            names = {"floral": "floral", "frill": "ruffled"}
            opening += (
                " The listings mention "
                + " or ".join(names[k] for k in task.filters.designs_any)
                + " designs."
            )
        if task.filters.exclude_types:
            opening = f"I left out {', '.join(task.filters.exclude_types)}. Here {'is one alternative' if count == 1 else f'are {count} alternatives'}."
        if task.filters.attributes.get("fragrance_free") is True:
            opening += " Each listing is labelled fragrance-free."
    refinements = [
        str(task.filters.attributes[key])
        for key in ("style", "color", "material")
        if key in task.filters.attributes
        and any(change.field == "attribute." + key for change in plan.changes)
    ]
    if refinements and cards_in_ui and plan.intent == "refine":
        opening = f"I narrowed {goal} to {' and '.join(refinements)}. "
        opening += f"I found {count} matching {'option' if count == 1 else 'options'}."
    elif (
        cards_in_ui
        and plan.intent == "refine"
        and task.filters.attributes.get("style") == "floral"
        and re.search(r"\bfloral\b", message, re.I)
    ):
        opening = f"I kept the floral filter on {goal}. I found {count} matching {'option' if count == 1 else 'options'}."
    top_match = re.search(r"\b(?:top|highest|best)[ -]rated\b", message, re.I)
    top_rated = bool(
        cards_in_ui
        and (message == TOP_RATED_CLOTHING or (top_match and not negated(top_match[0], message)))
    )
    if message == TOP_RATED_CLOTHING:
        opening = "I picked the highest customer ratings among the clothing matches I found, using review counts to break ties."
    elif top_rated:
        opening = f"I ranked the matching {goal} by highest historical customer ratings, using rating counts to break ties."
    if snow_match:
        more = "more " if plan.intent == "more" else ""
        options = "option" if count == 1 else "options"
        audience = f"For {recipient}, " if recipient else ""
        opening = f"{audience}I found {count} {more}{options} with listings that mention snow use."
    if plan.feedback == "dislike":
        opening = "I've left out the options you rejected. " + opening
    elif plan.feedback == "like":
        opening = "I've saved the options you liked. " + opening
    elif plan.intent == "more" and not snow_match:
        opening = f"I found {count} more {'option' if count == 1 else 'options'} {subject}."
    new_price = any(
        change.field == "max_price" for change in plan.changes
    ) or "max_price" in budget_overrides(message)
    bounds = budget_overrides(message)
    if (
        {"min_price", "max_price"} <= bounds.keys()
        and task.filters.min_price is not None
        and task.filters.max_price is not None
    ):
        opening += f" Budget: ${task.filters.min_price:.2f}–${task.filters.max_price:.2f}."
    elif plan.intent in {"refine", "cheaper"} and task.filters.max_price is not None and new_price:
        size = (
            task.filters.attributes.get("size")
            if not any(change.field == "attribute.size" for change in plan.changes)
            else None
        )
        change = f"I updated the maximum to ${task.filters.max_price:.2f}"
        opening = change + (f" and kept size {size}. " if size else ". ") + opening
    elif task.filters.max_price is not None:
        opening += f" Budget: up to ${task.filters.max_price:.2f}."
    if task.filters.min_rating is not None:
        opening += f" Minimum rating: {task.filters.min_rating:g} stars."
    if task.filters.min_rating_count is not None:
        opening += f" At least {task.filters.min_rating_count:,} customer ratings."
    if recipient and not snow_match and not (cards_in_ui and plan.intent == "similar"):
        audience = {"mens": "men’s", "womens": "women’s"}.get(department)
        if cards_in_ui and audience and opening.startswith("Here ") and not named_reference:
            if goal in {"long-sleeved shirts", "party outfits", "shirts", "socks"} and count > 1:
                opening = opening.replace(
                    f"{count} options for {goal}.", f"{count} {audience} {goal}.", 1
                )
            else:
                opening = opening.replace(
                    f"for {goal}.", f"for {goal} in the {audience} collection.", 1
                )
        else:
            opening += f" For {recipient}."
    if task.recipient.lower().startswith("my ") and task.filters.storefront_id == "fashion":
        opening += " I kept your " + task.recipient[3:] + " in mind."
    office = cards_in_ui and re.search(OFFICE_USE, f"{task.query} {task.need}", re.I)
    if office:
        formal = next(
            (
                (i, FORMAL_STYLE.search(row["title"]))
                for i, row in enumerate(products, 1)
                if available(row) and FORMAL_STYLE.search(row["title"])
            ),
            None,
        )
        if formal:
            opening += (
                f" For a dressier look, option {formal[0]} is listed as a {formal[1][0].lower()}."
            )
        priced = [
            (price_in_usd(row), i)
            for i, row in enumerate(products, 1)
            if price_in_usd(row) is not None
        ]
        if priced and available(products[min(priced)[1] - 1]):
            amount, position = min(priced)
            opening += f" Option {position} has the lowest listed price here at ${amount:.2f}."
    additions = [
        change.value
        for change in plan.changes
        if change.field == "need"
        and isinstance(change.value, str)
        and len(change.value) <= 100
        and change.value in task.need
    ]
    if (
        office
        and task.filters.max_price is None
        and not department
        and not re.search(r"\bshirts?\b", task.query, re.I)
    ):
        opening += " Do you have a budget or a preferred fit in mind?"
    if plan.intent == "refine" and additions and not office:
        if additions[-1].casefold() == "simpler" and task.filters.storefront_id == "fashion":
            opening += " I looked for simpler designs and kept your other preferences."
        else:
            opening += f" I've included ‘{additions[-1]}’ in this search."
    if snow_match:
        warm = next((row for row in products if row["footwear_weather"]["warmth"]), None)
        if warm:
            opening += f" I’d start with option {warm.get('display_position', 1)}. Its listing also mentions warmth."
        else:
            opening += " The available listings don’t confirm warmth."
        if "size" not in task.filters.attributes:
            opening += " What shoe size should I look for?"
    elif highlight is None and products and not products[0].get("selection"):
        highlight = recommendation_highlight(products)
    if highlight and not snow_match and not office:
        opening += " " + highlight
        if cards_in_ui:
            opening += price_alternative(products, highlight)
    if (
        cards_in_ui
        and not (highlight or snow_match or office)
        and count > 1
        and not products[0].get("selection")
    ):
        priced = [
            (price_in_usd(p), i) for i, p in enumerate(products, 1) if price_in_usd(p) is not None
        ]
        if (
            len(priced) == count
            and min(priced)[0] != max(priced)[0]
            and available(products[min(priced)[1] - 1])
            and (new_price or plan.intent == "search")
            and not top_rated
        ):
            amount, position = min(priced)
            opening += f" For the lowest price here, I'd pick option {position} at ${amount:.2f}."
    if (
        cards_in_ui
        and not plan.feedback
        and not named_reference
        and not products[0].get("selection")
        and plan.intent in {"search", "refine", "new_task", "more", "cheaper"}
        and re.fullmatch(r"shirts?|shorts", task.query, re.I)
        and (not task.need or office)
        and not top_rated
        and not (
            task.filters.min_rating
            or task.filters.min_rating_count
            or task.filters.designs_any
            or task.filters.audience
        )
    ):
        opening = _apparel_summary(task, count, plan.intent, office)
        if re.search(
            r"\b(?:similar|same) (?:style|pattern|design|look)", message, re.I
        ) and not task.sources.get("style_reference"):
            opening += " I couldn’t verify a shared pattern. Which option should I match?"
    if (
        cards_in_ui
        and re.fullmatch(r"dress(?:es)?", task.query, re.I)
        and not top_rated
        and not (
            task.need
            or task.filters.audience
            or task.filters.designs_any
            or plan.feedback
            or named_reference
            or department
        )
        and plan.intent in {"search", "new_task", "more"}
        and not task.filters.attributes.keys() - {"color"}
        and not (task.filters.min_price or task.filters.max_price or task.filters.min_rating)
    ):
        shade = task.filters.attributes.get("color")
        opening = f"Here {'is' if count == 1 else 'are'} {count} {'more ' if plan.intent == 'more' else ''}{str(shade) + ' ' if shade else ''}{'dress' if count == 1 else 'dresses'} to browse."
    if any(row.get("listing_quality", {}).get("feedback_conflicts") for row in products):
        opening += " Some listings still mention properties related to your feedback; check their cautions."
    if (
        cards_in_ui
        and re.fullmatch(r"\d+[ -]years?[ -]old", task.need, re.I)
        and department in {"girls", "boys"}
    ):
        opening = f"I found {count} options for {department}’ {goal}. I couldn’t confirm the fit for a {task.need.replace(' ', '-')}. Check the size chart before choosing."
    elif task.need and not snow_match:
        incomplete = [
            concern
            for concern in task_concerns(task)
            if not all(
                any(
                    item.get("concern") == concern and item.get("support") == "positive"
                    for item in row.get("concern_evidence", [])
                )
                for row in products
            )
        ]
        if office:
            incomplete = [
                c
                for c in incomplete
                if not re.search(OFFICE_USE, c, re.I)
                and c.casefold() not in {"affordable", "inexpensive", "not too expensive"}
            ]
        if task.filters.storefront_id == "fashion" and any(
            c.casefold() == "simpler" for c in incomplete
        ):
            incomplete = [c for c in incomplete if c.casefold() != "simpler"]
            opening += " I can’t verify the look from the listing text alone."
        if any(re.fullmatch(r"(?:nothing|not) (?:too )?flashy", c, re.I) for c in incomplete):
            incomplete = [
                c
                for c in incomplete
                if not re.fullmatch(r"(?:nothing|not) (?:too )?flashy", c, re.I)
            ]
            opening += " I looked for understated designs. Check the photos to see if they suit your taste."
        if cards_in_ui and len(incomplete) == 1 and re.fullmatch(SKIN_PROFILE, incomplete[0], re.I):
            profile = re.sub(r"^skin (?:is )?", "", incomplete[0].lower()).removesuffix(" skin")
            if count == 1:
                opening += f" The listing doesn’t say whether it’s suitable for {profile} skin."
            else:
                opening += f" Some listings don’t say whether they’re suitable for {profile} skin."
        elif incomplete:
            opening += (
                " These are partial matches. Some listings don’t confirm "
                + (
                    ", ".join(incomplete)
                    if all(
                        len(c) <= 65
                        and not re.search(r"\b(?:you|buddy|please|why|i am|i want)\b|[?!]", c, re.I)
                        for c in incomplete
                    )
                    else "every requested detail"
                )
                + "."
            )
        ambiguous = next(
            (
                item["concern"]
                for row in products
                for item in row.get("concern_evidence", [])
                if item.get("status") == "needs_clarification" and len(item["concern"]) <= 100
            ),
            None,
        )
        if ambiguous:
            opening += (
                f" To narrow down ‘{ambiguous}’, you can name an ingredient or property to avoid."
            )
    if cards_in_ui:
        inventory = (
            "Inventory is simulated."
            if any(row.get("demo_inventory") for row in products)
            else "Stock is unverified."
        )
        return opening + "\nPrices are historical USD. " + inventory
    return (
        opening
        + "\n"
        + card_reply(products, compact=True)
        + "\nPrices are historical USD; suitability and stock are unverified."
    )
