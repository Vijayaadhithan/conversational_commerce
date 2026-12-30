"""Text for validated shopping conversations."""

import re
import unicodedata
from decimal import Decimal

from app.commerce_taxonomy import FAMILIES


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def evidence_ok(quote, message):
    return bool(quote.strip()) and normalized(quote) in normalized(message)


def negated(value, message):
    text, value = (
        normalized(message).replace("-", " "),
        re.escape(normalized(value).replace("-", " ")),
    )
    return bool(
        re.search(
            r"\b(?:not|no|without|avoid|exclude|except|rather than|don.t want|do not want|don.t need|do not need)\s+(?:any\s+|a\s+|an\s+)?"
            + value
            + r"\b",
            text,
        )
        or re.search(value + r"(?: is)? (?:not required|not wanted|not necessary)\b", text)
    )


ONES = dict(
    zip(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(),
        range(20),
    )
)


TENS = dict(
    zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10))
)


def number_text(text):
    text = normalized(text)
    words = {**ONES, **TENS, "one hundred": 100, "a hundred": 100}
    words.update(
        {
            f"{ten} {one}": base + amount
            for ten, base in TENS.items()
            for one, amount in ONES.items()
            if 0 < amount < 10
        }
    )
    pattern = (
        r"\b(?:" + "|".join(re.escape(key) for key in sorted(words, key=len, reverse=True)) + r")\b"
    )
    text = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", text)
    return re.sub(pattern, lambda match: str(words[match.group()]), text)


def amounts(text):
    return {
        Decimal(value)
        for value in re.findall(
            r"(?<![\w.])[+-]?\d+(?:\.\d{1,2})?(?!\w|\.\d|,\d)", number_text(text)
        )
    }


FOREIGN_CURRENCY = r"(?:₹|€|£|\b(?:INR|EUR|GBP|CAD|AUD|JPY|CNY|SGD|rupees)\b|\bRs\.?\s*\d)"
MATERIAL_FREE_TERM = r"(?:parabens?|sulphates?|sulfates?)[ -]free"
PURE_FABRIC = (
    r"100\s*%\s*(?:cotton|polyester|linen|wool|silk|nylon|rayon|viscose|acrylic|elastane)\b"
)
CLOTHING_COLOR = r"black|blue|white|red|green|yellow|pink|brown|orange|purple|gray|grey|beige|navy"
REPEATED_PRODUCTS = re.compile(
    r"\b(?:don['’]?t|do not|never)\s+(?:(?:show|suggest|recommend)(?: me)?\s+"
    r"(?:the same|anything (?:i|we)(?:'ve| have)? (?:already )?(?:seen|saw))|repeat)\b",
    re.I,
)


def unseen_products_requested(message):
    return bool(
        REPEATED_PRODUCTS.search(message)
        or re.search(r"\b(?:unseen|fresh|new)\s+(?:stock|options|products)\b", message, re.I)
    )


def product_mentions(text):
    matches = []
    for family, (_, terms) in FAMILIES.items():
        for term in terms:
            suffix = r"\w*" if term in {"moisturi", "accessor"} else r"(?:s|es)?\b"
            for match in re.finditer(r"\b" + re.escape(term) + suffix, text, re.I):
                matches.append((match.start(), match.end(), family, match.group()))
    # Prefer 'makeup brush' to the overlapping 'makeup', for example.
    selected = []
    for item in sorted(matches, key=lambda item: (-(item[1] - item[0]), item[0])):
        if not any(item[0] < other[1] and other[0] < item[1] for other in selected):
            selected.append(item)
    return sorted(selected)


def matching_families(text):
    return list(dict.fromkeys(item[2] for item in product_mentions(text)))


def product_keys(text, *, storefront_id=None):
    from app.search_normalization import normalize_search

    text = normalize_search(text, storefront_id=storefront_id)
    return {normalized(item[3]).rstrip("s") for item in product_mentions(text)}


_GARMENT_GROUPS = {
    term.rstrip("s"): group
    for group, aliases in {
        "shirt": ("shirt", "t-shirt", "tee", "blouse"),
        "pants": ("pants", "leggings", "trouser", "jeans"),
        "jacket": ("coat", "jacket", "blazer"),
        "skirt": ("skirt",),
        "dress": ("dress", "dresses"),
        "shorts": ("shorts",),
        "socks": ("socks",),
        "saree": ("saree", "sari"),
        "sweater": ("sweater", "hoodie"),
    }.items()
    for term in aliases
}


