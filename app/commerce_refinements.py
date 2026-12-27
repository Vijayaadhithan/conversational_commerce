"""Resolve a single grounded shopping edit. No model or catalogue calls here."""

import re
from dataclasses import dataclass

from app.commerce_errors import PreferenceConflict
from app.commerce_recipients import recipient_evidence
from app.commerce_text import (
    CLOTHING_COLOR,
    budget_overrides,
    normalized,
    product_keys,
    product_mentions,
)
from app.listing_constraints import Feature, edit_feature, permitted, quoted_features
from app.storefronts import FAMILY_STOREFRONT

FOLLOW = re.compile(
    r"\b(?:those|these|ones|same|them|instead|previous|keep|just|only|actually|i meant|narrow|filter|make (?:it|that)|switch (?:it|that) to)\b"
)
FRESH = re.compile(
    r"\b(?:new (?:search|request|task)|start over|separate|another person|someone else|different person|forget|reset|back to|return to|for me|myself|for my)\b"
)
BUDGET = re.compile(
    r"\b(?:same (?:price range|budget|limit)|keep (?:my |the |that )?(?:budget|price limit))\b"
)
BOUND = re.compile(
    r"\b(?:under|below|less than|at most|up to|at least|above|over|more than|budget(?: of)?)\s*\$?\s*\d+(?:\.\d{1,2})?\b"
)
MATERIAL = r"cotton|linen|wool|silk|denim|polyester|leather|canvas|nylon|suede|satin|velvet"
ATTRS = {
    "color": re.compile(r"\b(?:" + CLOTHING_COLOR + r")\b"),
    "material": re.compile(r"\b(?:" + MATERIAL + r")\b"),
    "size": re.compile(r"\bsize\s+([xsml]|xx?s|[23x]?xl|medium|large|small|\d{1,2}(?:\.5)?)\b"),
}
FILLER = set(
    """a an the those these ones one please can could would you i show give get me find need want looking for some any only just now actually from those that them keep it make change switch to instead meant in with of and same but filter by narrow down products items options styles color colour material pattern design designs must be have too also""".split()
)


@dataclass(frozen=True)
class Refinement:
    goal: str
    family: str | None
    features: tuple[Feature, ...] = ()
    remove: str = ""
    attributes: tuple[tuple[str, str], ...] = ()
    restart: bool = False
    carry_budget: bool = False


def linked(state, message):
    """An explicit reference can continue a single task across product names."""
    text = normalized(message)
    return bool(
        state.active()
        and len(state.displayed_task_ids) <= 1
        and FOLLOW.search(text)
        and not FRESH.search(text)
        and not re.search(r"\b(?:task|earlier|back|another|also|new|different)\b", text)
    )


