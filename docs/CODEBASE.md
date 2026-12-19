# Codebase map

> **状态**：`Active`
> **运行位置**：Mac mini（macOS LaunchAgent 模板）
> **最后核对**：2026-12-19（基于当前源码与离线回归）
> **关联文档**：[根导航](../../README.md) · [README](../README.md) · [Architecture](ARCHITECTURE.md) · [DSH integration plan](../../PLAN-usage-hub-in-dsh.md)

This is the file-level companion to [the architecture guide](ARCHITECTURE.md).
It describes the working tree read on 2026-12-19. Remote collector and
deployment health were outside this check. Paths and line ranges below are
relative to the repository root.

## 1. Module and file responsibilities

| Path | Main lines | Responsibility and contract |
|---|---:|---|
| `app/config.py` | 13–172 | Loads `.env` unless `USAGE_HUB_SKIP_DOTENV=1`. Resolves paths, credentials, provider labels/currencies, plan metadata and pricing tables. |
| `app/adapters/base.py` | 10–105 | Defines `UsageEvent`, `BalanceSnapshot`, the file-adapter protocol, SHA-256 `event_id()`, ISO-to-ms conversion and defensive numeric/count coercion. Stored timestamps are epoch milliseconds unless a field explicitly says otherwise. |
| `app/adapters/__init__.py` | 27–60 | Registers 9 local log readers, 2 remote usage readers and 9 balance/quota/spend readers per run. `DSH_SOURCE` selects either DSH sessions or the local aggregate ledger. |
| `app/db.py` | 12–334 | Owns SQLite schema, additive migrations, WAL connections, event/snapshot upserts, file watermarks, collector status and the counted-events view. |
| `app/ingest.py` | 14–291 | Scans files with pricing, reconciles, classifies subscriptions and fills missing prices. `run_once()` then polls due remote usage APIs and balances. |
| `app/accounting.py` | 12–238 | Builds unique native/gateway associations, settles provider and missing gateway cost, collapses copies and labels unpriced subscription usage as `included`. |
| `app/main.py` | 32–606 | Parses local-time ranges, aggregates SQL rows, enforces bearer authentication, serves the API/dashboard, runs background collection and proxies magpie's read-only gateway statistics. |
| `app/forensics.py` | 1–40 | Optional `USAGE_HUB_TRACE_BAD_HTTP=1` diagnostic that adds the peer and first 24 request bytes to uvicorn's invalid-HTTP log message. |
| `static/dashboard.html` | 1–1103 | Dependency-free Chinese single-page UI with inline CSS, DOM/SVG renderers, token storage and seven parallel API requests. |
| `scripts/magpie_cutover.py` | 10–29 | Prints up to five candidate request pairs; `--apply` rebuilds associations. Neither mode deletes raw events. |
| `config/pricing.yaml` | 1–38 | Per-million-token fallback prices; currently contains four Abliteration models. |
| `config/plans.yaml` | 1–19 | Display labels, optional token budgets and CommandCode's configured monthly credit cap. |
| `deploy/local.usage-hub.plist` | 5–27 | LaunchAgent label, environment import, loopback bind on port 8787, log paths and a launchd-friendly `PATH`. |

## 2. Adapter inventory

There are 23 Python files under `app/adapters/`: 20 adapter implementation
files, plus the registry, shared types and DeepSeek pricing helper. They define
21 adapter classes; 20 are registered in one run because `dsh-sessions` and
`dsh-ledger` are alternatives. `fireworks.py` contains both a usage reader and
a spend reader.

### 2.1 Usage sources

