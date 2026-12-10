"""Resolve a shopper's shortlist, comparison, and cart actions against saved product IDs."""

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Literal

import psycopg
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.api_models import ChatRequest
from app.catalog import CatalogError
from app.commerce_errors import IntentError
from app.commerce_models import IntentPlan, preference_view, shopping_state_for
from app.commerce_replies import card_reply, compare_prices, fragrance_reply
from app.commerce_storefront import handle_storefront_turn
from app.demo_inventory import normalize_demo_size
from app.portal_shop import (
    PRODUCT_ID,
    SKU,
    ShopItemChange,
    allowed_sections,
    load_shop_products,
    owned_shop_chat,
    price_in_usd,
    product_variants,
)
from app.portal_shop_chat import (
    MAX_TURN_ITEMS,
    ShopChatRequest,
    apply_chat_item_changes,
    required_variants,
    saved_turn,
    select_items,
    store_reply,
)
from app.request_runtime import check_deadline
from app.sales_decision import listing_rating, parse_sales_decision

ProductID = Annotated[str, Field(pattern=PRODUCT_ID)]
VariantSKU = Annotated[str, Field(pattern=SKU)]


class CartVariantSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: int = Field(strict=True, ge=1)
    choices: dict[ProductID, VariantSKU] = Field(min_length=1, max_length=MAX_TURN_ITEMS)


