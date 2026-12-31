"""Deterministic chat turns for account shopping actions and comparisons."""

import json
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import ConfigDict, Field, model_validator

from app.api_models import ChatRequest
from app.commerce_models import preference_view, shopping_state_for
from app.portal_shop import (
    ShopItemChange,
    allowed_sections,
    apply_change,
    available_product,
    empty_cart,
    load_shop_products,
    owned_shop_chat,
    price_in_usd,
    product_variants,
    record_shop_event,
)

MAX_TURN_ITEMS = 20


class ShopChatRequest(ChatRequest):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    operation_id: UUID
    changes: list[ShopItemChange] = Field(default_factory=list, max_length=MAX_TURN_ITEMS)
    empty_cart: bool = Field(default=False, strict=True)
    result_id: int | None = Field(default=None, strict=True, ge=1)
    source: Literal["cart", "wishlist"] | None = None
    when: Literal["current", "previous_chat", "yesterday"] = "current"
    compare: bool = False
    start_at: int | None = Field(default=None, strict=True, ge=0)
    end_at: int | None = Field(default=None, strict=True, ge=0)
    source_turn_id: int | None = Field(default=None, strict=True, ge=1)
    source_query: str | None = Field(default=None, min_length=1, max_length=60)

    @model_validator(mode="after")
    def validate_intent(self):
        if sum((bool(self.changes), bool(self.source), self.empty_cart)) != 1:
            raise ValueError("Choose one shopping action")
        if not self.changes and self.result_id is not None:
            raise ValueError("Only item changes can reference a search result")
        if not self.source and (
            self.compare
            or self.when != "current"
            or self.source_turn_id is not None
            or self.source_query is not None
        ):
            raise ValueError("An update cannot also read a list")
        if self.changes and len({item.action for item in self.changes}) != 1:
            raise ValueError("Use one shopping action per request")
        if self.when == "yesterday":
            if (
                self.start_at is None
                or self.end_at is None
                or not (22 * 3600 <= self.end_at - self.start_at <= 26 * 3600)
            ):
                raise ValueError("Specify the local date range for yesterday")
        elif self.start_at is not None or self.end_at is not None:
            raise ValueError("A date range is only supported for yesterday")
        return self


def saved_turn(db, conversation_id, message_id):
    row = db.execute(
        """SELECT c.metadata FROM messages m JOIN commerce_turns c ON c.message_id=m.id
           WHERE m.conversation_id=? AND m.id=? AND m.role='assistant'""",
        (conversation_id, message_id),
    ).fetchone()
    if not row:
        raise HTTPException(409, "That reply is no longer in this chat. Choose a visible result.")
    return json.loads(row[0])


def validate_pinned_products(db, cid, request):
    if request.result_id is None:
        return
    result = saved_turn(db, cid, request.result_id)
    shown = {p["product_id"] for p in result.get("products", ())}
    if result.get("action") not in ("recommend", "multi") or any(
        item.product_id not in shown for item in request.changes
    ):
        raise HTTPException(409, "Choose product numbers from that search result.")


