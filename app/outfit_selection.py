"""Interpret outfit requests and rank compatible pieces within a total budget."""

import re
from decimal import Decimal
from itertools import product

from app.commerce_text import CLOTHING_COLOR, product_keys, product_mentions
from app.portal_shop import price_in_usd

BUDGET = re.compile(
    r"(?:,? (?:with )?(?:a )?(?:total (?:budget (?:of |is )?)?|combined budget (?:of |is )?)|[.,]? (?:my )?(?:total )?budget (?:of |is )?)?(?P<limit>under|below|up to|at most|within)? *\$ *(?P<amount>\d{1,6}(?:\.\d{1,2})?)(?: (?:in )?(?:total|combined|altogether|together|overall|for (?:both|everything|all)))?$"
)
OCCASIONS = r"interview|work|office|wedding|date|dinner|party|summer|college|everyday wear"
PREFIX = r"(?:(?:please|i need|i want|show me|find me|find|recommend|suggest|put together|help me find|i'm looking for|i would like) )*"
SAVE = re.compile(
    r"(?:please )?(?:save|wishlist) (?:this (?:outfit|combination|set|bundle)|the (?:outfit|combination|set|bundle)|those (?:two|three)|them both|both)(?: to my wishlist)?"
)
SUPPORTED = r"shirts?|t[ -]shirts?|blouses?|blazers?|pants|trousers|jeans|skirts?|dress(?:es)?|jackets?|hoodies?|sweaters?|sneakers?|shoes?|boots?|sandals?|loafers?|socks?|bags?|handbags?|necklaces?|earrings?|bracelets?|watches|watch|belts?|wallets?|shampoos?|conditioners?|moisturizers?|lipsticks?"
STYLE = {
    "interview": "professional office dress formal",
    "office": "professional business",
    "work": "smart casual",
    "date": "smart casual",
    "dinner": "smart casual",
    "wedding": "elegant formal",
    "summer": "linen lightweight",
    "party": "party",
    "college": "casual",
    "everyday wear": "casual everyday",
}


def parse_combination(text):
    if not re.search(
        r"\b(?:total|combined|altogether|together|overall|for both|for everything|for all)\b", text
    ):
        return None
    match = BUDGET.search(text)
    if not match or Decimal(match["amount"]) <= 0:
        return None
    brief = text[: match.start()].strip(" .,").removesuffix(" for")
    occasion = re.search(rf" for (?:my |a |an )?({OCCASIONS})$", brief)
    if occasion:
        brief = brief[: occasion.start()]
    brief = re.sub(r"^(?:which|what) ", "", brief)
    brief = re.sub(r" (?:together|combined|altogether)(?: are| would be| come to)?$", "", brief)
    brief = re.sub("^" + PREFIX, "", brief)
    department = re.match(r"(?:a |an )?(men['’]?s|women['’]?s) ", brief)
    if department:
        brief = brief[department.end() :]
    names = re.split(r"(?:,? (?:and|plus|&) |, *)", brief)
    names = [re.sub("^an? ", "", name) for name in names]
    if not 2 <= len(names) <= 4 or len(set(names)) != len(names):
        return None
    if any(not re.fullmatch(SUPPORTED, name) or len(product_mentions(name)) != 1 for name in names):
        return None
    return {
        "names": names,
        "budget": match["amount"],
        "strict": match["limit"] in {"under", "below"},
        "occasion": occasion[1] if occasion else "",
        "department": ("mens" if department[1].startswith("men") else "womens")
        if department
        else "",
    }


def viable(row):
    quality = row.get("listing_quality", {})
    return (
        price_in_usd(row) is not None
        and (row.get("demo_inventory") or {}).get("quantity", 0) > 0
        and not quality.get("contradicted_concerns")
        and not quality.get("feedback_conflicts")
        and not quality.get("cautions")
    )


# The word "dress" also occurs in tactical uniforms and black-tie listings.
WORK_CONFLICT = re.compile(
    r"\b(tactical|camo|camouflage|tuxedo|satin stripe|military|uniform|security|joggers?|gym|athletic wear|sportswear|sweat[ -]?pants?|french terry|lounge[ -]?pants?|track[ -]?pants?|workout|skate(?:board)? shoes?|punk|athletic shoes?|running shoes?|airsoft|painter|combat|costumes?|pajamas?|beach|swim|cufflinks?|tie clips?|food service|motorcycle|aloha|motorsports?)\b",
    re.I,
)
WORK_DETAILS = (
    (r"dress[ -]pants", "dress pants"),
    (r"oxford", "Oxford styling"),
    (r"dress[ -]shirts?", "a dress shirt"),
    (r"button[ -]down", "a button-down"),
    (r"tailored", "a tailored cut"),
    (r"chinos?|khaki", "chinos or khakis"),
    (r"loafers?", "loafers"),
    (r"dress[ -]shoes?", "dress shoes"),
)


