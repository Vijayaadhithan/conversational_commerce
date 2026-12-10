"""Dispatch owned conversations to chat or commerce processing."""

from collections.abc import Callable

from fastapi import HTTPException
from starlette.datastructures import State

from app.cart_correction import cart_correction_turn
from app.chat_service import ChatService
from app.commerce_service import CommerceTurnService
from app.commerce_store_help import store_help_turn, store_question
from app.commerce_storefront import TurnHandler
from app.config import Settings
from app.inference_usage import aggregate_usage
from app.sales_assistant import SalesMessage, sales_turn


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
                record, body.message, identity, progress, emit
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
