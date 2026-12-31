"""Commerce intent validation, search coordination, and atomic turn persistence."""

import asyncio
import logging
import re
from collections.abc import Callable
from decimal import InvalidOperation
from functools import partial

import psycopg
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.datastructures import State

from app.catalog import CatalogError
from app.chat_service import ChatService
from app.choice_memory import learn_feedback
from app.commerce_answer import natural_answer, select_listing_highlight
from app.commerce_decisions import decision_memory_signal, decision_route_turn
from app.commerce_dialogue import clean_concerns, dialogue_decision, dialogue_turn
from app.commerce_discovery import intent_clarification
from app.commerce_errors import IntentError, InvalidShoppingIntent
from app.commerce_intent import direct_plan
from app.commerce_literal_search import explicit_catalog_filter_plan
from app.commerce_memory import build_rolling_summary, update_session_brief
from app.commerce_models import (
    IntentPlan,
    preference_view,
    shopping_state_for,
)
from app.commerce_performance import StageTimer, turn_route
from app.commerce_policy import scope_reply
from app.commerce_preparation import prepare_turn
from app.commerce_search import TurnSearch
from app.commerce_shared_refinement import shared_refinement_plan
from app.commerce_storefront import TurnHandler, handle_storefront_turn
from app.commerce_summary import add_summary
from app.commerce_text import evidence_ok
from app.config import Settings
from app.inference_usage import aggregate_usage
from app.sales_router import UNIFIED_INTENTS, execute_unified_plan
from app.search_models import MAX_EXCLUDED_PRODUCTS
from app.shopper_language import browse_words, spf_product
from app.shopping_context import grounded_request, reconcile_plan

logger = logging.getLogger(__name__)


