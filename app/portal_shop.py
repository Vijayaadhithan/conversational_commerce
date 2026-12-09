"""Account-owned wishlist and demo cart with current catalog validation."""

import json
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.catalog import CatalogError, connect_database
from app.catalog_browse import catalog_product
from app.storefronts import FAMILY_STOREFRONT, STOREFRONTS

PRODUCT_ID = r"^amazon:[A-Z0-9]{10}$"
SKU = r"^DEMO-[A-Z0-9]{10}-[A-F0-9]{16}$"
MAX_QUANTITY = 50
MAX_LINES = 100


class ShopChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["save", "unsave", "add", "move", "quantity", "remove"]
    product_id: str = Field(pattern=PRODUCT_ID)
    sku: str | None = Field(default=None, pattern=SKU)
    quantity: int | None = Field(default=None, strict=True, ge=1, le=MAX_QUANTITY)
    operation_id: UUID

    @model_validator(mode="after")
    def validate_fields(self):
        if self.action in ("quantity", "remove") and not self.sku:
            raise ValueError("Choose a cart variant")
        if self.action in ("save", "unsave") and self.sku:
            raise ValueError("Save the product to your wishlist, without a variant")
        if (self.action == "quantity") != (self.quantity is not None):
            raise ValueError("Provide a quantity only when changing an existing cart line")
        return self


def load_shop_products(database_url, product_ids):
    if not product_ids:
        return {}
    with connect_database(database_url, options="-c statement_timeout=5000") as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        active = db.execute(
            "SELECT import_id FROM commerce.catalog_active WHERE singleton"
        ).fetchone()
        if active is None:
            raise CatalogError("No active catalog")
        rows = db.execute(
            """SELECT p.product_id, p.domain, p.family, p.document, d.quantity, d.variants
               FROM commerce.catalog_products p
               LEFT JOIN commerce.demo_inventory d USING (import_id, product_id)
               WHERE p.import_id=%s AND p.product_id=ANY(%s)""",
            (active[0], list(product_ids)),
        ).fetchall()
    products = {}
    for product_id, domain, family, document, quantity, variants in rows:
        storefront = FAMILY_STOREFRONT.get(family)
        if storefront and STOREFRONTS[storefront]["domain"] == domain:
            products[product_id] = (
                storefront,
                catalog_product(product_id, document, quantity, variants),
            )
    return products


def allowed_sections(store, db, owner):
    allowed = store.allowed_storefronts(db, owner)
    if allowed is None:
        raise HTTPException(403, "Sign in to use the wishlist and cart")
    return allowed


def available_product(products, product_id, allowed):
    match = products.get(product_id)
    if match is None or match[0] not in allowed:
        raise HTTPException(404, "This product is unavailable in your departments")
    return match


def shop_product(store, database_url, owner, product_id):
    with store.connect() as db:
        allowed = allowed_sections(store, db, owner)
    products = load_shop_products(database_url, (product_id,))
    return available_product(products, product_id, allowed)[1]


def price_in_usd(product):
    if product is None or product["price"]["currency"] != "USD":
        return None
    try:
        price = Decimal(str(product["price"]["amount"]))
        if price.is_finite() and price >= 0 and price == price.quantize(Decimal("0.01")):
            return price
    except InvalidOperation:
        pass
    return None


def product_variants(product):
    inventory = product.get("demo_inventory") if product else None
    return (inventory.get("variants") or []) if inventory else []


