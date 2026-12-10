"""Coordinate shopping shortcuts against saved results and cart state."""

import re

import psycopg
from fastapi import HTTPException

from app.catalog import CatalogError
from app.commerce_errors import IntentError
from app.commerce_models import IntentPlan, preference_view, shopping_state_for
from app.commerce_storefront import handle_storefront_turn
from app.portal_shop import allowed_sections, owned_shop_chat, price_in_usd
from app.portal_shop_chat import MAX_TURN_ITEMS
from app.sales_cart import (
    remove_priciest,
    shopping_response,
    update_saved_products,
    variant_choices,
)
from app.sales_requests import CHEAPER, NUMBER, NUMBERS, PLURAL, sales_action
from app.sales_results import (
    compare_candidates,
    comparison_winners,
    decision_reply,
    displayed_products,
    evidence_comparison,
    latest_saved,
    product_groups,
    select_from_results,
    shortlisted_groups,
    single_selection,
    subject_key,
)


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


def find_and_compare(store, record, body, identity, action, search, handler):
    cid = record["id"]
    with store.connect() as db:
        reset_id, _ = latest_saved(db, cid, "reset")
        _, latest = latest_saved(db, cid, "catalog", reset_id or 0)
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
        reset_id, _ = latest_saved(db, cid, "reset")
        latest_id, latest = latest_saved(db, cid, "catalog", reset_id or 0)
        shortlist_id, shortlist = latest_saved(db, cid, "shortlist", reset_id or 0)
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
                winners = comparison_winners(selected, criterion)
                if not winners or len(winners) != 1:
                    problem = (
                        "The lowest prices are tied."
                        if criterion == "price"
                        else "The highest listed ratings are tied."
                        if winners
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
