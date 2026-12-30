"""Load saved shopping results and resolve references to displayed products."""

import json
import re

from app.commerce_cards import card_reply, compare_prices, fragrance_reply
from app.commerce_text import normalized, product_keys
from app.portal_shop import price_in_usd
from app.sales_decision import listing_rating
from app.sales_requests import CHEAPER, NUMBER, ORDINALS, PLURAL

ORDINAL_REFERENCE = (
    r"(?:the )?(?:(?:options?|item|product|number)\s*)?(?:#\s*)?"
    r"([1-9][0-9]?|first|second|third|fourth|fifth|last)(?:st|nd|rd|th)?"
)
GARMENT_REFERENCE = r"t[- ]?shirts?|tees?|shirts?|dresses|jeans|tube[ -]?tops?|jackets?"

_TURN_FILTERS = {
    "any": "1=1",
    # A courtesy exchange may interrupt a decision. Never cross a reset,
    # new result set, cart operation or unrelated shopping request.
    "substantive": (
        "(coalesce(json_extract(c.metadata,'$.dialogue_act'),'') NOT IN "
        "('thanks','social','appreciation','check_in') "
        "OR json_extract(c.metadata,'$.shopping_reset')=1)"
    ),
    "batch": "(json_extract(c.metadata,'$.action') IN ('recommend','multi') "
    "OR json_extract(c.metadata,'$.sales_search_result') = 1)",
    "catalog": (
        "((json_extract(c.metadata,'$.action') IN ('recommend','multi') "
        "OR json_extract(c.metadata,'$.sales_search_result') = 1) "
        "AND json_array_length(c.metadata,'$.products') > 0)"
    ),
    "shortlist": "json_extract(c.metadata,'$.sales_shortlist') = 1",
    "reset": "(json_extract(c.metadata,'$.intent.intent')='reset' "
    "OR json_extract(c.metadata,'$.shopping_reset')=1)",
}


def latest_saved(db, conversation_id, kind="any", since=0):
    row = db.execute(
        "SELECT m.id,c.metadata FROM messages m JOIN commerce_turns c ON c.message_id=m.id "
        "WHERE m.conversation_id=? AND m.id>=? AND "
        + _TURN_FILTERS[kind]
        + " ORDER BY m.id DESC LIMIT 1",
        (conversation_id, since),
    ).fetchone()
    return (row["id"], json.loads(row["metadata"])) if row else (None, {})


def product_groups(result):
    if result.get("groups"):
        return result["groups"]
    preferences = result.get("preferences") or {}
    task_id = preferences.get("active_task_id")
    task = next((task for task in preferences.get("tasks", []) if task["id"] == task_id), None)
    return (
        [{**result, "task_id": task_id, "query": task["query"], "products": result["products"]}]
        if task and result.get("products")
        else []
    )


def subject_key(text):
    text = re.sub(r"^(?:(?:all|both)\s+)?(?:(?:the|my|those|these)\s+)?", "", normalized(text))
    text = re.sub(rf"^(?:{NUMBER})\s+", "", text)
    text = re.sub(r"\s+(?:options|products|items|listings|from (?:the |my )?shortlist)$", "", text)
    return tuple(
        word[:-3] + "y" if word.endswith("ies") else word.removesuffix("s") for word in text.split()
    )


def shortlisted_groups(result, counts):
    groups = product_groups(result)
    found = []
    for name, count in counts:
        matches = [
            group for group in groups if subject_key(group.get("query", "")) == subject_key(name)
        ]
        if len(matches) != 1 or matches[0] in [group for group, _ in found]:
            return None
        found.append((matches[0], count))
    return found


def displayed_products(products, sort):
    if sort is None:
        return products
    if sort == "rating-desc":
        ranked = sorted(products, key=lambda item: listing_rating(item) or 0, reverse=True)
        return [{**row, "display_position": i} for i, row in enumerate(ranked, 1)]
    priced = [item for item in products if price_in_usd(item) is not None]
    missing = [item for item in products if price_in_usd(item) is None]
    ordered = sorted(priced, key=price_in_usd, reverse=sort == "price-desc") + missing
    return [{**item, "display_position": index} for index, item in enumerate(ordered, 1)]


def comparison_winners(products, criterion):
    """Return all tied winners or None when any required listing fact is absent."""
    read_fact = price_in_usd if criterion == "price" else listing_rating
    facts = [read_fact(product) for product in products]
    if not facts or any(fact is None for fact in facts):
        return None
    best = min(facts) if criterion == "price" else max(facts)
    return [product for product, fact in zip(products, facts, strict=True) if fact == best]