class CommerceTurnService:
    def __init__(
        self, state: State, settings: Settings, chat: ChatService, turn_handler: TurnHandler
    ) -> None:
        self.state = state
        self.settings = settings
        self.chat = chat
        self.handle_turn = turn_handler

    async def process_message(
        self,
        record: dict,
        message: str,
        identity,
        progress: Callable[[str], None] | None = None,
        emit=None,
        *,
        original_message=None,
        policy_reply="",
        service_topics=(),
        prepare_commit=None,
        validated_plan=None,
        portal=False,
        user_id=None,
        body=None,
    ) -> dict:
        timings = StageTimer()
        with timings.measure("context_seconds"):
            key = record["id"]
            state = shopping_state_for(record)
            dialogue = await self.state.db_call(self.state.store.shopping_dialogue, key, True)
        clean_concerns(state)
        previous_state = state
        verified_brand = None
        if (
            state.storefront_id == "beauty"
            and self.settings.commerce_fast_path
            and not (validated_plan or policy_reply or prepare_commit)
            and (product := spf_product(browse_words("beauty", message)))
            and (prefix := product["prefix"])
            and not product["explicit"]
        ):
            try:
                if await asyncio.to_thread(self.state.product_search.has_skincare_brand, prefix):
                    verified_brand = prefix
            except psycopg.Error:
                logger.warning("Brand lookup unavailable, deferring SPF request to planner")
        turn = prepare_turn(
            record,
            state,
            dialogue,
            message,
            original_message=original_message,
            validated_plan=validated_plan,
            service_turn=bool(policy_reply or prepare_commit),
            fast_path=self.settings.commerce_fast_path,
            verified_brand=verified_brand,
        )
        state, dialogue, message = turn.state, turn.dialogue, turn.message
        original_message, validated_plan = turn.original_message, turn.plan
        resolved = turn.resolved
        seen_ids = (
            await self.state.db_call(
                self.state.store.displayed_product_ids, key, MAX_EXCLUDED_PRODUCTS + 1
            )
            if turn.unseen
            else []
        )
        search = TurnSearch(
            runtime=self.state,
            record=record,
            turn=turn,
            seen_ids=seen_ids,
            first_search=not previous_state.tasks,
            timings=timings,
            progress=progress,
        )
        repair_reason, inference, result = "", [], {}
        planner_budget = self.settings.commerce_planner_budget
        catalog_plan = explicit_catalog_filter_plan(state, message) or shared_refinement_plan(
            state, message
        )
        attempts = 1 if validated_plan or direct_plan(message) or catalog_plan else 2
        if policy_reply or prepare_commit:
            # Emit only the final response once all requested steps have completed.
            emit = None
        saved_summary = "" if turn.restart else (record.get("summary") or "")
        decision_hint = None
        routed_command = None
        if (
            self.settings.commerce_decision_routing
            and not (validated_plan or turn.direct_reply or direct_plan(message) or catalog_plan)
            and not (policy_reply or prepare_commit)
        ):
            decision_hint, route_usage = await decision_route_turn(
                self.chat, state, message, dialogue, timings=timings
            )
            if route_usage is not None:
                inference.append(route_usage)
        for attempt in range(attempts):
            if attempt:
                self.state.metrics.increment("intent_repairs_total")
            if progress:
                progress(
                    "Understanding your request…" if not attempt else "Checking your preferences…"
                )
            remaining = planner_budget - timings.seconds.get("intent_seconds", 0.0)
            deadline = asyncio.timeout(remaining if planner_budget else None)
            try:
                with timings.measure("intent_seconds"):
                    async with deadline:
                        if validated_plan:
                            plan, result = validated_plan, {}
                        else:
                            plan, result = await self.chat.shopping_plan(
                                state,
                                message,
                                repair_reason,
                                dialogue=dialogue,
                                summary=saved_summary,
                                defaults=record.get("defaults"),
                                routing_hint=decision_hint,
                            )
                inference.append(result)
                if turn.direct_reply:
                    commerce = turn.direct_reply
                    break
                if state.storefront_id and not (policy_reply or prepare_commit):
                    if not validated_plan:
                        reconcile_plan(state, plan, message)
                        resolved = grounded_request(state, plan, message)
                        if resolved:
                            selected = resolved.plan(state, message)
                            selected.shopping_clause = plan.shopping_clause
                            plan = selected
                    if act := dialogue_decision(state, plan, message):
                        commerce = dialogue_turn(
                            state,
                            act,
                            profile=record.get("defaults"),
                            memory=record.get("memory"),
                        )
                        plan = IntentPlan(
                            intent=commerce["action"],
                            evidence=message[:500],
                            recommendation_requested=False,
                        )
                        break
                scoped = scope_reply(state, plan, message)
                if scoped:
                    state, commerce = scoped
                    plan = IntentPlan(
                        intent="clarify",
                        scope=plan.scope,
                        evidence=message[:500],
                        recommendation_requested=False,
                    )
                    break
                if plan.intent in UNIFIED_INTENTS:
                    if not evidence_ok(plan.evidence, message):
                        raise IntentError("Intent lacks current-message evidence")
                    routed = await execute_unified_plan(
                        self.state,
                        self.chat,
                        record,
                        state,
                        plan,
                        message,
                        dialogue,
                        identity,
                        portal=portal,
                        user_id=user_id,
                        body=body,
                        timings=timings,
                    )
                    if routed is not None:
                        if "response" in routed:
                            return routed["response"]
                        if "rewrite_search" in routed:
                            recall_msg, recall_plan = routed["rewrite_search"]
                            return await self.process_message(
                                record,
                                recall_msg,
                                identity,
                                progress,
                                emit,
                                original_message=original_message or message,
                                validated_plan=recall_plan,
                                portal=portal,
                                user_id=user_id,
                                body=body,
                            )
                        inference.extend(routed.get("inference", []))
                        routed_command = routed.get("command")
                        commerce = routed["commerce"]
                        if routed.get("allow_natural"):
                            commerce["allow_natural"] = True
                        break
                guided = bool(
                    self.settings.commerce_sales_shortlists
                    and state.storefront_id
                    and not (prepare_commit or policy_reply or plan.requests or service_topics)
                )
                next_state, commerce = await asyncio.to_thread(
                    handle_storefront_turn,
                    state.model_dump(mode="json"),
                    plan,
                    message,
                    partial(search.search, guided=guided),
                    self.handle_turn,
                    resolved=resolved,
                )
            except TimeoutError:
                if not deadline.expired():
                    raise
                state, commerce = intent_clarification(state.model_dump(mode="json"), message)
                state.pending_question = commerce["reply"] = (
                    "I'm having trouble processing that request right now. "
                    "Please send it again in a moment. Your saved preferences haven't changed."
                )
                commerce["planner_outcome"] = "deadline"
                self.state.metrics.increment("intent_deadlines_total")
                plan = IntentPlan(intent="clarify", evidence=message[:500], question_kind="general")
                break
            except (InvalidShoppingIntent, IntentError, ValidationError, InvalidOperation) as exc:
                if isinstance(exc, InvalidShoppingIntent):
                    result = exc.result
                    inference.append(result)
                repair_reason = (
                    str(exc)
                    if isinstance(exc, (IntentError, InvalidShoppingIntent))
                    else "Preference schema or price validation failed"
                )
                logger.warning(
                    "Shopping intent rejected (attempt %s): %s; %s",
                    attempt + 1,
                    type(exc).__name__,
                    repair_reason,
                )
                if attempt + 1 < attempts:
                    continue
                next_state, commerce = intent_clarification(state.model_dump(mode="json"), message)
                state = next_state
                # The rejected proposal is not a validated intent or a state patch.
                plan = IntentPlan(intent="clarify", evidence=message[:500], question_kind="general")
                break
            except CatalogError:
                raise HTTPException(503, "Product search unavailable; retry later") from None
            except (psycopg.Error, OSError) as exc:
                raise HTTPException(
                    503, "Product search unavailable; shopping turn was not saved"
                ) from exc
            state = next_state
            break
        if (
            original_message
            and state.storefront_id == "clothing"
            and re.search(r"\bocean colou?r", original_message, re.I)
            and re.search(r"\bblue\b", message, re.I)
            and commerce.get("action") == "recommend"
        ):
            commerce["reply"] = "I interpreted ocean as blue. " + re.sub(
                r"^I narrowed [^.]+ to blue\. ", "", commerce["reply"]
            )
        if not commerce.get("dialogue_act"):
            state.last_dialogue_act = ""
            if commerce["action"] in {"recommend", "multi"}:
                state.browsing_paused = False
        if turn.restart:
            if (
                commerce.get("validation_recovered")
                or commerce.get("policy_redirect")
                or commerce["action"] == "handoff"
            ):
                state = previous_state
            else:
                commerce["shopping_reset"] = True
        if turn.unseen and commerce["action"] == "recommend":
            if commerce["products"]:
                commerce["unseen_results"] = True
                commerce["reply"] = "These options are new to this chat. " + commerce["reply"]
            else:
                commerce["reply"] = (
                    "I couldn’t find any more matching options you haven’t seen in this chat. "
                    "Would you like to adjust a preference?"
                )
        memory_signal = None
        if (
            self.settings.commerce_decision_memory
            and not turn.restart
            and not commerce.get("shopping_reset")
            and plan.intent != "reset"
            and commerce.get("dialogue_act") not in {"thanks", "social", "check_in", "appreciation"}
        ):
            memory_signal, mem_usage = await decision_memory_signal(
                self.chat, state, original_message or message, timings=timings
            )
            if mem_usage is not None:
                inference.append(mem_usage)
        update_session_brief(
            state,
            original_message or message,
            plan,
            commerce,
            decision_signal=memory_signal,
        )
        concise_disclaimer = bool(
            self.settings.commerce_concise_disclaimers
            and state.disclaimer_shown
            and commerce.get("products")
        )
        if commerce.get("products"):
            state.disclaimer_shown = True
        commerce.update(
            journey_stage=commerce.get("journey_stage")
            or {
                "clarify": "discovery",
                "compare": "comparison",
                "consult": "consultation",
                "details": "inspection",
                "handoff": "exploration",
                "recommend": "refinement"
                if plan.intent in {"refine", "more", "cheaper", "feedback"}
                else "recommendation",
            }.get(commerce["action"], "conversation"),
            intent=plan.model_dump(mode="json"),
            preferences=preference_view(state),
            state_version=record["state_version"] + 1,
            intent_attempts=len(inference),
            **({"decision_routing": decision_hint} if decision_hint else {}),
        )
        products_ready = timings.elapsed() if commerce.get("products") else None
        if turn.unseen or policy_reply or prepare_commit:
            commerce.pop("offered_filter_removal", None)
        route = turn_route(
            self.settings,
            message,
            commerce,
            service_turn=bool(policy_reply or prepare_commit),
            validated_catalog=bool((catalog_plan or validated_plan) and not result or resolved),
            decision_hint=decision_hint,
        )
        commerce.pop("allow_natural", None)
        commerce["response_route"] = route
        inference.extend(
            await self._generate_reply(
                state,
                turn,
                plan,
                commerce,
                timings,
                emit=emit,
                progress=progress,
                defaults=record.get("defaults"),
                concise_disclaimer=concise_disclaimer,
            )
        )
        if (
            concise_disclaimer
            and (commerce.get("answer_generation") or {}).get("status") != "generated"
        ):
            for suffix in (
                "\nPrices are historical USD. Inventory is simulated.",
                "\nPrices are historical USD. Stock is unverified.",
                "\nPrices are historical USD; suitability and stock are unverified.",
                "\nPrices are historical USD; suitability and current stock are unverified.",
            ):
                if commerce["reply"].endswith(suffix):
                    commerce["reply"] = commerce["reply"][: -len(suffix)]
                    break
        if not turn.restart:
            self._explain_memory(record, commerce)
        next_summary = (
            ""
            if (commerce.get("shopping_reset") or plan.intent == "reset")
            else build_rolling_summary(state)
        )
        commerce["timings"] = {
            "stages_seconds": timings.snapshot(),
            "search_stages_seconds": {
                name: round(value, 6) for name, value in search.stages.items()
            },
            "search_calls": search.calls,
            "language_model_results": sum(bool(item) for item in inference),
            "products_ready_seconds": round(products_ready, 6)
            if products_ready is not None
            else None,
            "before_commit_seconds": round(timings.elapsed(), 6),
        }
        commit_action = None
        if prepare_commit:
            commit_action = await self.state.db_call(prepare_commit, commerce)
        response = {
            "conversation_id": key,
            "reply": commerce["reply"],
            "model": self.settings.model,
            "done_reason": result.get("done_reason", "deterministic"),
            "commerce": commerce,
            "usage": aggregate_usage(inference),
        }

        effective_command = routed_command or turn.command

        def finish(db):
            if record.get("memory"):
                learn_feedback(db, record, state, original_message or message)
            if effective_command:
                self.state.store.update_defaults(db, record["owner_id"], effective_command)
            if commit_action:
                commit_action(db)
            if policy_reply:
                commerce.update(
                    reply=commerce["reply"] + "\n\n" + policy_reply,
                    service_topics=list(service_topics),
                )
            response["reply"] = commerce["reply"]

        with timings.measure("commit_seconds"):
            await self.state.db_call(
                self.state.store.commit_commerce_turn,
                key,
                original_message or message,
                state,
                commerce,
                record["state_version"],
                identity,
                response,
                summary=next_summary,
                **(
                    {"before_persist": finish}
                    if commit_action or policy_reply or effective_command or record.get("memory")
                    else {}
                ),
            )
        for stage, seconds in timings.seconds.items():
            self.state.metrics.increment("turn_" + stage + "_total", seconds)
        self.state.metrics.increment("turn_route_" + route["mode"] + "_total")
        return response

    async def _generate_reply(
        self,
        state,
        turn,
        plan,
        commerce,
        timings,
        *,
        emit,
        progress,
        defaults=None,
        concise_disclaimer=False,
    ):
        """Emit provisional cards and account for any optional writing or review calls."""
        route = commerce["response_route"]
        if route["mode"] == "consult":
            return []
        inference = []
        message, dialogue = turn.message, turn.dialogue
        has_cards = bool(commerce.get("products") or commerce.get("groups"))
        if (
            emit
            and has_cards
            and (
                route["mode"] in {"highlight", "reviewed"}
                or (route["mode"] == "legacy" and self.settings.commerce_summary)
                or (
                    self.settings.commerce_listing_highlights
                    and commerce["action"] in {"recommend", "multi"}
                    and commerce.get("products")
                )
            )
        ):
            emit("commerce", {**commerce, "provisional": True})
        if route["mode"] == "fast" or commerce.get("planner_outcome") == "deadline":
            commerce["answer_generation"] = {
                "status": "skipped",
                "reason": commerce.get("planner_outcome", "fast_path"),
            }
        elif route["mode"] == "highlight":
            selected_usage = await select_listing_highlight(
                self.chat, state.active(), plan, message, commerce, timings, emit=emit
            )
            if selected_usage is not None:
                inference.append(selected_usage)
            if commerce["answer_generation"]["status"] == "fallback":
                self.state.metrics.increment("listing_highlight_fallback_total")
        elif self.settings.commerce_natural:
            if progress:
                progress("Preparing your answer…")
            inference.extend(
                await natural_answer(
                    self.chat,
                    state,
                    message,
                    commerce,
                    dialogue,
                    timings=timings,
                    defaults=defaults,
                    concise_disclaimer=concise_disclaimer,
                )
            )
            generation = commerce["answer_generation"]
            if generation["status"] == "fallback":
                self.state.metrics.increment("grounded_answer_fallback_total")
            if self.settings.commerce_decision_review and generation.get("review_model"):
                outcome = "approved" if generation["status"] == "generated" else "unavailable"
                if generation.get("failure_stage") == "review_verdict":
                    outcome = "rejected"
                self.state.metrics.increment(f"decision_review_{outcome}_total")
            commerce["preferences"] = preference_view(state)
        elif self.settings.commerce_summary and (
            commerce.get("products") or commerce.get("groups")
        ):
            if progress:
                progress("Preparing highlights from the product listings…")
            with timings.measure("summary_seconds"):
                summary_usage = await add_summary(self.chat, message, commerce, emit)
            if summary_usage is not None:
                inference.append(summary_usage)
        return inference

    @staticmethod
    def _explain_memory(record, commerce):
        if commerce["action"] == "recommend" and record.get("memory"):
            matched = (commerce.get("search") or {}).get("memory_match")
            if record.get("anchor"):
                anchor = record["anchor"]["title"][:85]
                note = (
                    "I prioritized similar listing details."
                    if matched
                    else "I couldn't verify the same details."
                )
                commerce["reply"] = (
                    f"I used “{anchor}” as a reference. {note}\n" + commerce["reply"]
                )
            elif matched:
                commerce["reply"] += "\nI prioritized matches to your past choices in this section."
