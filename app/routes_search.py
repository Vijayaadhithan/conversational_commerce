"""HTTP endpoints for search."""

import asyncio

import psycopg
from fastapi import HTTPException, Query, Request

from app.api_models import RerankRequest
from app.catalog import CatalogError
from app.catalog_browse import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, CatalogChanged, catalog_browse
from app.catalog_summary import catalog_summary
from app.operations import finish_on_disconnect
from app.search_models import ProductSearchRequest
from app.storefronts import StorefrontID, category_allowed, filters_allowed


def register_routes(app, access):
    @app.get("/catalog/browse")
    async def browse(
        request: Request,
        storefront: StorefrontID,
        collection: int = Query(default=0, ge=0, le=3),
        max_price: int | None = Query(default=None, ge=1, le=10000),
        cursor: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}\.amazon:[A-Z0-9]{10}$"),
        page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
        in_stock: bool = False,
    ):
        if access.operations.auth_required and request.state.principal.get("kind") != "portal":
            raise HTTPException(403, "Sign in required")
        await app.state.db_call(app.state.store.check_storefront, access.owner(request), storefront)
        try:
            return await asyncio.to_thread(
                catalog_browse,
                app.state.product_search.database_url,
                storefront,
                collection,
                max_price,
                cursor,
                page_size,
                in_stock,
            )
        except CatalogChanged:
            raise HTTPException(
                409, "The catalog has refreshed. Start again from page one."
            ) from None
        except (CatalogError, psycopg.Error, OSError):
            raise HTTPException(503, "The collection is unavailable right now") from None

    @app.get("/catalog/summary")
    async def summary(request: Request):
        try:
            async with app.state.summary_lock:
                result = await asyncio.to_thread(
                    catalog_summary, app.state.product_search.database_url
                )
            if request.state.principal.get("kind") == "portal":
                user = await app.state.db_call(app.state.store.portal_me, access.owner(request))
                allowed = user["storefronts"]
                result["storefronts"] = [s for s in result["storefronts"] if s["id"] in allowed]
                result["categories"] = [
                    c for c in result["categories"] if any(category_allowed(c, s) for s in allowed)
                ]
                result["product_count"] = sum(c["count"] for c in result["categories"])
                result["indexed_product_count"] = result["product_count"]
                result["unmapped_product_count"] = 0
            return result
        except (CatalogError, psycopg.Error, OSError):
            raise HTTPException(503, "Catalog overview unavailable") from None

    @app.post("/products/search")
    async def products_search(body: ProductSearchRequest, request: Request):
        if body.filters.demo_in_stock and not body.filters.storefront_id:
            raise HTTPException(422, "Simulated stock requires a demo storefront")
        await app.state.db_call(
            app.state.store.check_storefront, access.owner(request), body.filters.storefront_id
        )
        if body.filters.storefront_id and not filters_allowed(
            body.filters, body.filters.storefront_id
        ):
            raise HTTPException(403, "Filters do not match the selected category")
        access.model_rate(request)
        return await finish_on_disconnect(
            app.state.runtime.run(
                lambda: search_work(body, access.owner(request)), access.owner(request)
            )
        )

    async def search_work(body, owner):
        async with app.state.admission.workload(owner):
            try:
                return await asyncio.to_thread(app.state.product_search.search, body)
            except CatalogError:
                raise HTTPException(503, "Product search unavailable; retry later") from None
            except (psycopg.Error, OSError) as exc:
                raise HTTPException(
                    503,
                    "Product search unavailable. Check PostgreSQL and initialize/build the search catalog.",
                ) from exc

    @app.post("/rerank")
    async def rerank(body: RerankRequest, request: Request):
        access.model_rate(request)
        return await finish_on_disconnect(
            app.state.runtime.run(
                lambda: rerank_work(body, access.owner(request)), access.owner(request)
            )
        )

    async def rerank_work(body, owner):
        async with app.state.admission.workload(owner):
            try:
                return await asyncio.to_thread(
                    app.state.reranker.rank, body.query, body.documents, body.top_k
                )
            except (RuntimeError, OSError) as exc:
                detail = (
                    "Local reranker is missing. See README.md for its download command."
                    if str(exc).startswith("Local reranker is missing.")
                    else "Reranker unavailable; check provider configuration and service availability"
                )
                raise HTTPException(503, detail) from None
