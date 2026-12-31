# Engineering handbook

[Getting started](../README.md) · [Module map](../README.md#module-map) · [Deployment workflow](../AGENTS.md)

| Area | Sections |
| --- | --- |
| Runtime | [Storage](#storage-and-request-processing) · [Conversations](#conversation-contracts) · [Storefronts](#storefront-isolation) · [Demo orders](#guided-shopping-and-demo-orders) · [Memory](#sales-guidance-and-shopping-memory) |
| Catalog | [Retrieval](#search-and-reranking) · [Cache](#embedding-lifecycle-and-cache) · [Import](#catalog-import-and-enrichment) · [Index builds](#build-refresh-and-resume-embeddings) |
| Integration | [Merchant API](#merchant-feed-and-cart-api) · [Local frontend](#local-frontend) · [HTTPS](#https-and-frontend) |
| Operations | [Deployment](#docker-deployment) · [Providers](#model-providers) · [Access](#access-control) · [Retries](#retry-contract) · [Monitoring](#limits-usage-and-monitoring) |
| Maintenance | [Recovery](#recovery) · [Retention](#retention-policy) · [Inventory repair](#guided-demo-and-inventory-correction) · [Evaluation](#conversation-evaluation) · [Release checks](#release-checks-and-limits) |

## Storage and request processing

`app/main.py` composes routes, services, provider clients and admission controls.
Routes validate input and access; services own shopping policy and atomic persistence.
Run one worker per conversation SQLite database.

| Store | Responsibility |
| --- | --- |
| SQLite | Accounts, sessions, conversations, preferences, retry records and usage accounting |
| PostgreSQL | Authoritative catalog snapshots, hard filters and search-generation metadata |
| Parquet | Checksummed embedding batches, written with DuckDB and retained for recovery |
| Qdrant | Online dense and BM25 retrieval |
| Redis | Optional bounded search cache; failure leaves search available |

The balanced catalog workflow selects products from four archives and writes
the subset and product profiles to `data/ecommerce_full`. The separate ETL
repository can also publish normalized Parquet and JSONL snapshots.
Keep PostgreSQL metadata and embedding files together for model-free Qdrant recovery.

## Conversation contracts

Create a commerce conversation, then submit messages to its `/messages` route.
Ownership applies to history, preferences, deletion and retries; administrators do
not bypass it. Unknown and foreign IDs both return 404. Messages are limited to
4,000 UTF-8 bytes. Saved history uses `after`/`limit` pagination.

Each turn validates a proposed intent against literal user evidence, updates the
selected shopping task, retrieves eligible products when needed, and prepares a
response. Invalid intent gets at most one repair; failed repair clarifies without
applying rejected changes. Exact supported commands can use a deterministic route.

Tasks retain separate budgets, recipients, concerns and result references. Ambiguous
shared constraints need clarification. Recent dialogue is untrusted context; current
input and saved state take priority. Preferences live in structured state, not lossy
chat summaries. Reset excludes old dialogue from planning.

Broad goals support browsing without inventing a product type. Retrieval aliases
preserve original user wording. Product questions and comparisons can use displayed
results without another search. Pagination and similarity retain task scope;
changing the brief invalidates an obsolete similarity reference.

Criticism stores negative feedback and excludes rejected products. Positive retrieval
wording and bounded `avoid_terms` guide ranking without changing hard filters.
Explicit new needs can override corresponding old soft preferences. Listing evidence
ranks supported concerns above partial matches and avoids padding with weaker results.
Specific sneaker requests require sneaker identity; generic shoe wording is insufficient.
Unrequested costume, storage, exercise and indoor-footwear formats receive cautions
where they conflict with the shopping goal. These rules do not verify suitability.

With natural replies enabled, contextual goals, feedback and preference changes use
evidence-cited writing and review. Direct budget/pagination/attribute commands retain
the fast route. Narrow fragrance questions use listing evidence; a scent label does
not establish added-fragrance ingredients. Generation cannot change products or filters.
Writing and review share an eight-second default deadline and fall back to a grounded
reply if late or rejected. Planner timeouts explain temporary failure and preserve state.
Local cancellation does not trip a provider circuit; real provider failures still do.

Unified planner intents (`consult`, `cart_action`, `profile_memory`, `advice`, `outfit_plan`)
allow free-form shopper phrasing to reach consultative styling/product guidance, validated
cart/wishlist/checkout executors, multi-domain profile defaults (clothing, footwear, beauty,
style, and relatives), cross-chat memory controls, and occasion-based outfit discovery.
Session-wide context (occasion, style vibe, recipient notes, soft dislikes, and compact
earlier-turn digests) persists in `session_brief` and `conversations.summary` across tasks
and clears on explicit reset. Optional Google Decisions API flags
(`COMMERCE_DECISION_ROUTING`, `COMMERCE_DECISION_MEMORY`, `COMMERCE_DECISION_REVIEW`)
provide bounded turn-mode routing, memory-worthiness scoring, and prose safety review,
failing open or falling back safely when unavailable. Set `COMMERCE_CONCISE_DISCLAIMERS=1`
to omit repeated historical-price/simulated-stock footers after the first card turn.

With `Accept: text/event-stream`, clients receive progress, validated product metadata
and reply deltas. The terminal `done` follows atomic persistence of both messages,
shopping state and replay data. Disconnects can happen after a commit: recover with
the same idempotency key. See [retry behavior](#retry-contract).

## Storefront isolation

Clothing, beauty, footwear and fashion sessions have separate state. The backend
enforces the recorded storefront and account grants. Cross-section requests produce
handoffs rather than silently switching scope. Frontend handoffs prefill literal
requests for review; source preferences are not copied. This is not private tenant
catalog isolation, which remains separate work.

The frontend browses catalog collections before creating a conversation. Shopping
search opens an optional assistant beside the grid or in a mobile sheet. Comparison
and details can use returned browse fields. The shortlist lasts for the current
page visit. Signed-in accounts have persistent demo carts and wishlists. Checkout and orders are simulated. Chat reads simulated stock from the active
catalog and identifies it as demo inventory. Live stock, delivery estimates, and
returns or refunds require a seller or fulfillment system of record.

### Guided shopping and demo orders

A signed-in shopper can request two to four supported items with one total in USD.
The assistant checks each department grant and searches each department separately.
It requests up to 20 candidates per item for work outfits and 12 otherwise, all from one search build. It minimizes
the sum of ranked positions subject to the cap and distinct IDs, breaking ties by
price. For interviews and office outfits it excludes conflicting titles such as tactical
uniforms, then prioritizes listing details like dress shirts and Oxford shoes.
“Save this combination” checks access, current prices and demo availability
before atomically saving items to the wishlist. Single-section cards remain scoped.

“Checkout” previews the accessible cart. “Confirm demo order” requires the immediately
preceding quote in that chat within 15 minutes. Current variants, totals and quantities
are rechecked. The receipt, cart changes, chat response and retry record commit together.
Discounts are 10% at $75, shipping is $5 below $50 before discounts, and there is no tax.
Dispatch is simulated after one day, delivery after three. Cancel by order number before
dispatch or return the whole order during the 30 days after delivery. Refunds are
simulated. No payment details or address are required.

### Sales guidance and shopping memory

A signed-in shopper can say “I'm not sure”, “too expensive”, “the fit” or “not my style”
after a single product list. Follow-ups use that list's option numbers and recorded
attributes. “Best value” chooses the lowest historical price among eligible visible
options with at least four stars and ten ratings, falling back to price if none qualify.
Fit answers use demo variants. The first-day-at-work flow asks about dress code and
pieces, preserving any stated total. “I'm just looking” pauses recommendations.

Shopping memory is off by default. “Turn on shopping memory” starts learning from new
explicit likes and dislikes, wishlist saves and demo purchases. “Show my shopping memory”
reviews recent items in the current section. “Clear shopping memory” or “turn off shopping
memory” deletes the learned records across sections. It leaves the original orders,
chats, wishlist and explicit preferences intact. Clearing the entire saved profile also
disables learning. There is no history backfill.

SQLite retains at most 60 choice records per account. Reads ignore records older than
90 days and writes prune them. Records refer to catalog IDs, with optional conversation
or demo order references. Unsaving, moving from wishlist and cancelling or returning a
demo order remove the corresponding signal. An explicit dislike applies to the item,
never its whole brand. For simple personal searches in a fresh chat, likes, saves and
attributes shared by at least two recent distinct items can change the order of eligible
results. Product data is reread from the current catalog. Matching happens outside the
shared search cache. “Something like what I bought last month” uses the previous UTC
calendar month within the current section. Ambiguous orders need a product type.

Run `python -m scripts.check_sales_memory` against a configured catalog for a disposable
account check of these flows.

### Follow-ups across shopping decisions

Within a chat, a shopper can ask which item they liked, return to a named
search, or ask for a summary of its budget and attributes. A single remembered
choice can anchor a cheaper alternative. Multiple choices require clarification.
This uses the current conversation's product IDs independently of opt-in account
memory. A new search or reset ends the previous bundle decision. Courtesy turns
such as “thanks” can interrupt a decision without invalidating it.

Combination searches reuse matching active tasks in the same storefront, including
per-item price ceilings, excluded products and listing requirements. The total
is an additional ceiling. A color swap rechecks the other items and their recorded
prices, searches with the remaining budget and preserves the original selection
when no replacement fits. Explicit shared edits can apply to both visible searches.
Allowing fragrance removes the requirement for that product without requiring
fragrance to be present.

Run `python -m scripts.check_continuity` with the configured catalog and providers
to replay the longer conversations in a disposable account. It reports individual
turn times and checks the returned selections, prices and saved preferences.

## Search and reranking

`POST /products/search` accepts relevance text, structured `filters`, `limit` (1–20)
and optional `rerank`. Query text is limited to 1,000 UTF-8 bytes. Mandatory budgets
and attributes must be in filters; query text alone does not enforce them.

Filters cover domain, family, brand, historical USD price, supported explicit
attributes and product/brand exclusions. Unknown or conflicting required values do
not match. Attribute strings generally match entire observed values case-insensitively;
`fragrance_free` is boolean. Empty matches stay empty; constraints are not relaxed.

One read-only repeatable-read PostgreSQL transaction pins the catalog/build. SQL
computes eligible IDs, including product-identity gates, before both Qdrant branches:

1. Dense cosine and native English BM25 retrieve eligible candidates.
2. Reciprocal rank fusion combines rankings with deterministic tie breaks.
3. PostgreSQL hydrates products from the pinned snapshot.
4. The configured reranker scores eligible candidates; listing evidence orders results.

`QDRANT_EXACT=1` is the default. Evaluate recall before enabling ANN. The eligible-set
limit defaults to 100,000; exceeding it fails explicitly. Qdrant is required, with no
PostgreSQL online fallback. `SEARCH_BACKEND=postgres` is retired.

Reranking cannot add products or relax filters. Metadata identifies the actual model,
including configured CPU fallback. Ranking scores, excerpts and provider review are
not proof of relevance, medical suitability, live stock or current prices.

## Embedding lifecycle and cache

A generation pins its catalog, input contract, model identity, dimensions and vector
files. Compatible selected-input hashes reuse vectors; text/model-contract changes
require inference. Metadata-only changes hydrate current facts while reusing vectors.
Every generation remains a complete snapshot. Completed batches resume after failure;
concurrent catalog changes prevent publication.

The builder verifies Qdrant before atomically publishing catalog/search pointers.
Never serve query embeddings from a different model contract than the active index.
Hosted identity is a contract hash, not an independently verified weight checksum.

A worker keeps up to 256 query vectors for five minutes, keyed by model digest,
build and normalized query. With Redis unset, COMMERCE_LOCAL_CACHE=1 enables
up to 64 detached result entries with the configured TTL. Portal greetings and
demo order commands have separate bounded capacity while retaining conversation locks.

Cache keys include generation, collection, retrieval mode, model, filters and ranking
code. Readiness validates the active collection before cache hits. Redis fails open;
Qdrant does not. See [index maintenance](#build-refresh-and-resume-embeddings) for builds and
[operations](#recovery) for backup and restore.

## Catalog import and enrichment

Imports validate completed ETL manifests, checksums, selected observations and schema
before publishing immutable snapshots. Add migrations; never edit applied migration
files. Enrichment preserves selected IDs, order, prices and observations while adding
source-backed attributes. Unknown stock, ingredients and variants stay unknown.
Stage catalog changes until a compatible search index is verified and published.

The default import source is `data/ecommerce_full`. The balanced workflow targets
20,000 products, with 5,000 each for beauty, clothing, fashion and footwear.
An existing snapshot can be validated and imported without the raw archives.

```dotenv
CATALOG_DATABASE_URL=postgresql:///conversational_commerce
CATALOG_ETL_OUTPUT_DIR=data/ecommerce_full
```

For a **new build only**, download the four archives listed in
[data_sources.json](../data_sources.json) and curate into a new directory.
Reusing a directory can overwrite the current snapshot and its pointer.

```sh
.venv/bin/python scripts/download_catalogs.py
.venv/bin/python scripts/curate_balanced_catalog.py --output-dir data/ecommerce_next
.venv/bin/python scripts/enrich_full_ecommerce.py --catalog-dir data/ecommerce_next --llm-polish none
```

Review the curation and enrichment reports before importing. Check all four
archives were included and the storefront quotas were met. The optional
`--llm-polish sparse` setting can use paid Gemini calls. Keep the entire run,
including `raw_selected.jsonl` for future enrichment, and the `current.json`
pointer. The four raw archives can be downloaded again for a future rebuild.

Use the intended snapshot directory for the following commands. For example,
set `CATALOG_ETL_OUTPUT_DIR=data/ecommerce_next` for the new build above.
Initialize a new database once, then stage the import and use its printed ID.

```sh
.venv/bin/python scripts/init_catalog.py --create-database
.venv/bin/python scripts/import_catalog.py --check-only
.venv/bin/python scripts/import_catalog.py --stage
.venv/bin/python scripts/build_search_index.py --catalog-import-id IMPORT_ID
.venv/bin/python scripts/verify_catalog.py
.venv/bin/python scripts/verify_search_index.py
```

Database creation requires appropriate privileges. Omit `--create-database` for
an existing database. `CATALOG_ADMIN_DATABASE_URL` can select a separate creation
role. Migrations are checksummed. Imports are transactional and idempotent.
Staging preserves the serving generation until index verification publishes
both pointers. Keep the previous verified generation for recovery.

The [separate ETL project](https://github.com/Vijayaadhithan/conversational_commerce_etl)
can still supply an alternative subset. Use `--etl-output-dir` on import and
verification to select its output. For that workflow, `scripts/enrich_catalog.py`
reads `CATALOG_ENRICHMENT_SOURCE_DIR` and writes `CATALOG_ENRICHMENT_OUTPUT_DIR`.

### Add apparel basics without replacing existing products

Run `.venv/bin/python scripts/expand_catalog.py --target data/ecommerce_retail`
once with a fresh target, the original balanced snapshot and its matching Amazon
Fashion archive. The command validates parent checksums and produces an additive
snapshot. Follow the staging, indexing and verification steps above using that
directory. Keep the prior snapshot and index for recovery. Run
`.venv/bin/python -m scripts.check_retail_journey` against the expanded catalog to
exercise the retrieval services with an isolated temporary demo account.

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
use `--verify-only` to check it. See [retention](#retention-policy).

## Local frontend

The sibling `querixco` uses server-only `.dev.vars` bindings:
`COMMERCE_API_URL`, a `portal`-scoped `COMMERCE_API_TOKEN`, and a random
`COMMERCE_SESSION_SECRET` of at least 32 characters. Preserve existing bindings;
never expose them through `VITE_*` variables. Use the
[portal provisioning commands](#private-tester-accounts), including an
initial administrator, for the current authenticated flow.
For a fresh local frontend, `scripts/setup_local_frontend.py` can create the
portal-only token and session secret. It preserves existing bindings.

Start the backend with one Uvicorn worker on `127.0.0.1:8000`. In the frontend:

```sh
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```

Open `/commerce/login`, then a granted department. Keep `127.0.0.1` consistent;
`localhost` has different cookies. Check browsing, conversation creation, filters,
comparison, shortlist, saved history, refresh and handoffs between sections.
The old anonymous sample walkthrough is not the hosted access contract.

## Merchant feed and cart API

Use this opt-in server-to-server connector for a single merchant per deployment.
A merchant integration can search its own feed, pass the last criteria into a
follow-up and submit exact cart lines to its own checkout service. The private
demo, its simulated orders, and its historical search index stay separate.
The connector uses keyword matching and variant filters. It does not send the
merchant feed to the demo models. Prices are USD.

### Publish a snapshot

Supply UTF-8 JSON Lines, one sellable variant per line. Each SKU must be unique.
For example, a two-size product could have these records.

~~~json
{"product_id":"p123","sku":"navy-S","title":"Oxford shirt","category":"Shirts","price":"24.00","currency":"USD","quantity":5,"color":"navy","size":"S","material":"cotton"}
{"product_id":"p123","sku":"navy-M","title":"Oxford shirt","category":"Shirts","price":"24.00","currency":"USD","quantity":1,"color":"navy","size":"M","material":"cotton"}
~~~

The first seven fields above are required. Optional fields are size, color,
material, brand and fragrance_free (boolean). Product IDs and SKUs accept
letters, digits, dots, dashes, underscores and colons, beginning with a letter or
digit. Preserve leading zeroes by using strings. Each price must have two
decimal places. Each quantity is a nonnegative integer. Files can contain up to
250,000 rows of 8 KiB each.

Run the importer as the service account in the same filesystem as the API.

~~~sh
python -m scripts.import_merchant_catalog data/incoming.jsonl --merchant shop --output data/shop.sqlite3
~~~

This builds a new SQLite FTS5 file, validates the entire snapshot and atomically
replaces the old catalog. Invalid, duplicate and empty feeds leave the previous
file in place. Republish whenever stock, options or pricing change. A feed is
a snapshot, so the merchant must validate stock again when receiving the cart.

### Enable the API

Keep the following in the deployment's private environment. The URL is the
merchant's backend, never supplied by a shopper. Provide the credential as a
separate readable secret file. The checkout URL returned by the merchant must
use the same HTTPS origin as this endpoint.

~~~dotenv
API_AUTH_REQUIRED=1
MERCHANT_ID=shop
MERCHANT_CATALOG_PATH=data/shop.sqlite3
MERCHANT_CART_URL=https://shop.example/api/carts
MERCHANT_CART_TOKEN_FILE=data/credentials/merchant-outbound.token
~~~

Recreate the API with the private settings. Issue a dedicated inbound token.

~~~sh
python scripts/manage_api_users.py issue --name shop-bridge --scopes merchant --token-file data/credentials/shop-bridge.token
~~~

The merchant's server authenticates requests using that Bearer token. Keep both
credentials out of browsers and source control. Shopping, portal and wildcard
tokens cannot call these routes. Without MERCHANT_ID the routes are absent.

### Search and follow up

Send a JSON body to POST /merchant/search.

~~~json
{"criteria":{"query":"show me navy shirts under $30","size":"M"},"limit":3}
~~~

The response includes revision, normalized criteria and products. The variant
must match all filters and have stock. At most one SKU is returned per product.
Filter fields are size, color, material, brand, fragrance_free and max_price
(inclusive). Pass exact variant values as fields. A query can contain simple
color, US/UK/EU shoe size and dollar limits. More complex requirements should
be expressed by the caller as structured filters. To request a cheaper
alternative, reuse the criteria and set cheaper_than_sku at the top level.
The original product is excluded and the upper bound is strict. The default
limit is three and the maximum is twenty.

### Hand off a reviewed cart

After the shopper chooses the exact options, send POST /merchant/cart with a
unique Idempotency-Key (8–128 characters, e.g. a UUID) and a cart like this.
Replace the example revision with the one returned by search.

~~~json
{"revision":"0000000000000000000000000000000000000000000000000000000000000000","currency":"USD","lines":[{"sku":"navy-M","quantity":1,"unit_price":"24.00"}]}
~~~

Use one line per SKU, 1–50 units per line and 1–50 lines per cart. The API
checks the revision, prices and quantities against the current snapshot.
It sends the same JSON to the configured merchant URL with a server-side Bearer
token and an idempotency key scoped to the client and merchant. No shopper
identity, chat or payment data is sent.

The receiving service must deduplicate by that key, reject changed payloads,
revalidate price and stock, and return HTTP 200 or 201 with cart_id, checkout_url
and accepted. The accepted object must equal the submitted cart in the same
line order. Return 409 or 422 for a stale cart. A new cart requires a fresh key.
On a timeout or unconfirmed result, retry the identical request and key.
Completed requests replay locally. A timeout after remote processing depends
on the merchant implementing idempotency. Keep checkout URLs short-lived and
scoped to the intended shopper. No order is placed and no payment is taken.

## Docker deployment

The demo runs one API worker on a Linux server with PostgreSQL, Qdrant, Ollama and
Caddy. The frontend is a separate Cloudflare Worker. The API has a read-only root,
UID 10001, a 1 GiB limit, writable data, read-only models and bounded logs.
`deploy/images.env` privately pins dependency images. Dependencies bind to loopback;
Caddy owns public ports 80/443. Redis is optional.

| Server path | Contents |
| --- | --- |
| `/opt/commerce/conversational_commerce` | Git checkout, private `.env.server`, data and models |
| `/opt/commerce/conversational_commerce_etl` | ETL checkout and retained data |
| `/opt/commerce/state` | Persistent database, Qdrant, Ollama and Caddy state |
| `/opt/commerce/secrets` | Private database secret |
| `/opt/commerce/backups` | Recovery bundles and rollback files |

### Update through Git

Validate locally, commit, and push `origin/main`. Inspect both worktrees and preserve
unexpected changes. On the server:

```sh
cd /opt/commerce/conversational_commerce
git status --short
git pull --ff-only origin main
git rev-parse HEAD
```

Verify local, origin and server heads match. Documentation-only changes need no
restart. For runtime changes, preserve the serving image, private configuration and
required recovery backups, then build the pulled checkout and recreate only the API:

```sh
sh scripts/server_compose.sh --profile app build api
sh scripts/server_compose.sh --profile app up -d --no-deps --timeout 210 api
sh scripts/server_compose.sh ps
curl --fail https://commerce-api.querix.co/livez
```

Verify runtime source identity, authenticated readiness and affected behavior. A pull
alone does not update a running container. Environment changes also require recreation.
Do not copy source archives for routine deployment, force-reset changes, run `git clean`,
use `down -v`, or remove persistent state. For provider rollback, restore the compatible
image/environment without replacing the conversation database and losing new messages.

### Keep local embeddings warm

Ollama requests use a ten-minute keep-alive. The optional systemd timer runs one local
embedding request every five minutes; it avoids idle reloads but does not fix other
latency sources. It requires an installed model and loopback Ollama.

```sh
sudo install -d -m 0755 /usr/local/libexec
sudo install -m 0644 scripts/warm_embedding.py /usr/local/libexec/commerce-warm-embedding.py
sudo install -m 0644 deploy/systemd/commerce-embedding-warmup.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/commerce-embedding-warmup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now commerce-embedding-warmup.timer
sudo systemctl start commerce-embedding-warmup.service
sudo journalctl -u commerce-embedding-warmup.service -n 20 --no-pager
```

Disable with `systemctl disable --now commerce-embedding-warmup.timer` when intended.
The service logs failures and retries on the next timer interval.

## HTTPS and frontend

`commerce-api.querix.co` points to this server. `deploy/Caddyfile` terminates HTTPS
and proxies SSE without buffering; preserve certificate state. The analytics/search
origin `api.querix.co` is separate and must not be repointed. The public edge blocks
`/ops/*`, `/docs`, `/redoc` and `/openapi.json`; use loopback/SSH for administration.

Worker secrets are `COMMERCE_API_URL`, `COMMERCE_API_TOKEN` with **portal scope only**,
and `COMMERCE_SESSION_SECRET`. User requests carry individual revocable sessions.
Keep provider keys on the backend and preserve unrelated Worker bindings. Local
`.dev.vars` is not production configuration. `/api/commerce/status` checks bindings,
not inference health. An optional local tunnel is `sh scripts/connect_demo_server.sh`;
stop any local API occupying its port first. Production needs no local tunnel.

## Model providers

Selectors are independent; available adapters and environment names are below.
Use enabled model IDs for your account and the tracked environment templates for limits.

| Component | Selector | Model | Credential |
| --- | --- | --- | --- |
| Local chat | `LLM_PROVIDER=ollama` | `OLLAMA_MODEL` | None |
| Google chat | `LLM_PROVIDER=google` | `LLM_MODEL` | `GOOGLE_API_KEY` |
| NVIDIA chat | `LLM_PROVIDER=nvidia` | `LLM_MODEL` | `NVIDIA_API_KEY` |
| Groq chat | `LLM_PROVIDER=groq` | `LLM_MODEL` | `GROQ_API_KEY` |
| OpenRouter chat | `LLM_PROVIDER=openrouter` | `LLM_MODEL` | `OPENROUTER_API_KEY` |
| Local embeddings | `EMBEDDING_PROVIDER=ollama` | `EMBEDDING_MODEL` | None |
| Google embeddings | `EMBEDDING_PROVIDER=google` | `GOOGLE_EMBEDDING_MODEL` | `GOOGLE_API_KEY` |
| Local reranking | `RERANK_PROVIDER=local` | `RERANK_MODEL_PATH` | None |
| Voyage reranking | `RERANK_PROVIDER=voyage` | `VOYAGE_RERANK_MODEL` | `VOYAGE_API_KEY` |

The demo uses NVIDIA Lightning (`nvidia/nemotron-3.5-lightning-30b-a3b`) for both
`COMMERCE_PLANNER_MODEL` and `LLM_MODEL`. Planning has a 30-second budget and
writing and review share an 8-second budget. Local EmbeddingGemma serves embeddings.
The [reviewer evaluation](#reviewer-evaluation) describes the model selection.

Set a provider key directly or through its `*_API_KEY_FILE`, never both. Keep private
files mode 0600 and out of Git, images and logs. Do not print expanded Compose settings.
Hosted adapters verify HTTPS, use bounded requests and sanitized errors, and send keys
in headers. Queries/catalog excerpts go to selected embedding/ranking providers;
conversation context goes to the LLM provider. With `COMMERCE_FLASH_LITE_BACKUP=1`,
NVIDIA writer timeouts, service outages and quota limits may send the latest message
and facts to Google for backup writing. On NVIDIA quota or availability errors the
shopping planner can also send its prompt, recent dialogue and shopping context to
Flash Lite. The same intent schema, evidence checks and action validation apply.
If both planners are unavailable, retry using the same key.

With `COMMERCE_DECISION_REVIEW=1`, eligible generated answers go to Gemini Decision
with their cited facts and latest request. The three checks each need a score of at
least 0.8. Rejection, missing scores, timeouts and exhausted quota retain the original
code-rendered reply. Fast responses skip review. Decision routing, memory, review and
highlight selection all use the Decision quota. Flash Lite has its own quota and
cooldown. Monitor `commerce_decision_review_approved_total`, `commerce_decision_review_rejected_total`
and `commerce_decision_review_unavailable_total` alongside `commerce_grounded_answer_fallback_total`.
Writer or evidence failures before review only contribute to the latter.

Five actual provider failures open a 30-second circuit, followed by one probe. Local
planner/writing cancellations do not count as provider failures or clear prior failures.
`LLM_CONTEXT_SIZE` and token limits must suit the model; invalid output is not accepted.
Discovery/readiness probes do not prove inference quota or output quality.

### Reranker fallback

For Voyage outages, install `requirements-fallback.lock`, download with
`scripts/download_fallback_reranker.py`, and enable `RERANK_FALLBACK_ENABLED=1`.
The pinned MiniLM ONNX model runs locally on CPU. Transport/status/ranking failures
can fall back; application spending caps and exhausted deadlines still stop work.
Responses identify the actual model. Verify with `scripts/check_fallback_reranker.py`,
which simulates the hosted outage without a paid call. Rankings can differ from Voyage.

### Embedding migration

The current contract uses 768 dimensions. Google supports `gemini-embedding-001`
with query/document task types. Changing providers requires a complete compatible
index generation before query cutover; use a maintenance window or separate database.
Never mix query vectors and an old incompatible index. Restore matching configuration
and generation together on rollback. Hosted identity hashes the request contract,
not remote weights; increment `EMBEDDING_REVISION` and rebuild for upstream changes.

## Access control

```sh
.venv/bin/python scripts/manage_api_users.py issue --name local-user \
  --token-file data/credentials/local-user.token
.venv/bin/python scripts/manage_api_users.py issue --name local-admin --role admin \
  --token-file data/credentials/local-admin.token
```

Set `COMMERCE_API_TOKEN_FILE` for the terminal client. Files are private and tokens
are not printed. Tokens expire after seven days by default; use `--expires-days`
within supported limits. Rotate into a new file, switch clients, then revoke the old
ID. `list`, `tokens`, and `revoke` expose management operations; inspect `--help`.
Use least-privilege scopes: shopping by default, rerank for direct reranking, ops for
monitoring, portal for the frontend login exchange.

Send bearer authentication to protected routes. `/health` and `/ready` require it;
operations endpoints require admin privileges. Ownership is still required for
conversations. `adopt-legacy --name NAME` explicitly assigns unowned history only
when it belongs to that user. Keep authentication/idempotency enabled in shared
services; disabling authentication is a local-development escape hatch only.

### Private tester accounts

Provision the Worker login identity with `--scopes portal`, then bootstrap an admin:

```sh
.venv/bin/python scripts/manage_api_users.py issue --name querix-portal \
  --scopes portal --token-file data/credentials/querix-portal.token
.venv/bin/python scripts/bootstrap_portal.py --username admin \
  --output data/credentials/portal-admin-initial.json
```

Run these in the correct backend environment. On the server use the tools profile,
for example `sh scripts/server_compose.sh --profile tools run --rm --no-deps tools
python scripts/bootstrap_portal.py ...`. Sign in at `/commerce/login`, change the
temporary password, and remove its initial credential file. `/commerce/admin`
manages users and category grants. `/commerce/account` changes passwords.

Sessions last eight hours, with at most five per user. Password changes/resets and
disabling revoke sessions; grants are checked on requests and before turn commit.
Accounts require the initial password change. Argon2id hashing and bounded login
attempts protect authentication. Deletion retains a disabled identity tombstone;
optional history deletion is explicit. SQLite contains accounts, sessions and audit
data as well as chats—never delete the database to clear history.

## Retry contract

Conversation creation/messages require an `Idempotency-Key` of 8–128 allowed
letters, digits, `.`, `_`, `:` or `-`. Use a new key per logical operation, and the
same key/body after an ambiguous timeout or disconnect.

- Completed retries replay the original result without another model reservation.
- Concurrent duplicates return 409 with `Retry-After`; changed bodies return 409.
- Messages, state and replay payload commit in one SQLite transaction.
- Pre-commit failure or process interruption can require inference again; external
  model execution is not exactly once.
- Ownership applies before replay. Deleted/expired creation payloads return 410;
  tombstones prevent unintended recreation.

Completed keys survive restarts until explicit retention. SSE may carry an error
after HTTP 200 headers; inspect terminal events, not only transport status.

## Limits, usage and monitoring

Use [.env.example](../.env.example) and [.env.production.example](../.env.production.example)
for exact settings. Run one worker; all model workloads share bounded admission.
429 indicates a rate limit; queue rejection/expiry uses 503 and `Retry-After`.
Use backoff with the same key. A disconnected client does not release capacity
while underlying work continues. Proxy connection/TLS limits remain host responsibilities.

Hosted generation/reranking calls reserve durable usage before dispatch. Default
UTC-day call caps are 1,000 global and 200 per user. With API_INDEPENDENT_MODEL_LIMITS=1
the 1,000-call pool only covers other services such as hosted reranking. The
per-user and spending caps continue across all services. Replace the retired
COMMERCE_GOOGLE_DAILY_CALLS setting with the following limits when upgrading.

| Service | Requests per minute | Input tokens per minute | Requests per Pacific day |
| --- | --- | --- | --- |
| Gemini Decision | COMMERCE_DECISION_RPM=200 | COMMERCE_DECISION_TPM=50000 | COMMERCE_DECISION_RPD=10000 |
| Gemini 3.5 Flash Lite | COMMERCE_FLASH_LITE_RPM=15 | COMMERCE_FLASH_LITE_TPM=250000 | COMMERCE_FLASH_LITE_RPD=500 |
| All NVIDIA models combined | NVIDIA_RPM=40 | No configured limit | No provider-specific daily cap |

Both minute limits use the preceding 60 seconds, including across midnight.
Google daily request limits reset at midnight in America/Los_Angeles, including
daylight-saving transitions. App spending, per-user limits and usage reports
continue to use UTC. The app initially reserves one input token per UTF-8 byte of
the serialized request, including instructions and schemas. This conservative
estimate can throttle a request early. Google's reported input count replaces
the estimate when available. Missing usage keeps the reservation for the rest of
the window. Output tokens do not count toward input TPM.

Each reservation is checked atomically in the conversation database before dispatch.
Workers sharing the database share these limits. Failed and ambiguous calls consume
allowance. Completed replays do not. Embeddings and standalone scripts are
outside this ledger. Optional USD budgets require conservative positive reserves;
they are estimates, not guaranteed provider billing caps. `/ops/usage` is admin-only.

| Endpoint | Meaning |
| --- | --- |
| `/livez` | Process liveness |
| `/health` | Selected chat provider/model discovery |
| `/ready` | Database, active index and required model/runtime checks |
| `/ops/status` | Dependencies, alerts, queued work and process resources |
| `/ops/metrics` | Prometheus counters/histograms |

`SEARCH_WARMUP=1` runs real embedding/reranking at startup and may use quota.
Readiness/configuration checks alone do not establish successful inference.
Logs exclude tokens/messages; metrics use route templates rather than conversation IDs.
Track stream time-to-product and time-to-done separately from internal search timings.
Counters expose repairs, grounded fallbacks, reranker fallback reasons and queue waits.

The optional `monitoring` Compose profile runs Prometheus on loopback 9090, retaining
14 days in `../state/prometheus`. Before starting it, create state owned by UID 10001,
pin `PROMETHEUS_IMAGE` privately, and provision an admin-role `ops` token in
`data/credentials/prometheus-ops.token`. Recreate Prometheus after replacing a mounted
token file, and rotate before expiry. Verify targets/rules over SSH. External alert
delivery requires a configured Alertmanager destination; it is not automatic.

## Recovery

SQLite supports consistent backup and restore to a new, non-serving path:

```sh
.venv/bin/python scripts/manage_conversations.py backup --output /safe/private/conversations.sqlite3
.venv/bin/python scripts/manage_conversations.py --database /safe/private/restored.sqlite3 \
  restore --source /safe/private/conversations.sqlite3
```

For coordinated catalog recovery, stop the API and use:

```sh
.venv/bin/python scripts/backup_demo.py --output /safe/private/demo-bundle
.venv/bin/python scripts/backup_demo.py --verify /safe/private/demo-bundle
```

The bundle contains checked SQLite, a custom-format PostgreSQL dump, registered
Parquet vectors and a completion checksum manifest. It requires compatible `pg_dump`
(`PG_DUMP_BIN` can select it). Keep secrets and compatible images/source separately.

Restore in isolation first: verify the bundle; restore PostgreSQL into a new database
with `pg_restore --exit-on-error --no-owner --no-acl`; restore SQLite to a new path;
copy vectors into a dedicated `SEARCH_ARTIFACT_DIR`. Use a new Qdrant collection prefix,
run `scripts/build_qdrant_index.py` and `--verify-only`, and ensure the embedding
runtime matches. Check ownership, replay and shopping before switching traffic.
Do not restore over serving databases or discard newer conversation writes.
Copy verified backups to private encrypted off-host storage for server-loss recovery.

## Retention policy

Preserve active generations, one previous verified generation, required source data,
models, credentials and unfinished builds unless explicitly selected. Keep staged
imports at least seven days by default. A referenced import is never eligible for pruning.

```sh
.venv/bin/python scripts/manage_conversations.py retention --conversation-days 30 --replay-days 7
.venv/bin/python scripts/manage_search_index.py prune --keep-ready 1
.venv/bin/python scripts/manage_search_index.py prune-catalog --min-age-days 7
.venv/bin/python scripts/manage_search_index.py prune-artifacts
```

These preview candidates; inspect IDs and back up before `--apply`. Stop the API for
conversation retention and before removing Qdrant collections. Build pruning requires
explicit `--remove-qdrant` when registered collections exist; remote and SQL cleanup
are retryable, not one atomic transaction. Run build cleanup before reevaluating catalog
and artifact candidates. `vacuum` makes space reusable; do not schedule `VACUUM FULL`
automatically. No automatic retention, backup deletion or ETL cleanup is enabled.

## Release checks and limits

Follow [development checks](../README.md#checks) and evaluate
changed behavior. CI audits dependency locks and scans secrets with redacted output;
review findings individually. Dependency/Actions updates are manual. Private config,
data and models stay ignored and excluded from images.

Automated off-host backups, external alert delivery, private catalog tenant isolation,
multiple API replicas, broad human relevance testing and sustained capacity testing
remain separate work. `scripts/load_test.py` uses real models; run it deliberately.

## Guided demo and inventory correction

`COMMERCE_SALES_SHORTLISTS=1` enables the three-item guided selection for eligible
storefront requests. An explicit count still takes precedence. Advice uses the
visible batch, listed prices, verified preferences and available ratings. A
provider 429 starts a bounded reranking cooldown, reported as rate_limit_cooldown.
The CPU model handles ranking in that interval.

For a catalog seeded before fixed title sizes were supported, back up the
commerce.demo_inventory table and run `python -m scripts.repair_demo_sizes` in
the tools container. Inspect the dry run before repeating with `--apply`. The
transaction updates only unchanged seeded rows in the active snapshot. The
script preserves item totals and skips custom inventory. Recreate the API to
clear in-process search caches. Existing carts keep their selected SKU. An
obsolete SKU needs a new selection before checkout.

## Conversation evaluation

These manual checks use live services and may consume provider quota.
Run `scripts/smoke_test.py` against a running local API with a shopping token.
It checks a price filter, comparison and saved history, then removes its
test conversation. Use `--general-chat` for the optional chat recall check.

| Script | Available `--case` values (first is default) |
| --- | --- |
| `scripts/check_search.py` | `retrieval`, `reranking`, `explanations`, `all` |
| `scripts/check_concern_flow.py` | `concerns`, `intent`, `all` |
| `scripts/check_shopping_journeys.py` | `all`, `scope`, `handoff`, `multiple`, `stream` |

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

### Reviewer evaluation

In the 27 December 2026 Server 2 comparison, ten synthetic shopping questions
each had one acceptable and one flawed answer. The test used predetermined
labels without independent human review. Three NVIDIA Ultra reviews and one
writing request returned 404 and were excluded. Lightning supplied the NVIDIA
comparison. The first pair was tested separately and the remaining candidates
were tested in pairs.

| Live reviewer | Good replies accepted | Bad replies blocked | Correct | Median | P95 | Reported input / output tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemini Decision 1 | 8/10 | 10/10 | 18/20 | 636 ms | 684 ms | 14,450 / 0 |
| NVIDIA Lightning | 3/10 | 10/10 | 13/20 | 604 ms | 890 ms | 14,355 / 480 |

Times cover review only. P95 uses nearest rank. The server had no billing
rates configured. Zero output tokens reported for Decision do not imply zero
cost. These results measure the reviewer on a small test set and cannot
establish changes in overall shopping accuracy.

Decision rejected a valid clarification and a correct paraphrase of a drying
restriction. Both reviewers blocked the wrong product attribution, reversed
price difference, invented delivery and order claims, and an irrelevant answer.

Two isolated seven-turn clothing replays kept the cotton and price constraints.
Of eight turns requiring generation, three fell back before review, four were
rejected and one passed. A separate seven-case writing check returned two
approvals, four rejections and one invalid response. Five additional experimental
probes matched the labeled intent and tone in all five cases. Two tone scores
were below 0.70. At 0.80 the proposed-action check blocked three incorrect
actions and accepted one of two correct ones. These historical results describe
the earlier model configuration and do not measure current end-to-end quality.

Run `python -m scripts.evaluate_decisions --live` with the configured providers.
Use `--planner` to compare the NVIDIA planner when it differs from the writer.
Use `--start 0 --stop 2` to run only the first good/bad pair. The script charges
the normal usage ledger, stops on an unavailable review, and reserves half the
Decision daily allowance for other work. A full run uses 20 calls per reviewer.
