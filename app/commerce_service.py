"""Commerce intent validation, search coordination, and atomic turn persistence."""

import asyncio
import logging
import re
from collections.abc import Callable
from decimal import InvalidOperation

import psycopg
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.datastructures import State

from app.catalog import CatalogError
from app.chat_service import ChatService
from app.choice_memory import learn_feedback, personalize, prepare_choices
from app.commerce_answer import natural_answer, select_listing_highlight
from app.commerce_brief import literal_brief
from app.commerce_dialogue import clean_concerns, dialogue_decision, dialogue_turn, prepare_dialogue
from app.commerce_discovery import intent_clarification
from app.commerce_errors import IntentError, InvalidShoppingIntent
from app.commerce_goals import DROP_MOISTURIZING, TOP_RATED_CLOTHING
from app.commerce_intent import direct_plan, filter_edit_plan, fresh_search_request
from app.commerce_literal_search import explicit_catalog_filter_plan, focused_catalog_request
from app.commerce_models import (
    Change,
    IntentPlan,
    ShoppingState,
    preference_view,
    shopping_state_for,
)
from app.commerce_performance import StageTimer, accumulate_search_stages, response_route
from app.commerce_policy import scope_reply
from app.commerce_shared_refinement import scoped_attributes, shared_refinement_plan
from app.commerce_storefront import TurnHandler, handle_storefront_turn
from app.commerce_summary import add_summary
from app.commerce_text import unseen_products_requested
from app.config import Settings
from app.inference_usage import aggregate_usage
from app.search_models import MAX_EXCLUDED_PRODUCTS, ProductFilters
from app.shopper_profile import apply_defaults
from app.shopping_context import grounded_request, reconcile_plan, resolve_request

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
    ) -> dict:
        timings = StageTimer()
        search_stages, search_calls = {}, 0
        with timings.measure("context_seconds"):
            key = record["id"]
            state = shopping_state_for(record)
            dialogue = await self.state.db_call(self.state.store.shopping_dialogue, key, True)
        clean_concerns(state)
        previous_state = state
        defaults = record.get("defaults", {})
        command = direct_reply = resolved = None
        if state.storefront_id and not (validated_plan or policy_reply or prepare_commit):
            command, direct_reply, validated_plan = prepare_dialogue(state, message, record)
            if not (direct_reply or validated_plan) and self.settings.commerce_fast_path:
                validated_plan = literal_brief(state, message)
            if not direct_reply and scoped_attributes(state, message):
                validated_plan = shared_refinement_plan(state, message)
            elif (
                not direct_reply
                and not validated_plan
                and (
                    not state.browsing_paused
                    or re.search(
                        r"\b(?:show|find|give|want|need|looking for|recommend|browse|search|do you have)\b",
                        message,
                        re.I,
                    )
                )
            ):
                resolved = resolve_request(state, message)
                if resolved:
                    validated_plan = resolved.plan(state, message)

        if state.active() and not (
            validated_plan or direct_reply or policy_reply or prepare_commit
        ):
            pairing = state.active().sources.pop("pairing_offer", None)
            if (
                pairing
                and dialogue
                and dialogue[-1]["content"] == state.pending_question
                and re.fullmatch(
                    r"\s*(?:yes(?: please)?|sure|okay|ok|go ahead)[!.\s]*", message, re.I
                )
            ):
                original_message = message
                message = "Show me " + pairing["value"]
                validated_plan = IntentPlan(
                    intent="new_task",
                    scope="shopping",
                    evidence=message,
                    recommendation_requested=True,
                    changes=[
                        Change(field="query", value=pairing["value"], evidence=pairing["value"])
                    ],
                )
                resolved = None
        offer = dialogue[-1].get("offered_filter_removal") if dialogue else None
        if (
            offer
            and not validated_plan
            and state.active()
            and offer["task_id"] == state.active_task_id
            and re.fullmatch(
                r"\s*(?:yes(?:[, ]+please)?|sure|okay|ok|go ahead)[.!?\s]*", message, re.I
            )
        ):
            edit = f"For task {state.active_task_id}, remove {offer['field']}"
            if validated_plan := filter_edit_plan(edit):
                original_message = original_message or message
                message = edit
        if (
            state.storefront_id == "clothing"
            and state.active()
            and dialogue
            and dialogue[-1]["content"].rstrip().endswith(DROP_MOISTURIZING)
            and re.fullmatch(
                r"\s*(?:yes(?:[, ]+please)?|sure|okay|ok|go ahead)[.!?\s]*", message, re.I
            )
        ):
            benefit = next(
                (
                    need.value
                    for need in state.active().needs
                    if re.fullmatch(r"moisturi[sz]ing(?: benefits?)?", need.value, re.I)
                ),
                None,
            )
            if benefit:
                original_message = original_message or message
                message = f"Remove the concern about {benefit}"
                validated_plan = IntentPlan(
                    intent="refine",
                    evidence=message,
                    recommendation_requested=True,
                    changes=[Change(field="need", value=None, evidence=message)],
                )
        unseen = bool(state.storefront_id and unseen_products_requested(message))
        unseen_stock = unseen and bool(re.search(r"\bfresh stocks?\b", message, re.I))
        if (
            state.storefront_id == "clothing"
            and len(dialogue) >= 2
            and dialogue[-1].get("action") == "handoff"
            and re.match(r"\s*(?:no|instead|what about)\b", message, re.I)
            and re.search(r"\b(?:in|from) (?:the )?clothing\b", message, re.I)
            and (
                benefit := re.search(
                    r"\bmoisturi[sz]ing(?: benefits?)?\b", dialogue[-2]["content"], re.I
                )
            )
        ):
            original_message = original_message or message
            message = "Show me new clothing options with " + benefit.group()
            validated_plan = IntentPlan(
                intent="new_task",
                scope="shopping",
                evidence=message,
                recommendation_requested=True,
                changes=[
                    Change(field="query", value="clothing", evidence="clothing"),
                    Change(field="need", value=benefit.group(), evidence=benefit.group()),
                ],
            )
        seen_ids = (
            await self.state.db_call(
                self.state.store.displayed_product_ids, key, MAX_EXCLUDED_PRODUCTS + 1
            )
            if unseen
            else []
        )
        if state.storefront_id == "clothing" and re.fullmatch(
            r"\s*(?:(?:leave it|never mind)[.!?,\s]+)?(?:just )?"
            r"(?:show|give)(?: me)? the best (?:things|items|products|options)"
            r"(?: you (?:do )?have)? in (?:the|your) store[.!?\s]*",
            message,
            re.I,
        ):
            original_message = original_message or message
            message = TOP_RATED_CLOTHING
            validated_plan = IntentPlan(
                intent="new_task",
                scope="shopping",
                evidence=message,
                recommendation_requested=True,
                changes=[Change(field="query", value="clothing", evidence="clothing")],
            )
        restart = fresh_search_request(message) if state.storefront_id else None
        if restart:
            original_message = original_message or message
            message = restart
            state = ShoppingState(storefront_id=state.storefront_id, turns=state.turns)
            dialogue = []
        elif not validated_plan and (focused := focused_catalog_request(state, message)):
            original_message = original_message or message
            message = focused
        repair_reason, inference, result = "", [], {}
        planner_budget = self.settings.commerce_planner_budget
        catalog_plan = explicit_catalog_filter_plan(state, message) or shared_refinement_plan(
            state, message
        )
        attempts = 1 if validated_plan or direct_plan(message) or catalog_plan else 2
        if policy_reply or prepare_commit:
            # Emit only the final response once all requested steps have completed.
            emit = None
        for attempt in range(attempts):
            if attempt:
                self.state.metrics.increment("intent_repairs_total")
            if progress:
                progress(
                    "Understanding your request…" if not attempt else "Checking your preferences…"
                )

            def search(request):
                nonlocal search_calls
                if seen_ids or unseen_stock:
                    excluded = list(
                        dict.fromkeys([*seen_ids, *request.filters.exclude_product_ids])
                    )
                    if len(excluded) > MAX_EXCLUDED_PRODUCTS:
                        return {
                            "results": [],
                            "query": request.query,
                            "filters_applied": request.filters.model_dump(mode="json"),
                        }
                    fields = request.filters.model_dump()
                    fields["exclude_product_ids"] = excluded
                    if unseen_stock:
                        fields["demo_in_stock"] = True
                    filters = ProductFilters.model_validate(fields)
                    request = request.model_copy(update={"filters": filters})
                choices = None
                if record.get("memory") and (record.get("anchor") or not previous_state.tasks):
                    choices = prepare_choices(
                        record, request, message, self.state.product_search.database_url
                    )
                    if choices:
                        excluded = list(
                            dict.fromkeys(
                                [*request.filters.exclude_product_ids, *sorted(choices[0])]
                            )
                        )
                        if len(excluded) <= MAX_EXCLUDED_PRODUCTS:
                            request = request.model_copy(
                                update={
                                    "filters": request.filters.model_copy(
                                        update={"exclude_product_ids": excluded}
                                    )
                                }
                            )
                original_attributes = request.filters.attributes
                request = apply_defaults(
                    request,
                    defaults,
                    message,
                    state.active()
                    if state.active() and state.active().query == request.product_goal
                    else None,
                )
                if (
                    "size" in request.filters.attributes
                    and "size" not in original_attributes
                    and request.filters.storefront_id
                ):
                    request = request.model_copy(
                        update={
                            "filters": request.filters.model_copy(update={"demo_in_stock": True})
                        }
                    )
                search_calls += 1
                if progress:
                    progress("Finding products that match your preferences…")
                with timings.measure("search_seconds"):
                    searched = self.state.product_search.search(request)
                applied = {
                    k: v
                    for k, v in request.filters.attributes.items()
                    if k not in original_attributes
                }
                if (
                    applied
                    and not searched.get("results")
                    and any(key in applied for key in ("material", "color"))
                ):
                    # Saved style defaults are preferences. Keep explicit requirements and sizing.
                    relaxed = {k: v for k, v in applied.items() if k in ("material", "color")}
                    attrs = {
                        k: v for k, v in request.filters.attributes.items() if k not in relaxed
                    }
                    request = request.model_copy(
                        update={"filters": request.filters.model_copy(update={"attributes": attrs})}
                    )
                    accumulate_search_stages(search_stages, searched)
                    search_calls += 1
                    with timings.measure("search_seconds"):
                        searched = self.state.product_search.search(request)
                    searched = {**searched, "unused_defaults": relaxed}
                    applied = {k: v for k, v in applied.items() if k not in relaxed}
                if applied:
                    searched = {**searched, "shopping_defaults": applied}
                    if searched.get("available_relaxation") in applied:
                        searched.pop("available_relaxation")
                accumulate_search_stages(search_stages, searched)
                result = personalize(searched, choices, anchor=record.get("anchor"))
                if (
                    self.settings.commerce_sales_shortlists
                    and state.storefront_id
                    and not (prepare_commit or policy_reply or plan.requests or service_topics)
                ):
                    result = {**result, "guided_selection": True}
                return result

            remaining = planner_budget - timings.seconds.get("intent_seconds", 0.0)
            deadline = asyncio.timeout(remaining if planner_budget else None)
            try:
                with timings.measure("intent_seconds"):
                    async with deadline:
                        if validated_plan:
                            plan, result = validated_plan, {}
                        else:
                            plan, result = await self.chat.shopping_plan(
                                state, message, repair_reason, dialogue=dialogue
                            )
                inference.append(result)
                if direct_reply:
                    commerce = direct_reply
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
                        commerce = dialogue_turn(state, act)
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
                next_state, commerce = await asyncio.to_thread(
                    handle_storefront_turn,
                    state.model_dump(mode="json"),
                    plan,
                    message,
                    search,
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
        if not commerce.get("dialogue_act"):
            state.last_dialogue_act = ""
            if commerce["action"] in {"recommend", "multi"}:
                state.browsing_paused = False
        if restart:
            if (
                commerce.get("validation_recovered")
                or commerce.get("policy_redirect")
                or commerce["action"] == "handoff"
            ):
                state = previous_state
            else:
                commerce["shopping_reset"] = True
        if unseen and commerce["action"] == "recommend":
            if commerce["products"]:
                commerce["unseen_results"] = True
                commerce["reply"] = "These options are new to this chat. " + commerce["reply"]
            else:
                commerce["reply"] = (
                    "I couldn’t find any more matching options you haven’t seen in this chat. "
                    "Would you like to adjust a preference?"
                )
        commerce.update(
            journey_stage={
                "clarify": "discovery",
                "compare": "comparison",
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
        )
        products_ready = timings.elapsed() if commerce.get("products") else None
        if unseen or policy_reply or prepare_commit:
            commerce.pop("offered_filter_removal", None)
        if commerce.get("dialogue_act") or commerce["action"] == "handoff":
            route = {"mode": "fast", "reason": commerce.get("dialogue_act", "storefront_handoff")}
        elif commerce.get("selection_summary") and not (policy_reply or prepare_commit):
            route = {"mode": "fast", "reason": "ranked_shortlist"}
        elif commerce.get("offered_filter_removal"):
            route = {"mode": "fast", "reason": "verified_alternative"}
        elif commerce.get("planner_outcome") == "deadline":
            route = {"mode": "fast", "reason": "planner_deadline"}
        elif ((catalog_plan or validated_plan) and not result or resolved) and not commerce.get(
            "validation_recovered"
        ):
            route = {"mode": "fast", "reason": "validated_catalog_request"}
        else:
            route = response_route(self.settings, message, commerce)
        commerce["response_route"] = route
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
                await natural_answer(self.chat, state, message, commerce, dialogue, timings=timings)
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
        commerce["timings"] = {
            "stages_seconds": timings.snapshot(),
            "search_stages_seconds": {
                name: round(value, 6) for name, value in search_stages.items()
            },
            "search_calls": search_calls,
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

        def finish(db):
            if record.get("memory"):
                learn_feedback(db, record, state, original_message or message)
            if command:
                self.state.store.update_defaults(db, record["owner_id"], command)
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
                **(
                    {"before_persist": finish}
                    if commit_action or policy_reply or command or record.get("memory")
                    else {}
                ),
            )
        for stage, seconds in timings.seconds.items():
            self.state.metrics.increment("turn_" + stage + "_total", seconds)
        self.state.metrics.increment("turn_route_" + route["mode"] + "_total")
        return response