def _without(text, phrase):
    return re.sub(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", " ", text, count=1)


def _attributes(text):
    attrs = {}
    for name, pattern in ATTRS.items():
        matches = list(pattern.finditer(text))
        if len(matches) > 1:
            return None, text
        if matches:
            m = matches[0]
            attrs[name] = m[1].upper() if name == "size" else m[0]
            text = _without(text, m[0])
    return attrs, text


def carry_budget(previous, task):
    """Only the explicitly referenced price bounds can cross tasks."""
    if not previous or previous.filters.min_price is previous.filters.max_price is None:
        raise PreferenceConflict("What price range should I use?")
    for key in ("min_price", "max_price"):
        value = getattr(previous.filters, key)
        setattr(task.filters, key, value)
        if value is not None:
            task.sources[key] = previous.sources.get(
                key, {"value": str(value), "source": "referenced_budget"}
            ).copy()
        else:
            task.sources.pop(key, None)


def explicit_budget(state, clause):
    """Materialize only an expressly linked budget in a visible handoff."""
    if not BUDGET.search(normalized(clause)):
        return clause
    task = state.active()
    if not task or len(state.displayed_task_ids) > 1 or budget_overrides(clause):
        return None
    bounds = []
    for name, term in (("min_price", "at least"), ("max_price", "up to")):
        value = getattr(task.filters, name)
        if value is not None:
            bounds.append(f"{term} ${value}")
    if not bounds:
        return None
    return re.sub(
        r"(?:with (?:the )?|at (?:the )?|the )?" + BUDGET.pattern,
        " and ".join(bounds),
        clause,
        flags=re.I,
    )


def check_coverage(task, fields, plan, message):
    """Refuse partial execution of unaccounted hard qualifiers, including after a planner repair."""
    text = normalized(message).strip(" .,?!…")
    if (
        plan.intent not in {"refine", "search", "new_task"}
        or plan.recommendation_requested is False
    ):
        return
    # We can verify short obligatory phrases independently of the planner.
    # A query/need or a retrieval paraphrase alone does not enforce a hard filter.
    if re.search(
        r"\b(?:remove|forget|skip|clear|don.t|do not|no longer|not required|not only|don.t need)\b",
        text,
    ):
        return
    required = [v for v in fields["attributes"].values() if isinstance(v, str)]
    required.extend(s for group in fields.get("listing_terms", []) for s in group)
    required.extend(fields.get("excluded_terms", []))
    required.extend(fields.get("exclude_types", []))
    if fields.get("brand"):
        required.append(fields["brand"])
    if fields.get("audience"):
        required.append(fields["audience"])
    if fields.get("attributes", {}).get("fragrance_free") is True:
        required.extend(["fragrance free", "fragrance-free"])
    if fields.get("designs_any"):
        required.extend(fields["designs_any"])
    allowed = " ".join(required).casefold().replace("-", " ").split()
    if fields.get("family") in {"apparel", "footwear", "bags", "watches", "jewelry", "accessories"}:
        for key, pat in ATTRS.items():
            found = list(pat.finditer(text))
            if len(found) > 1 and re.search(r"\b(?:or|and)\b", text):
                if any(m[0] not in allowed for m in found):
                    raise PreferenceConflict("Which " + key + " should I filter by first?")
            if len(found) != 1:
                continue
            word = found[0][1] if key == "size" else found[0][0]
            if word in allowed or re.search(
                r"\b(?:or|except|without|no|not|avoid|rather than|lining|blend|trim)\b", text
            ):
                continue
            if re.search(r"\b(?:only|must|require|strictly|just|size)\b", text):
                if key == "size" and re.search(r"\b(?:us|eu|uk)\b", text):
                    raise PreferenceConflict("Which exact size and sizing system should I use?")
                fields["attributes"][key] = word.upper() if key == "size" else word
                task.sources["attribute." + key] = {
                    "value": fields["attributes"][key],
                    "evidence": found[0][0],
                }
                allowed.append(word)
    for match in re.finditer(
        r"\b(?:must (?:have|include|be)|has to have|needs to have|only (?:the )?ones with|excluding|except for)\s+([^.!?,;]+)",
        text,
    ):
        phrase = BOUND.sub("", match[1]).strip()
        if not permitted(phrase) or product_mentions(phrase):
            continue
        if any(w not in allowed for w in phrase.replace("-", " ").split() if w not in FILLER):
            raise PreferenceConflict(
                f"Should I require the listing to mention “{phrase}”? Please specify the exact wording to filter by."
            )


def simple_edit(state, message, *, base=None):
    """Only take the shortcut when all meaningful words have been accounted for."""
    text = normalized(message).strip(" .!?…")
    active = state.active()
    if active and active.query and (edit := edit_feature(active.filters, text)):
        return Refinement(
            active.query,
            active.filters.family,
            remove=edit[0],
            features=(Feature(edit[1], edit[0] in active.filters.excluded_terms),)
            if len(edit) == 2
            else (),
        )
    # Remove a polite introduction only if it ends before the request.
    text = re.sub(
        r"^(?:i (?:was|am) wondering (?:if|whether) (?:you|we) (?:can|could)|(?:how|what) about|would you mind|is it possible to)\s+",
        "",
        text,
    )
    if FRESH.search(text) or re.search(
        r"\b(?:if|task|instead of|rather than|not only|different|or cheaper|how|does|why|is it|should|compare|which|remove|drop|what|cart|save|allerg\w*|prefer|details?|similar|cheapest|price of|don.t|do not|stop|love|hate|looks?)\b",
        text,
    ):
        return None
    if active and state.pending_kind not in {"", "design", "restore_design"}:
        return None
    if state.browsing_paused and not re.search(r"\b(?:show|find|search|give|want|need)\b", text):
        return None
    carry = bool(BUDGET.search(text))
    residue = re.sub(r"(?:at |with )?(?:the )?" + BUDGET.pattern, " ", text)
    residue = re.sub(r"\b(?:a )?pair of\b", " ", residue)
    if carry and (budget_overrides(text) or not active):
        return None
    if BOUND.search(residue):
        if not budget_overrides(text) or len(BOUND.findall(residue)) != len(budget_overrides(text)):
            return None
        residue = BOUND.sub(" ", residue)
    if re.search(r"[$€£₹]|\d", ATTRS["size"].sub("", residue)):
        return None
    features = quoted_features(text)
    for feature in features:
        residue = _without(residue, feature.words)
        if (
            feature.excluded
            and not base
            and re.match(r"^no ", text)
            and product_mentions(feature.words)
        ):
            return None
    if features:
        residue = re.sub(r"\bas well(?: please)?$", "", residue.strip())
        residue = re.sub(
            r"\b(?:without|except|excluding|exclude|other than|apart from|anything but|anything|everything|featuring|avoid|no more|no|not|must include)\b",
            " ",
            residue,
        )
    if re.search(r"\b(?:not|no|without|except|avoid|or|unless|either)\b", residue):
        return None
    mentions = product_mentions(residue)
    if len(mentions) > 1:
        return None
    goal = family = ""
    if mentions:
        _, _, family, goal = mentions[0]
        if FAMILY_STOREFRONT[family] != state.storefront_id:
            return None
        residue = _without(residue, goal)
    if base:
        if base.audience or (active and active.filters.audience in {"baby", "newborn"}):
            residue = re.sub(
                r"\b(?:just born|new[ -]?borns?|baby|babies|infants?|adult|grown[ -]?up)\b",
                " ",
                residue,
            )
        if base.department and (person := recipient_evidence(text)):
            residue = _without(residue, normalized(person[0]))
        goal = base.goal
        family = "apparel" if state.storefront_id == "clothing" else "skin_care"
    if state.storefront_id == "beauty":
        attrs = {}
    else:
        attrs, residue = _attributes(residue)
        if attrs is None:
            return None
    # A leading feature or an isolated "only the ... ones" refinement can be
    # open vocabulary. Never turn a full conversational sentence into a filter.
    remaining = [w for w in re.findall(r"[\w-]+", residue) if w not in FILLER]
    if remaining:
        phrase = " ".join(remaining)
        if (
            len(remaining) > 3
            or not permitted(phrase)
            or phrase not in text
            or not (
                re.search(r"\b(?:only|must|just)\b", text)
                and (
                    phrase + " ones" in text or phrase + " " + goal in text or text.endswith(phrase)
                )
            )
            or product_mentions(phrase)
            or recipient_evidence(phrase)
            or re.search(r"\b(?:baby|infant|newborn|adult|kids?|child|same|all)\b", phrase)
        ):
            return None
        features.append(Feature(phrase))
    if base:
        return Refinement(goal, family, tuple(features), attributes=tuple(attrs.items()))
    if (
        not goal
        and features
        and all(f.excluded for f in features)
        and re.search(r"\b(?:anything|everything|something)\b", text)
    ):
        if state.storefront_id != "clothing":
            return None
        return Refinement("clothing", "apparel", tuple(features), restart=True)
    if not active or not active.query:
        if not goal or not features:
            return None
        return Refinement(
            goal, family, tuple(features), attributes=tuple(attrs.items()), restart=True
        )
    if not (
        features
        or carry
        or attrs
        and FOLLOW.search(text)
        or goal
        and not product_keys(goal) & product_keys(active.query)
        and linked(state, message)
    ):
        return None
    if not goal:
        goal, family = active.query, active.filters.family
    same = bool(product_keys(goal) & product_keys(active.query)) or goal == active.query
    if same:
        goal = active.query
        family = active.filters.family or family
    if not same and any(
        t != active and product_keys(t.query) & product_keys(goal) for t in state.tasks
    ):
        return None
    if not same and not carry and family != active.filters.family:
        return None
    restart = not same and (carry or not linked(state, message))
    return Refinement(
        goal,
        family,
        tuple(features),
        attributes=tuple(attrs.items()),
        restart=restart,
        carry_budget=carry,
    )
