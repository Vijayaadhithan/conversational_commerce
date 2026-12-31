"""Dispatch owned conversations to chat or commerce processing."""

from collections.abc import Callable
from functools import partial

from fastapi import HTTPException
from starlette.datastructures import State

from app.cart_correction import cart_correction_turn
from app.chat_service import ChatService
from app.choice_memory import memory_turn, read_choices
from app.commerce_models import Change, IntentPlan
from app.commerce_service import CommerceTurnService
from app.commerce_store_help import (
    service_reply,
    split_policy_and_search,
    store_help_turn,
    store_question,
)
from app.commerce_storefront import TurnHandler
from app.commerce_text import normalized
from app.config import Settings
from app.demo_orders import demo_turn
from app.inference_usage import aggregate_usage
from app.sales_advice import ADVICE, advice_turn
from app.sales_assistant import sales_turn
from app.sales_guidance import guidance
from app.sales_journey import shopping_bundle
from app.sales_requests import SalesMessage
from app.sales_results import latest_saved
from app.sales_sequence import (
    ask_comparison_reference,
    comparison_reference,
    parse_search_sequence,
    prepare_sequence_commit,
)


def portal_context(store, record, body):
    defaults = store.shopping_defaults(record["owner_id"])
    context = body.result_context
    if context:
        with store.connect() as db:
            reset, _ = latest_saved(db, record["id"], "reset")
            turn, batch = latest_saved(db, record["id"], "batch", reset or 0)
        known = {p["product_id"] for p in batch.get("products", [])}
        if (
            turn != context.turn_id
            or not set(
                context.marked
                + context.failed_images
                + ([context.viewed] if context.viewed else [])
            )
            <= known
        ):
            context = None
    with store.connect() as db:
        memory = read_choices(db, record["owner_id"], record.get("storefront_id"))
    return defaults, context, memory


def portal_shopping_turn(store, database_url, user, record, body, identity, search, handler):
    args = (store, database_url, user, record, body, identity, search, handler)
    return cart_correction_turn(*args) or sales_turn(*args)