| File / registered name | Type | Data source | Key fields, identity and cautions |
|---|---|---|---|
| `commandcode.py` / `commandcode` | usage | `~/.commandcode/projects/*/*.jsonl`, excluding `*.checkpoints.jsonl` | Reads root or `message` `usage`, ISO `timestamp`, `model`, `inputTokens`, `outputTokens`, cache/reasoning tokens and `costUsd`. `costUsd` is `reported` USD credit consumption, not necessarily a card charge. ID hashes path, message id/timestamp and the full line. `inputTokens` includes cached prompt tokens; no `request_id` is emitted. |
| `kimi.py` / `kimi` | usage | `~/.kimi-code/sessions/**/wire.jsonl` | Accepts only `type=usage.record`; `time` is already epoch ms. Maps `inputOther`, `output`, `inputCacheRead` and `inputCacheCreation`; strips the `kimi-code/` model prefix. Subscription usage is `included`; ID hashes path and full line. |
| `opencode.py` / `opencode` | usage | `~/.local/share/opencode/storage/message/ses_*/msg_*.json` | Reads assistant messages, `time.created` in ms, `providerID`, `modelID`, `responseID`, token/cache/reasoning fields and `cost`. Maps Zhipu, Kimi and MiniMax provider ids. `mutable=True` lets a message settle after its first save. No positive amount means `included` only for configured subscriptions or explicit `coding-plan` IDs, otherwise `unknown`. |
| `codex.py` / `codex` | usage | `~/.codex/sessions/**/rollout-*.jsonl` | Uses `session_meta`, `turn_context` and `event_msg/token_count.info.last_token_usage`. Subtracts cached and cache-write input from total input, preserves reasoning separately and marks plan usage `included`. ID includes path, timestamp and full line. |
| `antigravity.py` / `antigravity` | usage | `<brain>/*/.system_generated/logs/transcript.jsonl` | Reads positive-token `DONE` steps (or rows without a status), with stable `(conversation id, step_index)` IDs. Input is already uncached; output already includes thinking. Checkpoints inherit the previous model. Subscription usage is `included`. This adapter is not in the gateway-match candidate set. |
| `dsh_sessions.py` / `dsh-sessions` | usage | `~/.dsh/sessions/**/session.v4.jsonl.zstd`, decompressed with the `zstd` CLI | Reads `assistant/message.data.usage` and message source/id. `time` is epoch ms. Maps provider/model prefixes, extracts `replayState.response.responseId`, and computes CNY cost per call for recognized DeepSeek models. ID is `(session id, message id)`. Fixed v4 filenames and the external decoder are hard dependencies. |
| `dsh_ledger.py` / `dsh-ledger` | usage, aggregate | `~/.dsh/dsh-usage/usage-ledger.json`, only when `DSH_SOURCE=ledger` | Expands `days → provider → model`; each day is stamped at local noon. Reads token/reasoning totals, CNY `cost` and validated integer `calls`. `aggregate=True` replaces a changed day/model row. The plugin starts at enablement and does not backfill TUI history. |
| `dsh_remote_ledger.py` / `dsh-remote-ledger` | usage, aggregate | SSH `cat` of a configured remote usage ledger, cached beside the hub database | Reuses the daily-ledger parser, prefixes IDs with `dsh-remote:`, and rewrites `source_ref` to an SSH reference. Both SSH target and path must be configured. Daily rows cannot be paired with individual local requests. |
| `astrbot.py` / `astrbot` | usage | AstrBot `data_v4.db` (and its `-wal` sidecar), table `provider_stats`; sibling `cmd_config.json` supplies provider mappings | Reads input/cached/output tokens, start/end Unix seconds and model/conversation fields. Positive-token rows are counted; `status` is selected but not used as a filter. Recognized DeepSeek models receive computed CNY cost. ID is database path plus `provider_stats.id`. |
| `magpie.py` / `magpie` | usage, gateway | `~/.config/magpie/usage.jsonl` | Requires ISO `t` and `route_id`. Reads `served`/`model`, provider, `in`, `out`, cache/reasoning fields, response id and native/session ids. Sets `gateway=magpie` and preserves `agent`. The stored ID is `event_id("magpie", route_id)`. Cost starts `unknown`. |
| `fireworks.py` / `fireworks` | usage API, aggregate | `GET /v1/accounts/{id}/billingUsage`, trailing 31 days, every 900 s | Reads `serverlessCosts`: start time, model, prompt/cached/uncached/completion tokens, usage type and `costNanoUsd / 1e9`. Rows are mutable aggregates with `calls=None`; the counted view excludes them because they overlap request logs. |
| `strata.py` / `strata` | usage API | Comma-separated configured metrics URLs, every 60 s; idle when no URL is configured | Reads `engine.model` and `requests[]` id, Unix-seconds `time`, `prompt_tokens`, `prompt_read`, `reused` and `output_tokens`. ID is `(source host:port, request id)`. Local inference cost remains `unknown`. A row whose tokens equal a magpie `strata` row's, landing 10 s before to 180 s after it with a unique pairing, is the same routed request and is suppressed via `duplicate_native_events`; magpie's `strata-4090` provider name is folded into `strata`. |

