"""Run explicit comparison and basket steps after a validated product search."""

import re
from dataclasses import dataclass
from typing import Literal

import psycopg
from fastapi import HTTPException

from app.catalog import CatalogError
from app.commerce_models import IntentPlan, shopping_state_for
from app.portal_shop import ShopItemChange, allowed_sections, load_shop_products, price_in_usd
from app.portal_shop_chat import apply_chat_item_changes, required_variants
from app.sales_assistant import (
    CATALOG_RESULT,
    CHEAPER,
    NUMBERS,
    SIZE,
    decision_reply,
    displayed_products,
    latest_saved,
    select_from_results,
    shopping_response,
    size_variants,
)
from app.sales_decision import listing_rating


@dataclass(frozen=True)
class SearchSequence:
    search: str
    operation: Literal["compare", "save", "add"]
    criterion: Literal["price", "rating"]
    size: str = ""
    reference: str = ""
    first_two: bool = False


def parse_search_sequence(message):
    match = re.fullmatch(
        r"(?P<search>(?:(?:can|could|would) you |please )?(?:find|show|recommend|suggest|look for) .+?)"
        r"[,;.!?]?(?:\s+(?:and then|and|then))?\s+compare "
        r"(?:(?P<selection>them|the results|the first two)|it (?:with|to|against) (?P<reference>.+?))"
        r"(?:(?:[,;.!?]?\s+(?:and then|and|then)\s+|[;.!?]\s+)(?P<verb>add|put|save|wishlist) "
        rf"(?P<target>{CHEAPER}|(?:the )?higher[- ]rated (?:one|item|option)|it)"
        rf"(?: (?:in|with) size (?P<size>{SIZE}))?"
        r"(?: (?:in|into|to) (?:my |the )?(?P<destination>cart|wishlist|basket))?"
        r"(?P<condition>,? if (?:it(?:'s| is) )?(?:available|in stock))?)?[.!?]?",
        message.strip(),
        re.I,
    )
    if not match:
        return None
    verb = (match["verb"] or "").casefold()
    operation = "compare" if not verb else "save" if verb in {"save", "wishlist"} else "add"
    destination = (match["destination"] or "").casefold()
    reference = (match["reference"] or "").casefold()
    if destination and (destination == "wishlist") != (operation == "save"):
        return None
    if (match["size"] or match["condition"]) and operation != "add":
        return None
    if (match["target"] or "").casefold() == "it" and not reference:
        return None
    if reference and not re.fullmatch(
        r"(?:(?:can|could|would) you |please )?(?:find|show)(?: me)? (?:a |an )?cheaper "
        r"(?:one|option|pair|alternative)",
        match["search"],
        re.I,
    ):
        return None
    criterion = "rating" if re.search(r"higher[- ]rated", match["target"] or "", re.I) else "price"
    return SearchSequence(
        match["search"],
        operation,
        criterion,
        (match["size"] or "").casefold(),
        reference,
        (match["selection"] or "").casefold() == "the first two",
    )


def comparison_reference(store, record, subject, sort):
    active = shopping_state_for(record).active()
    if not active:
        return None, None
    with store.connect() as db:
        reset_id, _ = latest_saved(
            db, record["id"], "json_extract(c.metadata,'$.intent.intent')='reset'"
        )
        _, snapshot = latest_saved(db, record["id"], CATALOG_RESULT, reset_id or 0)
    if match := re.fullmatch(r"(?:the )?option ([a-z]+)", subject):
        if match[1] in NUMBERS and NUMBERS[match[1]] > 0:
            subject = f"option {NUMBERS[match[1]]}"
    choices = select_from_results(snapshot, subject, sort)
    if len(choices) != 1 or not any(
        row["product_id"] == choices[0]["product_id"] for row in active.shown
    ):
        return None, None
    reference = choices[0]
    message = f"Find one cheaper option than {reference['product_id']} for task {active.id}"
    return reference, (
        message,
        IntentPlan(
            intent="cheaper",
            scope="shopping",
            evidence=message,
            task_id=active.id,
            recommendation_requested=True,
        ),
    )


