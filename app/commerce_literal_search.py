"""Recognize complete catalog requests whose requirements can all be validated."""

import re

from app.clothing_sizes import WAIST_SIZE, waist_size
from app.commerce_models import Change, IntentPlan, TaskRequest
from app.commerce_ratings import rating_requirements
from app.commerce_recipients import recipient_evidence
from app.commerce_requests import split_product_requests
from app.commerce_text import budget_overrides, normalized, product_mentions
from app.storefronts import FAMILY_STOREFRONT

COLORS = "black|white|navy|blue|red|green|brown|beige|grey|gray|pink|purple|orange|yellow"
IDENTITY_MODIFIERS = {
    "footwear": {"running"},
    "apparel": {"maternity"},
    "skin_care": {"charcoal"},
    "jewelry": {"silver", "gold"},
}
PREFIX = re.compile(
    r"\s*(?:please )?(?:show(?: me)?|find(?: me)?|recommend|suggest|give me|i want|i need|only|just)\s+"
    r"(?:(?:only|just)\s+)?(?:(?:a|an|some|[1-9]\d{0,3})\s+)?",
    re.I,
)
FILTER = re.compile(
    rf"(?P<price>(?:under|below|less than|up to|at most)\s+\$\d{{1,7}}(?:\.\d{{1,2}})?)"
    rf"|(?P<size>in (?P<system>US|UK|EU) (?:size )?(?P<number>\d{{1,3}}(?:\.\d{{1,2}})?))"
    rf"|(?P<waist>(?:in (?:size )?|with (?:a )?|size )?{WAIST_SIZE.pattern})"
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
    if len(matches) == 2 and re.fullmatch(
        r"crossbody\s+bags?", body[matches[0][0] : matches[1][1]], re.I
    ):
        start, end, family = matches[0][0], matches[1][1], "bags"
    elif len(matches) == 1:
        start, end, family, _ = matches[0]
    else:
        return None
    modifier = body[:start].strip()
    changes = [Change(field="query", value=body[:end], evidence=body[:end])]
    apparel = family in {"apparel", "footwear"}
    color_allowed = apparel or family in {"bags", "jewelry", "accessories", "watches"}
    fields = set()
    recipient = recipient_evidence(modifier) if apparel else None
    if recipient and recipient[0] == modifier:
        changes.append(Change(field="attribute.department", value=recipient[1], evidence=modifier))
    elif modifier and modifier.casefold() not in IDENTITY_MODIFIERS.get(family, ()):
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
        elif match["waist"]:
            if family != "apparel" or not re.search(
                r"\b(?:pants|jeans|trousers|shorts)\b", body[:end], re.I
            ):
                return None
            evidence = WAIST_SIZE.search(match["waist"])[0]
            width, length = waist_size(evidence)
            changes.append(
                Change(
                    field="attribute.size",
                    value=f"W{width}" + (f" L{length}" if length else ""),
                    evidence=evidence,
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


def separate_budget_plan(state, message):
    """Use literal, fully specified product clauses with independent price ceilings."""
    if not state.storefront_id or len(message) > 500 or not PREFIX.match(message):
        return None
    clauses = split_product_requests(message)
    if not 2 <= len(clauses) <= 5:
        return None
    requests = []
    for index, clause in enumerate(clauses):
        if set(budget_overrides(clause)) != {"max_price"} or any(
            FAMILY_STOREFRONT[family] != state.storefront_id
            for _, _, family, _ in product_mentions(clause)
        ):
            return None
        candidate = literal_search_plan(state, clause if index == 0 else "Find " + clause)
        if candidate is None:
            return None
        requests.append(TaskRequest(evidence=clause, changes=candidate.changes))
    return IntentPlan(
        intent="search",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        requests=requests,
    )


def explicit_catalog_filter_plan(state, message):
    """Take the model out of complete recipient, waist and rating requests."""
    if not state.storefront_id or len(message) > 500:
        return None
    literal = literal_search_plan(state, message)
    if literal and any(
        change.field == "attribute.department"
        or change.field == "attribute.size"
        and waist_size(change.value)
        for change in literal.changes
    ):
        return literal
    _, evidence, _ = rating_requirements(message)
    if not evidence:
        return None
    # Only bypass the model when the entire request consists of the rating criteria
    # and a generic shopping lead. Keep any other instructions for intent validation.
    remaining = normalized(message).rstrip(".!?")
    for quote in evidence:
        remaining = remaining.replace(quote, "", 1)
    if not re.fullmatch(
        r"(?:(?:please )?(?:find|show|give)(?: me)? (?:products?|items?|options?) (?:with (?:a )?)?)?"
        r"\s*(?:and)?\s*",
        remaining,
    ):
        return None
    return IntentPlan(intent="refine", evidence=message, recommendation_requested=True)