### 2.2 Balance, quota and spend sources

| File / registered name | Type | Data source and credentials | Stored fields and cautions |
|---|---|---|---|
| `deepseek_balance.py` / `deepseek-balance` | balance | `GET https://api.deepseek.com/user/balance`; `DEEPSEEK_API_KEY`, then the configured DSH credential fallback | One snapshot per `balance_infos[]` currency, with total/granted/topped-up balances. An empty list still stores the raw payload with null amounts. |
| `commandcode_quota.py` / `commandcode-quota` | quota | Four CommandCode alpha endpoints: whoami, credits, subscriptions and usage summary. `COMMANDCODE_API_KEY`, local CLI auth fallback, then `COMMANDCODE_HARNESS_KEY`. | Reads monthly/free/purchased credits, plan id/period, 5-hour and weekly `used/cap/resetAt`, and total cost/count. Adds a monthly window from `plans.commandcode.monthly_credits_usd`. Window reset values pass through as epoch ms. |
| `kimi_quota.py` / `kimi-quota` | quota | `KIMI_USAGE_URL` or `https://api.kimi.com/coding/v1/usages`; `KIMI_API_KEY` or OpenCode auth fallback; fixed `KimiCLI/1.6` User-Agent | Weekly usage plus arbitrary duration windows; ISO reset times become ms. Extra fields expose booster wallet values and 5-hour/7-day ratios. This private endpoint and its schema may change without notice. |
| `zhipu_quota.py` / `zhipu-quota` | quota | `ZHIPU_QUOTA_URL` or the official plugin endpoint at `open.bigmodel.cn`; `ZHIPU_API_KEY`, `ZAI_API_KEY`, or OpenCode config fallback | `TOKENS_LIMIT` becomes 5-hour/weekly percentages; `TIME_LIMIT` becomes monthly MCP counts. `nextResetTime` is passed through as epoch ms. |
| `codex_quota.py` / `codex-quota` | quota | Latest `rate_limits` block found by scanning local Codex rollouts; no HTTP call | Reads `used_percent`, `window_minutes` and Unix-seconds `resets_at` (converted to ms). An expired window is inferred reset: 0% used, null reset and `stale=true`. Snapshot `ts_ms` is poll time; `extra.sample_at_ms` is the source event time. |
| `antigravity_quota.py` / `antigravity-quota` | quota | `agy usage --json`; `ANTIGRAVITY_CLI`, PATH and Homebrew/user-local fallbacks | Reads every model group's `remaining_fraction` and ISO `reset_time`. Expired windows become 0% used and stale. The CLI starts a language server and has a 120 s subprocess timeout. |
| `fireworks.py` / `fireworks-spend` | spend | Current UTC calendar month's Fireworks billingUsage; same API-key/account resolution as usage | Sums `costNanoUsd` into a USD current-period spend snapshot. It is an account-spend card, not a prepaid balance and not an additional usage total. |
| `digitalocean_balance.py` / `digitalocean-balance` | balance | `GET https://api.digitalocean.com/v2/customers/my/balance`; `DIGITALOCEAN_TOKEN`, `DO_API_TOKEN`, then `DIGITALOCEAN_HARNESS_READ_ONLY` | Stores `account_balance`, raw month-to-date fields and a display note. A negative balance denotes credit/prepayment. `DIGITALOCEAN_MODEL_ACCESS_KEY` is deliberately rejected for billing reads. |
| `magpie_quota.py` / `magpie-quota` | quota plus delegated balances | Concurrent `magpie accounts --json`, `quota --json` and `quota history --json` subprocesses | Stores account windows/reset credits and history in a `provider=magpie` snapshot. Delegated cards exclude DeepSeek, CommandCode, Codex, Kimi and Zhipu. Nonzero exits and JSON decode errors fall back to empty lists. Timeouts or launch errors can fail the adapter. |