class ConversationService:
    def __init__(
        self, state: State, settings: Settings, chat: ChatService, turn_handler: TurnHandler
    ) -> None:
        self.state = state
        self.settings = settings
        self.chat = chat
        self.commerce = CommerceTurnService(state, settings, chat, turn_handler)

    async def process_message(
        self,
        key: str,
        body: SalesMessage,
        user_id: str,
        identity,
        progress: Callable[[str], None] | None = None,
        emit=None,
        *,
        portal=False,
    ) -> dict:
        record = await self.state.db_call(self.state.store.check_owner, key, user_id)
        if record["mode"] == "commerce":
            if portal:
                (
                    record["defaults"],
                    record["result_context"],
                    record["memory"],
                ) = await self.state.db_call(portal_context, self.state.store, record, body)
                record["sales_result_sort"] = body.sales_result_sort
                if body.cart_variants is None:
                    recall = await self.state.db_call(
                        memory_turn,
                        self.state.store,
                        self.state.product_search.database_url,
                        record,
                        body,
                        identity,
                    )
                    if isinstance(recall, str):
                        goal = recall.removeprefix("Show me ")
                        plan = IntentPlan(
                            intent="new_task",
                            scope="shopping",
                            evidence=recall,
                            recommendation_requested=True,
                            changes=[Change(field="query", value=goal, evidence=goal)],
                        )
                        return await self.commerce.process_message(
                            record,
                            recall,
                            identity,
                            progress,
                            emit,
                            original_message=body.message,
                            validated_plan=plan,
                            portal=portal,
                            user_id=user_id,
                            body=body,
                        )
                    if recall is not None:
                        return recall
                    guided = await self.state.db_call(
                        guidance, self.state.store, record, body, identity
                    )
                    if isinstance(guided, IntentPlan):
                        return await self.commerce.process_message(
                            record,
                            body.message,
                            identity,
                            progress,
                            emit,
                            validated_plan=guided,
                            portal=portal,
                            user_id=user_id,
                            body=body,
                        )
                    if isinstance(guided, str):
                        return await self.commerce.process_message(
                            record,
                            guided,
                            identity,
                            progress,
                            emit,
                            original_message=body.message,
                            validated_plan=IntentPlan(
                                intent="refine",
                                scope="shopping",
                                evidence=guided,
                                recommendation_requested=True,
                            ),
                            portal=portal,
                            user_id=user_id,
                            body=body,
                        )
                    if guided is not None:
                        return guided
                    if ADVICE.fullmatch(normalized(body.message).replace("’", "'").strip(" .?!")):
                        advice = await self.state.db_call(
                            advice_turn, self.state.store, record, body, identity
                        )
                        if advice is not None:
                            return advice
                    bundle = await self.state.db_call(
                        shopping_bundle,
                        self.state.store,
                        self.state.product_search,
                        record,
                        body,
                        identity,
                    )
                    if bundle is not None:
                        return bundle
                    demo = await self.state.db_call(
                        demo_turn,
                        self.state.store,
                        self.state.product_search.database_url,
                        record,
                        body,
                        identity,
                    )
                    if demo is not None:
                        return demo
            if body.cart_variants is None:
                policy, search = split_policy_and_search(body.message)
                sequence = (
                    parse_search_sequence(search)
                    if portal and self.settings.commerce_sales_shortlists
                    else None
                )
                if sequence:
                    reference, relative = (None, None)
                    if sequence.reference:
                        reference, relative = await self.state.db_call(
                            comparison_reference,
                            self.state.store,
                            record,
                            sequence.reference,
                            body.sales_result_sort,
                        )
                        if not relative:
                            return await self.state.db_call(
                                ask_comparison_reference,
                                self.state.store,
                                record,
                                body,
                                identity,
                                service_reply(policy),
                                policy,
                            )
                    query, plan = relative or (sequence.search, None)
                    return await self.commerce.process_message(
                        record,
                        query,
                        identity,
                        progress,
                        emit,
                        original_message=body.message,
                        service_topics=policy,
                        policy_reply=service_reply(policy),
                        validated_plan=plan,
                        prepare_commit=partial(
                            prepare_sequence_commit,
                            self.state.store,
                            self.state.product_search.database_url,
                            user_id,
                            key,
                            sequence,
                            reference,
                            body.sales_result_sort,
                        ),
                    )
                if policy:
                    return await self.commerce.process_message(
                        record,
                        search,
                        identity,
                        progress,
                        emit,
                        original_message=body.message,
                        policy_reply=service_reply(policy),
                        service_topics=policy,
                    )
            if body.cart_variants is None and (topics := store_question(body.message)):
                return await self.state.db_call(
                    store_help_turn,
                    self.state.store,
                    self.state.product_search.database_url,
                    record,
                    body,
                    identity,
                    topics,
                )
            if portal and self.settings.commerce_sales_shortlists:
                result = await self.state.db_call(
                    portal_shopping_turn,
                    self.state.store,
                    self.state.product_search.database_url,
                    user_id,
                    record,
                    body,
                    identity,
                    self.state.product_search.search,
                    self.commerce.handle_turn,
                )
                if result is not None:
                    return result
            if body.cart_variants is not None:
                raise HTTPException(409, "There is no cart variant request to finish")
            return await self.commerce.process_message(
                record,
                body.message,
                identity,
                progress,
                emit,
                portal=portal,
                user_id=user_id,
                body=body,
            )
        if self.settings.commerce_only:
            raise HTTPException(409, "Start a new shopping conversation; general chat is disabled")
        history = await self.state.db_call(
            self.state.store.messages, key, record["summarized_through"], limit=1000
        )
        messages, summary, boundary = await self.chat.prepare_context(record, history, body.message)
        answer, result = await self.chat.complete(messages)
        response = {
            "conversation_id": key,
            "reply": answer,
            "model": self.settings.model,
            "done_reason": result.get("done_reason"),
            "usage": aggregate_usage([result]),
        }

        await self.state.db_call(
            self.state.store.commit_turn,
            key,
            body.message,
            answer,
            summary,
            boundary,
            identity,
            response,
        )
        return response
