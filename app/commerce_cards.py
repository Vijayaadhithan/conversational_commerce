"""Format product cards and comparisons from listing evidence."""

import re
from copy import deepcopy
from decimal import Decimal

from app.demo_inventory import available
from app.listing_explanations import concern_evidence, concern_reasons
from app.portal_shop import price_in_usd

FORMAL_STYLE = re.compile(
    r"\b(dress shirt|formal shirt|blazer|button[- ]down|button[- ]up)\b", re.I
)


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
        for reason in dict.fromkeys(reasons):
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