### 2.3 Adapter support modules

- `base.py`: all events default to `gateway=native` and `calls=1`; aggregate
  readers must explicitly use `calls=None` when the request count is unknown.
- `dsh_pricing.py`: Beijing peak windows are weekdays 09:00–12:00 and
  14:00–18:00, excluding weekends and the 2026–2027 holiday periods. V4-Pro
  uses Pro until 2026-09-14 12:00 Beijing time and Flash thereafter. The
  fallback accepts listed Flash names and leaves unknown models unpriced.
- `__init__.py` sets registration order. Balance fetches run concurrently,
  writes follow registration order and `/v1/providers` queries statuses by adapter name.

## 3. Core data flow and scheduling

```text
local files ──► FileAdapter.parse_file() ──► _apply_pricing() ──┐
                                                               ├─► upsert_events()
remote usage ─► Adapter.fetch() ───────────────────────────────┘        │
                                                                       ▼
balance/quota/spend APIs ─► Adapter.fetch() ─► insert_balances()   usage_events
                                                                       │
                        full reconcile_gateway() after every local scan │
                             ├─► gateway_matches                        │
                             └─► duplicate_native_events                │
                                                                       ▼
                        classify_subscriptions() → price_stored_events()
                                                                       │
                                                           accounted_usage_events
                                                                       │
                                             summary / usage / monthly plan usage
```

- The FastAPI lifespan starts one background task. Each iteration scans local
  logs, polls due remote usage adapters, and polls balances when 900 s have
  elapsed; then it waits 60 s (`app/main.py:199-247`).
- Changed-file detection is `(mtime_ns // 1_000_000, size)`. `--force` bypasses
  it. A successful empty parse advances that file's watermark. `warn` requires
  at least one scanned file, zero parsed events across the adapter and no errors.
- Remote usage polling is isolated per adapter. Strata runs at 60 s and
  Fireworks at 900 s. Balance adapters run concurrently, then write serially.
- Collection order after local ingest is significant: reconciliation can settle
  a provider, subscription classification claims unpriced plan rows, and only
  then does stored-event pricing fill remaining gaps (`app/ingest.py:165-170`).

## 4. SQLite tables, views and update rules

### 4.1 Tables and view

| Object | Purpose | Important columns / semantics |
|---|---|---|
| `usage_events` | Raw request or aggregate facts; primary key `event_id` | Provider/model/time, five token fields, cost/currency/mode, session/source/request ids, gateway/agent and nullable `calls`. Indexes cover time, provider/model/time, gateway/time and agent/time. |
| `balance_snapshots` | Append-only raw observations | Provider, poll `ts_ms`, nullable currency, total/granted/topped-up, raw JSON, `kind=balance|quota|spend`, note. There is no uniqueness constraint or pruning job. |
| `file_state` | Local/remote-cache parse watermark | Path primary key, mtime in ms, byte size and last scan time. |
| `collector_status` | Latest status per adapter | Kind, `ok|warn|error`, last run/success, message and most recent inserted/snapshot count. |
| `gateway_matches` | Rebuilt native ↔ gateway associations | Both columns are unique, enforcing one association in each direction. |
| `duplicate_native_events` | Rebuilt fork/copy exclusions | Duplicate event id and canonical keeper id. |
| `schema_migrations` | One-time migration markers | Current markers trigger watermark replay and a stored DSH provider correction. |
| `accounted_usage_events` | Read model for totals | All raw usage rows except adapter `fireworks`, matched native rows whose magpie twin exists, and duplicate-native copies. |
| `gateway_bounds` | Legacy schema only | Still created for old databases, but no current reader or writer uses it. |

