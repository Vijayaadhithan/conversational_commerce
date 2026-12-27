"""Replies for validated shopping conversations."""

import re
from copy import deepcopy
from decimal import Decimal

from app.commerce_goals import OFFICE_USE, TOP_RATED_CLOTHING
from app.commerce_text import budget_overrides
from app.listing_explanations import concern_evidence, concern_reasons
from app.portal_shop import price_in_usd
from app.search_normalization import display_goal

FORMAL_STYLE = re.compile(
    r"\b(dress shirt|formal shirt|blazer|button[- ]down|button[- ]up)\b", re.I
)


def available(row):
    return (row.get("demo_inventory") or {}).get("quantity", 1) != 0


def office_shortlist(rows):
    """Include a price choice and a listing with an identifiable formal style."""
    rows = sorted(rows, key=lambda row: not available(row))
    if len(rows) <= 3:
        return rows
    priced = [row for row in rows if available(row) and price_in_usd(row) is not None]
    formal = next(
        (row for row in rows if available(row) and FORMAL_STYLE.search(row["title"])), rows[0]
    )
    choices = [formal, *([min(priced, key=price_in_usd)] if priced else []), *rows]
    return list({row["product_id"]: row for row in choices}.values())[:3]


def concise_reasons(row):
    """Render short listing evidence without dropping its uncertainty or negation."""
    reasons = []
    if row.get("listing_quality", {}).get("cautions"):
        reasons.append("This listing has cautions; check its detailed evidence before choosing.")
    labels = {
        "positive": "Related listing wording",
        "mixed": "Conflicting listing wording",
        "negated": "Listing warns against this requirement",
        "weak": "Only weak listing evidence",
    }
    concerns = sorted(
        row.get("concern_evidence", []),
        key=lambda item: {"mixed": 0, "negated": 0, "positive": 1, "weak": 2}.get(
            item.get("support"), 3
        ),
    )
    for item in concerns:
        # Do not truncate a long concern into a different requirement.
        if len(item["concern"]) > 120:
            reasons.append(
                "See the detailed evidence for your saved concern; suitability is unverified."
            )
            continue
        if item["status"] == "needs_clarification":
            label = "Preference needs clarification"
        else:
            label = labels.get(item.get("support"), "No matching listing evidence")
        if item.get("support") == "positive" and item.get("evidence"):
            excerpt = item["evidence"][0]["text"]
            reasons.append(
                f"Related listing wording for ‘{item['concern']}’: “{excerpt}”."
                if len(excerpt) <= 180
                else f"The listing includes wording related to ‘{item['concern']}’."
            )
        else:
            reasons.append(f"{label}: ‘{item['concern']}’. Suitability is unverified.")
    # Exact short attribute facts are preferable to repetitive budget statements.
    original = row.get("why_recommended", [])
    reasons.extend(
        re.sub(r"\s+\(/[^)]*\)(?=\.$)", "", reason)
        for reason in original
        if reason.startswith("The listing explicitly states ") and len(reason) <= 220
    )
    if not reasons:
        reasons.extend(
            reason
            for reason in original
            if len(reason) <= 220 and not reason.startswith("Its listed historical price")
        )
    return list(dict.fromkeys(reasons))


def _listing_highlight(row, position):
    """Quote one complete listing excerpt with its original attribution."""
    if row.get("listing_quality", {}).get("cautions"):
        return ""
    for concern in reversed(row.get("concern_evidence", [])):
        if concern.get("support") != "positive":
            continue
        for item in concern.get("evidence", []):
            text = item.get("text", "").strip()
            if (
                item.get("support") == "positive"
                and 0 < len(text) <= 160
                and not re.search(r"[<>\x00-\x1f]|https?://", text, re.I)
            ):
                label = {
                    "skin_type": "lists the skin type as",
                    "hair_type": "lists the hair type as",
                }.get(item.get("attribute"), "says")
                punctuation = "" if text.endswith((".", "!", "?")) else "."
                return f"Option {position}'s listing {label}: “{text}”{punctuation}"
    return ""


def recommendation_highlights(products):
    for index, row in enumerate(products[:3], 1):
        if highlight := _listing_highlight(row, row.get("display_position", index)):
            yield row, highlight


def recommendation_highlight(products):
    return next((text for _, text in recommendation_highlights(products)), "")


def price_alternative(products, highlight):
    featured = next(
        (row for row, text in recommendation_highlights(products) if text == highlight), None
    )
    if not featured or any(not (row.get("price") or {}).get("amount") for row in products):
        return ""
    priced = [
        (Decimal(row["price"]["amount"]), index, row) for index, row in enumerate(products, 1)
    ]
    amount, index, row = min(priced, key=lambda item: item[0])
    if not available(row) or amount >= Decimal(featured["price"]["amount"]):
        return ""
    position = row.get("display_position") or index
    return f" Option {position} is a lower-priced option at ${amount:.2f} USD."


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
    if message == TOP_RATED_CLOTHING:
        opening = "I picked the highest customer ratings among the clothing matches I found, using review counts to break ties."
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
            and message != TOP_RATED_CLOTHING
        ):
            amount, position = min(priced)
            opening += f" For the lowest price here, I'd pick option {position} at ${amount:.2f}."
    if any(row.get("listing_quality", {}).get("feedback_conflicts") for row in products):
        opening += " Some listings still mention properties related to your feedback; check their cautions."
    if task.need and not snow_match:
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
        if incomplete:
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


