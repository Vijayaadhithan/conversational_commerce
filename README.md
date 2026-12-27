# Conversational Commerce Backend

FastAPI service for persistent shopping conversations and catalog search. SQLite
stores accounts and conversations; PostgreSQL owns the catalog; Qdrant retrieves
products; local or hosted models plan, explain and rerank results.

The Querix demo supports clothing, beauty, footwear and fashion accessories with
storefront permissions and saved shopping state. The cart and wishlist persist for
portal accounts. Prices are historical and inventory is simulated. Signed-in
shoppers can review a simulated checkout in chat, track orders and request demo
cancellations or returns. No money, shipment or live merchant action is involved.

## Start here

```sh
bash scripts/setup.sh --dev
# Configure the ignored .env and provision dependencies and access as described below.
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Use one API worker per conversation database. Setup preserves existing configuration
and does not download models or catalog data. A running shopping service also needs
an imported catalog, a verified search index, model access and an API identity.

| Guide | Contents |
| --- | --- |
| [Development](docs/development.md) | Setup, catalog/index commands, frontend connection and checks |
| [Architecture](docs/architecture.md) | Conversation, retrieval, streaming and storage contracts |
| [Operations](docs/operations.md) | Deployment, providers, access, monitoring and recovery |

Configuration templates: [.env.example](.env.example) and
[.env.production.example](.env.production.example). Deployment rules: [AGENTS.md](AGENTS.md).
Run `make check` for local validation and `make eval-sales` for the catalog-backed
sales replay. Generated captures go under ignored `data/evaluation/`.

## API entry points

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

Local interactive schema: `http://127.0.0.1:8000/docs`. Protected routes require a
bearer token; conversation creation and messages also require an idempotency key.
The terminal client, `.venv/bin/python scripts/chat.py --commerce`, handles both.
See [access control](docs/operations.md#access-control) before exposing the service.

## Merchant integration

See the [opt-in merchant feed and cart API](docs/merchant.md) for importing
a retailer's variant feed, searching it and handing off a reviewed cart.
The demo stays on simulated stock until a merchant integration is explicitly used.
