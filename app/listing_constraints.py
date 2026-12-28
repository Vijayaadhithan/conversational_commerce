"""Evidence-backed, open-vocabulary features shared by both shopping paths.

These filters describe literal listing wording. They cannot establish safety,
ingredients, suitability or the absence of an unmentioned component.
"""

import re
from dataclasses import dataclass

from app.commerce_errors import IntentError, PreferenceConflict
from app.commerce_text import evidence_ok, negated, normalized, product_mentions

OPERATORS = {"require_listing", "exclude_listing", "remove_listing"}
NEGATIVE = r"without|excluding|exclude|except(?: for)?|apart from|other than|anything but|avoid|no more|no|not"
POSITIVE = r"with|featuring|must (?:have|include)|has to have|needs? to have|must be|in"
MARK = re.compile(rf"\b(?P<op>{NEGATIVE}|{POSITIVE})\s+")
STOP = re.compile(
    r"\s+(?:under|below|above|over|up to|at least|at most|for|priced|costing|please|but|instead|in size|that|which|from|than)\b|[!?.,;]"
)
PROTECTED = re.compile(
    r"\b(?:allerg\w*|ingredient\w*|chemical\w*|fragranc\w*|scent\w*|smell|parabens?|sul(?:ph|f)ates?|pregnan\w*|safe\w*|skin|hair|acne|eczema|dandruff|medical|treat\w*|stock|delivery|shipping|ratings?|reviews?|price|budget|size|options?|photos?|pictures?|images?|brands?)\b"
)
NON_LITERAL = re.compile(
    r"\b(?:any|other|previous|before|same|them|these|those|this|that|it|what|me|you|ones?|my|more|all|please|something|anything|products?|items?|want|need|show|looking|saved|tasks?|only|just|instead|either|prefer|help|should|which|order|buy|cart|wish|like|mind|store|collection|section|online|stock|sale|deal|affordable|cheap|best|fit|good|nice|available|designs? in)\b"
)
TERM = re.compile(r"[^\W_]+(?:[ -][^\W_]+){0,5}")
REMOVE = re.compile(
    r"(?:please )?(?:drop|remove|clear|forget|skip) (?:just |only )?(?:the )?(.+?)(?: requirement| restriction| filter)?(?: please)?$"
)
REPLACE = re.compile(
    r"(?:please )?(?:replace|swap|change) (?:the )?(.+?) (?:with|for|to) (.+?)(?: please)?$"
)


@dataclass(frozen=True)
class Feature:
    words: str
    excluded: bool = False


def canonical(s):
    return normalized(s).replace("-", " ")


def permitted(s):
    return (
        2 <= len(s) <= 70
        and TERM.fullmatch(s)
        and not PROTECTED.search(s)
        and not NON_LITERAL.search(s)
        and not re.search(r"\d|[^\w -]", s)
        and not MARK.match(s)
        and not re.search(r"\b(and|or|nor|but|not|no|without)\b", s)
    )


REQUIRED_AFTER = re.compile(
    r"(?:^|[,;.!?]\s*|\b(?:and|but|with) )(?:(?:a|an|the) )?"
    r"(?P<feature>[\w-]+(?: [\w-]+){0,5}?) (?:is|are) "
    r"(?:(?:a|an) )?(?:absolute(?:ly)? )?(?:must(?:[ -]have)?|mandatory|essential|required|non[ -]?negotiable)\b"
)


