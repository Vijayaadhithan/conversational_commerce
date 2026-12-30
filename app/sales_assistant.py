"""Coordinate shopping shortcuts against saved results and cart state."""

import re
from functools import partial

from app.commerce_models import shopping_state_for
from app.commerce_text import garment_mismatch, product_keys
from app.portal_shop import allowed_sections, get_shop, owned_shop_chat, price_in_usd
from app.portal_shop_chat import MAX_TURN_ITEMS
from app.sales_batches import batch_turn, find_and_compare, make_shortlist
from app.sales_cart import (
    matching_variant_skus,
    remove_priciest,
    shopping_response,
    update_saved_products,
    variant_choices,
    variant_feedback,
)
from app.sales_decision import listing_rating
from app.sales_requests import CHEAPER, NUMBER, NUMBERS, PLURAL, SIZE, SalesAction, sales_action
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
)


def _compare_marked(action, record, body, last, batch_id, batch, respond):
    if (
        action.subject.startswith("i ")
        and not last.get("awaiting_marks")
        and not body.result_context
    ):
        return None
    context = body.result_context
    marked = context.marked if context and context.turn_id == batch_id else []
    by_id = {p["product_id"]: p for p in batch.get("products", [])}
    if not (
        2 <= len(marked) <= 5 and len(marked) == len(set(marked)) and set(marked) <= by_id.keys()
    ):
        return respond(
            "I can’t see two current selections yet. Tick Compare on 2 to 5 results, or give me their option numbers."
            if not last.get("awaiting_marks")
            else "The checkmarks haven’t reached this chat. Which option numbers should I use?",
            awaiting_marks=True,
        )
    selected = [by_id[k] for k in marked]
    if record.get("storefront_id") == "clothing" and garment_mismatch(action.subject, selected):
        return respond(
            "The checked items don’t match what you described. Could you check the selections or give me the option numbers?",
            awaiting_marks=True,
        )
    if (
        last.get("sales_compared") == marked
        and last.get("sales_comparison_result") == batch_id
        and action.subject.startswith("i ")
    ):
        return respond(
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
    return respond(
        reply,
        action="compare",
        products=selected,
        sales_compared=marked,
        sales_comparison_result=batch_id,
    )


def _explain_color(record, body, batch, respond):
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
    return respond(
        f"I narrowed {task.query} to {color}. The current selection has {count} matching "
        f"{'listing' if count == 1 else 'listings'} after applying your filters.",
        action="details",
        products=rows,
    )


def _ranked_option(rows, criterion, respond):
    # The catalog records star averages and rating counts, not written-review counts.
    ranked = []
    for position, row in enumerate(rows, 1):
        count = (row.get("rating") or {}).get("count")
        score = (
            listing_rating(row)
            if criterion == "average"
            else count
            if type(count) is int and count > 0
            else None
        )
        if score is not None:
            ranked.append((score, position, row))
    if not ranked:
        return respond("These listings don’t include that rating information.", action="answer")
    best = max(entry[0] for entry in ranked)
    winners = [(pos, row) for score, pos, row in ranked if score == best]
    positions = [str(pos) for pos, _ in winners]
    numbers = (
        " and ".join(positions)
        if len(positions) <= 2
        else ", ".join(positions[:-1]) + ", and " + positions[-1]
    )
    label = f"Option {numbers} has" if len(winners) == 1 else f"Options {numbers} tie for"
    fact = (
        f"the highest rating at {best:g}/5"
        if criterion == "average"
        else f"the most ratings ({best:,})"
    )
    qualifier = " among the options with rating data" if len(ranked) < len(rows) else ""
    reply = f"{label} {fact}{qualifier}."
    if criterion == "count":
        reply += " Written review counts aren’t available separately."
    return respond(
        reply,
        action="answer",
        products=[dict(row, display_position=pos) for pos, row in winners],
        sales_metric=criterion,
    )


def sales_turn(store, database_url, owner, record, body, identity, search, handler):
    action = sales_action(body.message, body.cart_variants is not None)
    if action is None:
        return None
    if action.kind == "find_and_compare":
        return find_and_compare(store, record, body, identity, action, search, handler)
    if action.kind == "remove_priciest":
        return remove_priciest(store, database_url, owner, record, body, identity)
    shop = get_shop(store, database_url, owner) if action.kind == "cart_total" else None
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
                if not matching_variant_skus(last["sales_variants"], action.subject):
                    if not re.fullmatch(SIZE, action.subject) and not re.search(
                        r"\b(?:size|color|colour|variant)\b", body.message, re.I
                    ):
                        return None
        record = owned_shop_chat(db, owner, cid, allowed_sections(store, db, owner))
        respond = partial(shopping_response, store, db, record, body, identity)
        if shop is not None:
            count = shop["cart_count"]
            total = shop["subtotal"]
            reply = (
                f"Your cart subtotal is ${total} for {count} {'item' if count == 1 else 'items'}."
                if count
                else "Your cart is empty. Subtotal $0.00."
            )
            if any(line["line_total"] is None for line in shop["cart"]):
                reply = f"The available items total ${total}. Unavailable or unpriced items are excluded."
            return respond(reply, action="answer")
        reset_id, _ = latest_saved(db, cid, "reset")
        if action.kind == "ranked_option":
            batch_id, batch = latest_saved(db, cid, "batch", reset_id or 0)
            if len(batch.get("groups", [])) > 1:
                return respond("Which group of products should I compare?")
            if not batch.get("products") or (
                body.result_context and batch_id != body.result_context.turn_id
            ):
                return respond("Which products would you like to see first?")
            rows = displayed_products(batch["products"], body.sales_result_sort)
            return _ranked_option(rows, action.criterion, respond)
        latest_id, latest = latest_saved(db, cid, "catalog", reset_id or 0)
        shortlist_id, shortlist = latest_saved(db, cid, "shortlist", reset_id or 0)
        if action.kind in {"compare_marked", "explain_filter"}:
            batch_id, batch = latest_saved(db, cid, "batch", reset_id or 0)
            if action.kind == "explain_filter":
                return _explain_color(record, body, batch, respond)
            return _compare_marked(action, record, body, last, batch_id, batch, respond)
        if action.kind == "acknowledge_unseen":
            if not latest.get("unseen_results"):
                return None
            return respond(
                "Yes. You asked for options you haven’t seen in this chat. I left out the earlier products.",
                action="answer",
            )
        if action.kind in {
            "sort_rating",
            "cheapest",
            "best_three",
            "current_offer",
            "repeat_batch_operation",
        }:
            batch_id, batch = latest_saved(db, cid, "batch", reset_id or 0)
            if action.subject == "current" and batch_id != last_id:
                # A recent comparison, cart or detail view may have changed
                # the subject. Never silently pick from an older result set.
                return None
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
            return respond("Okay, I canceled the pending cart request.")
        if action.kind == "variant":
            selection = body.cart_variants
            pending = last.get("sales_pending")
            if not pending or (selection and selection.turn_id != last_id):
                return respond(
                    "That variant request is no longer active. Ask me to add the item again.",
                )
            choices = (
                selection.choices
                if selection
                else variant_choices(last["sales_variants"], action.subject)
            )
            required = {item["product"]["product_id"] for item in last["sales_variants"]}
            if set(choices) != required:
                return respond(
                    variant_feedback(last["sales_variants"], action.subject)
                    if selection is None
                    else "Choose a variant for each listed item.",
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
                return respond(
                    "I can’t match that count to an active list. Please select the items or give their option numbers. Your cart hasn’t changed.",
                )
            choices, compared = {}, []
        elif action.kind == "shortlist":
            if selections := shortlisted_groups(latest, action.counts):
                return make_shortlist(store, db, record, body, identity, selections)
            if action.subject == "shortlist" or action.subject.startswith("narrow"):
                return respond(
                    "Which products should I shortlist? Use the names of the groups shown in your results.",
                )
            return None
        else:
            explicit = "shortlist" in action.subject.split()
            active = shortlist_id is not None and latest_id == shortlist_id
            result_id, snapshot = (shortlist_id, shortlist) if explicit else (latest_id, latest)
            if not explicit and action.kind in {"add", "save_compared"} and result_id:
                # The latest nonempty catalog may predate an empty search or the
                # shopper's tab may still be showing a different batch.
                comparison_selection = action.kind == "save_compared" and bool(
                    last.get("sales_comparison_selection")
                )
                comparison_turn = comparison_selection or (
                    action.kind == "save_compared"
                    and last.get("sales_comparison_result") == latest_id
                    and bool(last.get("products"))
                )
                batch_id, _ = latest_saved(db, cid, "batch", reset_id or 0)
                valid_turns = {last_id, result_id} if comparison_turn else {result_id}
                stale_batch = not comparison_selection and batch_id != result_id
                stale_context = bool(
                    body.result_context and body.result_context.turn_id not in valid_turns
                )
                if stale_batch or stale_context:
                    if action.kind == "save_compared":
                        explicit_wishlist = bool(re.search(r"\bwishlist\b", body.message, re.I))
                        ordinal = bool(
                            re.fullmatch(
                                rf"{ORDINAL_REFERENCE}(?: (?:one|option|item|pair|{GARMENT_REFERENCE}))?",
                                action.subject,
                            )
                        )
                        if not (
                            explicit_wishlist
                            or ordinal
                            or select_from_results(
                                snapshot, action.subject, body.sales_result_sort, focus=focus
                            )
                        ):
                            return None
                    return respond(
                        "Which product do you mean? Please choose from the current results."
                    )
            if action.kind == "save_compared":
                if last.get("sales_comparison_selection"):
                    products = last["products"]
                    result_id = last_id
                    chosen = single_selection(products, action.subject, focus=focus)
                    if len(chosen) != 1:
                        return respond(
                            "Which option should I save? Use its number or exact listing name.",
                            action="compare",
                            products=last["products"],
                            sales_comparison_selection=True,
                        )
                elif last.get("sales_comparison_result") == latest_id and last.get("products"):
                    products = last["products"]
                    chosen = single_selection(products, action.subject, focus=focus)
                    if len(chosen) != 1:
                        return respond(
                            "Which option should I save? Use its number or exact listing name.",
                            action="compare",
                            products=last["products"],
                            sales_comparison_selection=True,
                        )
                elif result_id and snapshot.get("products"):
                    chosen = select_from_results(
                        snapshot, action.subject, body.sales_result_sort, focus=focus
                    )
                    if len(chosen) != 1:
                        explicit_wishlist = bool(re.search(r"\bwishlist\b", body.message, re.I))
                        ordinal = re.fullmatch(
                            rf"{ORDINAL_REFERENCE}(?: (?:one|option|item|pair|{GARMENT_REFERENCE}))?",
                            action.subject,
                        )
                        if explicit_wishlist or len(chosen) > 1 or ordinal:
                            return respond(
                                "Which option should I save? Give me its option number or listing name.",
                            )
                        return None
                else:
                    return None
            if not result_id:
                if action.kind in {"compare", "add"} and not explicit:
                    return None
                return respond(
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
                    return respond(
                        prompt,
                    )
                compared = [item["product_id"] for item in selected]
                comparison = {
                    "products": selected,
                    "sales_compared": compared,
                    "sales_comparison_result": result_id,
                }
                if action.kind == "compare":
                    return respond(
                        decision_reply(selected, criterion)
                        if criterion in {"price", "rating"}
                        else evidence_comparison(selected, criterion),
                        action="compare",
                        **comparison,
                    )
                if criterion not in {"price", "rating"}:
                    return respond(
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
                    return respond(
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
                    return respond(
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
                        return respond(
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
