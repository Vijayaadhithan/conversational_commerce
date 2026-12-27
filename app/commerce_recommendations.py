"""Recommendations for a single shopping task."""

import re
from decimal import Decimal

from app.commerce_answer_context import product_footer
from app.commerce_browsing import discover_goal, retrieval_avoid_terms, retrieval_query
from app.commerce_discovery import (
    no_results_reply,
    preference_question,
    question,
    skin_discovery,
)
from app.commerce_errors import IntentError
from app.commerce_feedback import (
    asks_what_is_better,
    focus_products,
    has_product_reference,
    rejected_ids,
    resolved_products,
)
from app.commerce_goals import (
    DROP_MOISTURIZING,
    OFFICE_USE,
    PARTY_USE,
    TOP_RATED_CLOTHING,
    snow_footwear,
)
from app.commerce_inspection import (
    comparison_fallback,
    comparison_scope,
    factual_reply,
    followup_topic,
)
from app.commerce_intent import named_similarity_target
from app.commerce_models import RECENT_PRODUCT_LIMIT
from app.commerce_replies import (
    card_reply,
    compare_prices,
    explain_products,
    fragrance_reply,
    office_shortlist,
    recommendation_reply,
    single_product_evaluation,
    task_concerns,
)
from app.commerce_retrieval import search_with_recovery
from app.commerce_taxonomy import IDENTITIES
from app.commerce_text import (
    negated,
    normalized,
    requested_product_count,
)
from app.demo_inventory import inventory_question, inventory_reply
from app.listing_constraints import describe_features
from app.listing_quality import title_product_type
from app.sales_decision import listing_rating
from app.sales_selection import matches_context, shortlist, summary
from app.search_models import (
    MAX_EXCLUDED_BRANDS,
    MAX_SEARCH_RESULTS,
    ProductFilters,
    ProductSearchRequest,
)
from app.search_normalization import normalize_search
from app.shopper_profile import describe


def _inspection_reply(state, task, plan, message, selected, evaluation):
    previous = ProductFilters.model_validate(task.last_search.get("filters_applied", {}))
    changed = previous.model_dump(exclude={"exclude_product_ids"}) != task.filters.model_dump(
        exclude={"exclude_product_ids"}
    ) or any(row not in task.shown for row in selected)
    note = (
        "These are earlier displayed options, not confirmed to match your current requirements.\n"
        if changed
        else ""
    )
    demo_answer = plan.intent == "answer" and state.storefront_id and inventory_question(message)
    if (
        state.storefront_id
        and not changed
        and not demo_answer
        and plan.intent in {"answer", "compare"}
    ):
        if verified := factual_reply(selected, message):
            result = {
                "action": plan.intent,
                "products": selected,
                "search": task.last_search,
                "snapshot_changed": False,
                "answer_source": "verified_listing_fields",
            }
            result["reply"] = verified + "\n\n" + product_footer(result)
            return state, result
    direct_answer = (
        inventory_reply(selected)
        if demo_answer
        else fragrance_reply(selected, message)
        if plan.intent == "answer"
        else None
    )
    display = (
        compare_prices(
            selected, [row.get("display_position", i) for i, row in enumerate(selected, 1)]
        )
        if state.storefront_id and plan.intent == "compare"
        else single_product_evaluation(selected[0])
        if plan.intent == "answer" and evaluation
        else card_reply(
            selected, compare=plan.intent == "compare", compact=plan.intent == "compare"
        )
    )
    if not changed and not direct_answer and plan.intent in {"compare", "answer"}:
        if fallback := comparison_fallback(selected, message):
            display = (
                fallback + "\n\n" + product_footer({"action": plan.intent, "products": selected})
            )
    return state, {
        "action": plan.intent,
        "reply": note + (direct_answer + "\n\n" if direct_answer else "") + display,
        "products": selected,
        "search": task.last_search,
        "snapshot_changed": changed,
        **(
            {
                "answer_source": "simulated_demo_inventory"
                if demo_answer
                else "explicit_fragrance_metadata"
            }
            if direct_answer
            else {}
        ),
    }


