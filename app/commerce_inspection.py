"""Resolve narrow follow-ups against the active task's displayed catalog snapshot."""

import re
from decimal import Decimal

from app.commerce_models import IntentPlan
from app.commerce_text import PRODUCT_REFERENCE, negated, normalized

# Match whole questions. A search, a second request or a reference to another
# task must go through the usual intent and task checks.
_ITEM = rf"(?:the )?(?:{PRODUCT_REFERENCE}|it|this one|that one)"
_PRICE = re.compile(rf"is {_ITEM} (?:cheaper|less expensive|more affordable)(?: than {_ITEM})?")
_MATERIAL = re.compile(
    r"(?:which (?:one|ones|of them|of these|of those) (?:is|are) "
    r"(?:made (?:of|from) )?(?:(?:pure|100\s*%) ?)?(?:cotton|silk|linen|wool|polyester)"
    r"|what (?:material )?(?:are they|are these|is each one) made (?:of|from))"
)
_DRYER = re.compile(
    rf"(?:what about {_ITEM}[, ]+)?(?:can i tumble[ -]dry {_ITEM}|"
    rf"can {_ITEM} (?:go (?:in|into) the dryer|be tumble[ -]dried)|is {_ITEM} dryer[ -]safe)"
)


def followup_topic(message):
    text = normalized(message).rstrip(" .?!")
    text = re.sub(r"^(?:no[, ]+)?i (?:meant|mean)[, ]+", "", text)
    for pattern, topic in ((_PRICE, "price"), (_MATERIAL, "material"), (_DRYER, "dryer")):
        if pattern.fullmatch(text):
            return topic
    return None


def followup_plan(state, message):
    task = state.active()
    if (
        state.storefront_id
        and task
        and task.shown
        and len(state.displayed_task_ids) <= 1
        and not state.pending_kind
        and len(message) <= 500
        and followup_topic(message)
    ):
        return IntentPlan(
            intent="answer", scope="shopping", evidence=message, recommendation_requested=False
        )
    return None


def comparison_scope(task, message, selected):
    """Keep a pair through a single-item inspection, never across new results."""
    topic = followup_topic(message)
    if topic not in {"price", "material"}:
        return selected
    by_id = {row["product_id"]: row for row in task.shown}
    pair = [by_id[key] for key in task.comparison_ids if key in by_id]
    if len(pair) != 2:
        pair = task.shown if len(task.shown) == 2 else []
    if topic == "material":
        if re.search(r"\b(?:these|those|them)\b", message, re.I):
            return task.shown
        return pair or task.shown
    if len(selected) == 1 and not re.search(r"\bthan\b", message, re.I):
        if selected[0] in pair:
            return selected + [row for row in pair if row != selected[0]]
        return []
    return selected


def _claim(row, field):
    claim = row.get("attributes", {}).get(field) or {}
    if claim.get("status") == "listing_claim" and isinstance(claim.get("value"), str):
        return normalized(claim["value"])
    return ""


def _material(rows, message):
    values = [_claim(row, "material") for row in rows]
    if not all(
        re.fullmatch(r"(?:100\s*% ?|pure )?(?:cotton|linen|wool|polyester|silk)", v) for v in values
    ):
        return None
    positions = [str(row["display_position"]) for row in rows]
    if re.search(r"\bpure\b|100\s*%", message, re.I) and any(
        not v.startswith(("100", "pure ")) for v in values
    ):
        # A material name alone does not establish the blend or percentage.
        return None
    if len(set(values)) == 1 and len(rows) > 1:
        labels = ", ".join(positions[:-1]) + " and " + positions[-1]
        return (
            f"Options {labels} are both listed as {values[0]}."
            if len(rows) == 2
            else f"Options {labels} are all listed as {values[0]}."
        )
    return " ".join(
        f"Option {n} is listed as {value}." for n, value in zip(positions, values, strict=True)
    )


def _unambiguous(rows):
    return len({row.get("display_position") for row in rows}) == len(rows) and not any(
        type(row.get("display_position")) is not int
        or row["display_position"] < 1
        or row.get("listing_quality", {}).get("cautions")
        or any(
            item.get("support") in {"mixed", "negated", "weak"}
            for item in row.get("concern_evidence", [])
        )
        for row in rows
    )


def factual_reply(rows, message):
    """Render a verified answer only when each referenced field is unambiguous."""
    if not rows or len(rows) > 5 or not _unambiguous(rows):
        return None
    topic = followup_topic(message)
    if topic == "price" and len(rows) == 2:
        if any(
            row["price"].get("currency") != "USD" or row["price"].get("status") != "historical"
            for row in rows
        ):
            return None
        left, right = rows
        a, b = (Decimal(row["price"]["amount"]) for row in rows)
        if a == b:
            return f"They were the same price at ${a:.2f} each in the listings."
        start, relation = ("Yes", "less") if a < b else ("No", "more")
        return (
            f"{start}, option {left['display_position']} was listed at ${a:.2f}, "
            f"${abs(a - b):.2f} {relation} than option {right['display_position']} (${b:.2f})."
        )
    if topic == "material":
        return _material(rows, message)
    if topic == "dryer" and len(rows) == 1:
        row = rows[0]
        care = _claim(row, "care_instructions")
        label = f"Option {row['display_position']}"
        if care in {"machine wash", "hand wash", "hand wash only"}:
            return (
                f"{label} lists “{care}” for washing. I can’t confirm tumble drying from that, "
                "so I’d check the care label before using a dryer."
            )
        if care == "do not tumble dry":
            return f"{label}’s care instructions say “do not tumble dry”."
    return None


def comparison_fallback(rows, message):
    """Make subjective comparisons useful even if no model draft passes review."""
    if len(rows) != 2 or not re.search(
        r"\b(?:hot|warm) (?:days?|weather|climates?)\b|\bsummer\b", message, re.I
    ):
        return None
    if not _unambiguous(rows) or not re.search(
        r"\b(?:better|prefer|pick|choose|recommend|best)\b", message, re.I
    ):
        return None
    positions = {}
    for row in rows:
        sleeves = list(re.finditer(r"\b(short|long)[ -]sleeve(?:d|s)?\b", normalized(row["title"])))
        if len(sleeves) != 1 or negated(sleeves[0].group(), row["title"]):
            return None
        positions[sleeves[0][1]] = row["display_position"]
    if len(positions) != 2:
        return None
    return (
        f"If you prefer less coverage, option {positions['short']} is listed with short sleeves and option {positions['long']} with long sleeves. "
        "I can’t tell from the listings which would feel cooler."
    )
