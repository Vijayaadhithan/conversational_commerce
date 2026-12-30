"""Interpret literal minimums for the catalog's historical star ratings."""

import re
from decimal import Decimal

from app.commerce_text import negated, normalized

MINIMUM_RATING = re.compile(
    r"\b(?:ratings?\s+(?:of\s+)?(?P<rating>[0-5](?:\.\d{1,2})?)\s*(?:stars?\s*)?(?:or\s+(?:higher|above|more)|\+)"
    r"|(?:ratings?\s+(?:of\s+)?)?at least\s+(?P<stars>[0-5](?:\.\d{1,2})?)\s*(?:stars?|average\s+rating)"
    r"|ratings?\s+(?:of\s+)?at least\s+(?P<average>[0-5](?:\.\d{1,2})?))(?!\w|\.\d)",
)
STAR_BADGE = re.compile(
    r"(?<!\.)\b(?P<badge>[0-5](?:\.\d{1,2})?)(?:[ -]star\b|\+\s*stars?\b)",
)
MINIMUM_RATING_COUNT = re.compile(
    r"\b(?:at least|minimum(?: of)?)\s+(?P<count>\d{1,9})\s+(?:customer\s+)?(?P<kind>ratings?|(?:written\s+)?reviews?)\b",
)


def _star_badge(text):
    for match in STAR_BADGE.finditer(text):
        prefix = text[: match.start()]
        suffix = text[match.end() :]
        if (
            not negated(match[0], text)
            and not re.search(
                r"(?:[-–—]\s*|\b(?:under|below|less than|at most|over|above|between|up to)\s+|\d\s+(?:to|and)\s+)$",
                prefix,
            )
            and not re.match(r"\s*(?:or\s+(?:lower|below|less)|max|maximum)\b", suffix)
        ):
            return match
    return None


def rating_requirements(message):
    text = normalized(message)
    minimum = next(
        (match for match in MINIMUM_RATING.finditer(text) if not negated(match[0], text)), None
    )
    badge = None if minimum else _star_badge(text)
    counts = [match for match in MINIMUM_RATING_COUNT.finditer(text) if not negated(match[0], text)]
    filters, evidence = {}, []
    chosen = minimum or badge
    if chosen:
        raw = chosen["badge"] if badge else chosen["rating"] or chosen["stars"] or chosen["average"]
        if (value := Decimal(raw)) <= 5:
            filters["min_rating"] = value
            evidence.append(chosen[0])
    reviews = None
    for count in counts:
        if count["kind"].startswith("rating"):
            filters["min_rating_count"] = max(
                int(count["count"]), filters.get("min_rating_count", 0)
            )
        elif reviews is None or int(count["count"]) > int(reviews["count"]):
            reviews = count
        evidence.append(count[0])
    return filters, evidence, reviews
