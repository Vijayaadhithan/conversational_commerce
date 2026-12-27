"""Opt-in server-to-server shopping bridge. Never submit orders or payments."""

import asyncio
import hashlib
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field, model_validator

from app.merchant_catalog import Code, Contract, Money, Search, search_feed, snapshot
from app.provider_safety import async_json


class Line(Contract):
    sku: Code
    quantity: int = Field(strict=True, ge=1, le=50)
    unit_price: Money


class Cart(Contract):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    currency: Literal["USD"]
    lines: list[Line] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def distinct(self):
        if len({x.sku for x in self.lines}) != len(self.lines):
            raise ValueError("Combine duplicate cart lines")
        return self


class Receipt(Contract):
    cart_id: Code
    checkout_url: str = Field(min_length=10, max_length=2048)
    accepted: Cart


def check_quote(path, merchant, cart):
    with snapshot(path, merchant) as (db, revision):
        if revision != cart.revision:
            raise HTTPException(409, "Catalog changed. Review the current prices and stock.")
        for line in cart.lines:
            item = db.execute(
                "SELECT json_extract(document,'$.price'),quantity FROM variants WHERE sku=?",
                (line.sku,),
            ).fetchone()
            if not item or item[0] != line.unit_price or item[1] < line.quantity:
                raise HTTPException(409, "Variant, price or availability changed. Review the cart.")


def origin(url):
    if not url.isascii() or re.search(r"[\s\\\x00-\x1f]", url):
        raise ValueError("Invalid merchant URL")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::\d+)?", parsed.netloc)
    ):
        raise ValueError("Expected an HTTPS merchant URL without credentials or fragments")
    return (parsed.hostname, parsed.port or 443)


async def submit_cart(url, secret_file, cart, identity, transport):
    key = hashlib.sha256("\n".join(identity).encode()).hexdigest()
    try:
        token = secret_file.read_text().strip()
        if not token or not token.isascii() or not token.isprintable():
            raise ValueError
    except (ValueError, OSError):
        raise HTTPException(503, "Merchant cart configuration unavailable") from None
    try:
        async with (
            asyncio.timeout(8),
            httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
            ) as client,
        ):
            response = await async_json(
                client,
                "POST",
                url,
                timeout=6,
                headers={"Authorization": "Bearer " + token, "Idempotency-Key": key},
                json=cart.model_dump(mode="json"),
            )
        receipt = Receipt.model_validate(response)
        if receipt.accepted != cart or origin(receipt.checkout_url) != origin(url):
            raise ValueError
        return receipt.model_dump(mode="json")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {409, 422}:
            raise HTTPException(409, "The merchant requires a refreshed cart.") from None
        raise HTTPException(502, "Merchant cart unavailable. Retry with the same key.") from None
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise HTTPException(502, "Unconfirmed merchant cart. Retry with the same key.") from None


def register_routes(app, access, transport=None):
    merchant = os.getenv("MERCHANT_ID", "").strip()
    if not merchant:
        return
    path = os.getenv("MERCHANT_CATALOG_PATH", "")
    url = os.getenv("MERCHANT_CART_URL", "")
    secret = os.getenv("MERCHANT_CART_TOKEN_FILE", "")
    if not (
        access.operations.auth_required
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", merchant)
        and path
        and url
        and secret
    ):
        raise ValueError(
            "Merchant integration requires authentication, catalog, cart URL and token file"
        )
    origin(url)
    if urlsplit(url).query:
        raise ValueError("Keep credentials out of the merchant URL")
    catalog = Path(path)

    def authorized(request):
        if "merchant" not in request.state.principal.get("scopes", "").split(","):
            raise HTTPException(403, "A dedicated merchant scope is required")
        return access.owner(request)

    @app.post("/merchant/search")
    async def search(request: Request, body: Search):
        authorized(request)
        return await asyncio.to_thread(search_feed, catalog, merchant, body)

    @app.post("/merchant/cart")
    async def cart(
        request: Request, body: Cart, idempotency_key: str = Header(min_length=8, max_length=128)
    ):
        owner = authorized(request)
        store = app.state.store
        identity, replay = await app.state.db_call(
            store.claim_request,
            owner,
            "merchant-cart:" + merchant,
            idempotency_key,
            body.model_dump(mode="json"),
            True,
        )
        if replay:
            return JSONResponse(replay[0], headers={"Idempotency-Replayed": "true"})
        try:
            await asyncio.to_thread(check_quote, catalog, merchant, body)
            receipt = await submit_cart(url, Path(secret), body, identity, transport)

            def complete():
                with store.connect() as db:
                    store.complete_request(db, identity, receipt)

            await app.state.db_call(complete)
            return receipt
        finally:
            await app.state.db_call(store.release_request, identity)