### 4.2 Upsert and migration contracts

- Immutable events (the default) only backfill a changed/non-null `request_id`;
  their token, model and cost fields do not change on conflict.
- `mutable` and `aggregate` events replace the listed mutable fields only when a
  value changed. This supports OpenCode settling and growing daily ledgers.
- Balance observations always append. `/v1/balances` selects the latest row per
  provider/currency/kind using SQLite's null-safe `IS` comparison. The highest
  insertion ID wins at the latest timestamp.
- Startup creates missing columns/tables and rebuilds the view. The
  `request_gateway_dedupe_v1` and `call_counts_v1` markers each clear file
  watermarks once; raw event rows are retained. Legacy aggregate rows become
  `calls=NULL` until replay supplies a real count.
- `dsh_gateway_provider_v1` rewrites stored DSH rows whose provider was
  literally `magpie`: explicit model prefixes are mapped, routing groups become
  `unknown`.

## 5. Reconciliation and accounting rules

1. Only `commandcode`, `kimi`, `opencode`, `codex` and `dsh-sessions` native
   rows enter request matching (`app/accounting.py:12`). Aggregate local/remote
   ledgers, AstrBot and Antigravity do not.
2. `_dedupe_natives()` first collapses identical `(adapter, request_id,
   signature)` rows before matching. `duplicate_natives()` separately records
   all such copies so the view can exclude them. Both use ascending `event_id`
   and require a nonempty request ID for fork detection.
3. Shared response IDs match on `(agent, request_id)` without a time limit, but
   are accepted only when the candidate is unique in both directions.
4. Fallback requires at least one missing ID, matching agent, model basename
   and four token counts, a positive token sum and compatible sessions.
   Providers must match within 5 s unless the native model starts with `magpie/`
   or its provider is `magpie`. Those rows allow different providers within
   120 s. Both directions must still be unique.
5. Only CommandCode models starting with `magpie/` subtract cache read/write
   from prompt input for matching, floored at zero.
6. `reconcile_gateway()` rebuilds the two association tables and retains all
   events. Only rows paired by `gateway_matches` can exchange metadata. A
   shared nonempty request ID permits settling native `unknown` or `magpie`
   providers. A missing gateway cost inherits known native cost, currency
   and mode for either matching pass.
7. The view counts the gateway row for a matched pair. An unmatched native row
   remains visible; time proximity alone never suppresses it.

Number semantics:

- `tokens.total = input + output + cache_read + cache_write`; `reasoning` is
  returned separately. Aggregates first subtract both cache fields from
  CommandCode input per row, flooring at zero. Raw events stay unchanged.
- Costs remain grouped by currency. `reported` is observed, `computed` comes
  from a price table/rate card, `included` has no marginal subscription charge,
  and `unknown` is not silently converted to zero.
- `calls` is one per request row. Valid aggregate counts may be zero or larger;
  invalid/missing counts are null. A group containing any unknown count returns
  `calls=null`, plus `known_calls` and `unknown_call_rows`.

## 6. HTTP API, authentication and external contracts

### 6.1 Route index

