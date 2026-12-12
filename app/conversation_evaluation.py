"""Mechanical conversation measures, kept separate from human quality judgments."""

import math
import re
from collections import Counter, defaultdict
from decimal import Decimal
from statistics import median

from app.portal_shop import price_in_usd
from app.sales_decision import listing_rating


def dialogue_metrics(cases):
    actions, generation, durations = Counter(), Counter(), []
    routes = Counter()
    stages, search_stages = defaultdict(list), defaultdict(list)
    products_ready = []
    errors = repairs = repeated = turns = product_turns = rejected_repeats = 0
    assertions = assertions_passed = 0
    failed_scenarios = []
    consecutive_questions, first_products = 0, []
    for case in cases:
        questions = set()
        question_streak, found_products = 0, False
        for turn_index, item in enumerate(case.get("observations", []), 1):
            turns += 1
            checks = item.get("scenario_checks", {}).get("checks", {})
            assertions += len(checks)
            assertions_passed += sum(value is True for value in checks.values())
            if checks and not all(checks.values()):
                failed_scenarios.append(
                    {
                        "case": case.get("id"),
                        "turn": turn_index,
                        "failed": [key for key, value in checks.items() if not value],
                    }
                )
            errors += item["http_status"] >= 400
            if valid_duration(item.get("seconds")):
                durations.append(item["seconds"])
            commerce = item.get("response", {}).get("commerce", {})
            products = commerce.get("products", [])
            if products:
                product_turns += 1
                if not found_products:
                    first_products.append(turn_index)
                    found_products = True
            preferences = commerce.get("preferences", {})
            rejected = {}
            for task in preferences.get("tasks", []):
                sentiments = {}
                for reaction in task.get("feedback", []):
                    sentiments.update(dict.fromkeys(reaction["product_ids"], reaction["sentiment"]))
                rejected[task["id"]] = {
                    key for key, value in sentiments.items() if value == "dislike"
                }
            rejected_repeats += sum(
                row.get("product_id")
                in rejected.get(row.get("task_id", preferences.get("active_task_id")), set())
                for row in products
            )
            routes[commerce.get("response_route", {}).get("mode", "not_reported")] += 1
            timing = commerce.get("timings", {})
            for field, samples in [
                ("stages_seconds", stages),
                ("search_stages_seconds", search_stages),
            ]:
                for stage, value in timing.get(field, {}).items():
                    if valid_duration(value):
                        samples[stage].append(value)
            if valid_duration(timing.get("products_ready_seconds")):
                products_ready.append(timing["products_ready_seconds"])
            actions[commerce.get("action", "error")] += 1
            generation[commerce.get("answer_generation", {}).get("status", "not_reported")] += 1
            repairs += bool(commerce.get("validation_recovered"))
            if commerce.get("action") == "clarify":
                question_streak += 1
                consecutive_questions += question_streak > 1
                question = " ".join(commerce.get("reply", "").casefold().split())
                repeated += bool(question and question in questions)
                if question:
                    questions.add(question)
            else:
                question_streak = 0
    durations.sort()
    return {
        "measurement_type": "mechanical_only_not_relevance_or_task_success",
        "turns": turns,
        "http_errors": errors,
        "validation_recoveries": repairs,
        "action_counts": dict(actions),
        "answer_generation_counts": dict(generation),
        "response_route_counts": dict(routes),
        "stage_latency_seconds": {
            stage: latency_summary(values) for stage, values in stages.items()
        },
        "search_stage_latency_seconds": {
            stage: latency_summary(values) for stage, values in search_stages.items()
        },
        "products_ready_latency_seconds": latency_summary(products_ready),
        "exact_repeated_clarifications": repeated,
        "consecutive_clarification_turns": consecutive_questions,
        "turns_with_products": product_turns,
        "first_products_turn": latency_summary(first_products),
        "rejected_product_repeats": rejected_repeats,
        "scenario_assertions": {"total": assertions, "passed": assertions_passed},
        "failed_scenarios": failed_scenarios,
        "latency_seconds": {
            "median": round(median(durations), 4) if durations else None,
            "p95": round(durations[math.ceil(len(durations) * 0.95) - 1], 4) if durations else None,
        },
    }


