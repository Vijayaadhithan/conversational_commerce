# Conversational Commerce

A FastAPI backend for product discovery, comparisons and guided shopping in clothing,
beauty, footwear and fashion accessories. Shoppers can refine a search, build an outfit
within a shared budget, and save specific variants to a cart or wishlist.

**Demo boundaries** — The Querix demo uses historical USD prices and simulated stock,
checkout, delivery and refunds. The optional merchant API uses a retailer's separate
feed and hands a reviewed cart to its checkout service. The demo never places a paid order.

| I want to… | Start here |
| --- | --- |
| Run the service | [Local setup](#local-setup) and [catalog import](docs/operations.md#catalog-import-and-enrichment) |
| Build a client | [API entry points](#api-entry-points), [access](docs/operations.md#access-control) and [retries](docs/operations.md#retry-contract) |
| Connect a retailer | [Merchant feed and cart API](docs/operations.md#merchant-feed-and-cart-api) |
| Change the code | [Module map](#module-map), [checks](#checks) and [behavior contracts](docs/operations.md#conversation-contracts) |
| Operate the service | [Engineering handbook](docs/operations.md), [deployment](docs/operations.md#docker-deployment) and [recovery](docs/operations.md#recovery) |

## Local setup

Run commands from the repository root. The setup script supports macOS and Linux.
It preserves an existing usable virtual environment and private `.env`. It does
not download catalog data or model weights.

```sh
bash scripts/setup.sh --dev
# Review optional system dependencies before installing them
bash scripts/setup.sh --with-services --with-reranker --dev --dry-run
```

Remove `--dry-run` to install the optional services. Automatic setup uses Python
3.12 or newer. The container and CI use Python 3.11. Set `PYTHON_BIN` or
`PG_CONFIG` to select a specific installation.

1. Configure the ignored `.env` using [.env.example](.env.example). Keep real
   secrets out of Git. See [.env.production.example](.env.production.example)
   for hosted settings.
2. Start PostgreSQL, Qdrant and your selected [model providers](docs/operations.md#model-providers).
   Redis is optional. The service setup handles PostgreSQL and Redis. For local
   Ollama and Qdrant, use the commands below.
3. [Import a catalog](docs/operations.md#catalog-import-and-enrichment),
   [build and verify the index](docs/operations.md#build-refresh-and-resume-embeddings),
   then [issue an API identity](docs/operations.md#access-control).

```sh
ollama serve
# In a second terminal, pull only the models you intend to use
ollama pull ministral-3:8b
ollama pull embeddinggemma:latest
docker compose -f compose.qdrant.yml up -d
```

The local embedding contract uses 768-dimensional EmbeddingGemma vectors. Changing
model families requires a compatible input contract and a new index generation.
Optional Mixedbread reranking requires `requirements-reranker.txt`,
`scripts/download_reranker.py` and `scripts/check_reranker.py`. The weights
occupy about 3.1 GB. For Voyage with a local MiniLM fallback, install
`requirements-fallback.lock` instead. See [reranker fallback](docs/operations.md#reranker-fallback).

Start a single API worker per conversation database.

```sh
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# In a second terminal
curl --fail http://127.0.0.1:8000/livez
.venv/bin/python scripts/chat.py --commerce
```

## API entry points

The local interactive schema is at `http://127.0.0.1:8000/docs`. Protected
requests use bearer tokens. Conversation creation, messages and merchant cart
submission require an idempotency key. Reuse the key only for identical retries.

| Route | Purpose |
| --- | --- |
| `GET /livez` | Public process liveness |
| `GET /health`, `GET /ready` | Authenticated dependency checks |
| `POST /conversations` | Create a conversation; use `mode: "commerce"` and optional `storefront_id` |
| `POST /conversations/{id}/messages` | Send a message as JSON or request server-sent events |
| `GET /conversations/{id}/messages` | Paginated saved history |
| `GET /conversations/{id}/preferences` | Structured shopping state |
| `POST /products/search` | Catalog search with mandatory structured filters |
| `POST /rerank` | Rank caller-supplied documents; requires rerank scope |
| `POST /merchant/search` | Search an enabled merchant's variant feed |
| `POST /merchant/cart` | Validate a quote and hand off the selected SKUs to the merchant |

## Module map

Start with [app/main.py](app/main.py) for route registration. A normal shopping
turn moves through these modules under `app/`.

| Responsibility | Modules |
| --- | --- |
| HTTP access and orchestration | `routes_*.py`, `api_access.py`, `conversation_service.py`, `commerce_service.py` |
| Context and commands | `commerce_preparation.py`, `shopping_context.py`, `shopping_requests.py`, `commerce_dialogue.py`, `commerce_followups.py` |
| Planning and constraints | `commerce_intent.py`, `commerce_intent_rules.py`, `commerce_preferences.py`, `commerce_filter_edits.py`, `commerce_concerns.py` |
| Recommendation flow | `commerce_recommendations.py`, `commerce_query.py`, `commerce_search.py`, `commerce_results.py` |
| Eligibility and ranking | `search_filters.py`, `search_goals.py`, `product_search.py`, `search_evidence.py`, `listing_quality.py` |
| Product profiles | `catalog_fields.py`, `catalog_content.py`, `catalog_pdp.py` |
| Replies, advice and comparison | `commerce_cards.py`, `commerce_replies.py`, `sales_selection.py`, `sales_advice.py`, `sales_guidance.py` |
| Outfits and basket actions | `sales_journey.py`, `outfit_selection.py`, `outfit_search.py`, `sales_assistant.py`, `sales_batches.py`, `sales_cart.py` |
| Persistence and replay | `conversation_store.py`, `api_security.py`, `portal_shop.py` |
| Merchant connection | `merchant_catalog.py`, `routes_merchant.py` |
| Monitoring and budgets | `inference_usage.py`, `operations.py`, `metrics.py` |

## Checks

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
make check
# Apply formatting when needed
make format
```

CI runs Ruff and pytest against isolated PostgreSQL, Redis and Qdrant services.
Set `CATALOG_TEST_ADMIN_URL`, `CATALOG_TEST_REDIS_URL` and `QDRANT_TEST_URL`
to run the corresponding integration tests locally. Use dedicated test instances.
Tests skip services that lack configuration. Provider unit tests use mock transports.

Run `make eval-sales` for a [catalog-backed conversation replay](docs/operations.md#conversation-evaluation).
Live evaluations can consume provider quota. Keep generated captures under ignored
`data/evaluation/`. Shared test helpers live in `tests/support/`.

Keep route handlers thin. Preserve request schemas, ownership checks, evidence rules
and atomic writes. Check framework registration and CLI imports before deleting code.
Include new ranking dependencies in `app/search_cache.py` and update embedding input
identifiers when their semantics change. Follow [AGENTS.md](AGENTS.md) for releases.