def garment_mismatch(message, products):
    """Reject a conflicting named garment even within the same apparel family."""

    def kinds(text):
        keys = product_keys(text, storefront_id="clothing")
        return {_GARMENT_GROUPS[k] for k in keys if k in _GARMENT_GROUPS}

    expected = kinds(message)
    return len(expected) == 1 and any(
        (actual := kinds(row["title"])) and actual.isdisjoint(expected) for row in products
    )


def task_matches(task, message):
    scope = task.filters.storefront_id or ("clothing" if task.filters.family == "apparel" else None)
    return bool(
        task.query
        and (
            normalized(task.query) in normalized(message)
            or product_keys(task.query, storefront_id=scope)
            & product_keys(message, storefront_id=scope)
        )
    )


def budget_text(message):
    """Exclude explicitly non-price quantities before interpreting numeric budgets.

    Bare budget replies remain supported, but ratings, sizes and measurements
    must never silently become dollar constraints.
    """
    text = number_text(message)
    number = r"\d+(?:\.\d+)?"
    value = number + rf"(?:\s*(?:to|and|[-–—])\s*{number})?"
    units = (
        r"(?:customer\s+)?(?:ratings?|reviews?)|(?:[-+]\s*)?stars?|percent|%|ml|milliliters?|"
        r"liters?|litres?|ounces?|oz|grams?|kg|kilograms?|pounds?|lbs?|inches?|cm|"
        r"centimeters?|mm|hours?|days?|years?|months?|options?|products?|items?"
    )

    def mask_quantity(match):
        # "$20 products" describes a price; "20 products" describes a count.
        prefix = text[: match.start()].rstrip()
        return match.group() if prefix.endswith("$") or re.search(r"\busd$", prefix) else " "

    text = re.sub(rf"\b{value}\s*(?:{units})(?!\w)", mask_quantity, text)
    comparator = r"(?:(?:is|of)\s+)?(?:(?:above|over|under|below|at least|at most|between|more than|less than)\s+)?"
    return re.sub(
        rf"\b(?:ratings?|rated|review count|spf|size|heel height|weight|volume|ages?)\s+"
        rf"{comparator}{value}(?!\w|\.\d)",
        " ",
        text,
    )


_US_PRICE = r"(?:usd\s*|\$\s*)?(\d{1,7}(?:\.\d{1,2})?)(?:\s*(?:usd|dollars?))?"
PRICE_RANGE = re.compile(rf"\bfrom\s+{_US_PRICE}\s+to\s+{_US_PRICE}(?!\w|\.\d)", re.I)
DOLLAR_RANGE = re.compile(
    r"(?:\bbetween\s+|\bfrom\s+)?\$\s*(\d{1,7}(?:\.\d{1,2})?)(?:\s+(?:to|and)\s+\$|\s*[-–—]\s*\$?)\s*(\d{1,7}(?:\.\d{1,2})?)(?!\w|\.\d)",
    re.I,
)
NO_PRICE = re.compile(
    r"\b(?:(?:(?:i\s+)?(?:don['’]?t|do not)\s+have\s+(?:any |a )?|no |without (?:any |a )?)"
    r"(?:price (?:constraints?|restrictions?|limits?|caps?|filters?)|budget(?: (?:constraints?|restrictions?|limits?|filters?))?)"
    r"|(?:remove|clear|drop|delete) (?:the |my )?(?:price (?:limit|cap|filter|range|constraints?|restrictions?)|budget(?: (?:limit|filter|range|constraints?|restrictions?))?)"
    r"|any price(?: is (?:fine|ok|okay))?)\b",
    re.I,
)