def select_items(db, owner, record, request, allowed, *, limit=MAX_TURN_ITEMS):
    if request.source_turn_id:
        source = saved_turn(db, record["id"], request.source_turn_id)
        if source.get("basket_source") != request.source:
            raise HTTPException(409, "Name the cart or wishlist you want to compare.")
        return [item for item in source["basket_items"] if item["storefront"] in allowed]

    clauses = ["user_id=?"]
    args = [owner]
    if request.when == "current":
        clauses.append("sku != ''" if request.source == "cart" else "sku = ''")
        sql = "portal_shop_items"
        order = "added_at DESC, product_id, sku"
    else:
        sql = "portal_shop_events"
        order = "created_at DESC,id DESC"
        clauses.append("action IN ('add','move')" if request.source == "cart" else "action='save'")
        if request.when == "previous_chat":
            prior = db.execute(
                """SELECT id FROM conversations
                   WHERE owner_id=? AND storefront_id=? AND mode='commerce' AND id<>?
                   AND EXISTS (SELECT 1 FROM messages WHERE conversation_id=conversations.id)
                   ORDER BY updated_at DESC,id DESC LIMIT 1""",
                (owner, record["storefront_id"], record["id"]),
            ).fetchone()
            if prior is None:
                return []
            clauses.append("conversation_id=?")
            args.append(prior["id"])
        else:
            clauses.append("created_at>=? AND created_at<?")
            args.extend((request.start_at, request.end_at))
    # Both table and clauses are chosen above from fixed server literals.
    rows = db.execute(
        "SELECT product_id,sku,storefront,title,options,quantity FROM "
        + sql
        + " WHERE "
        + " AND ".join(clauses)
        + " ORDER BY "
        + order,
        args,
    )
    by_variant = {}
    search_words = [word.casefold().rstrip("s") for word in (request.source_query or "").split()]
    for row in rows:
        if row["storefront"] not in allowed or any(
            word not in row["title"].casefold() for word in search_words
        ):
            continue
        key = (row["product_id"], row["sku"])
        if key not in by_variant:
            if limit is not None and len(by_variant) >= limit:
                continue
            by_variant[key] = dict(row) | {"options": json.loads(row["options"])}
        elif request.source == "cart" and request.when != "current":
            by_variant[key]["quantity"] += row["quantity"]
    return list(by_variant.values())


def names(items, catalog=None):
    labels = []
    for item in items:
        variant = ", ".join(f"{k} {v}" for k, v in item["options"].items())
        label = item["title"] + (f" ({variant})" if variant else "")
        if item["sku"] and item["quantity"] > 1:
            label += f" × {item['quantity']}"
        if catalog is not None:
            price = price_in_usd(catalog.get(item["product_id"]))
            label += f" · ${price:.2f} USD" if price is not None else " · Listing unavailable"
        labels.append(label)
    return labels


def read_message(request, items, products, comparison):
    if request.source_turn_id:
        scope = "from the list we just discussed"
    elif request.when == "previous_chat":
        scope = "in your previous chat in this department"
    elif request.when == "yesterday":
        scope = "yesterday"
    else:
        scope = f"in your {request.source} now"
    if not items:
        return f"I found no {request.source} items {scope}."
    lead = (
        f"Here are the items {scope}."
        if len(items) < MAX_TURN_ITEMS
        else f"Here are the first {MAX_TURN_ITEMS} items {scope}."
    )
    if request.compare and len(comparison) < 2:
        lead += " I need at least two available listings to compare."
    return (
        lead
        + "\n"
        + "\n".join(f"{i}. {label}" for i, label in enumerate(names(items, products), 1))
    )


def comparison_products(items, products):
    output = []
    seen = set()
    for item in items:
        product = products.get(item["product_id"])
        key = (item["product_id"], item["sku"])
        if product and key not in seen:
            seen.add(key)
            # Comparison keys include the chosen variant while original catalog IDs remain intact.
            output.append(
                {
                    **product,
                    "product_id": f"{product['product_id']}/{item['sku']}"
                    if item["sku"]
                    else product["product_id"],
                    "title": names([item])[0],
                    "attributes": {
                        **product["attributes"],
                        **{field: {"value": value} for field, value in item["options"].items()},
                    },
                    "display_position": len(output) + 1,
                }
            )
    return output


def required_variants(changes, products, allowed):
    choices = []
    for change in changes:
        if change.action not in ("add", "move") or change.sku:
            continue
        _, product = available_product(products, change.product_id, allowed)
        variants = product_variants(product)
        if price_in_usd(product) is None or not any(
            v["quantity"] >= change.units for v in variants
        ):
            raise HTTPException(
                409, f"{product['title']} is unavailable in that quantity. No items were added."
            )
        if len(variants) > 1:
            choices.append({"product": product, "units": change.units})
    return choices


def apply_chat_item_changes(store, db, owner, cid, changes, products):
    updated = []
    for change in changes:
        item = apply_change(store, db, owner, change, products)
        if item is None:
            raise HTTPException(404, "An item is no longer on that list. No changes were made.")
        record_shop_event(db, owner, cid, change.action, item)
        updated.append(item)
    action = changes[0].action
    lead = {
        "add": "Added to your cart",
        "save": "Saved to your wishlist",
        "move": "Moved to your cart",
        "remove": "Removed from your cart",
        "unsave": "Removed from your wishlist",
        "quantity": "Updated the cart quantity",
    }[action]
    reply = lead + ": " + "; ".join(names(updated)) + "."
    target = updated[0] if len(updated) == 1 and action in ("add", "move", "quantity") else None
    extra = {
        "basket_target": target,
        "basket_source": "wishlist" if action in ("save", "unsave") else "cart",
        "basket_items": updated,
    }
    return reply, extra


