"""HTTP endpoints for conversations."""

import asyncio
import json
from uuid import UUID

from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.api_models import NewConversation
from app.commerce_models import preference_view, shopping_state_for
from app.commerce_stream import ProgressQueue, StreamObservation, stream_turn
from app.demo_orders import CHECKOUT, CONFIRM, OFFERS, ORDER, SUPPORT
from app.operations import finish_on_disconnect
from app.request_runtime import check_deadline
from app.sales_requests import SalesMessage
from app.storefronts import StorefrontID


def is_lightweight(request, body):
    # Only portal commands guaranteed to complete without inference. Keep the same
    # per-owner limits, per-conversation lock, deadline and retry contract.
    if request.state.principal.get("kind") != "portal" or body.cart_variants is not None:
        return False
    text = body.message.replace("’", "'").casefold().strip(" .?!\n")
    return text in {"hi", "hey", "hello", "thanks", "thank you"} or any(
        pattern.fullmatch(text) for pattern in (CHECKOUT, CONFIRM, ORDER, OFFERS, SUPPORT)
    )


def register_routes(app, access, service):
    @app.post("/conversations", status_code=201)
    async def new_conversation(body: NewConversation, request: Request):
        mode = body.mode or (
            "commerce" if service.settings.commerce_only or body.storefront_id else "chat"
        )
        if service.settings.commerce_only and mode != "commerce":
            raise HTTPException(422, "This deployment supports shopping conversations only")
        await app.state.db_call(
            app.state.store.check_storefront, access.owner(request), body.storefront_id
        )
        if request.state.principal.get("kind") == "portal" and mode != "commerce":
            raise HTTPException(422, "Choose a shopping category")
        identity, replay = await access.claim(request, "create", body)
        if replay is not None:
            return replay
        try:
            return await app.state.db_call(
                app.state.store.create,
                body.title,
                mode,
                access.owner(request),
                identity,
                storefront_id=body.storefront_id,
            )
        finally:
            await app.state.db_call(app.state.store.release_request, identity)

    @app.get("/conversations")
    async def list_conversations(
        request: Request,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        storefront_id: StorefrontID | None = None,
    ):
        return {
            "conversations": await app.state.db_call(
                app.state.store.list, limit, offset, access.owner(request), storefront_id
            )
        }

    @app.get("/conversations/{conversation_id}")
    async def get_conversation(conversation_id: UUID, request: Request):
        return await app.state.db_call(
            app.state.store.check_owner, str(conversation_id), access.owner(request)
        )

    @app.get("/conversations/{conversation_id}/preferences")
    async def get_preferences(conversation_id: UUID, request: Request):
        record = await app.state.db_call(
            app.state.store.check_owner, str(conversation_id), access.owner(request)
        )
        if record["mode"] != "commerce":
            raise HTTPException(
                409, "Create a conversation with mode='commerce' to use shopping preferences"
            )
        return {
            "conversation_id": str(conversation_id),
            "state_version": record["state_version"],
            "preferences": preference_view(shopping_state_for(record)),
        }

    @app.get("/conversations/{conversation_id}/messages")
    async def get_messages(
        conversation_id: UUID,
        request: Request,
        after: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=500),
    ):
        key = str(conversation_id)
        await app.state.db_call(app.state.store.check_owner, key, access.owner(request))
        messages = await app.state.db_call(app.state.store.messages, key, after, limit)
        return {"messages": messages, "next_after": messages[-1]["id"] if messages else after}

    @app.post("/conversations/{conversation_id}/messages")
    async def send_message(conversation_id: UUID, body: SalesMessage, request: Request):
        key = str(conversation_id)
        await app.state.db_call(app.state.store.check_owner, key, access.owner(request))
        identity, replay = await access.claim(request, "message:" + key, body)
        streaming = "text/event-stream" in request.headers.get("accept", "")
        if replay is not None and not streaming:
            return replay
        progress = ProgressQueue()

        async def work():
            if replay is not None:
                return json.loads(replay.body)
            loop = asyncio.get_running_loop()

            def report(text):
                loop.call_soon_threadsafe(progress.put_nowait, ("status", {"text": text}))

            def emit(name, data):
                loop.call_soon_threadsafe(progress.put_nowait, (name, data))

            try:
                access.model_rate(request)
                async with app.state.admission.workload(
                    access.owner(request),
                    conversation_key=key,
                    lightweight=is_lightweight(request, body),
                ):
                    check_deadline()
                    return await service.process_message(
                        key,
                        body,
                        access.owner(request),
                        identity,
                        portal=request.state.principal.get("kind") == "portal",
                        **({"progress": report, "emit": emit} if streaming else {}),
                    )
            finally:
                await app.state.db_call(app.state.store.release_request, identity)

        if streaming:
            observation = StreamObservation(replayed=replay is not None)
            request.state.turn_stream = observation
            return StreamingResponse(
                stream_turn(
                    lambda: app.state.runtime.run(work, access.owner(request)),
                    progress,
                    observation=observation,
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
            )
        return await finish_on_disconnect(app.state.runtime.run(work, access.owner(request)))

    @app.delete("/conversations/{conversation_id}", status_code=204)
    async def delete_conversation(conversation_id: UUID, request: Request):
        async with app.state.admission.conversation(str(conversation_id)):
            key = str(conversation_id)
            await app.state.db_call(app.state.store.check_owner, key, access.owner(request))
            await app.state.db_call(app.state.store.delete, key)
        return Response(status_code=204)