class SalesMessage(ChatRequest):
    # Preserve existing request hashes for retries created before variants were introduced.
    cart_variants: CartVariantSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sales_result_sort: Literal["price-asc", "price-desc"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


@dataclass(frozen=True)
class SalesAction:
    kind: Literal[
        "shortlist",
        "compare",
        "add",
        "compare_and_add",
        "compare_and_save",
        "save_compared",
        "find_and_compare",
        "remove_priciest",
        "variant",
        "cancel",
    ]
    subject: str = ""
    counts: tuple[tuple[str, int], ...] = ()
    criterion: str = "price"
    position: int = 0
    size: str = ""


NUMBERS = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
NUMBERS.update({"a": 1, "an": 1, "couple": 2})
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
NUMBER = "|".join([r"[0-9]{1,3}", *NUMBERS])
COUNTED = rf"(?P<count>{NUMBER})\s+(?:(?:(?:products?|options?|items?)\s+)?(?:from|of|for)\s+)?(?P<name>.+)"
PLURAL = {"them", "these", "those", "both", "all", "these options", "those products", "the two"}
CHEAPER = (
    r"(?:the )?(?:cheaper|less expensive|lower[- ]priced|lowest[- ]priced|cheapest)"
    r"(?: (?:one|option|item|pair))?|(?:whichever|whatever) (?:one )?(?:is|costs) (?:cheaper|less)"
)
SIZE = r"(?:xxs|xs|s|m|l|xl|[23]xl|xxl|xxxl|small|medium|large|extra (?:small|large)|(?:(?:us|uk|eu) )?\d{1,2}(?:\.5)?)"
ADD_CART = re.compile(
    r"^(?:add|put|place)\s+(.+?)\s+(?:to|in|into)\s+(?:(?:my|the|teh)\s+)?"
    r"(?:shopping\s+)?(?:cart|car)$"
)
CATALOG_RESULT = (
    "(json_extract(c.metadata,'$.action') IN ('recommend','multi') "
    "OR json_extract(c.metadata,'$.sales_search_result') = 1)"
)
SHORTLIST_RESULT = "json_extract(c.metadata,'$.sales_shortlist') = 1"


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def sales_action(message, has_variant_selection):
    if has_variant_selection:
        return SalesAction("variant")
    text = normalized(message).strip(" .!?")
    text = re.sub(r"^(?:(?:please|can you|could you|would you)\s*[, ]\s*)+", "", text)
    text = re.sub(r"\s*,?\s+please$", "", text)
    # A compiled conditional add is safe because the executor checks demo stock.
    conditional = re.search(r",? if (?:it(?:'s| is) )?(?:available|in stock)$", text)
    if conditional:
        text = text[: conditional.start()]
    size = ""
    if match := re.fullmatch(rf"(.+) (?:in|with) size ({SIZE})(.*)", text):
        before, candidate, after = match.groups()
        if not after or re.fullmatch(
            r" (?:to|in|into) (?:my |the )?(?:shopping )?(?:cart|basket)", after
        ):
            size = candidate
            text = before + after
    decision = parse_sales_decision(text)
    if decision:
        if conditional and decision.operation != "add":
            return None
        if size and decision.operation != "add":
            return None
        kind = {
            "compare": "compare",
            "add": "compare_and_add",
            "save": "compare_and_save",
        }[decision.operation]
        return SalesAction(kind, decision.subject, criterion=decision.criterion, size=size)
    if conditional:
        return None
    if text in {"cancel", "cancel that", "cancel the cart request", "never mind", "nevermind"}:
        return SalesAction("cancel")
    if match := re.fullmatch(
        r"(?:show|find|give)(?: me)? (?:a |an )?cheaper (.{1,80}?),?\s+"
        r"(?:and )?compare (?:it|that) (?:with|to|against) (?:the )?"
        r"(?:option ([1-9][0-9]?)|(first|second|third|fourth|fifth)(?: one| option)?),?\s+"
        r"(?:and|then) (?:save|wishlist) whichever is (gentler|lighter|better)",
        text,
    ):
        return SalesAction(
            "find_and_compare",
            match[1],
            criterion=match[4],
            position=int(match[2]) if match[2] else ORDINALS[match[3]],
        )
    combined = re.fullmatch(
        r"compare\s+(.+?)(?:,?\s+(?:and|then))\s+(add|put|save|wishlist)\s+"
        rf"(?:({CHEAPER})"
        r"|whichever\s+is\s+(gentler|lighter|better))"
        r"(?:\s+(?:to|in)\s+(?:(?:my|the)\s+)?(?P<destination>cart|wishlist))?",
        text,
    )
    if combined:
        saving = combined[2] in {"save", "wishlist"}
        if combined["destination"] and combined["destination"] != (
            "wishlist" if saving else "cart"
        ):
            return None
        if size and saving:
            return None
        return SalesAction(
            "compare_and_save" if saving else "compare_and_add",
            combined[1],
            criterion=combined[4] or "price",
            size=size,
        )
    if re.fullmatch(
        r"(?:actually\s*,?\s+)?(?:remove|take out)\s+(?:the\s+)?"
        r"(?:most expensive|more expensive|expensive|priciest|highest[- ]priced)"
        r"\s+(?:one|option|item)\s+(?:from|of)\s+(?:(?:my|the)\s+)?(?:shopping\s+)?cart",
        text,
    ):
        return SalesAction("remove_priciest")
    if match := re.fullmatch(r"(?:save|wishlist) (.+?)(?: to (?:(?:my|the) )?wishlist)?", text):
        return SalesAction("save_compared", match[1])
    if not size and (
        match := re.fullmatch(
            r"(?:compare|show (?:me )?the difference between|what(?:'s| is) the difference between)"
            r"\s+(.+)",
            text,
        )
    ):
        return SalesAction("compare", re.sub(r"\s+(?:side[- ]by[- ]side|for me)$", "", match[1]))
    if match := re.fullmatch(r"how do (.+) compare", text):
        return SalesAction("compare", match[1])
    if match := ADD_CART.fullmatch(text):
        return SalesAction("add", match[1], size=size)
    if match := re.fullmatch(r"(?:add|put)\s+(.+)", text):
        if size or re.fullmatch(CHEAPER, match[1]):
            return SalesAction("add", match[1], size=size)
    if match := re.fullmatch(r"(?:add|put)\s+(them|both|these|those|all of them)", text):
        return SalesAction("add", "them" if match[1] == "all of them" else match[1])
    if match := re.fullmatch(
        rf"(?:add|put)\s+((?:all\s+)?(?:(?:{NUMBER})\s+)?(?:from\s+)?(?:my |the )?shortlist)",
        text,
    ):
        return SalesAction("add", match[1])
    if match := re.fullmatch(
        r"(show(?: me)?|give me|pick(?: out)?|shortlist|narrow (?:it|them) down to)\s+(.+)", text
    ):
        counted = []
        for clause in re.split(rf"(?:,\s*(?:and\s+)?|\s+and\s+)(?=(?:{NUMBER})\s)", match[2]):
            item = re.fullmatch(COUNTED, clause)
            if item is None:
                break
            count = int(item["count"]) if item["count"].isdigit() else NUMBERS[item["count"]]
            counted.append((item["name"], count))
        else:
            return SalesAction("shortlist", match[1], tuple(counted))
    if re.fullmatch(r"(?:(?:use|choose)\s+)?(?:size\s+)?[a-z0-9][a-z0-9 -]{0,24}", text):
        return SalesAction("variant", re.sub(r"^(?:(?:use|choose)\s+)?(?:size\s+)?", "", text))
    return None


def latest_saved(db, conversation_id, predicate="1=1", after=0):
    # Predicates are fixed SQL fragments defined in this module.
    row = db.execute(
        "SELECT m.id,c.metadata FROM messages m JOIN commerce_turns c ON c.message_id=m.id "
        "WHERE m.conversation_id=? AND m.id>? AND " + predicate + " ORDER BY m.id DESC LIMIT 1",
        (conversation_id, after),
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


def shopping_response(store, db, record, body, identity, reply, **extra):
    check_deadline()
    return store_reply(store, db, record, body, identity, reply, {"action": "clarify", **extra})


def make_shortlist(store, db, record, body, identity, selections):
    if any(count < 1 for _, count in selections) or sum(n for _, n in selections) > MAX_TURN_ITEMS:
        return shopping_response(
            store, db, record, body, identity, "Choose up to 20 products for the shortlist."
        )
    groups = []
    for group, count in selections:
        # A count asks the assistant to choose. Skip known sold-out cards before
        # pinning the products, then validate stock again when the shopper adds them.
        available = [
            item
            for item in group["products"]
            if not item.get("demo_inventory")
            or any(
                variant["quantity"] > 0 for variant in item["demo_inventory"].get("variants", [])
            )
        ]
        if len(available) < count:
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                f"I found {len(available)} available options for {group['query']}. "
                "Choose a smaller number or ask me to show more.",
            )
        products = [
            {**row, "display_position": position}
            for position, row in enumerate(available[:count], 1)
        ]
        groups.append(
            {
                "task_id": group["task_id"],
                "query": group["query"],
                "action": "recommend",
                "reply": f"{count} shortlisted for {group['query']}.",
                "products": products,
                "search": group.get("search"),
            }
        )
    products = [product for group in groups for product in group["products"]]
    if len({item["product_id"] for item in products}) != len(products):
        return shopping_response(
            store,
            db,
            record,
            body,
            identity,
            "One product appeared in more than one group. Name the distinct options you want to shortlist.",
        )
    breakdown = " and ".join(f"{len(group['products'])} for {group['query']}" for group in groups)
    return shopping_response(
        store,
        db,
        record,
        body,
        identity,
        f"I shortlisted {breakdown}.",
        action="multi",
        products=products,
        groups=groups,
        sales_shortlist=True,
    )


def displayed_products(products, sort):
    if sort is None:
        return products
    priced = [item for item in products if price_in_usd(item) is not None]
    missing = [item for item in products if price_in_usd(item) is None]
    ordered = sorted(priced, key=price_in_usd, reverse=sort == "price-desc") + missing
    return [{**item, "display_position": index} for index, item in enumerate(ordered, 1)]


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
    return (
        compare_prices(products, positions)
        + "\n"
        + card_reply(products, compare=True, compact=True)
        + "\nPrices are historical USD."
    )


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


def update_saved_products(
    store,
    database_url,
    owner,
    record,
    body,
    identity,
    result_id,
    ids,
    compared,
    variants,
    pending_id,
    operation,
    size="",
    criterion="price",
):
    cid = record["id"]
    try:
        catalog = load_shop_products(database_url, set(ids))
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            check_deadline()
            allowed = allowed_sections(store, db, owner)
            record = owned_shop_chat(db, owner, cid, allowed)
            if pending_id is not None and latest_saved(db, cid)[0] != pending_id:
                raise HTTPException(
                    409, "The conversation moved on. Choose from the current results."
                )
            pinned = saved_turn(db, cid, result_id)
            valid_source = (
                pinned.get("action") in {"recommend", "multi"}
                or pinned.get("sales_search_result")
                or (operation == "save" and pinned.get("sales_comparison_selection") is True)
            )
            if not valid_source or not set(ids + compared) <= {
                item["product_id"] for item in pinned.get("products", [])
            }:
                raise HTTPException(
                    409, "That result changed. Choose products from the current results."
                )
            if size:
                product = catalog.get(ids[0], (None, None))[1]
                matches = size_variants(product, size)
                available = [variant for variant in matches if variant["quantity"] > 0]
                if not available:
                    raise HTTPException(
                        409,
                        f"I don’t have size {size.upper()} available in the demo inventory for that option.",
                    )
                if variants and variants.get(ids[0]) not in {
                    variant["sku"] for variant in available
                }:
                    raise HTTPException(409, f"Choose an available variant in size {size.upper()}.")
                if len(available) == 1:
                    variants = {ids[0]: available[0]["sku"]}
            changes = [
                ShopItemChange(
                    action=operation, product_id=product_id, sku=variants.get(product_id)
                )
                for product_id in ids
            ]
            if picker := required_variants(changes, catalog, allowed):
                if size:
                    product = picker[0]["product"]
                    inventory = product["demo_inventory"]
                    picker = [
                        {
                            **picker[0],
                            "product": {
                                **product,
                                "demo_inventory": {**inventory, "variants": available},
                            },
                        }
                    ]
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Choose the available variants and I’ll add these items.",
                    sales_variants=picker,
                    sales_pending={
                        "result_id": result_id,
                        "ids": ids,
                        "compared": compared,
                        "size": size,
                        "criterion": criterion,
                    },
                )
            reply, extra = apply_chat_item_changes(store, db, owner, cid, changes, catalog)
            if compared:
                choices = [
                    item for item in pinned["products"] if item["product_id"] in set(compared)
                ]
                reply = decision_reply(choices, criterion) + "\n\n" + reply
                extra["basket_comparison"] = choices
                extra["sales_compared"] = compared
                extra["sales_comparison_result"] = result_id
            return shopping_response(
                store, db, record, body, identity, reply, action="basket", **extra
            )
    except (CatalogError, psycopg.Error, OSError):
        raise HTTPException(503, "The catalog is unavailable. Try again shortly.") from None
    except HTTPException as exc:
        if exc.status_code not in {404, 409}:
            raise
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = owned_shop_chat(db, owner, cid, allowed_sections(store, db, owner))
            return shopping_response(store, db, record, body, identity, str(exc.detail))


