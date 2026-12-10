"""Apply a single cart correction with a grounded replacement search."""

import hashlib
import json
import re

import psycopg
from fastapi import HTTPException

from app.catalog import CatalogError
from app.commerce_errors import IntentError
from app.commerce_models import Change, IntentPlan, preference_view, shopping_state_for
from app.commerce_storefront import handle_storefront_turn
from app.commerce_text import normalized, product_mentions, referenced_product_ids
from app.listing_explanations import evidence_fields, support_for
from app.portal_shop import (
    ShopItemChange,
    allowed_sections,
    load_shop_products,
    owned_shop_chat,
    price_in_usd,
)
from app.portal_shop_chat import ShopChatRequest, apply_chat_item_changes, names, select_items
from app.request_runtime import check_deadline
from app.sales_cart import shopping_response
from app.sales_results import latest_saved
from app.storefronts import FAMILY_STOREFRONT

CART = r"(?:(?:my|the)\s+)?(?:shopping\s+)?cart"
CORRECTION = re.compile(
    r"^(?:actually\s*,?\s+)?(?:remove|take(?: out)?|drop)\s+(.+?)"
    rf"(?:\s+(?:from|out of)\s+{CART})?(?:\s+out)?,?\s+(?:and|then)\s+"
    r"(?:show|find|suggest|recommend|give)(?:\s+me)?\s+(?:"
    r"(?:something|an option)\s+lighter|(?:a\s+)?lighter\s+(?:one|option|alternative|replacement)"
    r"|(?:a\s+)?lightweight\s+(?:one|option|alternative|replacement))"
    r"(?:\s+in\s+(?:colou?r|weight))?$"
)
NUMBER = re.compile(r"(?:the )?(?:(?:cart )?(?:item|number)\s*#?\s*)?([1-9][0-9]?)")
PRICIEST = re.compile(
    r"(?:the )?(?:most expensive|more expensive|expensive|priciest) (?:one|item|option)"
)
ATTACHED = re.compile(r"\s+\(referring to amazon:[a-z0-9]{10} in task [1-9][0-9]{0,2}\)$")
LIGHTWEIGHT = re.compile(r"\blight[ -]?weight\b", re.I)
LIGHTWEIGHT_TEXTURE = re.compile(
    r"\blight[ -]?weight\s+(?:[a-z-]+\s+){0,2}"
    r"(?:formula(?:tion)?|texture|finish|moisturi[sz]er|cream|lotion|gel|serum|sunscreen|foundation)\b",
    re.I,
)


def cart_correction_request(message):
    text = normalized(message).strip(" .!?")
    text = re.sub(r"^(?:(?:please|can you|could you|would you)[, ]+)+|,? please$", "", text)
    command = ATTACHED.sub("", text).rstrip(" .!?")
    if match := CORRECTION.fullmatch(command):
        target = match[1]
        if re.fullmatch(
            r"(?:all|every|everything|both|the whole cart)(?: (?:items|products|of them))?", target
        ):
            return None, False
        return target, bool(re.search(r"\bin colou?r$", command))
    if NUMBER.fullmatch(command):
        return command, None
    return None, False


def cart_line(items, target, last, body, catalog):
    if match := NUMBER.fullmatch(target):
        number = int(match[1])
        return items[number - 1] if number <= len(items) else None
    if PRICIEST.fullmatch(target):
        prices = [price_in_usd(catalog.get(item["product_id"], (None, None))[1]) for item in items]
        if prices and all(price is not None for price in prices) and prices.count(max(prices)) == 1:
            return items[prices.index(max(prices))]
        return None
    if target in {"it", "that", "this", "that one", "this one", "the one", "the item"}:
        ids = referenced_product_ids(body.message)
        if ids:
            matches = [item for item in items if item["product_id"] == ids[0]]
        elif recent := last.get("basket_target"):
            matches = [
                item
                for item in items
                if (item["product_id"], item["sku"]) == (recent["product_id"], recent["sku"])
            ]
        elif last.get("products"):
            shown = {item["product_id"] for item in last["products"]}
            matches = [item for item in items if item["product_id"] in shown]
        elif last.get("basket_source") == "wishlist":
            matches = []
        else:
            matches = items
    else:
        bare = target.removeprefix("the ")
        matches = [
            item
            for item, label in zip(items, names(items), strict=True)
            if target in {normalized(item["title"]), normalized(label)}
            or bare == normalized(item["title"])
        ]
    return matches[0] if len(matches) == 1 else None


def search_task(state, item):
    task = state.active()
    matches = [
        candidate
        for candidate in state.tasks
        if any(
            product["product_id"] == item["product_id"]
            for product in [*candidate.shown, *candidate.recently_shown]
        )
    ]
    if task in matches:
        return task, None
    if len(matches) == 1:
        return matches[0], None
    types = {
        normalized(term)
        for _, _, family, term in product_mentions(item["title"])
        if FAMILY_STOREFRONT[family] == state.storefront_id
    }
    return None, next(iter(types)) if not matches and len(types) == 1 else None


