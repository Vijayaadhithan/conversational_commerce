"""Keep stated concerns when the planner extracts only part of a request."""

import re
from difflib import SequenceMatcher

from app.commerce_goals import semantic_product_family
from app.commerce_models import Change
from app.commerce_recipients import recipient_evidence
from app.commerce_text import (
    evidence_ok,
    matching_families,
    negated,
    normalized,
    product_mentions,
)
from app.search_normalization import normalize_search


def concern_covered(value, existing):
    value, existing = normalized(value), normalized(existing)
    if value == existing or value in existing:
        return True
    fillers = {
        "i",
        "a",
        "an",
        "the",
        "need",
        "want",
        "product",
        "prduct",
        "something",
        "that",
        "is",
        "for",
        "please",
    }
    return existing in value and not (set(value.split()) - set(existing.split()) - fillers)


def vague_preference(message):
    """Detect an unclear preference, never translate it into a catalog claim."""
    words = re.findall(r"[a-z]+", normalized(message))
    chemical = any(
        SequenceMatcher(None, word, "chemical").ratio() >= 0.8 for word in words if len(word) >= 6
    )
    return chemical or bool(
        re.search(
            r"\b(?:gentler|less harsh|not too strong|more natural|clean beauty)\b",
            normalized(message),
        )
    )


def preserve_literal_preferences(plan, message, *, storefront_id=None):
    scope = plan.requested_storefront or storefront_id
    for change in plan.changes:
        if (
            change.field == "query"
            and isinstance(change.value, str)
            and evidence_ok(change.evidence, message)
            and not evidence_ok(change.value, change.evidence)
        ):
            candidates = [
                change.evidence,
                *(item[3] for item in product_mentions(change.evidence)),
                *(match.group() for match in re.finditer(r"\b[\w'-]+\b", change.evidence)),
            ]
            for literal in candidates:
                if normalized(normalize_search(change.value, storefront_id=scope)) == normalized(
                    normalize_search(literal, storefront_id=scope)
                ):
                    change.value = literal
                    break
        if change.field == "recipient" and isinstance(change.value, str):
            literal = recipient_evidence(change.evidence)
            proposed = recipient_evidence(change.value)
            if literal and proposed and literal[1] == proposed[1]:
                change.value = literal[0]
        if (
            evidence_ok(change.evidence, message)
            and vague_preference(change.evidence)
            and (change.field.startswith("attribute.") or change.field == "query")
            and change.value is not None
            and (
                not isinstance(change.value, str) or not evidence_ok(change.value, change.evidence)
            )
        ):
            change.field, change.value = "need", change.evidence
        if (
            change.field == "need"
            and isinstance(change.value, str)
            and evidence_ok(change.evidence, message)
            and not evidence_ok(change.value, change.evidence)
            and not matching_families(change.evidence)
        ):
            # Store what was actually said. A rewritten model value is never evidence.
            change.value = change.evidence
    if (
        plan.intent in {"search", "refine", "new_task"}
        and plan.recommendation_requested is not False
        and (
            set(matching_families(message)) & {"apparel", "footwear"}
            or semantic_product_family(plan, message, storefront_id=scope)
            in {"apparel", "footwear"}
        )
    ):
        for match in re.finditer(
            r"\b(?:winter|summer|spring|autumn|fall|monsoon)\b", message, re.I
        ):
            if not negated(match.group(), message) and not any(
                c.field == "need"
                and isinstance(c.value, str)
                and evidence_ok(match.group(), c.value)
                for c in plan.changes
            ):
                plan.changes.append(
                    Change(field="need", value=match.group(), evidence=match.group())
                )
    if (
        len(message) <= 500
        and vague_preference(message)
        and not any(change.field == "need" and change.value is None for change in plan.changes)
    ):
        if not any(
            change.field == "need"
            and isinstance(change.value, str)
            and vague_preference(change.value)
            for change in plan.changes
        ):
            plan.changes.append(Change(field="need", value=message, evidence=message))


def preserve_unextracted_concerns(state, plan, message):
    """Retain a short literal concern statement when extraction omitted a new issue."""
    if len(message) > 500 or len(message.encode("utf-8")) > 1000 or matching_families(message):
        return
    if re.search(
        r"\b(?:not|no|without|remove|forget|ignore|drop|clear|reset|compare|details)\b|don.t|do not",
        message,
        re.I,
    ):
        return
    if not re.search(
        r"\b(?:need|want|reduce|lighten\w*|brighten\w*|help|have|having|also)\b", message, re.I
    ):
        return
    active = state.active()
    covered = active.need if active else ""
    covered += " " + " ".join(
        change.value
        for change in plan.changes
        if change.field == "need"
        and isinstance(change.value, str)
        and evidence_ok(change.evidence, message)
        and evidence_ok(change.value, change.evidence)
    )
    mentions = list(re.finditer(SKIN_CONCERN, message, re.I))
    if mentions and any(normalized(match.group()) not in normalized(covered) for match in mentions):
        plan.changes.append(Change(field="need", value=message, evidence=message))
        plan.intent = "refine" if active else "clarify"


SKIN_CONCERN = (
    r"\b(?:face|facial|skin|complexion|pim(?:ple|ble)s?|acne|blemish(?:es)?|dark spots?)\b"
)


SKIN_PROFILE = r"\b(?:oily|dry|combination|sensitive|normal)\s+skin\b|\bskin\s+(?:is\s+)?(?:very\s+)?(?:oily|dry|combination|sensitive|normal)\b"