def quoted_features(text):
    """Parse explicit feature boundaries, preserving AND/OR instead of guessing a single value."""
    text = normalized(text).strip(" .?!…")
    if re.search(
        r"\b(?:optional|ideally|if possible|don't need|don.t want|do not|not only|not required|not necessary|prefer|would be nice|nice to have|no need|no preference)\b",
        text,
    ):
        return []
    features = []
    # A postposed obligation is as strong as "must have". Keep a model's
    # soft concern from weakening an explicit shopper requirement.
    for m in REQUIRED_AFTER.finditer(text):
        phrase = m["feature"]
        if permitted(phrase) and not product_mentions(phrase) and not negated(phrase, text):
            features.append(Feature(phrase))
    matches = list(MARK.finditer(text))
    for i, m in enumerate(matches):
        excluded = bool(re.fullmatch(NEGATIVE, m["op"]))
        tail = text[m.end() : matches[i + 1].start() if i + 1 < len(matches) else len(text)]
        tail = STOP.split(tail, 1)[0].strip()
        if re.search(r"\b(?:is|are)\b", tail):
            continue
        tail = re.sub(r"^(?:any |a |an |the )", "", tail)
        tail = re.sub(r" (?:and|or|in it|on them|on it|only|too|also|as well)$", "", tail)
        if (
            not tail
            or PROTECTED.search(tail)
            or re.search(r"\b(?:or|and)$", text[: m.start()].strip())
            and i == 0
        ):
            continue
        # "in the store", "in red", "in my 40s" and recipient phrases have other meanings.
        if m["op"] == "in" and (len(tail.split()) < 2 or product_mentions(tail)):
            continue
        if re.fullmatch(r"(?:same|similar) (?:pattern|style|look|design)s?", tail):
            continue
        if not excluded and product_mentions(tail):
            continue
        if excluded and m["op"] in {"not", "no"} and tail.startswith(("more ", "the ", "i ")):
            continue
        for phrase in re.split(r"\s+and\s+", tail):
            if all(permitted(x) for x in phrase.split(" or ")):
                features.append(Feature(phrase, excluded))
    return features


def planner_features(plan, message):
    """A model may propose a span, never invent a property or reverse polarity."""
    result = []
    for c in plan.changes:
        if c.field not in OPERATORS:
            continue
        if c.field == "remove_listing":
            continue
        negative = c.field == "exclude_listing"
        words = normalized(c.value) if isinstance(c.value, str) else ""
        if (
            not evidence_ok(c.evidence, message)
            or not words
            or not re.search(r"(?<!\w)" + re.escape(words) + r"(?!\w)", normalized(c.evidence))
            or not all(permitted(x) for x in words.split(" or "))
        ):
            raise IntentError("Use an exact, verifiable listing phrase from this turn")
        is_negative = negated(words, message) or bool(
            re.search(
                r"\b(?:" + NEGATIVE + r")\s+(?:(?:the|a|an|any) )?" + re.escape(words) + r"\b",
                normalized(message),
            )
        )
        if not negative and re.search(
            r"\b(?:prefer|optional|nice to have|ideally|if possible|not required|would be nice)\b",
            normalized(c.evidence),
        ):
            raise IntentError("Keep optional features as soft preferences")
        if is_negative != negative:
            raise IntentError("Listing condition does not match the shopper's wording")
        result.append(Feature(words, negative))
    return result


def saved_feature(filters, phrase):
    return any(
        canonical(phrase) == canonical(" or ".join(group)) for group in filters.listing_terms
    ) or any(canonical(phrase) == canonical(x) for x in filters.excluded_terms)


def named_removal(filters, text):
    """Resolve an explicit removal against one saved term mentioned in this turn."""
    text = normalized(text).strip(" .?!…")
    if not re.search(
        r"\b(?:remove|drop|clear|forget|skip|no longer (?:need|want)|don.t need)\b", text
    ):
        return None
    if re.search(
        r"\b(?:never|don.t (?!need)|do not|not to|unless|if|except|all|instead of|cart|wishlist|order|task|budget|size|price|color|brand)\b",
        text,
    ):
        return None
    terms = [*filters.excluded_terms, *(" or ".join(g) for g in filters.listing_terms)]
    matches = [
        term
        for term in terms
        if re.search(r"\b" + re.escape(canonical(term)) + r"\b", canonical(text))
    ]
    if len(matches) != 1:
        return None
    name = re.escape(canonical(matches[0]))
    direct = (
        r"(?:remove|drop|clear|forget|skip|no longer (?:need|want)|don.t need) (?:just |only )?(?:the )?"
        + name
    )
    reference = (
        name
        + r"[ ,.:!—-]+(?:please )?(?:drop|remove|clear|skip) (?:only |just )?(?:it|that|this)(?: requirement| filter| condition)?"
    )
    if re.search(r"\b(?:" + direct + "|" + reference + r")\b", canonical(text)):
        return matches[0]
    return None