def ask_comparison_reference(store, record, body, identity, policy_reply, policy):
    reply = "Which displayed option should I use as the price reference?"
    if policy_reply:
        reply += "\n\n" + policy_reply
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.check_commit_access(db, record["id"])
        return shopping_response(
            store, db, record, body, identity, reply, service_topics=list(policy)
        )


def prepare_sequence_commit(
    store, database_url, owner, conversation_id, sequence, reference, sort, commerce
):
    if commerce["action"] != "recommend":
        return None
    products = displayed_products(commerce["products"], sort)
    compared = (
        [products[0], reference]
        if products and reference
        else products[:2]
        if sequence.first_two
        else products
    )
    if not 2 <= len(compared) <= 5 or any(price_in_usd(product) is None for product in compared):
        commerce["reply"] += "\n\nChoose two to five priced options for the comparison."
        return None
    compared = [{**product, "display_position": index} for index, product in enumerate(compared, 1)]
    commerce["reply"] += "\n\n" + decision_reply(compared, sequence.criterion)
    if sequence.operation == "compare":
        return None
    scores = [
        -price_in_usd(product) if sequence.criterion == "price" else listing_rating(product)
        for product in compared
    ]
    if any(score is None for score in scores) or scores.count(max(scores)) != 1:
        commerce["reply"] += "\n\nWhich option should I use?"
        return None
    winner = compared[scores.index(max(scores))]
    product_id = winner["product_id"]
    try:
        catalog = load_shop_products(database_url, {product_id})
    except (CatalogError, psycopg.Error, OSError):
        commerce["reply"] += (
            "\n\nI couldn’t refresh the listing. Please try the basket request again."
        )
        return None
    current = catalog.get(product_id, (None, None))[1]
    if current is None or price_in_usd(winner) != price_in_usd(current):
        commerce["reply"] += "\n\nThe listing changed. Choose from refreshed results."
        return None
    if sequence.criterion == "rating" and listing_rating(winner) != listing_rating(current):
        commerce["reply"] += "\n\nThe listed rating changed. Compare the refreshed results first."
        return None
    # A relative search may act only on the newly found option.
    if reference and product_id == reference["product_id"]:
        commerce["reply"] += "\n\nWhich option should I use?"
        return None
    available = []
    if sequence.size:
        available = [
            variant for variant in size_variants(current, sequence.size) if variant["quantity"] > 0
        ]
        if not available:
            commerce["reply"] += (
                f"\n\nSize {sequence.size.upper()} is unavailable for the selected option."
            )
            return None
    change = ShopItemChange(
        action=sequence.operation,
        product_id=product_id,
        sku=available[0]["sku"] if len(available) == 1 else None,
    )

    def commit(db):
        allowed = allowed_sections(store, db, owner)
        try:
            if picker := required_variants([change], catalog, allowed):
                if available:
                    product = picker[0]["product"]
                    inventory = product["demo_inventory"]
                    picker[0]["product"] = {
                        **product,
                        "demo_inventory": {**inventory, "variants": available},
                    }
                commerce.update(
                    sales_variants=picker,
                    sales_pending={
                        "result_id": None,
                        "ids": [product_id],
                        "compared": [],
                        "size": sequence.size,
                    },
                    reply=commerce["reply"] + "\n\nChoose a variant and I’ll add it.",
                )
                return
            reply, extra = apply_chat_item_changes(
                store, db, owner, conversation_id, [change], catalog
            )
        except HTTPException as exc:
            if exc.status_code not in {404, 409}:
                raise
            commerce["reply"] += "\n\n" + str(exc.detail)
        else:
            commerce.update(
                extra,
                action="basket",
                sales_search_result=True,
                basket_comparison=compared,
                reply=commerce["reply"] + "\n\n" + reply,
            )

    return commit