def recommend_or_inspect(state, plan, message, old_pending, search, *, correction=False):
    task = state.active()
    if state.storefront_id:
        task.filters.storefront_id = state.storefront_id
    if plan.intent in {"details", "compare", "similar", "answer"}:
        selected = resolved_products(task, message)
        if state.storefront_id and plan.intent in {"answer", "compare"}:
            selected = comparison_scope(task, message, selected)
            if followup_topic(message) == "price" and len(selected) != 2:
                return state, question(
                    state, "Which two options should I compare by price?", "reference"
                )
        evaluation = len(selected) == 1 and asks_what_is_better(message)
        if plan.intent == "compare" and evaluation:
            plan.intent = "answer"
        if plan.intent == "answer" and not selected and not has_product_reference(message, task):
            selected = task.shown
        if not selected or (plan.intent == "compare" and len(selected) < 2):
            return state, question(
                state,
                "Which option should I match at a lower price? Choose one from the current results."
                if plan.intent == "similar" and plan.cheaper_than_reference
                else "Which product should I match? You can say ‘Find products similar to’ followed by its name."
                if plan.intent == "similar"
                else "Which other product should I compare it with?"
                if plan.intent == "compare" and selected
                else "Which of the products you've seen do you mean?",
                "reference",
            )
        focus_products(task, selected)
        if (
            state.storefront_id
            and plan.intent in {"answer", "compare"}
            and len(selected) == 2
            and all(row in task.shown for row in selected)
        ):
            task.comparison_ids = task.focused_product_ids.copy()
        if plan.intent != "similar":
            return _inspection_reply(state, task, plan, message, selected, evaluation)
        if len(selected) != 1:
            return state, question(
                state, "Which single product should I use for similar options?", "reference"
            )
        query = selected[0]["title"]
    else:
        query = " ".join(part for part in (task.query, task.need) if part)
    if (
        plan.question_kind == "recipient"
        and plan.intent in {"search", "new_task"}
        and state.storefront_id == "clothing"
        and "department" not in task.filters.attributes
        and re.search(r"\b(?:party|wedding|celebration)\b", task.query, re.I)
    ):
        return state, question(
            state, "Who’s the outfit for? You can also say “any style”.", "recipient"
        )
    if task.query and plan.recommendation_requested is False and plan.intent != "similar":
        return state, question(
            state,
            f"I've saved your preferences for {task.query}. {preference_question(task)}",
            "general",
        )
    if not task.query:
        guided = skin_discovery(state, task, message, old_pending, plan)
        if guided:
            return state, guided
        discover_goal(state, task, plan, message)
        query = " ".join(part for part in (task.query, task.need) if part)
    if not task.query:
        examples = {
            "clothing": "a shirt, dress, or jacket",
            "beauty": "a moisturizer, shampoo, or lipstick",
            "footwear": "running shoes, sandals, or boots",
            "fashion": "a bag, watch, or necklace",
        }.get(state.storefront_id, "a moisturizer, cleanser, shirt, or bag")
        return state, question(
            state,
            f"What type of product are you looking for—for example {examples}?",
            "product_type",
        )
    if plan.intent != "similar":
        query = retrieval_query(task, plan, message, state.storefront_id)
    named_reference = named_similarity_target(message)
    if named_reference and normalized(task.query) == normalized(named_reference):
        task.sources.setdefault("query", {})["similar_to"] = named_reference
    named_reference = task.sources.get("query", {}).get("similar_to")
    similarity = task.last_search.get("similarity_reference")
    keep_similarity = (
        plan.intent == "more"
        and similarity
        and similarity.get("requirements") == task.requirements()
        and task.last_search.get("query")
    )
    if keep_similarity:
        query = task.last_search["query"]
    # All shopping routes, including corrections and UI edits, pass here.
    # Only a deliberate availability edit may opt back into sold-out sizes.
    if state.storefront_id:
        if (
            task.filters.attributes.get("size")
            and "demo_in_stock" not in task.sources
            and not task.filters.demo_in_stock
        ):
            task.filters.demo_in_stock = True
            task.sources["demo_in_stock"] = {"value": True, "source": "available_size"}
        elif (
            not task.filters.attributes.get("size")
            and task.sources.get("demo_in_stock", {}).get("source") == "available_size"
        ):
            task.filters.demo_in_stock = None
            task.sources.pop("demo_in_stock")
    filters = task.filters.model_copy(deep=True)
    filters.exclude_product_ids = list(
        dict.fromkeys([*filters.exclude_product_ids, *rejected_ids(task)])
    )
    if plan.cheaper_than_reference and plan.intent != "similar":
        raise IntentError("A relative price modifier requires a similar-product request")
    if plan.intent == "cheaper" or plan.cheaper_than_reference:
        if not task.shown:
            return state, question(
                state,
                "Which displayed product or price should the cheaper options be compared with?",
                "reference",
            )
        if not re.search(r"cheap|less expensive|lower[- ](?:price|cost)", normalized(message)):
            raise IntentError("Relative budget change lacks evidence")
        reference_rows = selected if plan.cheaper_than_reference else task.shown
        if plan.intent == "cheaper" and re.search(r"\bthan\b", message, re.I):
            reference_rows = resolved_products(task, message)
            if len(reference_rows) != 1:
                return state, question(
                    state,
                    "Which displayed option should I use as the price reference?",
                    "reference",
                )
        reference = min(reference_rows, key=lambda row: Decimal(row["price"]["amount"]))
        maximum = Decimal(reference["price"]["amount"]) - Decimal("0.01")
        if filters.max_price is not None:
            maximum = min(maximum, filters.max_price)
        if maximum < 0 or (filters.min_price is not None and maximum < filters.min_price):
            return state, question(
                state,
                "A cheaper maximum would conflict with your saved minimum price. Which price requirement should change?",
            )
        task.filters.max_price = maximum
        filters.max_price = maximum
        task.sources["max_price"] = {
            "value": str(maximum),
            "source": "computed_from_displayed_price",
            "product_id": reference["product_id"],
            "evidence": message,
        }
    if plan.intent == "different_brand":
        if not re.search(r"another brand|different brand|other brand", normalized(message)):
            raise IntentError("Brand exclusion was not requested")
        brands = {row["brand"]["value"] for row in task.shown if row.get("brand")}
        if not brands:
            return state, question(
                state,
                "The displayed listings have no explicit brand metadata. Which brand should I avoid?",
                "reference",
            )
        filters.brand = None
        exclusions = sorted(
            {
                brand.casefold(): brand for brand in [*filters.exclude_brands, *sorted(brands)]
            }.values()
        )
        if len(exclusions) > MAX_EXCLUDED_BRANDS:
            return state, question(
                state,
                "There are already too many excluded brands. Explicitly clear brand preferences before excluding more.",
            )
        filters.exclude_brands = exclusions
        task.filters.brand = None
        task.filters.exclude_brands = filters.exclude_brands
        task.sources["exclude_brands"] = {
            "value": filters.exclude_brands,
            "source": "explicit_other_brand_request",
            "evidence": message,
        }
    if plan.intent == "more":
        if len(task.seen_ids) >= 100:
            return state, question(
                state,
                "You have seen 100 products in this task. Start a new task or explicitly reset it to allow a fresh result set.",
            )
        filters.exclude_product_ids = list(
            dict.fromkeys([*filters.exclude_product_ids, *task.seen_ids])
        )
    if plan.intent == "similar":
        filters.exclude_product_ids = list(
            dict.fromkeys([*filters.exclude_product_ids, selected[0]["product_id"]])
        )
    if len(query.encode("utf-8")) > 1000:
        return state, question(
            state,
            "Your saved request is too long to search in one query. Which concerns should I remove or replace to focus this search?",
            "query_size",
        )
    product_goal = task.query
    if state.storefront_id == "clothing":
        sleeve = re.search(r"\b(?:full|long|short)[ -]sleeves?d?\b", task.need, re.I)
        if (
            sleeve
            and not negated(sleeve[0], task.need)
            and not re.search(r"\bsleeve", product_goal, re.I)
        ):
            product_goal += " " + sleeve[0]
        if plan.intent == "similar" or keep_similarity:
            if re.search(r"\b(?:cloths|clothing|clothes|apparel|attire)\b", product_goal, re.I):
                kind = title_product_type(query, "apparel")
                if re.search(r"\b(?:pants|trousers|leggings)\b", query, re.I):
                    kind = "pants"
                if kind:
                    product_goal += " " + kind
    moisturizing_use = state.storefront_id == "clothing" and re.search(
        r"\bmoisturi[sz]ing\b", task.need, re.I
    )
    if moisturizing_use:
        product_goal += " with a moisturizing claim"
    if state.storefront_id == "clothing" and not re.search(
        r"\b(?:less formal|more casual|less dressy)\b", task.need, re.I
    ):
        office = re.search(OFFICE_USE, task.need, re.I)
        if office and not re.search(OFFICE_USE, product_goal, re.I):
            product_goal += f" for {office.group()}"
    if state.storefront_id == "clothing" and re.search(
        r"\b(?:dress(?:es)?|costumes?|outfits?)\b", product_goal, re.I
    ):
        party = re.search(PARTY_USE, task.need, re.I)
        if party and not re.search(PARTY_USE, product_goal, re.I):
            product_goal += f" for {party.group()}"
    snow_use = snow_footwear(product_goal, task.need)
    if snow_use and not snow_footwear(product_goal):
        product_goal += " for snow"
    bundle = task.sources.get("bundle_contents")
    if bundle:
        product_goal = f"{bundle['goal']} with {bundle['value']}"
        query = f"{product_goal} {task.need}".strip()
    if re.search(r"\bpockets?\b", task.need, re.I) and not negated("pockets", task.need):
        product_goal += " with pockets"
    need = normalize_search(task.need)
    if (
        re.search(r"\bshampoos?\b", product_goal, re.I)
        and not re.search(r"\bdandruff\b", product_goal, re.I)
        and re.search(r"\bdandruff\b", need, re.I)
        and not negated("dandruff", need)
    ):
        product_goal += " for dandruff"
    requested = requested_product_count(message)
    default_limit = MAX_SEARCH_RESULTS if state.storefront_id else 5
    if (
        state.storefront_id
        and not requested
        and not re.search(r"\b(?:all|everything|entire|full list)\b", message, re.I)
    ):
        if re.search(r"\b(?:recommend|suggest|pick|shortlist|help me choose)\b", message, re.I):
            default_limit = 3
        elif plan.intent == "similar":
            default_limit = 3
        elif re.search(r"\b(?:show|find|give) me\b", message, re.I):
            default_limit = 6
    previous_limit = task.last_search.get("page_size") if plan.intent == "more" else None
    page_size = min(requested or previous_limit or default_limit, MAX_SEARCH_RESULTS)
    limit = min(page_size, 100 - len(task.seen_ids)) if plan.intent == "more" else page_size
    # Explicit identity, age and design gates run before retrieval. For these
    # narrow, verified requests RRF can rank without an external cross-encoder.
    exact_context = bool(
        (
            (
                filters.storefront_id == "clothing"
                and task.query == "clothing"
                and filters.attributes.get("department")
            )
            or filters.audience
            or filters.designs_any
            or filters.listing_terms
            or filters.exclude_types
            or filters.attributes.get("fragrance_free")
            or task.query == "moisturizers for men"
        )
        and not task.need
        and plan.intent in {"search", "new_task", "refine"}
    )
    if filters.audience in {"newborn", "baby"} and plan.intent != "similar":
        query = " ".join([filters.audience, query, *filters.designs_any])
    terms = " ".join(" or ".join(group) for group in filters.listing_terms)
    if terms and len((query + " " + terms).encode()) <= 1000:
        query += " " + terms
    plain_identity = bool(
        filters.storefront_id
        and plan.intent in {"search", "new_task", "refine", "more", "cheaper"}
        and not (
            task.need
            or plan.interpretation
            or named_reference
            or keep_similarity
            or retrieval_avoid_terms(task)
        )
        and re.fullmatch(
            "|".join(
                [
                    *IDENTITIES,
                    r"shirts?|t[ -]?shirts?|handkerchiefs?|socks?|jeans|trousers|pants|shampoos?|conditioners?|necklaces?|sneakers?|boots?|lipsticks?|moisturi[sz]ers?",
                ]
            ),
            normalize_search(product_goal),
            re.I,
        )
    )
    # Typed edits and identity-specific requests have already passed the SQL
    # gates. Keep hybrid ranking for these, including on an external outage.
    structured = bool(
        state.storefront_id
        and plan.intent in {"search", "new_task", "refine"}
        and not (plan.interpretation or named_reference or retrieval_avoid_terms(task))
        and (
            not task.need
            and (
                re.fullmatch(r"(?:office shirts?|walking shoes?)", task.query, re.I)
                or filters.attributes.get("size")
                or filters.attributes.get("material")
                and re.search(r"100\s*%", str(filters.attributes["material"]))
            )
            or (
                task.filters.family == "watches"
                and task.recipient
                and re.fullmatch(
                    r"(?:nothing (?:too )?flashy|understated|subtle|minimalist)", task.need, re.I
                )
            )
        )
    )
    request = ProductSearchRequest(
        rerank=not (exact_context or plain_identity or structured),
        query=query,
        product_goal=product_goal,
        concerns=task_concerns(task),
        avoid_terms=retrieval_avoid_terms(task),
        filters=ProductFilters.model_validate(filters.model_dump()),
        limit=min(limit + bool(named_reference), MAX_SEARCH_RESULTS),
    )
    literal_query = " ".join(part for part in (task.query, task.need) if part)
    response = (
        search_with_recovery(search, request, literal_query)
        if plan.intent != "similar"
        else search(request)
    )
    rows = response["results"]
    if message == TOP_RATED_CLOTHING:
        rated = [
            row
            for row in rows
            if listing_rating(row) is not None
            and (row.get("demo_inventory") or {}).get("quantity", 1) > 0
        ]
        rows = sorted(
            rated,
            key=lambda row: (listing_rating(row), row["rating"].get("count") or 0),
            reverse=True,
        )[:3]
    if (
        state.storefront_id == "clothing"
        and re.search(OFFICE_USE, product_goal, re.I)
        and not requested
    ):
        rows = office_shortlist(rows)
    if named_reference:
        title = normalized(named_reference)
        rows = [row for row in rows if normalized(row["title"]) != title][:limit]
    guided = (
        response.get("guided_selection")
        and not requested
        and not correction
        and plan.intent
        in {"search", "refine", "new_task", "similar", "more", "cheaper", "different_brand"}
        and not re.search(r"\b(?:all|everything|entire|full list|sold out)\b", message, re.I)
        and not named_reference
        and message != TOP_RATED_CLOTHING
        and not snow_use
        and task.sources.get("demo_in_stock", {}).get("value", True) is not None
    )
    context_miss = False
    if guided and rows:
        rows = [r for r in rows if matches_context(r, task)]
        context_miss = not rows
        picks = shortlist(rows, task)
        if picks:
            rows = picks
            page_size = 3
        elif any((r.get("demo_inventory") or {}).get("quantity") == 0 for r in rows):
            rows = [r for r in rows if (r.get("demo_inventory") or {}).get("quantity") != 0][:3]
        else:
            # Show cautioned results with their original evidence, never label
            # them as a pick or discard a safety warning.
            rows = rows[:3]
    products = explain_products(rows, task)
    new_ids = [row["product_id"] for row in products if row["product_id"] not in task.seen_ids]
    if len(task.seen_ids) + len(new_ids) > 100:
        return state, question(
            state,
            "This task's 100-product history is full. Start a new task or explicitly reset it before showing more products.",
        )
    task.seen_ids.extend(new_ids)
    search_metadata = {key: value for key, value in response.items() if key != "results"}
    search_metadata["page_size"] = page_size
    if plan.intent == "similar":
        search_metadata["similarity_reference"] = {
            "product_id": selected[0]["product_id"],
            "requirements": task.requirements(),
        }
    elif keep_similarity:
        search_metadata["similarity_reference"] = similarity
    if products or correction:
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
            reply = f"The lowest listed price I found for {task.query} with your other requirements is ${Decimal(response['lowest_matching_price']):.2f}. If that works, say “up to ${Decimal(response['lowest_matching_price']):.2f}” to change just your budget."
        elif response.get("no_match_reason") == "goal_unavailable" and not (
            filters.listing_terms or moisturizing_use or snow_use
        ):
            reply = f"I couldn’t find {task.query} in this section, even before applying your preferences. Would you like to look at something similar?"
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
