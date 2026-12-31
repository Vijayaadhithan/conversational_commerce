"""Compose literal shopping requirements. Leave unexplained words to the planner."""

import re

from app.commerce_models import Change, IntentPlan
from app.commerce_text import (
    CLOTHING_COLOR,
    DOLLAR_RANGE,
    NO_PRICE,
    PRICE_RANGE,
    PURE_FABRIC,
    budget_overrides,
    normalized,
    product_mentions,
    requested_product_count,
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
    r"\b(?:under|below|less than|up to|at most)\s*(?:\$\s*\d{1,6}(?:\.\d{1,2})?|\d{1,6}(?:\.\d{1,2})?\s*(?:bucks|dollars|usd)\b)(?!\d|\.\d)",
    re.I,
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


APPAREL_SIZE = r"xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large|extra (?:large|small)"
GARMENT_SIZE = re.compile(rf"""\bsize\s*["'“]?({APPAREL_SIZE})\b|\b({APPAREL_SIZE})\s+size\b""")
STYLE_LINK = re.compile(r"\b(?:same|similar)\s+(?:pattern|style|design|look)s?\b", re.I)


def browse_plan(state, message):
    """Recognize a single ordinary browse request only when every qualifier is understood."""
    if not state.storefront_id or len(message) > 450 or len(state.displayed_task_ids) > 1:
        return None
    active = state.active()
    text = normalized(message).strip(" .!?")
    if not text or re.search(
        r"\b(?:don['’]?t|do not|never)\s+(?:show|remove|ignore|drop|clear|delete|forget)\b", text
    ):
        return None
    changes = []
    clear = NO_PRICE.search(text)
    span = PRICE_RANGE.search(text) or DOLLAR_RANGE.search(text)
    ceiling = PRICE.search(text)
    if sum(bool(m) for m in (clear, span, ceiling)) > 1:
        return None
    if clear:
        changes.extend(
            Change(field=k, value=None, evidence=clear[0]) for k in ("min_price", "max_price")
        )
        text = text.replace(clear[0], " ", 1)
    elif price := span or ceiling:
        bounds = budget_overrides(message)
        zero_ceiling = bool(
            ceiling
            and re.fullmatch(
                r"(?:under|below|less than)\s*(?:\$\s*0(?:\.00?)?|0(?:\.00?)?\s*(?:bucks|dollars|usd))",
                ceiling[0],
                re.I,
            )
        )
        if (not bounds and not zero_ceiling) or (span and len(bounds) != 2):
            return None
        text = text.replace(price[0], " ", 1)
    if (
        active
        and active.query
        and not state.browsing_paused
        and not (clear or span or ceiling)
        and (
            drop := re.fullmatch(
                r"(?:please )?(?:(?:remove|clear|drop|delete) (?:the |my )?"
                r"(?P<field>colou?r|size|material|fabric|brand|(?:minimum )?rating)(?: filter)?|"
                r"any (?P<any_field>colou?r|size|material|fabric|brand)(?: is (?:fine|ok|okay))?)",
                text,
            )
        )
    ):
        label = (drop["field"] or drop["any_field"]).removeprefix("minimum ")
        field = {
            "color": "attribute.color",
            "colour": "attribute.color",
            "size": "attribute.size",
            "material": "attribute.material",
            "fabric": "attribute.material",
            "brand": "brand",
            "rating": "min_rating",
        }[label]
        return IntentPlan(
            intent="refine",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field=field, value=None, evidence=message)],
        )
    if (
        active
        and active.query
        and (clear or span or ceiling or re.search(r"\b(?:all|everything)\b", text))
        and re.fullmatch(
            r"[\s,.!]*(?:(?:please )?(?:show|give|list)(?: me)? (?:all|everything)(?: (?:options|products))?)?[\s,.!]*",
            text,
        )
    ):
        return IntentPlan(
            intent="refine",
            scope="shopping",
            evidence=message,
            changes=changes,
            recommendation_requested=True,
        )
    if state.storefront_id != "clothing":
        return None
    if (
        active
        and active.filters.family == "apparel"
        and (
            fabric := re.fullmatch(
                r"(?:only )?(cotton|linen|silk|wool|denim)(?: preferred| only)?", text
            )
        )
    ):
        return IntentPlan(
            intent="refine",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="attribute.material", value=fabric[1], evidence=fabric[1])],
        )
    text = re.sub(r"^not (?:the )?shoes?\b[\s,!.]+", "", text)
    text = re.sub(r"^(?:hey|hi|hello)[\s,.!]+", "", text)
    text = re.sub(r"^(?:ok(?:ay)?|sure|yes)[\s,.!]+", "", text)
    # Acknowledging the fabric suggestion before requesting that same fabric.
    text = re.sub(
        r"^i like the (linen|cotton|silk|wool|denim) idea[.,! ]+(?=(?:show|find|give)\b.*\b\1\b)",
        "",
        text,
    )
    text = re.sub(r"^just (?:thinking|thought) of buying\b", "", text)
    # A recipient's age is guidance, not an exact size or catalog string.
    kids = re.fullmatch(
        r"(?:(?:please |show |me |some |just |only )+)?(?:(girls|boys)['’]? )?"
        r"(tops|shirts|dresses|shorts)[.,! ]+for (?:a )?((?:[4-9]|1[0-7])[ -]years?[ -]old) (girl|boy)",
        text,
    )
    if kids and not (clear or span or ceiling) and (not kids[1] or kids[1] == kids[4] + "s"):
        return IntentPlan(
            intent="search",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[
                Change(field="query", value=kids[2], evidence=kids[2]),
                Change(field="attribute.department", value=kids[4] + "s", evidence=kids[4]),
                Change(field="need", value=kids[3], evidence=kids[3]),
            ],
        )
    if re.search(r"\bbaby\s+dress(?:es)?\b", text):
        text = re.sub(r"\bbaby\b", "", text, count=1)
    mentions = product_mentions(text)
    linked_style = STYLE_LINK.search(text)
    if linked_style:
        if not active or not active.shown or active.filters.family != "apparel":
            return None
        text = text.replace(linked_style[0], " ", 1)
    if mentions:
        if len(mentions) != 1 or mentions[0][2] != "apparel":
            return None
        goal = mentions[0][3]
        if not re.fullmatch(
            r"shirts?|shorts|pants|trousers|slacks|chinos|jeans|jackets?|tops?|dresses|dress|skirts?|socks|sweaters?|blazers?|suits?",
            goal,
        ):
            return None
        start, end = mentions[0][:2]
        if goal in {"pants", "trousers"} and text[:start].endswith("formal "):
            start -= len("formal ")
            goal = text[start:end]
            if shades := re.search(
                rf"\b(?:{CLOTHING_COLOR})(?: or (?:{CLOTHING_COLOR}))?\b", text[end:]
            ):
                changes.append(Change(field="attribute.color", value=shades[0], evidence=shades[0]))
                text = text[:end] + re.sub(
                    r"\band all should be\b", " ", text[end:].replace(shades[0], " ", 1)
                )
        changes.append(Change(field="query", value=goal, evidence=goal))
        text = text[:start] + " " + text[end:]
    elif not active or active.filters.family != "apparel":
        return None
    # Normalize missing-apostrophe possessives and contractions before matching bare letter sizes.
    text = re.sub(r"\b(men|women|boy|girl|kid|child|children)\s+s\b", r"\1's", text)
    text = re.sub(r"\bi\s+m\b", "i'm", text)
    text = re.sub(r"\b(it|that|what|who|let|there|here)\s+s\b", r"\1's", text)
    # Accept a plain size only for apparel, with all surrounding words
    # accounted for below. A bare "s" can also be a possessive suffix.
    size = GARMENT_SIZE.search(text) or re.search(rf"(?<![\w'’])({APPAREL_SIZE})\b", text)
    if size:
        value = size[1] or size[2]
        changes.append(
            Change(
                field="attribute.size",
                value=value.upper() if len(value) <= 3 else value,
                evidence=size[0],
            )
        )
        text = text[: size.start()] + " " + text[size.end() :]
    if mentions and (fabric := re.search(r"\b(cotton|linen|silk|wool|denim|polyester)\b", text)):
        changes.append(Change(field="attribute.material", value=fabric[0], evidence=fabric[0]))
        text = text[: fabric.start()] + " " + text[fabric.end() :]
    if active and not mentions:
        text = re.sub(r"^(?:the )?same in ", "", text)
    if color := re.search(rf"\b(?:{CLOTHING_COLOR})(?: or (?:{CLOTHING_COLOR}))?\b", text):
        changes.append(Change(field="attribute.color", value=color[0], evidence=color[0]))
        text = text[: color.start()] + " " + text[color.end() :]
    elif active and not changes and re.fullmatch(r"any colou?r(?: is (?:fine|ok|okay))?", text):
        return IntentPlan(
            intent="refine",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="attribute.color", value=None, evidence=text)],
        )
    if office := re.search(r"\boffice (?:wear|purpose|meeting)\b", text):
        changes.append(Change(field="need", value=office[0], evidence=office[0]))
        text = text.replace(office[0], " ", 1)
    if audience := re.search(r"\b(?:men|women|boy|girl)(?:['’]?s)?\b", text):
        text = text[: audience.start()] + " " + text[audience.end() :]
    if count := requested_product_count(message):
        text = re.sub(rf"\b{count}\b", " ", text, count=1)
    if not (mentions or size or color or office or clear or span or ceiling):
        return None
    if (
        active
        and active.filters.audience
        and not (
            audience
            or linked_style
            or size
            or office
            or clear
            or span
            or ceiling
            or re.search(r"\bbaby\b", message, re.I)
        )
    ):
        return None
    if not mentions and state.browsing_paused:
        return None
    words = re.sub(r"""[.,!?"“”]+""", " ", text).split()
    if set(words) - (
        FILLER
        | {
            "all",
            "plan",
            "planning",
            "buy",
            "fro",
            "shwo",
            "can",
            "could",
            "would",
            "may",
            "see",
            "have",
            "you",
            "of",
            "items",
            "few",
            "options",
        }
    ):
        return None
    return IntentPlan(
        intent="search" if mentions else "refine",
        scope="shopping",
        evidence=message,
        changes=changes,
        recommendation_requested=True,
    )