def get_shop(store, database_url, owner):
    with store.connect() as db:
        allowed = allowed_sections(store, db, owner)
        lines = [
            row
            for row in db.execute(
                """SELECT product_id, sku, storefront, title, quantity, options
                   FROM portal_shop_items WHERE user_id=? ORDER BY added_at DESC, product_id, sku""",
                (owner,),
            )
            if row["storefront"] in allowed
        ]
    products = load_shop_products(database_url, {row["product_id"] for row in lines})
    wishlist, cart = [], []
    subtotal = Decimal(0)
    for row in lines:
        match = products.get(row["product_id"])
        product = match[1] if match and match[0] in allowed else None
        item = {key: row[key] for key in ("product_id", "storefront", "title")} | {
            "product": product
        }
        if not row["sku"]:
            wishlist.append(item)
            continue
        variant = next((v for v in product_variants(product) if v["sku"] == row["sku"]), None)
        available = variant["quantity"] if variant else 0
        price = price_in_usd(product)
        unit_price = format(price, ".2f") if price is not None else None
        line_total = None
        if price is not None and available >= row["quantity"]:
            total = price * row["quantity"]
            subtotal += total
            line_total = format(total, ".2f")
        cart.append(
            item
            | {
                "sku": row["sku"],
                "quantity": row["quantity"],
                "available_quantity": available,
                "options": variant["options"] if variant else json.loads(row["options"]),
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )
    return {
        "wishlist": wishlist,
        "cart": cart,
        "cart_count": sum(line["quantity"] for line in cart),
        "subtotal": format(subtotal, ".2f"),
        "currency": "USD",
    }


def put_item(db, owner, product_id, storefront, title, sku="", quantity=1, options=None):
    exists = db.execute(
        "SELECT 1 FROM portal_shop_items WHERE user_id=? AND product_id=? AND sku=?",
        (owner, product_id, sku),
    ).fetchone()
    if (
        not exists
        and db.execute(
            "SELECT count(*) FROM portal_shop_items WHERE user_id=?", (owner,)
        ).fetchone()[0]
        >= MAX_LINES
    ):
        raise HTTPException(409, "Your wishlist and cart are full. Remove an item to add another.")
    db.execute(
        """INSERT INTO portal_shop_items
           (user_id, product_id, sku, storefront, title, quantity, options)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT (user_id, product_id, sku) DO UPDATE SET
           storefront=excluded.storefront, title=excluded.title,
           quantity=excluded.quantity, options=excluded.options""",
        (owner, product_id, sku, storefront, title, quantity, json.dumps(options or {})),
    )


def delete_item(db, owner, product_id, sku):
    db.execute(
        "DELETE FROM portal_shop_items WHERE user_id=? AND product_id=? AND sku=?",
        (owner, product_id, sku),
    )


def apply_change(store, db, owner, change, products):
    allowed = allowed_sections(store, db, owner)
    action, product_id, sku = change.action, change.product_id, change.sku
    if action in ("remove", "unsave"):
        delete_item(db, owner, product_id, sku or "")
        return

    storefront, product = available_product(products, product_id, allowed)
    if action == "save":
        put_item(db, owner, product_id, storefront, product["title"])
        return

    if price_in_usd(product) is None:
        raise HTTPException(409, "This listing does not have a usable USD price")
    variants = product_variants(product)
    if not variants:
        raise HTTPException(409, "Availability is unavailable for this item")
    if sku is None and len(variants) != 1:
        raise HTTPException(409, "Choose a size, color, or other variant first")
    variant = next((item for item in variants if item["sku"] == sku), None) if sku else variants[0]
    if not variant:
        raise HTTPException(409, "That variant is no longer available. Choose another variant.")
    sku = variant["sku"]
    current = db.execute(
        "SELECT quantity FROM portal_shop_items WHERE user_id=? AND product_id=? AND sku=?",
        (owner, product_id, sku),
    ).fetchone()
    if action == "quantity" and not current:
        raise HTTPException(404, "This item is no longer in your cart")
    quantity = (
        change.quantity if action == "quantity" else (current["quantity"] if current else 0) + 1
    )
    if quantity > min(MAX_QUANTITY, variant["quantity"]):
        raise HTTPException(409, "There are not enough units available for that quantity")
    if action == "move":
        saved = db.execute(
            "SELECT 1 FROM portal_shop_items WHERE user_id=? AND product_id=? AND sku=''",
            (owner, product_id),
        ).fetchone()
        if not saved:
            raise HTTPException(404, "This item is no longer in your wishlist")
        delete_item(db, owner, product_id, "")
    put_item(db, owner, product_id, storefront, product["title"], sku, quantity, variant["options"])


def change_shop(store, database_url, owner, change):
    with store.connect() as db:
        allowed_sections(store, db, owner)
    identity, replay = store.claim_request(
        owner, "portal-shop", str(change.operation_id), change.model_dump(exclude={"operation_id"})
    )
    if replay is None:
        try:
            products = (
                {}
                if change.action in ("remove", "unsave")
                else load_shop_products(database_url, (change.product_id,))
            )
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                apply_change(store, db, owner, change, products)
                store.complete_request(db, identity, {"updated": True})
        except Exception:
            store.release_request(identity)
            raise
    return get_shop(store, database_url, owner)
