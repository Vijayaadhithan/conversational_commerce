# Architecture and contracts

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

With `Accept: text/event-stream`, clients receive progress, validated product metadata
and reply deltas. The terminal `done` follows atomic persistence of both messages,
shopping state and replay data. Disconnects can happen after a commit: recover with
the same idempotency key. See [retry behavior](operations.md#retry-contract).

## Storefront isolation

Clothing, beauty, footwear and fashion sessions have separate state. The backend
enforces the recorded storefront and account grants. Cross-section requests produce
handoffs rather than silently switching scope. Frontend handoffs prefill literal
requests for review; source preferences are not copied. This is not private tenant
catalog isolation, which remains separate work.

The frontend browses catalog collections before creating a conversation. Shopping
search opens an optional assistant beside the grid or in a mobile sheet. Comparison
and details can use returned browse fields. The shortlist lasts for the current
page visit. Signed-in accounts have persistent demo carts and wishlists. Checkout
and real orders are outside the demo. Chat reads simulated stock from the active
catalog and identifies it as demo inventory. Live stock, delivery estimates, and
returns or refunds require a seller or fulfillment system of record.

### Guided shopping and demo orders

A signed-in shopper can request two to four supported items with one total in USD.
The assistant checks each department grant and searches each department separately.
It considers up to 12 eligible candidates per item from one search build. It minimizes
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

## Catalog and enrichment

Imports validate completed ETL manifests, checksums, selected observations and schema
before publishing immutable snapshots. Add migrations; never edit applied migration
files. Enrichment preserves selected IDs, order, prices and observations while adding
source-backed attributes. Unknown stock, ingredients and variants stay unknown.
Stage catalog changes until a compatible search index is verified and published.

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
Qdrant does not. See [development](development.md) for builds and
[operations](operations.md#recovery) for backup and restore.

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

Run python -m scripts.check_sales_memory against a configured catalog for a disposable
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