def store_reply(store, db, record, request, identity, reply, extra, *, shopping_state=None):
    stamp = datetime.now(timezone.utc).isoformat()
    cid = record["id"]
    state = shopping_state or shopping_state_for(record)
    version = record["state_version"]
    if shopping_state is not None:
        version += 1
        db.execute(
            "UPDATE conversations SET shopping_state=?,state_version=? WHERE id=?",
            (state.model_dump_json(), version, cid),
        )
    metadata = {
        "action": "basket",
        "reply": reply,
        "products": [],
        "preferences": preference_view(state),
        "state_version": version,
        **extra,
    }
    user_message = record.get("_display_message") or request.message
    db.execute(
        """UPDATE conversations SET updated_at=?,
           title=CASE WHEN title='Querix shopping demo' THEN ? ELSE title END WHERE id=?""",
        (stamp, user_message[:80], cid),
    )
    db.execute(
        "INSERT INTO messages(conversation_id,role,content,created_at) VALUES (?,'user',?,?)",
        (cid, user_message, stamp),
    )
    assistant = db.execute(
        "INSERT INTO messages(conversation_id,role,content,created_at) VALUES (?,'assistant',?,?)",
        (cid, reply, stamp),
    ).lastrowid
    db.execute(
        "INSERT INTO commerce_turns(message_id,metadata) VALUES (?,?)",
        (assistant, json.dumps(metadata, ensure_ascii=False)),
    )
    response = {
        "conversation_id": cid,
        "reply": reply,
        "message_id": assistant,
        "commerce": metadata,
    }
    store.complete_request(db, identity, response)
    return response


def shop_chat(store, database_url, owner, request):
    cid = str(request.conversation_id)
    with store.connect() as db:
        allowed = allowed_sections(store, db, owner)
        record = owned_shop_chat(db, owner, cid, allowed)
    identity, replay = store.claim_request(
        owner,
        "portal-shop-chat",
        str(request.operation_id),
        request.model_dump(
            mode="json",
            exclude={"operation_id"} if request.empty_cart else {"operation_id", "empty_cart"},
        ),
    )
    if replay is not None:
        return replay[0]

    try:
        with store.connect() as db:
            items = select_items(db, owner, record, request, allowed) if request.source else []
        products = load_shop_products(
            database_url,
            {item["product_id"] for item in items}
            | {
                item.product_id
                for item in request.changes
                if item.action not in ("remove", "unsave")
            },
        )
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            allowed = allowed_sections(store, db, owner)
            record = owned_shop_chat(db, owner, cid, allowed)
            if request.source:
                items = [item for item in items if item["storefront"] in allowed]
                permitted = {
                    key: product
                    for key, (section, product) in products.items()
                    if section in allowed
                }
                comparison = comparison_products(items, permitted) if request.compare else []
                reply = read_message(request, items, permitted, comparison)
                extra = {
                    "basket_source": request.source,
                    "basket_items": items,
                    "basket_comparison": comparison if len(comparison) > 1 else [],
                }
            elif request.empty_cart:
                empty_cart(db, owner, cid, allowed)
                reply = "Your cart is empty."
                extra = {"basket_source": "cart", "basket_items": []}
            else:
                validate_pinned_products(db, cid, request)
                choices = required_variants(request.changes, products, allowed)
                if choices:
                    db.execute(
                        "DELETE FROM api_requests WHERE owner=? AND operation=? AND key=? AND response IS NULL",
                        identity,
                    )
                    return {"needs_variants": choices}
                reply, extra = apply_chat_item_changes(
                    store, db, owner, cid, request.changes, products
                )
            return store_reply(store, db, record, request, identity, reply, extra)
    except Exception:
        store.release_request(identity)
        raise