def budget_overrides(message):
    text = budget_text(message)
    number = r"\$?\s*(\d+(?:\.\d{1,2})?)(?!\d|\.\d|,\d)"
    result = {}
    for pattern, key, step in [
        (r"(?:under|below|less than)\s*" + number, "max_price", Decimal("-0.01")),
        (
            r"(?:up to|at most|maximum(?: budget)?(?: is)?|max(?: budget)?(?: is)?|budget(?: is| of)?)\s*"
            + number,
            "max_price",
            Decimal(0),
        ),
        (r"(?:at least|minimum(?: is)?)\s*" + number, "min_price", Decimal(0)),
        (r"(?:over|above|more than)\s*" + number, "min_price", Decimal("0.01")),
    ]:
        matches = [
            match
            for match in re.finditer(r"\b" + pattern, text)
            if not re.search(
                r"\b(?:not|never|don['’]?t|do not|no longer)\s+$", text[: match.start()]
            )
        ]
        if matches:
            computed = Decimal(matches[-1].group(1)) + step
            if computed >= 0:
                result[key] = str(computed)
    match = re.search(r"between\s*" + number + r"\s*and\s*" + number, text)
    if match:
        result.update(min_price=match.group(1), max_price=match.group(2))
    if span := PRICE_RANGE.search(text):
        if re.search(r"\$|usd|dollars?", span[0]) and not re.search(FOREIGN_CURRENCY, text, re.I):
            result.update(min_price=span[1], max_price=span[2])
    if span := DOLLAR_RANGE.fullmatch(text.strip(" .?!")):
        if " to " in span[0] or re.search(r"[-–—]", span[0]):
            result.update(min_price=span[1], max_price=span[2])
    return result


def bundle_request(text):
    """Recognize a named kit followed by a literal list of required products."""
    match = re.fullmatch(
        r"\s*(?:(?:please |i (?:want|need) |show me |find(?: me)? |recommend |suggest |looking for )+)?"
        r"(?:(?:a|an|the) )?(?P<goal>[\w -]+?\b(?:kit|set|bundle))\s+"
        r"(?:with|including|containing|that includes)\s+(?P<contents>.+?)"
        r"(?:\s+(?:under|below|up to|at most|less than)\s*\$?\s*\d+(?:\.\d{1,2})?(?:\s+USD)?)?[.!?]?\s*",
        text,
        re.I,
    )
    if (
        not match
        or len(matching_families(match["goal"])) != 1
        or re.search(r"\b(?:not|no|without|compare|does|is|are|which)\b", match["goal"], re.I)
    ):
        return None
    contents = match["contents"]
    items = re.split(r"\s*,\s*(?:and\s+)?|\s+(?:and|&)\s+", contents, flags=re.I)
    components = [re.sub(r"^(?:a|an|the)\s+", "", item, flags=re.I) for item in items]
    if not 2 <= len(components) <= 5 or any(
        not any(term.casefold() == item.casefold() for _, _, _, term in product_mentions(item))
        for item in components
    ):
        return None
    return match["goal"], contents, components


def can_clear(field, quote):
    quote = normalized(quote).replace("-", " ")
    if re.search(
        r"\b(?:don['’]?t|do not|never) (?:remove|ignore|drop|forget|clear|delete)",
        quote,
    ):
        return False
    if field in {"min_price", "max_price"} and NO_PRICE.fullmatch(quote):
        return True
    aliases = {
        "query": r"search|product|start over",
        "need": r"need|skin|hair|concern",
        "recipient": r"recipient|who|person",
        "domain": r"category|domain",
        "family": r"category|type|family",
        "brand": r"brand",
        "min_price": r"budget|price|minimum",
        "max_price": r"budget|price|maximum",
        "min_rating": r"rating|stars?",
        "min_rating_count": r"ratings?|reviews?",
        "attribute.color": r"colou?r",
        "attribute.material": r"material|fabric",
        "unsupported": r"requirement|constraint|that|stock|delivery|allergy|safe|currency",
    }
    if field == "attribute.color" and re.fullmatch(r"any colour(?: is (?:fine|ok|okay))?", quote):
        return True
    target = aliases.get(field, re.escape(field.removeprefix("attribute.").replace("_", " ")))
    return bool(
        re.search(target, quote)
        and re.search(
            r"any|remove|clear|delete|ignore|drop|forget|no longer|not required|not necessary|no preference|doesn.t matter|don.t (?:care|need|require)|without|no budget",
            quote,
        )
    )


