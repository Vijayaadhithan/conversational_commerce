"""Recognize complete catalog requests whose requirements can all be validated."""

import re

from app.commerce_models import Change, IntentPlan
from app.commerce_text import budget_overrides, product_mentions

COLORS = "black|white|navy|blue|red|green|brown|beige|grey|gray|pink|purple|orange|yellow"
IDENTITY_MODIFIERS = {
    "footwear": {"running"},
    "apparel": {"maternity"},
    "skin_care": {"charcoal"},
    "jewelry": {"silver", "gold"},
}
PREFIX = re.compile(
    r"\s*(?:please )?(?:show(?: me)?|find(?: me)?|recommend|suggest|give me|i want|i need)\s+"
    r"(?:(?:a|an|some|[1-9]\d{0,3})\s+)?",
    re.I,
)
FILTER = re.compile(
    rf"(?P<price>(?:under|below|less than|up to|at most)\s+\$\d{{1,7}}(?:\.\d{{1,2}})?)"
    rf"|(?P<size>in (?P<system>US|UK|EU) (?:size )?(?P<number>\d{{1,3}}(?:\.\d{{1,2}})?))"
    rf"|(?P<color>in (?P<shade>{COLORS}))",
    re.I,
)


def literal_search_plan(state, message):
    if not state.storefront_id or len(message) > 500:
        return None
    prefix = PREFIX.match(message)
    if not prefix:
        return None
    body = message[prefix.end() :].strip().rstrip(".!")
    matches = product_mentions(body)
    if len(matches) != 1:
        return None
    start, end, family, _ = matches[0]
    modifier = body[:start].strip()
    changes = [Change(field="query", value=body[:end], evidence=body[:end])]
    apparel = family in {"apparel", "footwear"}
    color_allowed = apparel or family in {"bags", "jewelry", "accessories", "watches"}
    fields = set()
    if modifier and modifier.casefold() not in IDENTITY_MODIFIERS.get(family, ()):
        if not color_allowed or not re.fullmatch(COLORS, modifier, re.I):
            return None
        fields.add("color")
        changes.append(Change(field="attribute.color", value=modifier, evidence=modifier))
    remaining = re.sub(r"^\s+(?:options|choices)(?=\s|$)", "", body[end:], flags=re.I).strip()
    while remaining:
        match = FILTER.match(remaining)
        if not match or match.lastgroup in fields:
            return None
        fields.add(match.lastgroup)
        if match["price"]:
            price = budget_overrides(match[0]).get("max_price")
            if price is None or price.startswith("-"):
                return None
            # The ordinary preference validator applies the literal comparator.
        elif match["size"]:
            if family != "footwear":
                return None
            changes.append(
                Change(
                    field="attribute.size",
                    value=f"{match['system'].upper()} {match['number']}",
                    evidence=match["size"],
                )
            )
        else:
            if not color_allowed:
                return None
            changes.append(
                Change(field="attribute.color", value=match["shade"], evidence=match["color"])
            )
        tail = remaining[match.end() :]
        if tail and not tail[0].isspace():
            return None
        remaining = re.sub(r"^\s+and\s+", "", tail, flags=re.I).strip()
    return IntentPlan(
        intent="search",
        scope="shopping",
        evidence=message,
        changes=changes,
        recommendation_requested=True,
    )