def supports_lightweight(product, storefront):
    pattern = LIGHTWEIGHT_TEXTURE if storefront == "beauty" else LIGHTWEIGHT
    claims = list(evidence_fields(product))
    for concern in product.get("concern_evidence", []):
        claims.extend((item["field"], item["text"]) for item in concern["evidence"])
    if product.get("description"):
        claims.append(("/description", product["description"]))
    supports = {
        support_for(text, match)
        for _, text in claims
        if isinstance(text, str)
        for match in pattern.finditer(text)
    }
    return "positive" in supports and "negated" not in supports


def lighter_options(record, item, color, search, handler):
    state = shopping_state_for(record)
    if color:
        return state, {"action": "basket", "reply": "What lighter color should I look for?"}
    if item["storefront"] != state.storefront_id:
        return state, {
            "action": "basket",
            "reply": "Which product should I look for in this department?",
        }
    task, goal = search_task(state, item)
    if task is None and goal is None:
        return state, {
            "action": "basket",
            "reply": "What type of lightweight product should I look for?",
        }

    message = "Show me a lightweight option" if task else f"Show me a lightweight {goal}"
    plan = IntentPlan(
        intent="refine" if task else "new_task",
        task_id=task.id if task else None,
        evidence=message,
        recommendation_requested=True,
        changes=[Change(field="need", value="lightweight", evidence="lightweight")],
    )

    def grounded(request):
        result = search(request)
        products = [
            row
            for row in result["results"]
            if row["product_id"] != item["product_id"]
            and supports_lightweight(row, state.storefront_id)
        ]
        return {**result, "results": products}

    try:
        next_state, result = handle_storefront_turn(
            record["shopping_state"], plan, message, grounded, handler
        )
    except IntentError:
        return state, {
            "action": "basket",
            "reply": "Which product preferences should I use for a lightweight replacement?",
        }
    if result["action"] != "recommend" or not result.get("products"):
        reply = (
            result["reply"]
            if result["action"] == "clarify"
            else (
                "I couldn't find a listing that describes a lightweight option under your saved requirements."
            )
        )
        return state, {"action": "basket", "reply": reply}
    description = (
        "a lightweight formula or texture"
        if state.storefront_id == "beauty"
        else "lightweight construction"
    )
    result["reply"] = f"I found alternatives whose listings describe {description}."
    return next_state, result


def cart_correction_turn(store, database_url, owner, record, body, identity, search, handler):
    if body.cart_variants is not None:
        return None
    target, color = cart_correction_request(body.message)
    if target is None:
        return None

    cid = record["id"]
    request = ShopChatRequest(
        message=body.message, conversation_id=cid, operation_id=cid, source="cart"
    )
    with store.connect() as db:
        last_id, last = latest_saved(db, cid)
        pending = last.get("sales_cart_correction") if color is None else None
        if color is None and not pending:
            return None
        allowed = allowed_sections(store, db, owner)
        record = owned_shop_chat(db, owner, cid, allowed)
        items = select_items(db, owner, record, request, allowed, limit=None)
        keys = [(item["product_id"], item["sku"]) for item in items]
        cart_hash = hashlib.sha256(json.dumps(keys).encode()).hexdigest()
        if pending and cart_hash != pending["cart_hash"]:
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "Your cart changed. Which current cart item should I remove and find an alternative for?",
            )
        if not items:
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "Your cart is empty. Which product should I find an alternative for?",
            )
        if pending:
            color = pending["color"]

    try:
        catalog = (
            load_shop_products(database_url, {item["product_id"] for item in items})
            if PRICIEST.fullmatch(target)
            else {}
        )
        item = cart_line(items, target, last, body, catalog)
        if item is None:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                record = owned_shop_chat(db, owner, cid, allowed_sections(store, db, owner))
                check_deadline()
                if latest_saved(db, cid)[0] != last_id:
                    raise HTTPException(409, "The chat changed. Which cart item should I use?")
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Which cart item should I remove? Reply with its number from your cart.",
                    sales_cart_correction={"cart_hash": cart_hash, "color": color},
                )
        next_state, result = lighter_options(record, item, color, search, handler)
    except (CatalogError, psycopg.Error, OSError):
        raise HTTPException(
            503, "The catalog is temporarily unavailable. Your cart was kept as it was."
        ) from None

    result.update(
        products=result.get("products", []),
        preferences=preference_view(next_state),
        state_version=record["state_version"] + 1,
    )
    response = {"conversation_id": cid, "reply": result["reply"], "commerce": result}
    change = ShopItemChange(action="remove", product_id=item["product_id"], sku=item["sku"])

    def remove(db):
        allowed = allowed_sections(store, db, owner)
        current = owned_shop_chat(db, owner, cid, allowed)
        if (
            latest_saved(db, cid)[0] != last_id
            or select_items(db, owner, current, request, allowed, limit=None) != items
        ):
            raise HTTPException(
                409, "Your cart or chat changed. Check the current cart before retrying."
            )
        receipt, extra = apply_chat_item_changes(store, db, owner, cid, [change], catalog)
        result.update(extra, cart_updated=True, reply=receipt + "\n\n" + result["reply"])
        response["reply"] = result["reply"]

    store.commit_commerce_turn(
        cid,
        body.message,
        next_state,
        result,
        record["state_version"],
        identity,
        response,
        before_persist=remove,
    )
    return response
