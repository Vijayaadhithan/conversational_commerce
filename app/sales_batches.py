"""Handle batch choices, shortlists and comparisons across saved shopping results."""

from functools import partial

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
from app.demo_inventory import available
from app.portal_shop import price_in_usd
from app.portal_shop_chat import MAX_TURN_ITEMS
from app.sales_cart import shopping_response
from app.sales_decision import listing_rating
from app.sales_results import (
    displayed_products,
    evidence_comparison,
    latest_saved,
    product_groups,
    subject_key,
)
from app.sales_selection import shortlist, summary
from app.search_models import MAX_SEARCH_RESULTS


def batch_turn(store, db, record, body, identity, action, latest):
    respond = partial(shopping_response, store, db, record, body, identity)
    if latest and not latest.get("products") and action.kind != "current_offer":
        return respond(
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
                if price_in_usd(row) is not None and available(row)
            ]
            if priced:
                amount, pos = min(priced)
                reply = f"I can’t verify live discounts. Among the options in demo stock, option {pos} has the lowest historical price at ${amount:.2f}."
                if last.get("offered_lowest"):
                    reply = f"Option {pos} at ${amount:.2f} is the lowest historical price I can verify in demo stock. Today’s discounts aren't available in this catalog."
                return respond(
                    reply + " " + question,
                    action="answer",
                    offered_price_sort=True,
                    offered_lowest=True,
                )
        return respond(
            "I have historical listing prices. I can’t verify today’s offers or discounts. "
            + question,
            action="answer",
            offered_price_sort=has_batch,
        )
    products = latest.get("products", [])
    if not products or len(latest.get("groups", [])) > 1:
        return respond(
            "Which results should I use? Name the product group or ask me to find options first.",
        )
    state = shopping_state_for(record)
    source = product_groups(latest)
    task_id = source[0]["task_id"] if source else state.active_task_id
    task = next((task for task in state.tasks if task.id == task_id), None)
    if action.kind == "repeat_batch_operation":
        if not latest.get("batch_operation"):
            return respond(
                "What would you like me to do with those results?",
            )
        reply = latest["reply"]
    elif action.kind == "best_three":
        if not task or task.id != state.active_task_id:
            return respond("Which results should I choose from?")
        products = shortlist(products, task)
        if not products:
            return respond(
                "I couldn’t verify a suitable pick from these results. Would you like more options?",
                action="answer",
            )
        reply = summary(products)
    elif action.kind == "sort_rating":
        products = sorted(products, key=lambda row: listing_rating(row) or 0, reverse=True)
        reply = "I’ve sorted these options by highest customer rating."
        if len(products) == 1 and (rating := listing_rating(products[0])) is not None:
            reply = f"Only one item matches. Its customer rating is {rating:g} out of 5."
        if any(listing_rating(row) is None for row in products):
            reply += " Listings without a rating are at the end."
    else:
        if not 1 <= action.position <= MAX_SEARCH_RESULTS:
            return respond(
                f"Choose between 1 and {MAX_SEARCH_RESULTS} options from these results.",
            )
        priced = [row for row in products if price_in_usd(row) is not None]
        products = sorted(priced, key=price_in_usd)[: action.position]
        if not products:
            return respond(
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
    operation = (
        latest.get("batch_operation") if action.kind == "repeat_batch_operation" else action.kind
    )
    return respond(
        reply,
        action="recommend",
        **(
            {"sales_shortlist": True}
            if action.kind == "best_three"
            else {"batch_operation": operation}
        ),
        products=products,
        shopping_state=state if task else None,
    )


def make_shortlist(store, db, record, body, identity, selections):
    respond = partial(shopping_response, store, db, record, body, identity)
    if any(count < 1 for _, count in selections) or sum(n for _, n in selections) > MAX_TURN_ITEMS:
        return respond("Choose up to 20 products for the shortlist.")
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
            return respond(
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
        return respond(
            "One product appeared in more than one group. Name the distinct options you want to shortlist.",
        )
    breakdown = " and ".join(f"{len(group['products'])} for {group['query']}" for group in groups)
    return respond(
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