ORDINAL_POSITION = {
    word: position
    for position, word in enumerate(
        (
            "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
            "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth"
        ).split(),
        start=1,
    )
}
REFERENCE_LABEL = r"(?:options?|products?|items?|choices?|numbers?)"
REFERENCE_NUMBER = r"[0-9]{1,4}(?:st|nd|rd|th)?"
PRODUCT_REFERENCE = (
    rf"(?:{REFERENCE_LABEL}\s*#?\s*)?(?:{REFERENCE_NUMBER}|{'|'.join(ORDINAL_POSITION)})"
    rf"(?:\s+(?:one|option|product|item))?|last (?:one|option|product|item)|amazon:[a-z0-9]{{10}}"
)


def referenced_product_ids(message):
    return list(
        dict.fromkeys(
            "amazon:" + match.upper()
            for match in re.findall(r"\bamazon:([a-z0-9]{10})\b", message, re.I)
        )
    )


def reference_positions(message, count):
    text = re.sub(
        r"\b(?:task\s+\d+|(?:us|uk|eu)(?:\s+size)?\s+\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:usd|dollars?))\b|\$\s*\d+(?:\.\d+)?",
        "",
        normalized(message),
    )
    values = []
    connectors = r"and|vs\.?|with" if re.match(r"\s*compare\b", text) else r"and|vs\.?"
    for match in re.finditer(
        rf"\bfirst\s+(?P<first>\d{{1,4}}|{'|'.join(ONES)})\b"
        rf"|\b(?P<ordinal>{'|'.join(ORDINAL_POSITION)})\b"
        r"|\b(?P<last>last (?:one|option|product|item))\b"
        rf"|\b{REFERENCE_LABEL}\s*#?\s*(?P<labelled>\d{{1,4}})(?:st|nd|rd|th)?\b"
        r"|\b(?P<numeric_ordinal>\d{1,4})(?:st|nd|rd|th)\b"
        r"|(?<=\s)#(?P<marked>\d{1,4})\b"
        rf"|\b(?:compare|about|between|like|prefer|dislike|{connectors})\s+(?:the\s+)?(?P<bare>\d{{1,4}})(?!\d|\.\d|%|-)\b",
        text,
    ):
        if word := match["first"]:
            end = ONES[word] if word in ONES else int(word)
            values.extend(range(1, end + 1) if 1 <= end <= count else [end])
        elif word := match["ordinal"]:
            values.append(ORDINAL_POSITION[word])
        elif match["last"]:
            values.append(count)
        else:
            values.append(
                int(
                    next(
                        value
                        for value in (
                            match["labelled"],
                            match["numeric_ordinal"],
                            match["marked"],
                            match["bare"],
                        )
                        if value is not None
                    )
                )
            )
    return list(dict.fromkeys(values))


def requested_product_count(message):
    """Read a result count independently of prices, sizes, pack sizes and card references."""
    text = number_text(message)
    for match in re.finditer(
        r"(?<![\w$€£₹.])([1-9]\d{0,3})(?!\d|\.\d|\s*%)",
        text,
    ):
        before, after = text[: match.start()], text[match.end() :]
        if re.search(
            r"(?:[$€£₹]|\b(?:us|uk|eu|size|task|option|product|item|number)\s+)\s*$", before
        ) or re.match(
            r"\s+(?:ml|oz|mg|cm|mm|kg|usd|dollars?|pack|liters?|percent|inches?|years?|months?)\b",
            after,
        ):
            continue
        quantity_suffix = re.match(
            r"\s+(?:(?:more|matching|cheaper|cheapest|similar|different|other|new)\s+)*(?:options?|choices?|results?|recommendations?|products?)\b|\s+more(?:[.!?]|$)",
            after,
        )
        explicit_request = re.search(
            r"(?:^|\b)(?:(?:show|find|give|send|recommend|suggest)(?: me)?|(?:can|could|may) i (?:get|see|have)|list|want|need|top|next|another|just|only)\s+(?:(?:just|only|the|top|best|at least|up to)\s+)*$",
            before,
        )
        if quantity_suffix or (
            (explicit_request or not before and after.strip(" .!?"))
            and (
                not after.strip(" .!?")
                or re.match(r"\s+", after)
                and product_mentions(after)
                or re.match(r"\s+(?:more|only|please)\b", after)
            )
        ):
            return int(match[1])
    return None
