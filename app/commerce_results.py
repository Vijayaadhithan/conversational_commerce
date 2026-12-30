"""Select and remember a recommendation batch, then explain matches or missing results."""

import re
from decimal import Decimal

from app.commerce_cards import (
    explain_products,
    office_shortlist,
)
from app.commerce_discovery import (
    no_results_reply,
    question,
)
from app.commerce_goals import (
    DROP_MOISTURIZING,
    OFFICE_USE,
    TOP_RATED_CLOTHING,
)
from app.commerce_models import RECENT_PRODUCT_LIMIT
from app.commerce_query import RecommendationQuery, wants_shortlist
from app.commerce_replies import listing_label, recommendation_reply
from app.commerce_text import negated, normalized
from app.demo_inventory import available
from app.listing_constraints import describe_features
from app.sales_decision import listing_rating
from app.sales_selection import matches_context, shortlist, summary
from app.shopper_profile import describe


def _select_rows(state, task, plan, message, response, spec, correction, named_reference):
    requested, limit, page_size = spec.requested, spec.limit, spec.page_size
    product_goal = spec.request.product_goal
    rows = response["results"]
    top_match = re.search(r"\b(?:top|highest|best)[ -]rated\b", message, re.I)
    top_rated = bool(
        state.storefront_id
        and (message == TOP_RATED_CLOTHING or (top_match and not negated(top_match[0], message)))
    )
    if top_rated:
        rated = [row for row in rows if listing_rating(row) is not None and available(row)]
        rows = sorted(
            rated,
            key=lambda row: (listing_rating(row), row["rating"].get("count") or 0),
            reverse=True,
        )[: 3 if message == TOP_RATED_CLOTHING else limit]
    if (
        state.storefront_id == "clothing"
        and re.search(OFFICE_USE, product_goal, re.I)
        and wants_shortlist(message)
        and not requested
    ):
        rows = office_shortlist(rows)
    if named_reference:
        title = normalized(named_reference)
        rows = [row for row in rows if normalized(row["title"]) != title][:limit]
    guided = (
        response.get("guided_selection")
        and wants_shortlist(message)
        and not requested
        and not correction
        and plan.intent
        in {"search", "refine", "new_task", "similar", "more", "cheaper", "different_brand"}
        and not re.search(r"\b(?:all|everything|entire|full list|sold out)\b", message, re.I)
        and not named_reference
        and not top_rated
        and not spec.snow_use
        and task.sources.get("demo_in_stock", {}).get("value", True) is not None
    )
    context_miss = False
    if response.get("guided_selection") and not guided and rows:
        compatible = [row for row in rows if matches_context(row, task)]
        context_miss = not compatible
        rows = compatible[:limit]
    if guided and rows:
        picks = shortlist(rows, task)
        if picks:
            rows = picks
            page_size = 3
        else:
            # Preserve cautions without endorsing these listings. Distinguish
            # a context mismatch from a matching product that is sold out.
            matches = [r for r in rows if matches_context(r, task)]
            context_miss = not matches
            rows = [r for r in matches if available(r)][:3]
    products = explain_products(rows, task)
    return products, page_size, context_miss


def _remember_batch(task, products, search_metadata):
    current_ids = {row["product_id"] for row in products}
    history = {
        row["product_id"]: row
        for row in [*task.recently_shown, *task.shown]
        if row.get("product_id")
    }
    task.recently_shown = [
        row for product_id, row in history.items() if product_id not in current_ids
    ][-RECENT_PRODUCT_LIMIT:]
    task.shown = products
    task.focused_positions = []
    task.focused_product_ids = []
    task.comparison_ids = []
    task.last_search = search_metadata


