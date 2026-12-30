"""Validate variants and commit cart or wishlist actions from saved results."""

import psycopg
from fastapi import HTTPException

from app.catalog import CatalogError
from app.commerce_text import normalized
from app.demo_inventory import normalize_demo_size
from app.portal_shop import (
    ShopItemChange,
    allowed_sections,
    load_shop_products,
    owned_shop_chat,
    price_in_usd,
    product_variants,
)
from app.portal_shop_chat import (
    ShopChatRequest,
    apply_chat_item_changes,
    required_variants,
    saved_turn,
    select_items,
    store_reply,
)
from app.request_runtime import check_deadline
from app.sales_results import decision_reply, latest_saved


def shopping_response(store, db, record, body, identity, reply, *, shopping_state=None, **extra):
    check_deadline()
    return store_reply(
        store,
        db,
        record,
        body,
        identity,
        reply,
        {"action": "clarify", **extra},
        shopping_state=shopping_state,
    )


def size_variants(product, size, *, in_stock=False):
    wanted = normalize_demo_size(size)
    return [
        variant
        for variant in product_variants(product)
        if (not in_stock or variant["quantity"] > 0)
        and (value := normalized(str(variant["options"].get("size", ""))))
        and normalize_demo_size(value) == wanted
    ]


def size_variant_picker(picker, available):
    """Narrow a single-item picker to the size requested in the conversation."""
    entry = picker[0]
    product = entry["product"]
    inventory = {**product["demo_inventory"], "variants": available}
    return [{**entry, "product": {**product, "demo_inventory": inventory}}]


def matching_variant_skus(picker, subject):
    if not subject or len(picker) != 1:
        return []
    product = picker[0]["product"]
    wanted = normalize_demo_size(subject)
    return [
        variant["sku"]
        for variant in product["demo_inventory"]["variants"]
        if variant["quantity"] >= picker[0]["units"]
        and any(
            normalize_demo_size(normalized(value)) == wanted
            for value in variant["options"].values()
        )
    ]


def variant_choices(picker, subject):
    matches = matching_variant_skus(picker, subject)
    return {picker[0]["product"]["product_id"]: matches[0]} if len(matches) == 1 else {}


def variant_feedback(picker, subject):
    if len(picker) != 1:
        return "Choose a variant for each listed item."
    item = picker[0]["product"]
    units = picker[0]["units"]
    in_stock = [v for v in product_variants(item) if v["quantity"] >= units]
    options = [v["options"] for v in in_stock]
    axes = sorted(
        key
        for key in {key for row in options for key in row}
        if len({row.get(key) for row in options}) > 1
    )
    if len(axes) == 1:
        labels = list(dict.fromkeys(str(o[axes[0]]) for o in options if o.get(axes[0])))
    else:
        labels = list(
            dict.fromkeys(
                " / ".join(str(o[k]) for k in sorted(o) if o.get(k)) for o in options if o
            )
        )
    available = f" Available in the demo: {', '.join(labels[:8])}." if labels else ""
    matches = matching_variant_skus(picker, subject)
    if len(matches) > 1:
        return f"Multiple variants match “{subject}” for {item['title']}.{available}"
    return f"That option isn’t available in the demo for {item['title']}.{available}"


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
                available = size_variants(product, size, in_stock=True)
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
                    picker = size_variant_picker(picker, available)
                prompt = "Choose an available variant for each item and I’ll add them."
                if len(picker) == 1:
                    item = picker[0]["product"]
                    options = [
                        v["options"]
                        for v in product_variants(item)
                        if v["quantity"] >= picker[0]["units"]
                    ]
                    axes = sorted(
                        key
                        for key in {key for row in options for key in row}
                        if len({row.get(key) for row in options}) > 1
                    )
                    choice = " and ".join(axes) or "variant"
                    prompt = f"Which {choice} would you like for {item['title']}?"
                    if len(axes) == 1:
                        choices = list(
                            dict.fromkeys(str(o[choice]) for o in options if o.get(choice))
                        )
                        if 1 < len(choices) <= 8:
                            prompt += " Available in the demo: " + ", ".join(choices) + "."
                    _, prior = latest_saved(db, cid)
                    if (prior.get("sales_pending") or {}).get("ids") == ids:
                        prompt = (
                            "I still have that item selected. It isn't in your cart yet. " + prompt
                        )
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    prompt,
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
