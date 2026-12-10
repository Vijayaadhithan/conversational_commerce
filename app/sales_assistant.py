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
from app.commerce_replies import card_reply, compare_prices
from app.portal_shop import (
    PRODUCT_ID,
    SKU,
    ShopItemChange,
    allowed_sections,
    load_shop_products,
    owned_shop_chat,
    price_in_usd,
)
from app.portal_shop_chat import (
    MAX_TURN_ITEMS,
    apply_chat_item_changes,
    required_variants,
    saved_turn,
    store_reply,
)
from app.request_runtime import check_deadline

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


@dataclass(frozen=True)
class SalesAction:
    kind: Literal["shortlist", "compare", "add", "compare_and_add", "variant", "cancel"]
    subject: str = ""
    counts: tuple[tuple[str, int], ...] = ()


NUMBERS = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
NUMBERS.update({"a": 1, "an": 1, "couple": 2})
NUMBER = "|".join([r"[0-9]{1,3}", *NUMBERS])
COUNTED = rf"(?P<count>{NUMBER})\s+(?:(?:(?:products?|options?|items?)\s+)?(?:from|of|for)\s+)?(?P<name>.+)"
PLURAL = {"them", "these", "those", "both", "all", "these options", "those products", "the two"}
ADD_CART = re.compile(
    r"^(?:add|put|place)\s+(.+?)\s+(?:to|in|into)\s+(?:(?:my|the|teh)\s+)?"
    r"(?:shopping\s+)?(?:cart|car)$"
)
CATALOG_RESULT = "json_extract(c.metadata,'$.action') IN ('recommend','multi')"
SHORTLIST_RESULT = "json_extract(c.metadata,'$.sales_shortlist') = 1"


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def sales_action(message, has_variant_selection):
    if has_variant_selection:
        return SalesAction("variant")
    text = normalized(message).strip(" .!?")
    text = re.sub(r"^(?:(?:please|can you|could you|would you)\s*[, ]\s*)+", "", text)
    text = re.sub(r"\s*,?\s+please$", "", text)
    if text in {"cancel", "cancel that", "cancel the cart request", "never mind", "nevermind"}:
        return SalesAction("cancel")
    combined = re.fullmatch(
        r"compare\s+(.+?)(?:,?\s+(?:and|then))\s+(?:add|put)\s+"
        r"(?:the\s+)?(?:cheaper|less expensive|lowest-priced)\s+(?:one|option|item)"
        r"(?:\s+(?:to|in)\s+(?:my |the )?cart)?",
        text,
    )
    if combined:
        return SalesAction("compare_and_add", combined[1])
    if match := re.fullmatch(r"(?:compare|show the difference between)\s+(.+)", text):
        return SalesAction("compare", re.sub(r"\s+(?:side[- ]by[- ]side|for me)$", "", match[1]))
    if match := ADD_CART.fullmatch(text):
        return SalesAction("add", match[1])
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


def compare_shortlist(snapshot, subject):
    if subject in PLURAL or subject_key(subject) == ("shortlist",):
        return snapshot.get("products", [])
    name = subject_key(subject)
    matches = [g for g in product_groups(snapshot) if subject_key(g.get("query", "")) == name]
    return matches[0]["products"] if len(matches) == 1 else []


def comparison_reply(products):
    positions = [p.get("display_position", i) for i, p in enumerate(products, 1)]
    return (
        compare_prices(products, positions)
        + "\n"
        + card_reply(products, compare=True, compact=True)
        + "\nPrices are historical USD."
    )


def add_shortlist(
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
):
    cid = record["id"]
    changes = [
        ShopItemChange(action="add", product_id=product_id, sku=variants.get(product_id))
        for product_id in ids
    ]
    try:
        catalog = load_shop_products(database_url, set(ids))
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            check_deadline()
            allowed = allowed_sections(store, db, owner)
            record = owned_shop_chat(db, owner, cid, allowed)
            if pending_id is not None and latest_saved(db, cid)[0] != pending_id:
                raise HTTPException(409, "That variant request is no longer active.")
            pinned = saved_turn(db, cid, result_id)
            if not pinned.get("sales_shortlist") or not set(ids) <= {
                item["product_id"] for item in pinned.get("products", [])
            }:
                raise HTTPException(
                    409, "That shortlist changed. Choose products from the current shortlist."
                )
            if picker := required_variants(changes, catalog, allowed):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Choose the available variants and I’ll add these items.",
                    sales_variants=picker,
                    sales_pending={"result_id": result_id, "ids": ids, "compared": compared},
                )
            reply, extra = apply_chat_item_changes(store, db, owner, cid, changes, catalog)
            if compared:
                choices = [
                    item for item in pinned["products"] if item["product_id"] in set(compared)
                ]
                reply = comparison_reply(choices) + "\n\n" + reply
                extra["basket_comparison"] = choices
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


def variant_choices(picker, subject):
    aliases = {"small": "s", "medium": "m", "large": "l", "extra large": "xl"}
    if not subject or len(picker) != 1:
        return {}
    product = picker[0]["product"]
    wanted = aliases.get(subject, subject)
    matches = [
        variant["sku"]
        for variant in product["demo_inventory"]["variants"]
        if variant["quantity"] >= picker[0]["units"]
        and any(
            aliases.get(normalized(value), normalized(value)) == wanted
            for value in variant["options"].values()
        )
    ]
    return {product["product_id"]: matches[0]} if len(matches) == 1 else {}


def sales_turn(store, database_url, owner, record, body, identity):
    action = sales_action(body.message, body.cart_variants is not None)
    if action is None:
        return None
    cid = record["id"]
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
                    "That variant request is no longer active. Ask me to add your shortlist again.",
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
            result_id, ids, compared = pending["result_id"], pending["ids"], pending["compared"]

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
            if not active and not explicit:
                return None
            if not shortlist_id:
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "Show me which products you want to shortlist first.",
                )
            if action.kind in {"compare", "compare_and_add"}:
                choices = compare_shortlist(shortlist, action.subject)
                if not choices and action.kind == "compare" and not explicit:
                    return None
                if not 2 <= len(choices) <= 5 or any(
                    price_in_usd(item) is None for item in choices
                ):
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        "Which two to five priced options from your shortlist should I compare?",
                    )
                ids = [item["product_id"] for item in choices]
                if action.kind == "compare":
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        comparison_reply(choices),
                        action="compare",
                        products=choices,
                        sales_compared=ids,
                    )
                if len(choices) != 2 or price_in_usd(choices[0]) == price_in_usd(choices[1]):
                    return shopping_response(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        "Which option should I add? I need two options with different prices to pick the cheaper one.",
                    )
                compared = ids
                ids = [min(choices, key=price_in_usd)["product_id"]]
            else:
                if action.subject not in PLURAL and not explicit:
                    return None
                ids = [row["product_id"] for row in shortlist["products"]]
                if not explicit and last.get("sales_compared"):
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
            result_id, choices = shortlist_id, {}
    return add_shortlist(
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
        last_id if action.kind == "variant" else None,
    )