def finish_recommendations(
    state,
    plan,
    message,
    response,
    spec: RecommendationQuery,
    *,
    selected,
    correction,
    named_reference,
    keep_similarity,
):
    task = state.active()
    filters = spec.request.filters
    snow_use, moisturizing_use = spec.snow_use, spec.moisturizing_use
    requested, limit = spec.requested, spec.limit
    products, page_size, context_miss = _select_rows(
        state, task, plan, message, response, spec, correction, named_reference
    )
    new_ids = [row["product_id"] for row in products if row["product_id"] not in task.seen_ids]
    if len(task.seen_ids) + len(new_ids) > 100:
        return state, question(
            state,
            "This task's 100-product history is full. Start a new task or explicitly reset it before showing more products.",
        )
    task.seen_ids.extend(new_ids)
    search_metadata = {key: value for key, value in response.items() if key != "results"}
    search_metadata["page_size"] = page_size
    if state.storefront_id:
        search_metadata["returned_by_search"] = len(response["results"])
        eligible = response.get("eligible_products")
        if isinstance(eligible, int):
            search_metadata["has_more"] = len(task.seen_ids) < 100 and eligible > len(products)
        if (
            plan.intent == "cheaper"
            or plan.cheaper_than_reference
            or (plan.intent == "more" and task.last_search.get("relative_price"))
        ):
            search_metadata["relative_price"] = str(filters.max_price)
        if not products and plan.intent == "more":
            reply = (
                f"You’ve seen all the matching {task.query} I could find. Want to change a filter?"
            )
            return state, {
                "action": "recommend",
                "products": [],
                "search": search_metadata,
                "reply": reply,
            }
    if plan.intent == "similar":
        search_metadata["similarity_reference"] = {
            "product_id": selected[0]["product_id"],
            "requirements": task.requirements(),
        }
    elif keep_similarity:
        search_metadata["similarity_reference"] = task.last_search["similarity_reference"]
    if products or correction:
        _remember_batch(task, products, search_metadata)
    alternative = response.get("available_relaxation")
    if not products and alternative and plan.intent != "more" and not named_reference:
        if alternative == "availability":
            shade = filters.attributes.get("color")
            name = f"{shade} {task.query}" if shade else task.query
            reply = f"I found {name}, but the matching options are sold out in the demo. Would you like to see them anyway?"
        else:
            value = (
                filters.min_rating
                if alternative == "minimum rating"
                else filters.attributes[alternative]
            )
            reply = (
                f"I couldn't find {task.query} with all your requirements. "
                f"I found candidates without the {alternative} filter ({value}). "
                f"Would you like to remove just that filter?"
            )
    elif not products and filters.designs_any:
        reply = "I couldn’t verify that design in the listings. A photo may show a detail the seller didn’t describe."
        if (
            task.shown
            and task.last_search.get("filters_applied", {}).get("designs_any", [])
            != filters.designs_any
        ):
            reply += " Would you like to go back to the previous design options?"
            task.pending_kind = state.pending_kind = "restore_design"
            task.pending_question = state.pending_question = reply
    elif not products and snow_use:
        reply = (
            "I couldn’t find footwear with listing evidence for snow use under your current filters. "
            "Would you like to change a filter or keep looking for the same kind of footwear?"
        )
    elif not products and filters.demo_in_stock:
        color = filters.attributes.get("color")
        color_text = f" in {color}" if color else ""
        reply = (
            f"I didn’t find any {task.query}{color_text} in stock in the demo with these requirements. "
            "Would you like to try a different size or colour?"
        )
    elif not products and moisturizing_use:
        material = filters.attributes.get("material")
        fabric = f" made of {material}" if material else ""
        reply = (
            f"I couldn’t find clothing{fabric} with a listed moisturizing benefit under these filters. "
            + DROP_MOISTURIZING
        )
    elif not products:
        reply = no_results_reply(task, more=plan.intent == "more", message=message)
    else:
        reply = recommendation_reply(
            task, products, plan, cards_in_ui=bool(state.storefront_id), message=message
        )
        if requested and requested > limit:
            reply += f"\nI can show up to {limit} in this batch. Ask for more to continue."
        elif requested and len(products) < requested:
            reply += f"\nThis search returned {len(products)} of the {requested} you requested."
    if (
        not products
        and plan.intent == "similar"
        and plan.cheaper_than_reference
        and not alternative
    ):
        reply = (
            f"I couldn’t find similar options for {task.query} below ${Decimal(selected[0]['price']['amount']):.2f} with your other requirements. "
            "Would you like to see a different style in that price range?"
        )
    if context_miss:
        reply = f"I couldn’t verify a close match for {task.query} with these preferences. Would you like to change the style or try another product?"
    selection = ""
    if products and all(p.get("selection") for p in products):
        selection = summary(products)
        reply = selection + "\n" + reply
    if wording := describe_features(filters):
        if products:
            reply += "\nI filtered for listings " + wording + "."
        elif not alternative and plan.intent != "more" and not filters.designs_any:
            reply = f"I couldn’t find a match for {task.query} with all your filters. I checked for listings {wording}. Which requirement would you like to change?"
    if not products and plan.intent != "more" and not named_reference and not alternative:
        if response.get("no_match_reason") == "above_budget":
            label = listing_label(task.query, filters)
            reply = f"The lowest listed price I found for {label} with your other requirements is ${Decimal(response['lowest_matching_price']):.2f}. If that works, say “up to ${Decimal(response['lowest_matching_price']):.2f}” to change just your budget."
            if wording:
                reply += f" I checked for listings {wording}."
        elif response.get("no_match_reason") == "goal_unavailable" and not (
            filters.listing_terms or moisturizing_use or snow_use
        ):
            reply = f"I couldn’t find {task.query} in this section, even before applying your preferences. Would you like to look at something similar?"
    if (
        state.storefront_id
        and plan.intent == "cheaper"
        and not products
        and filters.max_price is not None
    ):
        reply = f"I couldn’t find any new {task.query} at USD {filters.max_price:.2f} or less. Want to try a different price?"
    # Only replace the generic empty result. A known reason (especially the
    # lowest matching price) is more helpful than relaxing the brand or SPF.
    if (
        not products
        and state.storefront_id
        and plan.intent in {"search", "new_task", "refine"}
        and (filters.brand or filters.spf)
        and not (
            alternative
            or context_miss
            or response.get("no_match_reason")
            or filters.demo_in_stock
            or filters.designs_any
            or named_reference
        )
    ):
        label = listing_label(task.query, filters)
        reply = (
            f"I couldn’t find a matching {label} listing with these filters. Would you like to try another brand?"
            if filters.brand
            else f"I couldn’t find a matching {label} listing. Would you like a different SPF?"
        )
        if filters.brand and plan.intent == "refine" and not filters.spf:
            brands = list(
                dict.fromkeys(
                    name
                    for row in task.shown
                    if (name := (row.get("brand") or {}).get("value"))
                    and name.casefold() != filters.brand.casefold()
                    and len(name) <= 35
                )
            )
            if brands:
                options = " or ".join(brands[:2])
                reply = f"I couldn’t find a matching {label} listing. Would you like to compare the earlier options from {options}?"
        if wording:
            reply += f" I checked for listings {wording}."
    if response.get("shopping_defaults"):
        reply += (
            "\nI used your saved preferences for " + describe(response["shopping_defaults"]) + "."
        )
    if products and response.get("unused_defaults"):
        reply += (
            "\nI couldn’t match your usual "
            + describe(response["unused_defaults"])
            + ", so I’ve included alternatives that keep your stated requirements."
        )
    if correction:
        reply = "I checked the snow footwear again. " + reply
    elif state.storefront_id and re.search(r"\bi (?:said|asked for|told you)\b", message, re.I):
        reply = "Thanks for clarifying. " + reply
    return state, {
        "action": "recommend",
        "reply": reply,
        "products": products,
        "search": search_metadata,
        **({"selection_summary": selection} if selection else {}),
        **(
            {"offered_filter_removal": {"task_id": task.id, "field": alternative}}
            if not products and alternative and plan.intent != "more" and not named_reference
            else {}
        ),
        **({"answer_source": "snow_results_correction"} if correction else {}),
    }