| Method and path | Implementation | Input/output contract |
|---|---|---|
| `GET /` | `app/main.py:266-268` | Open static dashboard. |
| `GET /healthz` | 271–278 | Open liveness, raw event-row count and latest collector run in ms. |
| `GET /openapi.json`, `/docs`, `/redoc` | FastAPI defaults | Open generated schema and interactive API documentation; no custom routes disable them. |
| `GET /v1/providers` | 281–314 | Configured coverage, plan metadata and available collector statuses grouped by provider. |
| `GET /v1/summary` | 317–335 | Optional `from`/`to`; current range plus today/month totals, provider/gateway splits and display-only `fx_usd_cny`. |
| `GET /v1/usage` | 338–425 | Optional `from`, `to`, exact `provider`, exact `model`; `group_by=day\|provider\|model\|gateway\|agent\|client`. `day` and `client` split providers and agents respectively by `interval` (hour, day, week or month). All groups preserve known amounts by currency. |
| `GET /v1/balances` | 428–520 | Latest balance/quota/spend cards plus configured plans and current-month counted tokens. Quota windows may contain counts, percentages, currency units and stale markers. |
| `GET /v1/events` | 523–535 | Raw newest-first events; `limit=1..500` (default 100), `offset` (default 0), and `next_offset`. Includes local `source_ref`; it is not a counted-total endpoint. |
| `POST /v1/ingest` | 538–541 | Calls `run_once(True)`. Only file watermarks are bypassed. Remote usage still obeys 60/900 s intervals, balances refresh immediately. Writes the database and may use the network. |
| `GET /v1/gateway` | 548–596 | `period=today\|7d\|30d\|all`; read-only proxy to `MAGPIE_GATEWAY_URL/v1/magpie/usage`, with a five-second timeout. Failure returns `available=false`; locally stored magpie accounts remain available in either case. |

`from`/`to` accept ISO8601. Naive values use the server's local timezone; a
date-only `to` includes 23:59:59.999 local time. The default range is the current
calendar month through now. The SQL values for dates/provider/model are bound
parameters, and group names/bucket expressions come from a fixed branch, not
raw query text.

### 6.2 Authentication boundary

- The middleware protects paths beginning `/v1/` by exact comparison with
  `Authorization: Bearer <USAGE_API_TOKEN>` (`app/main.py:249-263`). Wrong or
  absent credentials receive 401.
- With no configured token, `/v1/` is closed with 503 by default.
  `USAGE_HUB_ALLOW_UNAUTHENTICATED=1` opens it on every bound interface in
  this case. The middleware does not enforce loopback.
- `/` and `/healthz` are intentionally open. FastAPI's default schema and
  interactive documentation endpoints are also open. No CORS middleware is
  configured.
- The dashboard stores its token in `localStorage` and can import `#token=...`
  from the URL fragment before removing it from browser history
  (`static/dashboard.html:291-298`). Treat browser access and any future BFF as
  part of the secret boundary.
- Raw events expose `source_ref`; magpie account snapshots can include account
  identifiers. Do not publish either response without an explicit redaction
  policy.

## 7. Dashboard structure

- **State and loading** (`static/dashboard.html:291-375,1001-1100`): token, range
  (`1`, `7`, `30`, `90`, `month`, `365`, `custom`), chart mode and a 60 s timer. Each load requests
  summary, day/client usage, agent usage, balances, providers, health and
  gateway in parallel. Gateway failure alone is contained; another failed
  request prevents that render pass. Only the most recent request can update the chart.
- **Summary and tables** (`417-425,632-670,819-861`): today/month cards,
  provider cost modes, CommandCode's approximate GOAT credit label, client
  shares and lower-bound display for unknown call counts.
- **SVG chart** (`326-360,427-630`) uses hourly, daily, weekly or monthly bars.
  Date slots include gaps, and partial weeks and months show clipped dates in
  tooltips. Chart totals use the same rows as the bars, including separately
  labeled daily ledgers for single-day views. No chart package is required.
- **Balance/quota cards** (`672-793`): multi-currency amounts, percent/count
  meters, reset times, stale-window notes, current spend and optional token
  budgets. The magpie provider quota is rendered in the gateway panel instead.
- **Sources and gateway** (`863-999`): collector statuses, gateway health,
  account-specific windows/reset credits, request/error totals and TTFT/decode
  averages.
- Dynamic API text is generally inserted with `textContent`; SVG and table DOM
  are built directly. There is no template engine or frontend build step.

## 8. Operations and coupling points

- `config/pricing.yaml` is consulted before storage and again for stored
  `unknown` rows. Exact model name wins, then the final `/`-separated basename.
  Its four current Abliteration entries make the fallback active, not an empty
  placeholder.