def check_turn_expectations(response, expected, previous=None, *, history=()):
    """Scenario assertions are observable behaviour, never a relevance judgment."""
    old = (previous or {}).get("commerce", {})
    empty_case = expected.get("when_empty_batch")
    if empty_case:
        expected = {k: v for k, v in expected.items() if k != "when_empty_batch"}
        latest_batch = next(
            (
                item["commerce"]
                for item in reversed(history)
                if item.get("commerce", {}).get("action") in {"recommend", "multi"}
            ),
            None,
        )
        if latest_batch is not None and not latest_batch.get("products"):
            expected = empty_case
    if alternate := expected.get("when_fewer_prior_products"):
        expected = {
            key: value for key, value in expected.items() if key != "when_fewer_prior_products"
        }
        if len(old.get("products", [])) < alternate["count"]:
            expected.update(alternate["expect"])
    unknown = set(expected) - {
        "action",
        "products",
        "search",
        "task_count",
        "active_filters",
        "task_filters",
        "need_excludes",
        "constraints_preserved",
        "products_changed",
        "no_validation_recovery",
        "titles_exclude",
        "reply_contains",
        "service_topics",
        "max_products",
        "ordered_by",
        "exact_cheapest",
        "title_pattern",
        "verify_values",
        "unseen_products",
        "reuse_last_batch",
        "selected_positions",
        "cart_position",
    }
    if unknown:
        raise ValueError(f"Unknown scenario expectations: {sorted(unknown)}")
    commerce = response.get("commerce", {})
    checks = {}
    products = commerce.get("products", [])
    if "action" in expected:
        checks["action"] = commerce.get("action") == expected["action"]
    if "products" in expected:
        checks["products"] = bool(products) == expected["products"]
    if "max_products" in expected:
        checks["max_products"] = len(products) <= expected["max_products"]
    if "exact_cheapest" in expected:
        prior = [row for row in old.get("products", []) if price_in_usd(row) is not None]
        cheapest = sorted(prior, key=price_in_usd)[: expected["exact_cheapest"]]
        checks["exact_cheapest"] = bool(cheapest) and [p["product_id"] for p in products] == [
            p["product_id"] for p in cheapest
        ]
    if "title_pattern" in expected:
        checks["title_pattern"] = bool(products) and all(
            re.search(expected["title_pattern"], p["title"], re.I) for p in products
        )
    if "verify_values" in expected:
        spec = expected["verify_values"]

        def verified(row):
            price = price_in_usd(row)
            if "max_price" in spec and (price is None or price > Decimal(spec["max_price"])):
                return False
            if "min_price" in spec and (price is None or price < Decimal(spec["min_price"])):
                return False
            if "min_rating" in spec and (listing_rating(row) or 0) < Decimal(spec["min_rating"]):
                return False
            if "material" in spec:
                material = (row["attributes"].get("material") or {}).get("value", "")
                if str(material).lower().replace(" ", "") != spec["material"].lower().replace(
                    " ", ""
                ):
                    return False
            return True

        checks["verify_values"] = bool(products) and all(map(verified, products))
    if "ordered_by" in expected:
        metric = {"rating_desc": listing_rating, "price_asc": price_in_usd}[expected["ordered_by"]]
        values = [value for row in products if (value := metric(row)) is not None]
        checks["ordered_by"] = bool(values) and values == sorted(
            values, reverse=expected["ordered_by"] == "rating_desc"
        )
    if "unseen_products" in expected:
        seen = {
            row["product_id"]
            for item in history
            for row in item.get("commerce", {}).get("products", [])
        }
        checks["unseen_products"] = bool(products) and all(
            row["product_id"] not in seen for row in products
        )
    if {"reuse_last_batch", "selected_positions", "cart_position"} & expected.keys():
        last_batch = next(
            (
                turn["products"]
                for item in reversed(history)
                if (turn := item.get("commerce", {})).get("products")
                and turn.get("action") in {"recommend", "multi"}
            ),
            [],
        )
        positions = {pos: row["product_id"] for pos, row in enumerate(last_batch, 1)}
        if "reuse_last_batch" in expected:
            checks["reuse_last_batch"] = bool(positions) and set(positions.values()) == {
                row["product_id"] for row in products
            }
        if "selected_positions" in expected:
            checks["selected_positions"] = [
                positions.get(pos) for pos in expected["selected_positions"]
            ] == [row["product_id"] for row in products]
        if "cart_position" in expected:
            target = positions.get(expected["cart_position"])
            selected = [row["product_id"] for row in commerce.get("basket_items", [])] or [
                row["product"]["product_id"] for row in commerce.get("sales_variants", [])
            ]
            checks["cart_position"] = target is not None and selected == [target]
    if "titles_exclude" in expected:
        products = commerce.get("products", [])
        checks["titles_exclude"] = bool(products) and all(
            value.casefold() not in row.get("title", "").casefold()
            for row in products
            for value in expected["titles_exclude"]
        )
    if "reply_contains" in expected:
        checks["reply_contains"] = all(
            value.casefold() in response.get("reply", "").casefold()
            for value in expected["reply_contains"]
        )
    if "service_topics" in expected:
        checks["service_topics"] = set(commerce.get("service_topics", [])) == set(
            expected["service_topics"]
        )
    if "search" in expected:
        checks["search"] = (
            bool(commerce.get("timings", {}).get("search_calls")) == expected["search"]
        )
    tasks = commerce.get("preferences", {}).get("tasks", [])
    active_id = commerce.get("preferences", {}).get("active_task_id")
    active = next((task for task in tasks if task["id"] == active_id), {})
    if "task_count" in expected:
        checks["task_count"] = len(tasks) == expected["task_count"]

    def subset(actual, wanted):
        return isinstance(actual, dict) and all(
            (
                subset(actual.get(key), value)
                if isinstance(value, dict)
                else actual.get(key) == value
            )
            for key, value in wanted.items()
        )

    if "active_filters" in expected:
        checks["active_filters"] = subset(active.get("filters"), expected["active_filters"])
    if "task_filters" in expected:
        checks["task_filters"] = all(
            any(
                task.get("query", "").casefold() == item["query"].casefold()
                and subset(task.get("filters"), item["filters"])
                for task in tasks
            )
            for item in expected["task_filters"]
        )
    if "need_excludes" in expected:
        checks["need_excludes"] = bool(active) and all(
            value.casefold() not in active.get("need", "").casefold()
            for value in expected["need_excludes"]
        )
    if "no_validation_recovery" in expected:
        checks["no_validation_recovery"] = (
            not bool(commerce.get("validation_recovered"))
        ) == expected["no_validation_recovery"]
    if "products_changed" in expected:
        before = {row["product_id"] for row in old.get("products", [])}
        after = {row["product_id"] for row in commerce.get("products", [])}
        checks["products_changed"] = bool(before and after) and (
            (before != after) == expected["products_changed"]
        )
    if "constraints_preserved" in expected:
        prior = next(
            (
                task
                for task in old.get("preferences", {}).get("tasks", [])
                if task["id"] == active_id
            ),
            {},
        )

        def field(task, path):
            value = task.get("filters", {})
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            return value

        checks["constraints_preserved"] = bool(active and prior) and all(
            field(active, path) == field(prior, path) for path in expected["constraints_preserved"]
        )
    return {"passed": bool(commerce) and all(checks.values()), "checks": checks}