def size_variants(product, size):
    wanted = normalize_demo_size(size)
    return [
        variant
        for variant in product_variants(product)
        if (value := normalized(str(variant["options"].get("size", ""))))
        and normalize_demo_size(value) == wanted
    ]


def variant_choices(picker, subject):
    if not subject or len(picker) != 1:
        return {}
    product = picker[0]["product"]
    wanted = normalize_demo_size(subject)
    matches = [
        variant["sku"]
        for variant in product["demo_inventory"]["variants"]
        if variant["quantity"] >= picker[0]["units"]
        and any(
            normalize_demo_size(normalized(value)) == wanted
            for value in variant["options"].values()
        )
    ]
    return {product["product_id"]: matches[0]} if len(matches) == 1 else {}


def evidence_comparison(products, criterion, operation=None):
    reply = comparison_reply(products)
    if criterion == "gentler":
        reply += "\n" + fragrance_reply(products, "Which options are fragrance-free?")
    verb = "save" if operation == "save" else "add"
    reply += f"\nI can’t verify which is {criterion} from these listings."
    return reply + f" Which option should I {verb}?" if operation else reply


def find_and_compare(store, record, body, identity, action, search, handler):
    cid = record["id"]
    with store.connect() as db:
        reset_id, _ = latest_saved(db, cid, "json_extract(c.metadata,'$.intent.intent')='reset'")
        _, latest = latest_saved(db, cid, CATALOG_RESULT, reset_id or 0)
        references = [
            (group["task_id"], product)
            for group in product_groups(latest)
            if subject_key(group.get("query", "")) == subject_key(action.subject)
            for index, product in enumerate(
                displayed_products(group["products"], body.sales_result_sort), 1
            )
            if (product.get("display_position") or index) == action.position
        ]
        state = shopping_state_for(record)
        task_id, reference = references[0] if len(references) == 1 else (None, None)
        task = next((item for item in state.tasks if item.id == task_id), None)
        if (
            not task
            or not any(product["product_id"] == reference["product_id"] for product in task.shown)
            or price_in_usd(reference) is None
        ):
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "Which listing should I use as the price reference? Include its result group and option number.",
            )

    search_message = f"Find one cheaper option than {reference['product_id']} for task {task_id}"
    plan = IntentPlan(
        intent="cheaper", task_id=task_id, evidence=search_message, recommendation_requested=True
    )
    try:
        next_state, result = handle_storefront_turn(
            record["shopping_state"], plan, search_message, search, handler
        )
    except (CatalogError, psycopg.Error, OSError):
        raise HTTPException(503, "The catalog is unavailable. Try again shortly.") from None
    except IntentError:
        raise HTTPException(
            409, "The price reference changed. Choose it from the current results."
        ) from None
    candidates = [
        product
        for product in result.get("products", [])
        if price_in_usd(product) is not None and price_in_usd(product) < price_in_usd(reference)
    ]
    if result["action"] == "recommend" and candidates:
        products = [
            {**product, "display_position": index}
            for index, product in enumerate([candidates[0], reference], 1)
        ]
        result.update(
            action="compare",
            products=products,
            reply=evidence_comparison(products, action.criterion, "save"),
            sales_comparison_selection=True,
        )
    result.update(
        preferences=preference_view(next_state), state_version=record["state_version"] + 1
    )
    response = {"conversation_id": cid, "reply": result["reply"], "commerce": result}
    store.commit_commerce_turn(
        cid, body.message, next_state, result, record["state_version"], identity, response
    )
    return response