def work_detail(row):
    for rank, (pattern, detail) in enumerate(WORK_DETAILS):
        if re.search(rf"\b(?:{pattern})\b", row["title"], re.I):
            return rank, detail
    return len(WORK_DETAILS), ""


def work_options(pool):
    return sorted(
        (row for row in pool if not WORK_CONFLICT.search(row["title"])),
        key=lambda row: work_detail(row)[0],
    )


def department(row):
    """Only use a collection when there is one clear label."""
    label = ((row.get("attributes") or {}).get("department") or {}).get("value", "")
    words = str(label) + " " + row.get("title", "")
    groups = {
        group
        for group, pattern in (
            ("mens", r"\bmen(?:['’]?s)?\b"),
            ("womens", r"\bwomen(?:['’]?s)?\b"),
            ("boys", r"\bboys?\b"),
            ("girls", r"\bgirls?\b"),
        )
        if re.search(pattern, words, re.I)
    }
    if len(groups) > 1:
        # "Women & Girls" must not act as a wildcard in a men's outfit.
        return "mixed"
    return next(iter(groups), None)


def choose(pools, cap):
    """Bounded exact combination search. Prefer stronger ranks, then smaller totals."""
    best = None
    labels = {row["product_id"]: department(row) for pool in pools for row in pool}
    for picks in product(*(enumerate(pool[:12]) for pool in pools)):
        rows = [row for _, row in picks]
        if len({r["product_id"] for r in rows}) != len(rows):
            continue
        selected = {labels[r["product_id"]] for r in rows} - {None}
        if "mixed" in selected or len(selected) > 1:
            continue
        total = sum(price_in_usd(row) for row in rows)
        if total <= cap:
            candidate = (sum(index for index, _ in picks), total, rows)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
    return best


SWAP = re.compile(
    rf"(?:(?:can|could) (?:we|you) |please )?(?:just |only )?(?:swap|replace|change|switch) (?:only |just )?(?:the |my )?"
    rf"(?P<item>{SUPPORTED}) (?:for|with|to) (?:a |an |some )?(?P<color>{CLOTHING_COLOR})(?: ones?| (?P=item))?"
    r"(?:[?.!, ]+keep (?:the )?(?P<keep>[\w ,]+))?"
)


def matching_tasks(state, name, scope):
    if state.storefront_id != scope:
        return []
    keys = product_keys(name)
    return [task for task in state.tasks if keys & product_keys(task.query)]


def work_outfit(text):
    """Read an occasion, goal and one optional total, irrespective of clause order."""
    if not re.search(r"\b(?:first day|start(?:ing)? (?:a |my )?new (?:job|role))\b", text):
        return None
    if not re.search(r"\b(?:work|office|job|role)\b", text):
        return None
    if not re.search(
        r"\b(?:outfit|what to wear|clothes|something to wear|everything|look)\b", text
    ):
        return None
    price = list(
        re.finditer(
            r"(?:(under|below|less than|up to|at most|within) )?\$(\d{1,6}(?:\.\d\d?)?)(?![\d.,]\d)",
            text,
        )
    )
    if len(price) > 1 or (price and not 0 < Decimal(price[0][2]) <= 999999):
        return None
    # Decline incomplete parsing rather than losing a size, a recipient or other conditions.
    remainder = text if not price else text[: price[0].start()] + " " + text[price[0].end() :]
    if re.search(r"\b(?:not|don't want|without|except|no|avoid|each|per)\b", remainder):
        return None
    filler = set(
        "i i'm im i’ve i've my me a the an at for to of on is in and with it can could you help please need want have got starting start new job role work office first day tomorrow next week outfit everything full something wear what clothes look pick choose find put together get dress suggest recommend spend budget total altogether overall max maximum only just keep around today don't know should do some".split()
    )
    if set(re.findall(r"[\w'$]+", remainder)) - filler:
        return None
    if not price:
        return (text, None, None, None)
    return (
        text,
        None,
        "under" if price[0][1] in {"under", "below", "less than"} else "up to",
        price[0][2],
    )