- `config/plans.yaml` currently gives every `monthly_tokens` as null, so no
  token-budget progress card is generated by those values. CommandCode's
  `monthly_credits_usd: 70` independently drives its monthly credit window.
- `deploy/local.usage-hub.plist` sources `.env`, then starts uvicorn on
  `127.0.0.1:8787`. Remote access therefore requires an explicit host change or
  a private-network reverse proxy; the template itself does not bind a Tailnet
  address. The [2026-12-12 Mac mini snapshot](../../TOPOLOGY.md) recorded
  a private interface instead. Only the template shares the default loopback
  socket with strata-switch.
- `scripts/magpie_cutover.py` calls `db.init_db()` even in preview mode. Preview
  does not rebuild matches, but it is not schema-read-only on a new/old database.
- `MAGPIE_GATEWAY_URL` is an HTTP coupling to magpie's own accounting schema;
  `magpie-quota` separately couples to three CLI JSON schemas.
- The DSH integration plan is a design document, not current implementation in
  this repository. Its historical bind/auth observations must not override the
  current plist and middleware above.

## 9. Test coverage and blind spots

The [edge-case audit](EDGE-CASE-AUDIT.md) records the offline Python and
dashboard regression runs.

| Test file | Covered behavior |
|---|---|
| `tests/test_accounting.py` | Late arrival in either order, response-id and signature matching, ambiguity, time gaps, fork copies, provider settlement, Fireworks exclusion, OpenCode mutation, immutable id backfill, log rotation, migrations and subscription classification. |
| `tests/test_antigravity.py` | Transcript discovery, planner/checkpoint parsing, stable ids, CLI JSON extraction, all model groups, empty payload rejection and expired windows. |
| `tests/test_auth.py` | Default fail-closed 503, explicit unauthenticated mode, and exact valid/invalid bearer behavior. |
| `tests/test_call_counts.py` | Local/remote aggregate counts, updates, unknown subtotals, legacy migration/replay, input validation and Fireworks unknown-count isolation. |
| `tests/test_magpie_accounts.py` | Account-specific windows, reset-credit expiry, and locally stored account output while the gateway is down. |
| `tests/test_parsers.py` | Most local/remote payload parsers, DeepSeek samples, quota-window conversions, provider mapping, balance kind storage, selected API groupings and historical pricing fallback. |
| `tests/test_edge_cases.py` | Authentication, all six currency groupings, fork order, collisions, cost transfer, cache accounting, plans, snapshot ties, millisecond ranges, calendar intervals, parser failures and holiday pricing. |
| `tests/dashboard.test.js` | Date presets, time buckets, chart totals and inline renderers with a minimal DOM stub, arbitrary currency maps, plan labels, unknown costs and reported credits. |

Important gaps:

- No direct fetch tests for DeepSeek or DigitalOcean balances, Fireworks spend,
  Strata HTTP, or the CommandCode/Kimi/Zhipu HTTP clients; no real SSH, `zstd`,
  `agy`, or `magpie` subprocess integration tests.
- No real browser tests, no successful live magpie-proxy contract test, and no
  background-loop/concurrency test.

## 10. Boundary risks for review

1. **Calendar and historical pricing** — add the next year's holiday dates
   when released. Existing computed costs are skipped during stored pricing.
2. **Time units** — adapters must convert Unix seconds (Strata, AstrBot,
   Codex reset) and ISO strings to ms. CommandCode/Zhipu reset values pass
   through as ms.
3. **Collection freshness** — file watermarks can mark empty parses as scanned;
   magpie CLI failures can become empty successful snapshots. Consumers should
   inspect collector status/sample times rather than treating a rendered card as
   proof of a complete current poll.
4. **Scaling and UI races** — reconciliation loads full native/gateway history
    every scan, balance snapshots are never pruned, and overlapping dashboard
    `load()` calls have no sequence/abort guard. Large histories or out-of-order
    responses can produce stale or slow views.