def single_selection(products, subject, *, focus=None):
    if re.fullmatch(CHEAPER, subject):
        prices = [price_in_usd(product) for product in products]
        if prices and all(price is not None for price in prices):
            lowest = min(prices)
            return [product for product, price in zip(products, prices) if price == lowest]
        return []
    if subject in {"it", "this", "that", "this one", "that one"}:
        return [product for product in products if product["product_id"] == focus]
    position = re.fullmatch(
        r"(?:the )?(?:options? |number |#)?([1-9][0-9]?|first|second|third|fourth|fifth)"
        r"(?:st|nd|rd|th)?(?: (?:one|option|item|pair))?",
        subject,
    )
    if position:
        number = ORDINALS.get(position[1]) or int(position[1])
        return [
            item
            for index, item in enumerate(products, 1)
            if (item.get("display_position") or index) == number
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


def remove_priciest(store, database_url, owner, record, body, identity):
    cid = record["id"]
    request = ShopChatRequest(
        message=body.message, conversation_id=cid, operation_id=cid, source="cart"
    )
    with store.connect() as db:
        allowed = allowed_sections(store, db, owner)
        owned_shop_chat(db, owner, cid, allowed)
        items = select_items(db, owner, record, request, allowed, limit=None)
    try:
        catalog = load_shop_products(database_url, {item["product_id"] for item in items})
    except (CatalogError, psycopg.Error, OSError):
        raise HTTPException(503, "The catalog is unavailable. Try again shortly.") from None

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        allowed = allowed_sections(store, db, owner)
        record = owned_shop_chat(db, owner, cid, allowed)
        current = select_items(db, owner, record, request, allowed, limit=None)
        if current != items:
            return shopping_response(
                store, db, record, body, identity, "Your cart changed. Which item should I remove?"
            )
        if not items:
            return shopping_response(store, db, record, body, identity, "Your cart is empty.")
        prices = [price_in_usd(catalog.get(item["product_id"], (None, None))[1]) for item in items]
        if any(price is None for price in prices) or prices.count(max(prices)) > 1:
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "Which cart item should I remove? I couldn't identify a single highest-priced item.",
            )
        item = items[prices.index(max(prices))]
        change = ShopItemChange(action="remove", product_id=item["product_id"], sku=item["sku"])
        reply, extra = apply_chat_item_changes(store, db, owner, cid, [change], catalog)
        return shopping_response(store, db, record, body, identity, reply, action="basket", **extra)


