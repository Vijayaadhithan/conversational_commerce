"""Per-turn stage timing and conservative routing for code-rendered answers."""

import math
import re
import time
from contextlib import contextmanager

from app.commerce_intent import direct_plan
from app.search_models import SEARCH_PHASES

SEARCH_STAGES = frozenset(("setup_cache_seconds", *SEARCH_PHASES))


class StageTimer:
    def __init__(self, clock=None):
        self.clock = clock or time.perf_counter
        self.started = self.clock()
        self.seconds = {}

    @contextmanager
    def measure(self, stage):
        started = self.clock()
        try:
            yield
        finally:
            self.seconds[stage] = self.seconds.get(stage, 0.0) + self.clock() - started

    def elapsed(self):
        return self.clock() - self.started

    def snapshot(self):
        return {name: round(value, 6) for name, value in self.seconds.items()}


def turn_route(settings, message, commerce, *, service_turn, validated_catalog, decision_hint=None):
    """Honor deterministic outcomes before applying optional reply-generation policy."""
    if commerce["action"] == "consult":
        return {"mode": "consult", "reason": "consultative_advice"}
    if commerce.get("dialogue_act") or commerce["action"] == "handoff":
        return {"mode": "fast", "reason": commerce.get("dialogue_act", "storefront_handoff")}
    if commerce.get("allow_natural") and settings.commerce_natural:
        return {"mode": "reviewed", "reason": "unified_sales_advice"}
    if commerce.get("selection_summary") and not service_turn:
        return {"mode": "fast", "reason": "ranked_shortlist"}
    if commerce.get("offered_filter_removal"):
        return {"mode": "fast", "reason": "verified_alternative"}
    if commerce.get("planner_outcome") == "deadline":
        return {"mode": "fast", "reason": "planner_deadline"}
    if (
        decision_hint
        and decision_hint.get("needs_warm_prose")
        and settings.commerce_natural
        and not validated_catalog
        and commerce["action"] in {"recommend", "answer", "compare", "details", "clarify"}
    ):
        return {"mode": "reviewed", "reason": "decision_warm_prose"}
    if validated_catalog and not commerce.get("validation_recovered"):
        return {"mode": "fast", "reason": "validated_catalog_request"}
    return response_route(settings, message, commerce)


def response_route(settings, message, commerce):
    if commerce.get("answer_source") == "verified_listing_fields":
        return {"mode": "fast", "reason": "verified_listing_fields"}
    if commerce.get("answer_source") == "simulated_demo_inventory":
        return {"mode": "fast", "reason": "validated_demo_inventory"}
    if commerce.get("answer_source") == "snow_results_correction":
        return {"mode": "fast", "reason": "validated_snow_results_correction"}
    if not settings.commerce_natural:
        return {"mode": "legacy", "reason": "natural_replies_disabled"}
    if (
        settings.commerce_fast_path
        and commerce.get("reply")
        and not commerce.get("validation_recovered")
        and not commerce.get("policy_redirect")
    ):
        intent = commerce.get("intent", {})
        if (
            commerce["action"] == "recommend"
            and commerce.get("preferences", {}).get("storefront_id") == "fashion"
            and intent.get("intent") == "refine"
            and intent.get("interpretation")
            and len(intent.get("changes", [])) == 1
            and intent["changes"][0].get("field") == "need"
            and str(intent["changes"][0].get("value")).casefold() == "simpler"
        ):
            return {"mode": "fast", "reason": "validated_style_refinement"}
        if (
            commerce["action"] == "recommend"
            and commerce.get("products")
            and commerce.get("preferences", {}).get("storefront_id")
            and (
                intent.get("interpretation")
                or intent.get("feedback")
                or any(change.get("field") == "need" for change in intent.get("changes", []))
            )
            and direct_plan(message) is None
        ):
            if (
                settings.commerce_listing_highlights
                and intent.get("intent") in {"search", "refine", "new_task", "feedback"}
                and not commerce.get("snapshot_changed")
                and not re.search(
                    r"\b(?:why|explain|trade.?offs?|how|better|difference|compare|"
                    r"which|should i|would you|what do you think)\b",
                    message,
                    re.I,
                )
            ):
                return {"mode": "highlight", "reason": "validated_listing_recommendation"}
            return {"mode": "reviewed", "reason": "contextual_recommendation"}
        if (
            commerce["action"] == "answer"
            and commerce.get("answer_source") == "explicit_fragrance_metadata"
        ):
            return {"mode": "fast", "reason": "validated_attribute_answer"}
        if commerce["action"] == "clarify":
            return {"mode": "fast", "reason": "validated_question"}
        if (
            commerce["action"] in {"recommend", "multi"}
            and not re.search(
                r"\b(?:why|explain|trade.?offs?|how|better|difference|compare)\b", message, re.I
            )
            and all(
                group["action"] in {"recommend", "clarify"} for group in commerce.get("groups", [])
            )
        ):
            return {"mode": "fast", "reason": "validated_product_results"}
    if (
        settings.commerce_fast_path
        and direct_plan(message) is not None
        and not commerce.get("groups")
        and not commerce.get("validation_recovered")
        and not commerce.get("policy_redirect")
        and commerce["action"] in {"recommend", "details", "compare", "preferences", "smalltalk"}
    ):
        return {"mode": "fast", "reason": "deterministic_command"}
    return {"mode": "reviewed", "reason": "natural_reply_policy"}


def accumulate_search_stages(total, search):
    # Only called for a search executed in this turn. Inspection provenance and
    # timings persisted with old product snapshots are not current search work.
    for name, value in search.get("timings", {}).items():
        if (
            name in SEARCH_STAGES
            and type(value) in (int, float)
            and math.isfinite(value)
            and value >= 0
        ):
            total[name] = total.get(name, 0.0) + value