def single_selection(products, subject, *, focus=None):
    if re.fullmatch(CHEAPER, subject):
        return comparison_winners(products, "price") or []
    if subject in {"it", "this", "that", "this one", "that one"}:
        return [product for product in products if product["product_id"] == focus]
    position = re.fullmatch(
        rf"{ORDINAL_REFERENCE}(?: (?:one|option|item|pair|(?P<garment>{GARMENT_REFERENCE})))?",
        subject,
    )
    if position:
        if position[1] == "last":
            products = products[-1:]
            number = None
        else:
            number = ORDINALS.get(position[1]) or int(position[1])
        return [
            item
            for index, item in enumerate(products, 1)
            if (number is None or (item.get("display_position") or index) == number)
            and (
                not position["garment"]
                or product_keys(position["garment"], storefront_id="clothing")
                & product_keys(item["title"], storefront_id="clothing")
            )
        ]
    return [item for item in products if normalized(item["title"]) == subject]


def select_from_results(snapshot, subject, sort, *, focus=None):
    products = snapshot.get("products", [])
    groups = product_groups(snapshot) or [{"products": products}]
    selected = {}
    for group in groups:
        for item in single_selection(
            displayed_products(group["products"], sort), subject, focus=focus
        ):
            selected[item["product_id"]] = item
    return list(selected.values())


def compare_candidates(snapshot, subject, sort=None, *, focus=None):
    products = snapshot.get("products", [])
    groups = product_groups(snapshot)
    if subject in PLURAL or subject_key(subject) == ("shortlist",):
        return products
    name = subject_key(subject)
    matches = [group for group in groups if subject_key(group.get("query", "")) == name]
    if len(matches) == 1:
        return displayed_products(matches[0]["products"], sort)
    if len(matches) > 1:
        return []

    # Exact listing titles are checked as a pair without splitting titles that contain "and".
    named = [
        [first, second]
        for first in products
        for second in products
        if first["product_id"] != second["product_id"]
        and subject == normalized(f"{first['title']} and {second['title']}")
    ]
    if named:
        return named[0] if len(named) == 1 else []

    scoped = re.fullmatch(r"(.+?)\s+(?:in|for|from)\s+(.+)", subject)
    if scoped:
        subject, scope = scoped.groups()
        groups = [
            group
            for group in groups
            if scope == f"task {group['task_id']}"
            or subject_key(group.get("query", "")) == subject_key(scope)
        ]

    if subject in {"the first two", "first two", "the first two options"}:
        references = ["1", "2"]
    else:
        references = re.split(r"\s+(?:and|with|to|against|versus|vs\.?)\s+", subject)
    if len(references) != 2:
        return []
    if (
        len(groups) <= 1
        and re.fullmatch(ORDINAL_REFERENCE, references[0])
        and (
            ordinal := re.fullmatch(
                rf"({ORDINAL_REFERENCE}) (?:{GARMENT_REFERENCE})", references[1]
            )
        )
    ):
        references[1] = ordinal[1]

    choices = []
    for group in groups or ([{"products": products}] if not scoped else []):
        cards = displayed_products(group["products"], sort)
        pair = [single_selection(cards, reference, focus=focus) for reference in references]
        if all(len(items) == 1 for items in pair):
            first, second = pair[0][0], pair[1][0]
            if first["product_id"] != second["product_id"]:
                choices.append([first, second])
    return choices[0] if len(choices) == 1 else []


def comparison_reply(products):
    positions = [p.get("display_position", i) for i, p in enumerate(products, 1)]
    summary = compare_prices(products, positions)
    ratings = [listing_rating(p) for p in products]
    if len(products) == 2 and all(ratings) and ratings[0] != ratings[1]:
        best = ratings.index(max(ratings))
        count = products[best]["rating"].get("count")
        detail = f" from {count:,} ratings" if count else ""
        summary += f" Option {positions[best]} has the higher customer rating at {ratings[best]:g}/5{detail}."
    return summary + "\n" + card_reply(products, compact=True) + "\nPrices are historical USD."


def decision_reply(products, criterion):
    reply = comparison_reply(products)
    if criterion != "rating":
        return reply
    ratings = [
        f"Option {product.get('display_position') or index} has a listed rating of {rating}/5."
        for index, product in enumerate(products, 1)
        if (rating := listing_rating(product)) is not None
    ]
    if len(ratings) != len(products):
        ratings.append("A rating is missing, so I can’t rank all of these by stars.")
    return reply + "\n" + " ".join(ratings)


def evidence_comparison(products, criterion, operation=None):
    reply = comparison_reply(products)
    if criterion == "gentler":
        reply += "\n" + fragrance_reply(products, "Which options are fragrance-free?")
    verb = "save" if operation == "save" else "add"
    reply += f"\nI can’t verify which is {criterion} from these listings."
    return reply + f" Which option should I {verb}?" if operation else reply
