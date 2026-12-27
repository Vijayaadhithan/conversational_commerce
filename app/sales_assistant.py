"""Coordinate shopping shortcuts against saved results and cart state."""

import re

import psycopg
from fastapi import HTTPException

from app.catalog import CatalogError
from app.commerce_errors import IntentError
from app.commerce_models import (
    RECENT_PRODUCT_LIMIT,
    IntentPlan,
    preference_view,
    shopping_state_for,
)
from app.commerce_storefront import handle_storefront_turn
from app.commerce_text import garment_mismatch, product_keys
from app.portal_shop import allowed_sections, owned_shop_chat, price_in_usd
from app.portal_shop_chat import MAX_TURN_ITEMS
from app.sales_cart import (
    remove_priciest,
    shopping_response,
    update_saved_products,
    variant_choices,
)
from app.sales_decision import listing_rating
from app.sales_requests import CHEAPER, NUMBER, NUMBERS, PLURAL, SalesAction, sales_action
from app.sales_results import (
    GARMENT_REFERENCE,
    ORDINAL_REFERENCE,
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
from app.search_models import MAX_SEARCH_RESULTS


def batch_turn(store, db, record, body, identity, action, latest):
    if latest and not latest.get("products") and action.kind != "current_offer":
        return shopping_response(
            store,
            db,
            record,
            body,
            identity,
            "There are no matching items to sort. You can change a filter or ask me to use the previous list.",
            action="answer",
        )
    if action.kind == "current_offer":
        has_batch = bool(latest.get("products") and len(latest.get("groups", [])) <= 1)
        question = (
            "Would you like to see the three lowest-priced options from these results?"
            if has_batch
            else "Which products would you like me to look for?"
        )
        _, last = latest_saved(db, record["id"])
        if has_batch and last.get("offered_price_sort"):
            shown = displayed_products(latest["products"], body.sales_result_sort)
            priced = [
                (price_in_usd(row), i)
                for i, row in enumerate(shown, 1)
                if price_in_usd(row) is not None
                and (row.get("demo_inventory") or {}).get("quantity", 1) > 0
            ]
            if priced:
                amount, pos = min(priced)
                reply = f"I can’t verify live discounts. Among the options in demo stock, option {pos} has the lowest historical price at ${amount:.2f}."
                if last.get("offered_lowest"):
                    reply = f"Option {pos} at ${amount:.2f} is the lowest historical price I can verify in demo stock. Today’s discounts aren't available in this catalog."
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    reply + " " + question,
                    action="answer",
                    offered_price_sort=True,
                    offered_lowest=True,
                )
        return shopping_response(
            store,
            db,
            record,
            body,
            identity,
            "I have historical listing prices. I can’t verify today’s offers or discounts. "
            + question,
            action="answer",
            offered_price_sort=has_batch,
        )
    products = latest.get("products", [])
    if not products or len(latest.get("groups", [])) > 1:
        return shopping_response(
            store,
            db,
            record,
            body,
            identity,
            "Which results should I use? Name the product group or ask me to find options first.",
        )
    if action.kind == "repeat_batch_operation":
        if not latest.get("batch_operation"):
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "What would you like me to do with those results?",
            )
        reply = latest["reply"]
    elif action.kind == "sort_rating":
        products = sorted(products, key=lambda row: listing_rating(row) or 0, reverse=True)
        reply = "I’ve sorted these options by highest customer rating."
        if len(products) == 1 and (rating := listing_rating(products[0])) is not None:
            reply = f"Only one item matches. Its customer rating is {rating:g} out of 5."
        if any(listing_rating(row) is None for row in products):
            reply += " Listings without a rating are at the end."
    else:
        if not 1 <= action.position <= MAX_SEARCH_RESULTS:
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                f"Choose between 1 and {MAX_SEARCH_RESULTS} options from these results.",
            )
        priced = [row for row in products if price_in_usd(row) is not None]
        products = sorted(priced, key=price_in_usd)[: action.position]
        if not products:
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "These listings have no recorded USD prices. I can look for other options.",
                action="answer",
            )
        reply = (
            f"I found {len(products)} {'option' if len(products) == 1 else 'options'} "
            "with the lowest listed prices in this batch."
        )
        if len(products) == 1:
            reply = f"The lowest listed price here is ${price_in_usd(products[0]):.2f}."
        if len(products) < action.position:
            reply += f" Only {len(products)} had a recorded USD price."
    products = [{**row, "display_position": index} for index, row in enumerate(products, 1)]
    state = shopping_state_for(record)
    source = product_groups(latest)
    task_id = source[0]["task_id"] if source else state.active_task_id
    task = next((task for task in state.tasks if task.id == task_id), None)
    if task:
        shown = {row["product_id"] for row in products}
        previous = {
            row["product_id"]: row
            for row in [*task.recently_shown, *task.shown]
            if row["product_id"] not in shown
        }
        task.recently_shown = list(previous.values())[-RECENT_PRODUCT_LIMIT:]
        task.shown = products
        task.focused_positions = []
        task.focused_product_ids = []
        task.comparison_ids = []
        state.active_task_id = task.id
        state.displayed_task_ids = [task.id]
        state.turns += 1
    return shopping_response(
        store,
        db,
        record,
        body,
        identity,
        reply,
        action="recommend",
        batch_operation=latest.get("batch_operation")
        if action.kind == "repeat_batch_operation"
        else action.kind,
        products=products,
        shopping_state=state if task else None,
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
        db.execute("BEGIN IMMEDIATE")
        last_id, last = latest_saved(db, cid)
        if action.kind == "accept_offer":
            if not last.get("offered_price_sort"):
                return None
            action = SalesAction("cheapest", position=3)
        if action.kind in {"variant", "cancel"}:
            pending = last.get("sales_pending")
            if not pending:
                if body.cart_variants is None:
                    return None
            elif action.kind == "variant" and body.cart_variants is None:
                if not variant_choices(last["sales_variants"], action.subject):
                    if not re.search(r"\b(?:size|color|colour|variant)\b", body.message, re.I):
                        return None
        record = owned_shop_chat(db, owner, cid, allowed_sections(store, db, owner))
        reset_id, _ = latest_saved(db, cid, "reset")
        latest_id, latest = latest_saved(db, cid, "catalog", reset_id or 0)
        shortlist_id, shortlist = latest_saved(db, cid, "shortlist", reset_id or 0)
        if action.kind == "compare_marked":
            if (
                action.subject.startswith("i ")
                and not last.get("awaiting_marks")
                and not body.result_context
            ):
                return None
            batch_id, batch = latest_saved(db, cid, "batch", reset_id or 0)
            context = body.result_context
            marked = context.marked if context and context.turn_id == batch_id else []
            by_id = {p["product_id"]: p for p in batch.get("products", [])}
            if not (
                2 <= len(marked) <= 5
                and len(marked) == len(set(marked))
                and set(marked) <= by_id.keys()
            ):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "I can’t see two current selections yet. Tick Compare on 2 to 5 results, or give me their option numbers."
                    if not last.get("awaiting_marks")
                    else "The checkmarks haven’t reached this chat. Which option numbers should I use?",
                    awaiting_marks=True,
                )
            selected = [by_id[k] for k in marked]
            if record.get("storefront_id") == "clothing" and garment_mismatch(
                action.subject, selected
            ):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "The checked items don’t match what you described. Could you check the selections or give me the option numbers?",
                    awaiting_marks=True,
                )
            if (
                last.get("sales_compared") == marked
                and last.get("sales_comparison_result") == batch_id
                and action.subject.startswith("i ")
            ):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    f"Yes, I can see the {len(marked)} items you marked. Which detail would you like to compare more closely?",
                    action="answer",
                    sales_compared=marked,
                    sales_comparison_result=batch_id,
                )
            reply = (
                decision_reply(selected, "price")
                if all(price_in_usd(p) is not None for p in selected)
                else "Here are the selected listings side by side. Some prices are unavailable."
            )
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                reply,
                action="compare",
                products=selected,
                sales_compared=marked,
                sales_comparison_result=batch_id,
            )
        if action.kind == "explain_filter":
            _, batch = latest_saved(db, cid, "batch", reset_id or 0)
            groups = product_groups(batch)
            if record.get("storefront_id") != "clothing" or len(groups) != 1:
                return None
            task = shopping_state_for(record).active()
            color = task.filters.attributes.get("color") if task else None
            rows = batch.get("products", [])
            if not (
                color
                and rows
                and groups[0]["task_id"] == task.id
                and re.search(r"\b" + re.escape(color) + r"\b", body.message, re.I)
                and product_keys(task.query, storefront_id="clothing")
                & product_keys(body.message, storefront_id="clothing")
                and (batch.get("search") or {})
                .get("filters_applied", {})
                .get("attributes", {})
                .get("color")
                == color
            ):
                return None
            count = len(rows)
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                f"I narrowed {task.query} to {color}. The current selection has {count} matching "
                f"{'listing' if count == 1 else 'listings'} after applying your filters.",
                action="details",
                products=rows,
            )
        if action.kind == "acknowledge_unseen":
            if not latest.get("unseen_results"):
                return None
            return shopping_response(
                store,
                db,
                record,
                body,
                identity,
                "Yes. You asked for options you haven’t seen in this chat. I left out the earlier products.",
                action="answer",
            )
        if action.kind in {"sort_rating", "cheapest", "current_offer", "repeat_batch_operation"}:
            _, batch = latest_saved(db, cid, "batch", reset_id or 0)
            if (
                action.kind == "repeat_batch_operation"
                and not batch.get("products")
                and latest.get("products")
            ):
                # An explicit reference to a displayed batch can cross a failed
                # refinement, never a reset or a change of product.
                current = (batch.get("preferences") or {}).get("active_task_id")
                if current and current == (latest.get("preferences") or {}).get("active_task_id"):
                    batch = {
                        **latest,
                        "batch_operation": "previous_list",
                        "reply": "Here’s the previous list. These items may not match your latest filters.",
                    }
            return batch_turn(store, db, record, body, identity, action, batch)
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

        elif action.kind == "add_batch":
            result_id, batch = latest_saved(db, cid, "batch", reset_id or 0)
            ids = [p["product_id"] for p in batch.get("products", [])]
            if last.get("sales_comparison_result") == result_id and last.get("sales_compared"):
                ids = last["sales_compared"]
            if (
                not result_id
                or not 1 <= len(ids) <= MAX_TURN_ITEMS
                or len(set(ids)) != len(ids)
                or len(ids) != action.position
                or (body.result_context and body.result_context.turn_id != result_id)
                or last.get("action") not in {"recommend", "multi", "compare"}
            ):
                return shopping_response(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "I can’t match that count to an active list. Please select the items or give their option numbers. Your cart hasn’t changed.",
                )
            choices, compared = {}, []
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
                    ordinal = re.fullmatch(
                        rf"{ORDINAL_REFERENCE}(?: (?:one|option|item|pair|{GARMENT_REFERENCE}))?",
                        action.subject,
                    )
                    if price_choice or size or len(selected) > 1 or ordinal:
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