def planner_removal(filters, plan, message):
    proposals = [c for c in plan.changes if c.field == "remove_listing"]
    if not proposals:
        return ""
    name = named_removal(filters, message)
    change = proposals[0]
    if (
        not name
        or len(proposals) != 1
        or not evidence_ok(change.evidence, message)
        or not isinstance(change.value, str)
        or canonical(change.value) != canonical(name)
    ):
        raise IntentError("Remove only one explicitly named saved feature")
    return name


def already_applied(filters, text):
    """A shopper may correct a filler word we already removed from the feature."""
    match = re.fullmatch(
        r"(?:(?:use|show me|make it|only|just|with) )?(.+?) (?:instead of|rather than) (.+?) (?:too|also|as well)",
        normalized(text).strip(" .?!…"),
    )
    if match and canonical(match[1]) == canonical(match[2]):
        for group in filters.listing_terms:
            if len(group) == 1 and canonical(group[0]) == canonical(match[1]):
                return group[0]
    return None


def edit_feature(filters, text):
    text = normalized(text).strip(" .?!…")
    if m := re.fullmatch(
        r"(?:(?:use|show me|make it|only|just|with) )?(.+?) (?:instead of|rather than) (.+)", text
    ):
        if saved_feature(filters, m[2]) and permitted(m[1]):
            return (m[2], m[1])
    # A relaxed requirement is different from a new exclusion. Accept only
    # one complete clause naming an existing positive constraint.
    relaxed = re.fullmatch(
        r"(?:(?:actually|please)[, ]+)?(?:the )?(.+?) "
        r"(?:(?:isn.t|aren.t|is not|are not|is no longer|are no longer) "
        r"(?:a must|required|necessary|essential|mandatory)|(?:is|are) optional)"
        r"(?:[,. ]+(?:but )?keep (?:everything else|the rest)(?: the same)?)?",
        text,
    )
    if relaxed:
        for group in filters.listing_terms:
            name = " or ".join(group)
            if canonical(relaxed[1]) == canonical(name):
                return (name,)
        return None
    if name := named_removal(filters, text):
        # A compound instruction must still go through the planner.
        if not re.search(
            r"\b(?:and|also|but|plus|with|without|keep|change to|under|over)\b|[$\d]", text
        ):
            return (name,)
    for pattern in [REMOVE, REPLACE]:
        match = pattern.fullmatch(text)
        if match and saved_feature(filters, match[1]):
            if pattern is REPLACE and not permitted(match[2]):
                return None
            return match.groups()
    return None


def apply_features(task, fields, features, message, remove=""):
    """Merge on a copy so an invalid or conflicting edit cannot partly update the task."""
    groups = fields.get("listing_terms", [])
    excluded = fields.get("excluded_terms", [])
    if remove:
        groups = [g for g in groups if canonical(" or ".join(g)) != canonical(remove)]
        excluded = [x for x in excluded if canonical(x) != canonical(remove)]
    for f in features:
        terms = list(dict.fromkeys(f.words.split(" or ")))
        if len(terms) > 4 or not all(permitted(x) for x in terms):
            raise PreferenceConflict("Which feature should I check first?")
        if f.excluded:
            for term in terms:
                if term not in excluded:
                    excluded.append(term)
        elif terms not in groups:
            groups.append(terms)
    if not features and not remove and not excluded:
        return
    if len(groups) > 6 or len(excluded) > 8:
        raise PreferenceConflict(
            "There are too many requirements for one search. Which should I remove?"
        )
    positive = {canonical(x) for group in groups for x in group}
    positive.update(canonical(str(v)) for v in fields["attributes"].values())
    if any(canonical(x) in positive for x in excluded):
        raise PreferenceConflict(
            "That conflicts with an existing requirement. Which feature should I keep?"
        )
    for name, values in (("listing_terms", groups), ("excluded_terms", excluded)):
        if getattr(task.filters, name) == values:
            continue
        fields[name] = values
        if values:
            task.sources[name] = {
                "value": values,
                "evidence": message[:500],
                "source": "listing_wording",
            }
        else:
            task.sources.pop(name, None)


def describe_features(filters):
    parts = []
    if filters.listing_terms:
        parts.append(
            "mentioning " + ", ".join(" or ".join(group) for group in filters.listing_terms)
        )
    if filters.excluded_terms:
        parts.append("excluding listings mentioning " + ", ".join(filters.excluded_terms))
    return " and ".join(parts)
