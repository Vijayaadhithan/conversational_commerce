"""Compose literal shopping requirements. Leave unexplained words to the planner."""

import re

from app.commerce_models import Change, IntentPlan
from app.commerce_text import (
    CLOTHING_COLOR,
    PURE_FABRIC,
    budget_overrides,
    normalized,
    product_mentions,
)
from app.storefronts import FAMILY_STOREFRONT

KIN = re.compile(
    r"\bmy (sister|brother|mom|mum|mother|father|dad|wife|husband|friend|partner)\b", re.I
)
SUBTLE = re.compile(
    r"\b(?:nothing (?:too )?flashy|not (?:too )?flashy|understated|minimalist|subtle|simple design)\b",
    re.I,
)
SIZE = re.compile(
    r"(?<![\w.])(?:(us|uk|eu)\s+(?:size\s+)?(\d{1,3}(?:\.\d{1,2})?)|(?:size\s+)?(\d{1,3}(?:\.\d{1,2})?)\s+(us|uk|eu))(?!\w|[./-]\d)",
    re.I,
)
PRICE = re.compile(
    r"\b(?:under|below|less than|up to|at most)\s*\$\s*\d{1,6}(?:\.\d{1,2})?(?!\d|\.\d)", re.I
)
COLOR = re.compile(rf"\b(?:{CLOTHING_COLOR})\b", re.I)
LETTER = re.compile(r"\bsize (xxs|xs|s|m|l|xl|xxl|[23]xl)\b", re.I)
FILLER = set(
    (
        "a an some i i'm need want looking please can could you we do get find show give me just only keep it them ones one in for instead actually and with that those this the make change to let's try go maybe"
    ).split()
)


def size_value(match):
    return (match[1] or match[4]).upper() + " " + (match[2] or match[3])


def literal_brief(state, message):
    """Only accept fully accounted clauses on one storefront and one task."""
    if not state.storefront_id or len(message) > 450 or len(state.displayed_task_ids) > 1:
        return None
    task = state.active()
    text = normalized(message).strip(" .?!")
    mentions = product_mentions(text)
    if len(mentions) > 1 or (
        not mentions and (not task or not task.query or state.browsing_paused)
    ):
        return None
    changes = []
    family = task.filters.family if task else None
    identity = None
    if mentions:
        start, end, family, _ = mentions[0]
        if FAMILY_STOREFRONT.get(family) != state.storefront_id:
            return None
        identity = re.search(r"\b(office|walking|running) $", text[:start])
        if identity:
            start = identity.start()
        changes.append(Change(field="query", value=text[start:end], evidence=text[start:end]))
        text = text[:start] + " " + text[end:]
    patterns = [("price", PRICE)]
    if state.storefront_id == "footwear":
        patterns.append(("attribute.size", SIZE))
    if state.storefront_id == "clothing":
        patterns.extend(
            [("attribute.size", LETTER), ("attribute.material", re.compile(PURE_FABRIC, re.I))]
        )
    if state.storefront_id != "beauty":
        patterns.append(("attribute.color", COLOR))
    if state.storefront_id == "fashion":
        patterns.extend([("recipient", KIN), ("need", SUBTLE)])
    if family in {"skin_care", "hair_care"}:
        patterns.append(("attribute.fragrance_free", re.compile(r"\bfragrance[ -]free\b")))
    fields = set()
    for field, pattern in patterns:
        match = pattern.search(text)
        if not match:
            continue
        fields.add(field)
        if field == "price":
            if not budget_overrides(message).get("max_price"):
                return None
        else:
            value = (
                size_value(match)
                if pattern is SIZE
                else match[1].upper()
                if pattern is LETTER
                else True
                if field == "attribute.fragrance_free"
                else match[0]
            )
            changes.append(Change(field=field, value=value, evidence=match[0]))
        text = text[: match.start()] + " " + text[match.end() :]
    if "recipient" in fields:
        text = re.sub(r"\b(?:gift|present)\b", " ", text)
    if mentions and family in {"footwear", "apparel"}:
        who = re.search(r"\b(?:women|men)(?:['’]?s)?\b", text)
        if who:
            text = text[: who.start()] + " " + text[who.end() :]
            fields.add("department")
    # Keep existing simple commands, focus, task transitions and scoped edits intact.
    if not fields or (
        mentions
        and not fields.intersection(
            {"recipient", "need", "attribute.fragrance_free", "attribute.size"}
        )
        and not identity
    ):
        return None
    if not mentions and not fields.intersection(
        {"price", "attribute.size", "attribute.material", "recipient", "need"}
    ):
        return None
    if set(re.findall(r"[\w'$]+", text)) - FILLER or re.search(r"[^a-z ,.!?']", text):
        return None
    if state.pending_kind and state.pending_kind not in {"intent_repair", "budget_conflict"}:
        return None
    return IntentPlan(
        intent="search" if mentions else "refine",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        changes=changes,
    )