def sales_turn(store, database_url, owner, record, body, identity, search, handler):
    action = sales_action(body.message, body.cart_variants is not None)
    if action is None:
        return None
    if action.kind == "find_and_compare":
        return find_and_compare(store, record, body, identity, action, search, handler)
    if action.kind == "remove_priciest":
        return remove_priciest(store, database_url, owner, record, body, identity)
    cid = record["id"]
    operation = "save" if action.kind in {"compare_and_save", "save_compared"} else "add"
    with store.connect() as db:
        last_id, last = latest_saved(db, cid)
        if action.kind in {"variant", "cancel"}:
            pending = last.get("sales_pending")
            if not pending:
                if body.cart_variants is None:
                    return None
            elif action.kind == "variant" and body.cart_variants is None:
                if not variant_choices(last["sales_variants"], action.subject):
                    if not re.search(r"\b(?:size|color|colour|variant)\b", body.message, re.I):
                        return None
        db.execute("BEGIN IMMEDIATE")
        record = owned_shop_chat(db, owner, cid, allowed_sections(store, db, owner))
        reset_id, _ = latest_saved(db, cid, "json_extract(c.metadata,'$.intent.intent')='reset'")
        latest_id, latest = latest_saved(db, cid, CATALOG_RESULT, reset_id or 0)
        shortlist_id, shortlist = latest_saved(db, cid, SHORTLIST_RESULT, reset_id or 0)
        focus = last.get("sales_focus_id") if last.get("sales_focus_result") == latest_id else None
        size = action.size
        criterion = action.criterion

        if action.kind == "cancel":
            return shopping_response(
                store, db, record, body, identity, "Okay, I canceled the pending cart request."
            )
        if action.kind == "variant":
            selection = body.cart_variants
            pending = last.get("sales_pending")
            if not pending or (selection and selection.turn_id != last_id):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "That variant request is no longer active. Ask me to add the item again.",
                )
            choices = (
                selection.choices
                if selection
                else variant_choices(last["sales_variants"], action.subject)
            )
            required = {item["product"]["product_id"] for item in last["sales_variants"]}
            if set(choices) != required:
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Choose a variant for each listed item.",
                    sales_variants=last["sales_variants"],
                    sales_pending=pending,
                )
            result_id = pending["result_id"] or last_id
            ids, compared = pending["ids"], pending["compared"]
            size = pending.get("size", "")
            criterion = pending.get("criterion", "price")

        elif action.kind == "shortlist":
            if selections := shortlisted_groups(latest, action.counts):
                return make_shortlist(store, db, record, body, identity, selections)
            if action.subject == "shortlist" or action.subject.startswith("narrow"):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Which products should I shortlist? Use the names of the groups shown in your results.",
                )
            return None
        else:
            explicit = "shortlist" in action.subject.split()
            active = shortlist_id is not None and latest_id == shortlist_id
            result_id, snapshot = (shortlist_id, shortlist) if explicit else (latest_id, latest)
            if action.kind == "save_compared":
                if last.get("sales_comparison_selection"):
                    products = last["products"]
                    result_id = last_id
                elif last.get("sales_comparison_result") == latest_id and last.get("products"):
                    products = last["products"]
                else:
                    return None
                chosen = single_selection(products, action.subject, focus=focus)
                if len(chosen) != 1:
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        "Which option should I save? Use its number or exact listing name.",
                        action="compare",
                        products=last["products"],
                        sales_comparison_selection=True,
                    )
            if not result_id:
                if action.kind in {"compare", "add"} and not explicit:
                    return None
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Which products should I use? Show me the results or give me their names.",
                )
            if action.kind == "save_compared":
                ids = [chosen[0]["product_id"]]
                compared = []
            elif action.kind in {"compare", "compare_and_add", "compare_and_save"}:
                selected = compare_candidates(
                    snapshot,
                    action.subject,
                    body.sales_result_sort if not explicit else None,
                    focus=focus,
                )
                visible_count = len(snapshot.get("products", []))
                if (
                    action.kind == "compare"
                    and not selected
                    and not explicit
                    and visible_count != 1
                ):
                    return None
                if not 2 <= len(selected) <= 5 or any(
                    price_in_usd(item) is None for item in selected
                ):
                    if visible_count == 1:
                        prompt = "There’s one option in these results. Ask me to look for another within your budget."
                    else:
                        prompt = "Which options should I compare? If option numbers repeat, include the product group."
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        prompt,
                    )
                compared = [item["product_id"] for item in selected]
                comparison = {
                    "products": selected,
                    "sales_compared": compared,
                    "sales_comparison_result": result_id,
                }
                if action.kind == "compare":
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        decision_reply(selected, criterion)
                        if criterion in {"price", "rating"}
                        else evidence_comparison(selected, criterion),
                        action="compare",
                        **comparison,
                    )
                if criterion not in {"price", "rating"}:
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        evidence_comparison(selected, action.criterion, operation),
                        action="compare",
                        sales_comparison_selection=operation == "save",
                        **comparison,
                    )
                if criterion == "price":
                    scores = [-price_in_usd(item) for item in selected]
                else:
                    scores = [listing_rating(item) for item in selected]
                best = max(scores) if all(score is not None for score in scores) else None
                winners = [
                    item
                    for item, score in zip(selected, scores)
                    if best is not None and score == best
                ]
                if len(winners) != 1:
                    problem = (
                        "The lowest prices are tied."
                        if criterion == "price"
                        else "The highest listed ratings are tied."
                        if best is not None
                        else "I need a listed rating for both options to pick a winner."
                    )
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        decision_reply(selected, criterion)
                        + f"\n{problem} Which option should I use?",
                        action="compare",
                        **comparison,
                    )
                ids = [winners[0]["product_id"]]
            elif action.subject in PLURAL or explicit:
                if size or not (active or explicit) or not shortlist_id:
                    return None
                ids = [row["product_id"] for row in shortlist["products"]]
                if not explicit and last.get("sales_comparison_result") == result_id:
                    ids = last["sales_compared"]
                count = re.match(rf"(?:all\s+)?({NUMBER})\b", action.subject)
                expected = (
                    2
                    if action.subject == "both"
                    else int(count[1])
                    if count and count[1].isdigit()
                    else NUMBERS[count[1]]
                    if count
                    else None
                )
                if expected is not None and len(ids) != expected:
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        f"The referenced list has {len(ids)} products. Which {expected} should I add?",
                    )
                compared = []
            else:
                price_choice = bool(re.fullmatch(CHEAPER, action.subject))
                if price_choice:
                    products = (
                        last.get("products", [])
                        if last.get("sales_comparison_result") == latest_id
                        else []
                    )
                    selected = single_selection(products, action.subject)
                else:
                    selected = select_from_results(
                        snapshot, action.subject, body.sales_result_sort, focus=focus
                    )
                if len(selected) != 1:
                    if price_choice or size or len(selected) > 1:
                        return shopping_response(
                            store,
                            db,
                            record,
                            body,
                            identity,
                            "Which option should I add? Give me its name or compare the options first.",
                        )
                    return None
                ids = [selected[0]["product_id"]]
                compared = []
            choices = {}
    return update_saved_products(
        store,
        database_url,
        owner,
        record,
        body,
        identity,
        result_id,
        ids,
        compared,
        choices,
        last_id,
        operation,
        size,
        criterion,
    )
