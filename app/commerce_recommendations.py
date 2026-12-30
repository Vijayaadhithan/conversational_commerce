"""Recommendations for a single shopping task."""

import re
from decimal import Decimal

from app.commerce_answer_context import product_footer
from app.commerce_browsing import discover_goal, retrieval_query
from app.commerce_cards import (
    card_reply,
    compare_prices,
    fragrance_reply,
    single_product_evaluation,
)
from app.commerce_discovery import (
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
from app.commerce_inspection import (
    comparison_fallback,
    comparison_scope,
    factual_reply,
    followup_topic,
)
from app.commerce_intent_rules import named_similarity_target
from app.commerce_query import build_query
from app.commerce_results import finish_recommendations
from app.commerce_retrieval import search_with_recovery
from app.commerce_text import normalized
from app.demo_inventory import inventory_question, inventory_reply
from app.search_models import (
    MAX_EXCLUDED_BRANDS,
    ProductFilters,
)


def _inspection_reply(state, task, plan, message, selected, evaluation):
    previous = ProductFilters.model_validate(task.last_search.get("filters_applied", {}))
    if (
        task.last_search.get("relative_price")
        and str(previous.max_price) == task.last_search["relative_price"]
    ):
        previous.max_price = task.filters.max_price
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
            selected,
            compare=plan.intent == "compare",
            compact=plan.intent == "compare" or bool(state.storefront_id and len(selected) > 1),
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
    selected = []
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
        if style := task.sources.get("style_reference", {}).get("value"):
            if not task.filters.attributes.get("style"):
                query += f" {style}"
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
        if not re.search(
            r"cheap|less expensive|lower[- ](?:price|cost)|more affordable|affordable|"
            r"cost(?:s)? less|too (?:expensive|pricey|pricy|high|much)|budget[- ]friendly|save money",
            normalized(message),
        ):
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
        # A generic browse action looks below the middle of the visible range.
        # An explicit comparison always uses the selected listing.
        ordered = sorted(reference_rows, key=lambda row: Decimal(row["price"]["amount"]))
        reference = (
            ordered[len(ordered) // 2]
            if state.storefront_id and plan.intent == "cheaper"
            else ordered[0]
        )
        maximum = Decimal(reference["price"]["amount"]) - Decimal("0.01")
        if filters.max_price is not None:
            maximum = min(maximum, filters.max_price)
        if maximum < 0 or (filters.min_price is not None and maximum < filters.min_price):
            return state, question(
                state,
                "A cheaper maximum would conflict with your saved minimum price. Which price requirement should change?",
            )
        filters.max_price = maximum
        if state.storefront_id and plan.intent == "cheaper":
            filters.exclude_product_ids = list(
                dict.fromkeys([*filters.exclude_product_ids, *task.seen_ids])
            )
        if not state.storefront_id:
            task.filters.max_price = maximum
            task.sources["max_price"] = {
                "value": str(maximum),
                "source": "computed_from_displayed_price",
                "product_id": reference["product_id"],
                "evidence": message,
            }
    if plan.intent == "different_brand":
        if not re.search(
            r"(?:another|different|other|new) brand|"
            r"(?:not|avoid|skip|exclude) (?:this|that|the same) brand|"
            r"(?:switch|change) brands?",
            normalized(message),
        ):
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
        if state.storefront_id and task.last_search.get("relative_price"):
            cap = Decimal(task.last_search["relative_price"])
            filters.max_price = (
                min(cap, filters.max_price) if filters.max_price is not None else cap
            )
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
    spec = build_query(
        state,
        task,
        plan,
        message,
        query,
        filters,
        named_reference=named_reference,
        keep_similarity=keep_similarity,
    )
    request = spec.request
    literal_query = " ".join(part for part in (task.query, task.need) if part)
    response = (
        search_with_recovery(search, request, literal_query)
        if plan.intent != "similar"
        else search(request)
    )
    return finish_recommendations(
        state,
        plan,
        message,
        response,
        spec,
        selected=selected,
        correction=correction,
        named_reference=named_reference,
        keep_similarity=keep_similarity,
    )
