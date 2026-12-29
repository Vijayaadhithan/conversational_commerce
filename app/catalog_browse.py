"""Read curated storefront pages directly from the published catalog."""

from typing import NamedTuple

import psycopg

from app.catalog import CatalogError
from app.catalog_enrichment import apparel_claims
from app.catalog_pdp import pdp_presentation
from app.demo_inventory import inventory_payload
from app.storefronts import STOREFRONTS

DEFAULT_PAGE_SIZE = 5
MAX_PAGE_SIZE = 12


class Collection(NamedTuple):
    family: str
    title: str = ""
    exclude: str = ""


# Order matches the collection tabs. Some imported categories include accessories or books.
COLLECTIONS = {
    "clothing": (
        Collection(
            "apparel",
            r"\m(shirts?|tees?|blouses?)\M",
            r"\m(cuff[ -]?links?|tie (bars?|clips?)|collar stays?|shirt (stays?|clips?|extenders?|hangers?)|hoodies?|sweatshirts?|tank tops?)\M",
        ),
        Collection(
            "apparel",
            r"\m(dress(es)?|sundress(es)?|gowns?)\M",
            r"\m(dress (shirts?|uniforms?|socks?|pants?|shoes?)|fancy dress|doll|sewing pattern)\M",
        ),
        Collection(
            "apparel",
            r"\m(jackets?|windbreakers?|overshirts?)\M",
            r"\m(figma|action figure|fishing rod|rod cover)\M",
        ),
        Collection(
            "apparel",
            r"\m(sweaters?|cardigans?|knitwear|pullovers?)\M",
            r"\m(clips?|pins?|diy kits?|sewing patterns?)\M",
        ),
    ),
    "beauty": (
        Collection("skin_care"),
        Collection(
            "hair_care",
            r"\m(shampoos?|conditioners?|hair (oils?|colou?r|masks?|spray|serums?)|mousse|pomade)\M",
            r"\m(pumps?|dispensers?|manuals?)\M",
        ),
        Collection("makeup", exclude=r"\m(books?|manuals?|sketchbooks?|tattoo designs)\M"),
        Collection(
            "fragrance",
            r"\m(perfumes?|colognes?|fragrance|eau de (parfum|toilette|cologne)|edp|edt)\M",
            r"\m(auctions?|empty|fixatives?|perfume making)\M",
        ),
    ),
    "footwear": (
        Collection(
            "footwear",
            r"\mrunning\M.*\m(shoes?|sneakers?|trainers?)\M",
            r"\m[0-9]+[- ]pair pack\M.*\([^)]*\mshoe( size)? [0-9]",
        ),
        Collection("footwear", r"\m(sneakers?|trainers?)\M"),
        Collection("footwear", r"\m(sandals?|flip[- ]flops?)\M"),
        Collection("footwear", r"\mboots?\M"),
    ),
    "fashion": (
        Collection(
            "bags",
            r"\m(bags?|handbags?|backpacks?|purses?|totes?|clutches?)\M",
            r"\m(organizers?|inserts?|replacement straps?|manicure sets?)\M",
        ),
        Collection("jewelry"),
        Collection("watches", exclude=r"\m(watch (bands?|straps?)|replacement bands?)\M"),
        Collection("accessories"),
    ),
}


class CatalogChanged(Exception):
    pass


def catalog_product(product_id, document, quantity, variants, *, image_limit=1, profile=None):
    presentation = pdp_presentation(document, profile)
    brand_value = (
        document["brand"]["value"]
        if document.get("brand")
        else (profile.get("resolved_brand") if isinstance(profile, dict) else None)
    )
    return {
        "product_id": product_id,
        "title": document["title"],
        "brand": {"value": brand_value} if brand_value else None,
        "price": {key: document["price"][key] for key in ("amount", "currency")},
        "attributes": apparel_claims(document),
        "image_urls": document["image_urls"][:image_limit],
        "demo_inventory": inventory_payload(quantity, variants),
        **presentation,
    }


def catalog_browse(
    database_url,
    storefront,
    collection,
    max_price,
    cursor,
    page_size=DEFAULT_PAGE_SIZE,
    in_stock=False,
):
    family, pattern, exclude = COLLECTIONS[storefront][collection]
    domain = STOREFRONTS[storefront]["domain"]
    with psycopg.connect(
        database_url, connect_timeout=3, options="-c statement_timeout=5000"
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        active = db.execute(
            "SELECT import_id FROM commerce.catalog_active WHERE singleton"
        ).fetchone()
        if not active:
            raise CatalogError("No active catalog")
        (import_id,) = active
        expected, after = cursor.split(".", 1) if cursor else (import_id, "")
        if expected != import_id:
            raise CatalogChanged

        filters = ["p.import_id=%s", "p.domain=%s", "p.family=%s", "p.product_id > %s"]
        params = [import_id, domain, family, after]
        if pattern:
            filters.append("p.title ~* %s")
            params.append(pattern)
        if exclude:
            filters.append("p.title !~* %s")
            params.append(exclude)
        if storefront == "footwear":
            filters.append("p.title !~* %s")
            params.append(
                r"\m(charms?|cleaners?|insoles?|laces?|socks?|key[- ]?(chains?|rings?)|"
                r"shoe trees?|boot (trays?|holders?)|toe guards?|cushions?|"
                r"replacement heels?|polish|deodorizers?)\M"
            )
        if max_price is not None:
            filters.append("p.historical_price <= %s")
            params.append(max_price)
        if in_stock:
            filters.append("d.quantity > 0")
        rows = db.execute(
            """SELECT p.product_id, p.document, d.quantity, d.variants, pdp.profile
                FROM commerce.catalog_products p
                LEFT JOIN commerce.demo_inventory d USING (import_id, product_id)
                LEFT JOIN commerce.catalog_pdp_profiles pdp USING (import_id, product_id)
                WHERE """
            + " AND ".join(filters)
            + " ORDER BY p.product_id LIMIT %s",
            [*params, page_size + 1],
        ).fetchall()

    return {
        "products": [
            catalog_product(product_id, document, quantity, variants, profile=pdp_profile)
            for product_id, document, quantity, variants, pdp_profile in rows[:page_size]
        ],
        "next_cursor": f"{import_id}.{rows[page_size - 1][0]}" if len(rows) > page_size else None,
    }