def compare_prices(products, positions):
    index, cheapest = min(enumerate(products), key=lambda pair: Decimal(pair[1]["price"]["amount"]))
    highest = max(Decimal(row["price"]["amount"]) for row in products)
    difference = highest - Decimal(cheapest["price"]["amount"])
    return (
        f"Option {positions[index]} has the lowest historical price at ${cheapest['price']['amount']} USD, "
        f"${difference:.2f} USD below the highest."
        if difference
        else f"These options have the same historical price of ${highest:.2f} USD."
    )


def card_reply(products, compare=False, compact=False):
    lines = []
    for index, row in enumerate(products, 1):
        lines.append(
            f"{row.get('display_position', index)}. {row['title']} — ${row['price']['amount']} USD (historical)."
        )
        reasons = (
            [
                reason
                for reason in concise_reasons(row)
                if not reason.startswith(
                    ("No matching listing evidence", "Preference needs clarification")
                )
            ][:1]
            if compact
            else row.get("why_recommended", [])
        )
        for reason in reasons:
            lines.append("   " + reason)
    if compare and len(products) > 1:
        cheapest = min(products, key=lambda row: Decimal(row["price"]["amount"]))
        highest = max(Decimal(row["price"]["amount"]) for row in products)
        difference = highest - Decimal(cheapest["price"]["amount"])
        lines.append(
            f"Lowest historical price: {cheapest['title']}; difference from the highest: ${difference:.2f} USD."
        )
        lines.append(
            "Missing attributes remain unknown; the listings do not establish which product will work better for you."
        )
    return "\n".join(lines)


def single_product_evaluation(row):
    # Prefer a complete feature claim over restating a long product name.
    details = (
        phrase.strip()
        for concern in row.get("concern_evidence", [])
        if concern.get("support") == "positive"
        for item in concern.get("evidence", [])
        if item.get("support") == "positive"
        and item.get("field", "").startswith(("/features/", "/description/"))
        for phrase in re.split(r"(?<=[.!?])\s+", item.get("text", ""))
    )
    excerpt = next(
        (
            phrase
            for phrase in details
            if 20 <= len(phrase) <= 180
            and phrase[0].isupper()
            and phrase.endswith((".", "!"))
            and not re.search(r"[<>\x00-\x1f]|https?://", phrase, re.I)
        ),
        "",
    )
    highlight = f"The listing highlights this feature: “{excerpt}”" if excerpt else ""
    if not highlight:
        highlight = recommendation_highlight([row]) or next(iter(concise_reasons(row)), "")
    return "\n\n".join(
        part
        for part in (
            highlight,
            "Which option is better depends on what matters most to you, such as price, material, or intended use.",
            card_reply([row], compact=True),
        )
        if part
    )


def fragrance_reply(products, message):
    """Answer a narrow ingredient question without equating scent with ingredients."""
    if (
        not re.search(r"\bfragrance\b", message, re.I)
        or not re.search(r"\b(?:contain|have|has|free|scent|status)\b", message, re.I)
        or re.search(r"\b(?:and|or|also|why|better|compare)\b|;", message, re.I)
    ):
        return None
    lines = []
    for index, row in enumerate(products, 1):
        attributes = row.get("attributes", {})
        claim = attributes.get("fragrance_free")
        prefix = f"Option {row.get('display_position', index)}: "
        if claim and claim.get("value") is True:
            lines.append(prefix + "the listing explicitly labels it fragrance-free.")
        elif claim and claim.get("value") is False:
            lines.append(prefix + "the listing explicitly marks it as not fragrance-free.")
        else:
            scent = attributes.get("scent")
            lines.append(
                prefix
                + f"the listed scent is ‘{scent['value']}’. A scent label does not confirm whether added fragrance is present."
                if scent and isinstance(scent.get("value"), str)
                else prefix
                + "the listing does not explicitly confirm whether added fragrance is present."
            )
    return "\n".join(lines)


def explain_products(rows, task):
    products = deepcopy(rows)
    for position, row in enumerate(products, 1):
        reasons = []
        if task.filters.max_price is not None:
            reasons.append(
                f"Its listed historical price is within your ${task.filters.max_price:.2f} maximum."
            )
        for name in task.filters.attributes:
            claim = row["attributes"].get(name)
            if claim:
                reasons.append(
                    f"The listing explicitly states {name.replace('_', ' ')}: {claim['value']} ({claim['field']})."
                )
        concerns = task_concerns(task)
        evidence = row.get("concern_evidence")
        if evidence is None or [item["concern"] for item in evidence] != concerns:
            evidence = concern_evidence(row, concerns)
        reasons.extend(concern_reasons(evidence))
        for caution in row.get("listing_quality", {}).get("cautions", []):
            sources = [caution["evidence"], *caution.get("other_evidence", [])]
            quotes = " ".join(f"“{source['text']}” ({source['field']})." for source in sources)
            reasons.append(caution["text"] + " Listing: " + quotes)
        if not concerns:
            snippets = row.get("listing_evidence", [])
            if snippets:
                for snippet in snippets[:2]:
                    reasons.append(
                        f"Related listing text: “{snippet['text']}” ({snippet['field']})."
                    )
            else:
                reasons.append(
                    "Retrieved for similarity to your product request; the listing does not provide an exact matching excerpt."
                )
        row.update(
            display_position=position,
            why_recommended=list(dict.fromkeys(reasons)),
            concern_evidence=evidence,
        )
    return products


def task_concerns(task):
    return (
        list(dict.fromkeys(item.value for item in task.needs))
        if task.needs
        else list(dict.fromkeys(part.strip() for part in task.need.split(";") if part.strip()))[:20]
    )
