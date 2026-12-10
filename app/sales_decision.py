"""Parse a comparison, decision and optional basket action from explicit clauses."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class SalesDecision:
    subject: str
    criterion: str
    operation: Literal["compare", "add", "save"] = "compare"


PRICE = (
    r"(?:is (?:cheaper|less expensive|lower[- ]priced)|costs less|has the (?:lower|lowest) price)"
)
RATING = r"(?:is (?:better|higher)[- ]rated|has the (?:higher|highest|better) (?:star )?rating)"
CRITERION = rf"(?P<price>{PRICE})|(?P<rating>{RATING})|is (?P<judgment>gentler|lighter|better)"


def parse_sales_decision(text):
    # The full request must be understood before an operation may be performed.
    # Clauses with unsupported conditions or a different action fall through.
    match = (
        re.fullmatch(
            rf"(?:(?:between|of) (?P<subject>.+?),? (?:tell me )?which(?: one)?|"
            r"(?:tell me |show me )?which(?: one)? of (?P<which_subject>.+?)) "
            rf"(?:{CRITERION})"
            r"(?:[,;?]? (?:and |then |and then )(?P<verb>add|put|save|wishlist) "
            r"(?:it|that one|the winner)(?: (?:in|into|to) (?:my |the )?(?P<destination>cart|basket|wishlist))?)?",
            text,
        )
        or re.fullmatch(
            r"(?P<verb>add|put|save|wishlist) whichever of (?P<subject>.+?) "
            rf"(?:{CRITERION})"
            r"(?: (?:in|into|to) (?:my |the )?(?P<destination>cart|basket|wishlist))?",
            text,
        )
        or re.fullmatch(
            r"compare (?P<subject>.+?)[,;]? (?:and |then |and then )"
            r"(?P<verb>add|put|save|wishlist) whichever "
            rf"(?:{CRITERION})(?: (?:in|into|to) (?:my |the )?(?P<destination>cart|basket|wishlist))?",
            text,
        )
    )
    if not match:
        return None
    verb = match["verb"]
    operation = "compare" if not verb else "save" if verb in {"save", "wishlist"} else "add"
    destination = match["destination"]
    if destination and (destination == "wishlist") != (operation == "save"):
        return None
    return SalesDecision(
        match["subject"] or match.groupdict().get("which_subject"),
        "price" if match["price"] else "rating" if match["rating"] else match["judgment"],
        operation,
    )


def listing_rating(product):
    rating = product.get("rating")
    average = rating.get("average") if isinstance(rating, dict) else None
    if type(average) not in {float, int} or not 0 < average <= 5:
        return None
    return Decimal(str(average))