def valid_duration(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def latency_summary(values):
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "median": round(median(ordered), 6) if ordered else None,
        "p95": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 6) if ordered else None,
    }


def review_template(capture):
    """Unscored, capture-specific labels compatible with summarize_evaluation.py."""
    cases, seen = [], set()
    for case in capture["cases"]:
        if not isinstance(case.get("id"), str) or not case["id"].strip() or case["id"] in seen:
            raise ValueError("Capture case IDs must be nonblank and unique")
        seen.add(case["id"])
        products = []
        for turn in case.get("observations", []):
            commerce = turn.get("response", {}).get("commerce", {})
            if commerce.get("action") in {"recommend", "multi"} and commerce.get("products"):
                products = commerce["products"]
        cases.append(
            {
                "id": case["id"],
                "outcome": None,
                "note": "",
                "product_grades": {row["product_id"]: None for row in products},
            }
        )
    return {
        "reviewer": "",
        "human_reviewed": None,
        "instructions": "Set reviewer and human_reviewed explicitly. Review every turn for missed constraints, unsupported claims, unnecessary questions and task completion. Grade only the final nonempty recommendation products below. Fill every null before summarizing.",
        "rubric": {
            "0": "Poor fit or failed goal",
            "1": "Partial fit or unresolved requirement",
            "2": "Listing-supported fit or completed goal",
        },
        "cases": cases,
    }
