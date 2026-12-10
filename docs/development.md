# Development

## Setup

```sh
bash scripts/setup.sh --dev
# Optional local services and large reranker libraries:
bash scripts/setup.sh --with-services --with-reranker --dev --dry-run
```

Remove `--dry-run` to apply the optional setup. Setup supports macOS/Linux, preserves
`.env` and an existing usable `.venv`, and installs no model weights or catalog data.
Automatic Python setup uses 3.12+; CI also covers the Docker runtime's Python 3.11.
Use `PYTHON_BIN` or `PG_CONFIG` to select an installation. Service setup manages
PostgreSQL/Redis; Qdrant and Ollama are separate.

Configure [.env.example](../.env.example), then provision
[API access](operations.md#access-control). For local model operation:

```sh
ollama serve                         # Only if not already running
# In another terminal; download only models you intend to use:
ollama pull ministral-3:8b
ollama pull embeddinggemma:latest
docker compose -f compose.qdrant.yml up -d
```

The embedding contract uses 768-dimensional EmbeddingGemma vectors. Changing model
families needs a compatible input contract and a new generation, not only a new tag.
For optional Mixedbread reranking, install `requirements-reranker.txt`, then run
`scripts/download_reranker.py` and `scripts/check_reranker.py`. Weights are roughly
3.1 GB. MPS selection requires a real GPU operation; CPU needs more memory.
Hosted providers and the smaller CPU fallback are described in
[operations](operations.md#model-providers).

## Checks and code organization

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
make check
# Apply formatting when needed:
make format
```

CI covers Python 3.11 and isolated PostgreSQL, Qdrant and Redis. Local integration
tests need `CATALOG_TEST_ADMIN_URL`, `QDRANT_TEST_URL` and `CATALOG_TEST_REDIS_URL`;
otherwise they skip. Use dedicated test services, never production credentials.
Provider unit tests use mock transports; they do not prove live inference or quota.
Shared catalog records, API clients and model fakes live in `tests/support/`.
Conversation and portal suites are grouped by responsibility so a focused run can
target routing, preferences, account access, cart operations or sales behavior.

| Responsibility | Main modules under `app/` |
| --- | --- |
| Composition and HTTP | `main.py`, `config.py`, `routes_*.py`, `api_access.py` |
| State and security | `conversation_store.py`, `api_security.py` |
| Conversation orchestration | `conversation_service.py`, `commerce_service.py`, `commerce_flow.py` |
| Planning and preferences | `commerce_models.py`, `commerce_prompts.py`, `commerce_intent.py`, `commerce_task_*.py` |
| Sales requests and basket actions | `sales_requests.py`, `sales_results.py`, `sales_assistant.py`, `sales_cart.py`, `sales_sequence.py` |
| Replies and feedback | `commerce_answer.py`, `commerce_answer_context.py`, `commerce_feedback.py` |
| Retrieval | `product_search.py`, `search_filters.py`, `listing_quality.py` |
| Provider budgets and monitoring | `inference_usage.py`, `operations.py`, `metrics.py` |

Keep handlers thin and preserve schemas, ownership, idempotency and atomic commits.
Prompt wording and literal evidence are behavior. Search imports, tests, scripts and
framework registration before deleting code; compatibility exports and CLIs can be
valid without request-handler references. Include ranking/filter modules in the cache
code signature. Update embedding input identifiers when their semantics change.

Maintain README and the three guides, plus `AGENTS.md` for agent instructions.
Keep generated reports out of Git; avoid per-release Markdown plans and handoffs.

## Catalog import and enrichment

The [ETL project](https://github.com/Vijayaadhithan/conversational_commerce_etl)
publishes normalized data. `scripts/download_catalogs.py` downloads and verifies the
sources in [data_sources.json](../data_sources.json); archives remain ignored.

```dotenv
CATALOG_DATABASE_URL=postgresql:///conversational_commerce
CATALOG_ETL_OUTPUT_DIR=../conversational_commerce_etl/data/processed
```

```sh
.venv/bin/python scripts/init_catalog.py --create-database
.venv/bin/python scripts/import_catalog.py --check-only
.venv/bin/python scripts/import_catalog.py
.venv/bin/python scripts/verify_catalog.py
```

Database creation needs appropriate privileges; omit `--create-database` for an
existing database. `CATALOG_ADMIN_DATABASE_URL` can select a separate creation role.
Initialization refuses administrative/template databases. Migrations are checksummed.
Imports are transactional and idempotent; failed imports preserve existing snapshots.

For source-backed enrichment, configure `CATALOG_ENRICHMENT_SOURCE_DIR` and
`CATALOG_ENRICHMENT_OUTPUT_DIR`. The demo retains `data/duckdb_demo` and writes
`data/enriched_duckdb`. Enrichment does not change selected IDs or invent missing facts.

```sh
.venv/bin/python scripts/enrich_catalog.py
.venv/bin/python scripts/import_catalog.py --etl-output-dir data/enriched_duckdb --stage
.venv/bin/python scripts/build_search_index.py --catalog-import-id IMPORT_ID
.venv/bin/python scripts/verify_catalog.py --etl-output-dir data/enriched_duckdb
.venv/bin/python scripts/verify_search_index.py
```

Use the printed import ID. Staging preserves the serving generation until index
verification publishes both pointers. For later default imports, set
`CATALOG_ETL_OUTPUT_DIR` to the intended output directory.

## Build, refresh and resume embeddings

```sh
.venv/bin/python scripts/build_search_index.py
.venv/bin/python scripts/verify_search_index.py
.venv/bin/python scripts/search_products.py 'moisturizer for dry skin' \
  --filters '{"domain":"beauty","family":"skin_care","max_price":"30.00"}'
```

Unchanged compatible input reuses vectors. New or changed text needs inference;
price-only changes do not. Removed products disappear from the next generation.
Use a dedicated `SEARCH_ARTIFACT_DIR` per database and retain previous verified builds.

```sh
.venv/bin/python scripts/build_search_index.py --reembed-product amazon:YOURASIN01
.venv/bin/python scripts/build_search_index.py --reembed-all
.venv/bin/python scripts/build_search_index.py --resume-build BUILD_ID
```

Each force invocation starts a new generation; resume the printed build ID instead
of repeating force flags. Staged builds also need `--catalog-import-id IMPORT_ID`
when resuming. Resume requires the same catalog/model/input contract.
`scripts/build_qdrant_index.py` rebuilds Qdrant from retained vectors without inference;
use `--verify-only` to check it. See [retention](operations.md#retention-policy).

## Local frontend

The sibling `querixco` uses server-only `.dev.vars` bindings:
`COMMERCE_API_URL`, a `portal`-scoped `COMMERCE_API_TOKEN`, and a random
`COMMERCE_SESSION_SECRET` of at least 32 characters. Preserve existing bindings;
never expose them through `VITE_*` variables. Use the
[portal provisioning commands](operations.md#private-tester-accounts), including an
initial administrator, for the current authenticated flow.

Start the backend with one Uvicorn worker on `127.0.0.1:8000`. In the frontend:

```sh
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```

Open `/commerce/login`, then a granted department. Keep `127.0.0.1` consistent;
`localhost` has different cookies. Check browsing, conversation creation, filters,
comparison, shortlist, saved history, refresh and handoffs between sections.
The old anonymous sample walkthrough is not the hosted access contract.

## Conversation evaluation

```sh
make eval-sales
```

The sales smoke suite uses a temporary portal account and conversation database.
It calls the configured catalog and models and may consume provider quota.
The capture goes to `data/evaluation/sales/capture.json`.
Set `EVAL_OUTPUT` to write a separate capture.

Pass `--cases` and `--output` to `scripts/evaluate_conversations.py` for a different replay.
Use `--portal` when those cases need cart or wishlist actions.

| Fixture | Coverage |
| --- | --- |
| `conversations_sales.json` | Portal shopping smoke test across four storefronts |
| `conversations_demo.json` | 44 journeys covering preference changes, retrieval and conversation flow |
| `storefront_conversations.json` | Storefront scope and handoff matrix |
| `storefront_latency.json` | Latency comparisons |
| `listing_quality.json` | Search evidence and candidate checks through `scripts/evaluate_listing_quality.py` |

Review actual replies and the first five cards, including identity, budgets, rejected
items, recipient retention, ingredient uncertainty and references. Vary wording and
verify catalog exhaustion. HTTP success and mechanical assertions do not prove relevance.

Use `scripts/prepare_conversation_review.py` and `scripts/summarize_evaluation.py`
for capture-specific labels, or `scripts/review_storefront_replay.py` for the storefront
worksheet/scoring flow. Do not reuse historical labels after catalog changes. Identify
AI-only review, distinguish warm/cold measurements, and report failures as well as latency.
Live release checks also need authenticated SSE, saved history and desktop/mobile UI.
