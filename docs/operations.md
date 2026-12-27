# Deployment and operations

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
The [reviewer evaluation](decision-evaluation.md) describes the model selection.

Set a provider key directly or through its `*_API_KEY_FILE`, never both. Keep private
files mode 0600 and out of Git, images and logs. Do not print expanded Compose settings.
Hosted adapters verify HTTPS, use bounded requests and sanitized errors, and send keys
in headers. Queries/catalog excerpts go to selected embedding/ranking providers;
conversation context goes to the LLM provider. With `COMMERCE_FLASH_LITE_BACKUP=1`,
eligible NVIDIA writer timeouts or service outages may send the latest message and
facts to Google for backup writing.

With `COMMERCE_DECISION_REVIEW=1`, eligible generated answers go to Gemini Decision
with their cited facts and latest request. The three checks each need a score of at
least 0.8. Rejection, missing scores, timeouts and exhausted quota retain the original
code-rendered reply. Fast responses skip review. Decision review, optional highlight
selection and Flash Lite share `COMMERCE_GOOGLE_DAILY_CALLS` (60 per UTC day on the
demo). Monitor `commerce_decision_review_approved_total`, `commerce_decision_review_rejected_total`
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
UTC-day call caps are 1,000 global and 200 per user. Failed/ambiguous calls still
consume allowance; completed replays do not. Embeddings and standalone scripts are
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

Follow [development checks](development.md#checks-and-code-organization) and evaluate
changed behavior. CI audits dependency locks and scans secrets with redacted output;
review findings individually. Dependency/Actions updates are manual. Private config,
data and models stay ignored and excluded from images.

Automated off-host backups, external alert delivery, private catalog tenant isolation,
multiple API replicas, broad human relevance testing and sustained capacity testing
remain separate work. `scripts/load_test.py` uses real models; run it deliberately.

## Guided demo and inventory correction

COMMERCE_SALES_SHORTLISTS=1 enables the three-item guided selection for eligible
storefront requests. An explicit count still takes precedence. Advice uses the
visible batch, listed prices, verified preferences and available ratings. A
provider 429 starts a bounded reranking cooldown, reported as rate_limit_cooldown.
The CPU model handles ranking in that interval.

For a catalog seeded before fixed title sizes were supported, back up the
commerce.demo_inventory table and run python -m scripts.repair_demo_sizes in
the tools container. Inspect the dry run before repeating with --apply. The
transaction updates only unchanged seeded rows in the active snapshot. The
script preserves item totals and skips custom inventory. Recreate the API to
clear in-process search caches. Existing carts keep their selected SKU. An
obsolete SKU needs a new selection before checkout.
