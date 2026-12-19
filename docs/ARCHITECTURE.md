# Architecture and reconciliation

> **状态**：`Active`
> **运行位置**：Mac mini（macOS LaunchAgent 模板）
> **最后核对**：2026-12-19（基于当前源码与离线回归）
> **关联文档**：[根导航](../../README.md) · [README](../README.md) · [Codebase](CODEBASE.md) · [DSH integration plan](../../PLAN-usage-hub-in-dsh.md)

This is the map I wanted on day one: what each file does, why the gateway is
modelled as a dimension instead of a provider, and how two records of the same
request end up in the totals exactly once.

The design sections below describe the working tree read on 2026-12-19. Paths
are relative to the repository root. Historical measurements are labelled with
their observation date. For the full file, adapter, route and test inventory,
see [CODEBASE.md](CODEBASE.md).

## 1. What the service does

usage-hub is a single-machine bookkeeping service for personal LLM usage.

- **Collectors** read client logs (DSH, Codex, Kimi, CommandCode, OpenCode,
  AstrBot, the magpie gateway) and a few remote ledgers, plus balance, quota and
  billing APIs.
- **SQLite** stores normalized events keyed by `event_id`, a reconciliation layer
  and a view that defines what counts.
- **FastAPI** exposes the numbers behind a bearer token.
- **One HTML page** renders them.

Nothing is deleted on ingest. The only rows that never reach the totals are
matched native rows (their gateway twin is counted instead), forked-session
copies, and Fireworks billing aggregates — and every exclusion is expressed in a
view, not by removing data.

## 2. Three orthogonal dimensions

| Column | Values | Answers |
|---|---|---|
| `provider` | `deepseek`, `commandcode`, `codex`, … | who bills the request |
| `gateway` | `native`, `magpie` | whether it went through the local gateway |
| `agent` | `dsh`, `codex`, `commandcode`, … | which client produced it |

A DSH request routed through magpie to a CommandCode subscription is
`agent=dsh`, `gateway=magpie`, `provider=commandcode`. Keeping the three apart
is what makes both questions answerable from one table:

- “how much did CommandCode cost me this month” (group by `provider`), and
- “how much traffic came from DSH” (group by `agent`),

without the same request being counted twice in either answer. `magpie` is
therefore **not** a provider: it is a transport. The one place it looks like a
vendor — a client log that records only the routing group — is repaired during
reconciliation (see §5.6).

## 3. Module map

| Path | Responsibility |
|---|---|
| `app/adapters/base.py` | `UsageEvent`, `BalanceSnapshot`, `event_id()`, parse helpers |
| `app/adapters/<source>.py` | one source each: `files()` + `parse_file()`, or `fetch()` for APIs |
| `app/adapters/__init__.py` | registry; `DSH_SOURCE=sessions\|ledger` picks the DSH reader |
| `app/ingest.py` | scan loop, file watermarks, pricing fallback, balance polling |
| `app/db.py` | schema, migrations, upsert rules, the `accounted_usage_events` view |
| `app/accounting.py` | request-level gateway reconciliation |
| `app/main.py` | routes, background loop, gateway proxy |
| `static/dashboard.html` | single-page UI |
| `scripts/magpie_cutover.py` | preview / refresh associations by hand |

## 4. Ingest pipeline

```
client logs + magpie usage.jsonl ──► parse_file() ──► _apply_pricing() ─┐
                                                                       ├─► upsert_events(event_id)
remote usage APIs ──► fetch() ─────────────────────────────────────────┘         │
                                                                                ▼
                                                                     usage_events (raw facts)
                                                                                │
                                                     reconcile_gateway() after each local scan
                                                                                │
                                                     gateway_matches / duplicate_native_events
                                                                                │
                                                     classify_subscriptions() + stored pricing
                                                                                ▼
                                                         accounted_usage_events (counted rows)
                                                                                │
                                                               /v1/summary, /v1/usage, plans
```

### 4.1 Discovery and watermarks

`run_usage()` (`app/ingest.py`) walks the registered log adapters in order. For
each file it compares `(mtime_ns // 1e6, size)` against `file_state`; an
unchanged file is skipped without being parsed. `--force` bypasses the check,
which is how a parser fix gets replayed over history.

### 4.2 Event identity and upsert

`event_id` is a SHA-256 over the parts of a record that identify one request:
magpie uses its `route_id`, DSH uses `session_id + message_id`, and so on. This
is the idempotency mechanism — re-reading a file cannot create a second row,
so watermarks are an optimisation, not a correctness requirement.

`upsert_events()` (`app/db.py`) then behaves differently per event class:

| Class | On conflict |
|---|---|
| immutable (most logs) | only a different non-null `request_id` can update the stored row on conflict |
| `mutable` (OpenCode) | tokens, cost and metadata are rewritten when they change |
| `aggregate` (DSH ledger days, Fireworks billing) | changed fields trigger the same update as `mutable` |

### 4.3 Pricing fallback

File adapters can emit `included` or `computed` directly. `_apply_pricing()`
only looks up `unknown` rows with no amount. It checks `config/pricing.yaml`
by exact model name, then by basename after the last `/`. OpenCode marks
missing and non-positive costs `included` only for configured subscription
providers or explicit `coding-plan` IDs. Other unpriced rows start as `unknown`.

Three passes run after every scan, in this order, because each needs the previous
one's answer:

1. `reconcile_gateway()` settles which vendor an `auto/…` call really reached.
2. `classify_subscriptions()` marks that vendor's still-unpriced rows
   `included`: a plan already paid for costs nothing at the margin. A row whose
   log did carry an amount keeps `reported`.
3. `price_stored_events()` examines stored `unknown` rows with `cost IS NULL`
   and nonzero token counts. It checks the loaded price table and then the
   DeepSeek rate card for recognized Flash and V4-Pro names. The holiday
   calendar covers 2026 and 2027. Changing the table and reloading
   configuration can fill gaps. Existing computed amounts are skipped.

Cost modes in use: `reported` (the log carried an amount), `computed` (derived
from a price table, e.g. DeepSeek peak/off-peak or abliteration.ai rates),
`included` (a subscription with no marginal cost), `unknown` (no price).

## 5. Gateway reconciliation

This is the part worth reading twice.

### 5.1 Why there are two records

A request that goes through magpie is written twice: once by the client that
made it, once by the gateway that forwarded it. Both are true. Deleting either
loses information — the client row knows the session and the model the user
asked for, the gateway row knows the vendor that actually served it, the latency
and the failure. So both are stored and an association is declared between them.

### 5.2 Matching order

`gateway_matches()` (`app/accounting.py`) considers native rows from
`commandcode`, `kimi`, `opencode`, `codex` and `dsh-sessions` in two passes.

**Pass 1 — shared response id.** The gateway logs a `response_id`; clients that
record one store it in `request_id`. A pair with the same `(agent, request_id)`
has no time constraint, but it is accepted only when the candidate is unique in
both directions. The 2026-11-29 notes disagree on the DSH denominator
(10,428 here and 10,418 in §9.2). Treat those figures as unverified.

**Pass 2 — signature fallback.** For logs that predate shared ids, or where the
client never recorded one, two rows may only match if all of these hold:

- same agent (daily ledgers participate in display grouping only);
- same model basename (`model.split("/")[-1]`, so `magpie/foo/bar` matches
  `deepseek/bar`);
- identical `input`, `output`, `cache_read`, `cache_write` with positive sum;
- session ids compatible (equal if both are present);
- at least one missing request id;
- same provider, unless the native row is explicitly routed (`model` starts
  with `magpie/`, or its stored provider is `magpie`);
- timestamp within 5 s, or within 120 s for an explicitly routed row.

**Verdict — uniqueness.** A candidate pair is accepted only if it is the only
candidate in *both* directions (`unique_pairs()`). If two rows could plausibly
belong to each other, neither association is declared.

### 5.3 Signature normalisation

`_signature()` adjusts one client before comparing: **CommandCode reports a
prompt total that already includes cached tokens**. Only when the model starts
with `magpie/` does the signature subtract `cache_read + cache_write`, with a
floor of zero. CommandCode's adapter emits no shared response ID.

### 5.4 Forked sessions

Resuming or forking a DSH session copies the history into a new
`session.v4.jsonl.zstd`, so the same response — same message id, same token
counts — appears in several files. `duplicate_natives()` keeps one keeper per
`(adapter, request_id, signature)` and records the rest in
`duplicate_native_events`. Both passes sort by `event_id` and keep the first
row with a given nonempty request ID and signature. The keeper is then matched
or counted normally. The view suppresses copies. DSH is the observed case, but the same rule
applies to every local adapter in the request-matching set that carries a
`request_id`.

### 5.5 What the view keeps

`accounted_usage_events` (`app/db.py`) is the definition of “counted”:

```sql
FROM usage_events e
WHERE e.adapter != 'fireworks'                    -- billing aggregate, overlaps requests
  AND NOT EXISTS (
    SELECT 1 FROM gateway_matches m               -- this row lost to its gateway twin
      JOIN usage_events g ON g.event_id = m.gateway_event_id AND g.gateway = 'magpie'
     WHERE m.native_event_id = e.event_id)
  AND NOT EXISTS (
    SELECT 1 FROM duplicate_native_events d       -- fork history
     WHERE d.native_event_id = e.event_id)
```

So for a matched pair only the gateway row contributes; for an unmatched pair
the client row does. `/v1/summary`, `/v1/usage` and `/v1/balances` read this
view. `/v1/events` and `/healthz` read the raw table on purpose — they are
debugging tools, not totals.

### 5.6 Invariants

These are the properties a change must not break:

1. Every ingested row stays in `usage_events`; exclusions are a view decision.
2. The view excludes native copies listed in `duplicate_native_events` and
   native matches with an existing Magpie partner. Time alone is insufficient.
3. An association is unique in both directions, or not made at all.
4. Re-running reconciliation on unchanged input rebuilds both association
   tables idempotently. Only unique pairs in `gateway_matches` can exchange
   metadata. With a shared nonempty request ID, the gateway settles a native
   `unknown` or `magpie` provider. For either matching pass a missing gateway
   cost inherits the native amount, currency and mode. Known gateway amounts
   including zero remain authoritative.
5. Re-running reconciliation after a new file arrives (or a log rotates) still
   finds the pairs, because it is a full recomputation, not an increment.

## 6. What a number means

- **tokens**: `input + output + cache_read + cache_write`. For CommandCode,
  aggregates use `max(0, raw_input - cache_read - cache_write)` per row.
  Signature matching reads raw events independently. `reasoning` is stored
  and reported separately, not added to the total.
- **calls**: one per request row. Aggregate rows that cannot state how many
  requests they represent have `calls = NULL`; a total containing one of those
  reports `calls: null` and a `known_calls` lower bound rather than inventing a
  count.
- **cost**: `/v1/summary` and `/v1/usage` group known amounts by currency,
  including zero. Missing amounts can be `unknown` or `included`.
- **excluded from totals on purpose**: Fireworks billing aggregates (they
  overlap the request rows), forked copies and matched native rows (their gateway twin is
  counted instead).

## 7. Running it

| Thing | Value |
|---|---|
| Usage scan | every 60 s |
| Balance/quota poll | every 15 min |
| Remote usage poll | per adapter: Strata 60 s, Fireworks 900 s |
| Auth | With a configured token, missing or incorrect credentials give 401 on `/v1/*`. With no configured token the default is 503. `USAGE_HUB_ALLOW_UNAUTHENTICATED=1` opens all bound interfaces in that case. |
| Migrations | applied at startup; some one-time migrations clear `file_state` to force a replay |

Endpoints: `/healthz`, `/`, `/v1/providers`, `/v1/summary`, `/v1/usage`,
`/v1/balances`, `/v1/events`, `/v1/gateway`, `POST /v1/ingest`.

`POST /v1/ingest` and `--force` bypass file watermarks only. Remote usage
retains its polling intervals. Ingest writes SQLite and may call external
services. Even cutover preview calls `db.init_db()` and can apply migrations.

```bash
.venv/bin/python -m app.ingest --once            # scan once, print per-adapter stats
.venv/bin/python -m app.ingest --once --force    # ignore watermarks
.venv/bin/python -m scripts.magpie_cutover       # preview request pairs
.venv/bin/python -m scripts.magpie_cutover --apply
```

The bind address is deployment-specific: `deploy/local.usage-hub.plist` binds
loopback and expects a tailnet/VPN proxy in front. A direct bind to a private
interface is equally valid; keep `/v1/*` behind the token either way.

## 8. Snapshot, 2026-11-29

Numbers drift; this is a snapshot of one machine after ~7 weeks of use, kept
here because it makes the proportions concrete (and shows which parts have
actually been exercised).

| Metric | Value |
|---|---|
| Raw events | 52,320 |
| Counted rows | ~29,600 |
| Counted tokens | 5.83 B |
| Gateway requests | 14,154 |
| Matched pairs | 12,377 (87.4 % of gateway rows) |
| Fork copies collapsed | 11,936 (all DSH) |
| Unmatched gateway rows | 1,782 reported, 1,777 implied by 14,154 − 12,377. The historical discrepancy remains unresolved |
| Balance snapshots stored | 29,226 |
| Database size | 264 MB |
| Test suite | 76 passed in 3.9 s |

The unmatched 1,782 break down as roughly: 370 with no local adapter at all
(Orca, curl, urllib, demiurge — gateway-only by design), 539 model-name drift
(the gateway records a snapshot suffix the client does not), 568 same model but
different token counts, 215 gateway rows with all-zero tokens, 43 with no client
record nearby, 47 unclassified.

How to reproduce any of it:

```bash
DB="$HOME/Library/Application Support/usage-hub/usage.db"
sqlite3 -readonly "$DB" "SELECT COUNT(*) FROM usage_events"
sqlite3 -readonly "$DB" "SELECT COUNT(*) FROM gateway_matches"
sqlite3 -readonly "$DB" \
  "SELECT n.model, n.input_tokens, g.model, g.input_tokens
     FROM gateway_matches m
     JOIN usage_events n ON n.event_id = m.native_event_id
     JOIN usage_events g ON g.event_id = m.gateway_event_id LIMIT 5"
```

## 9. Known observations

The measurements and incidents below were found on 2026-11-29; they are not a
current health check. See [the edge-case audit](EDGE-CASE-AUDIT.md) for the
2026-12-19 fixes and [CODEBASE.md](CODEBASE.md) for remaining test gaps.

### 9.1 Historical CommandCode double counting (fixed in B5)

Every matched CommandCode pair satisfies `native.input − native.cache_read ==
gateway.input`, i.e. the client's prompt total includes cached tokens. The
4,063 CommandCode rows without a gateway twin were then summed as
`input + cache_read`, so 640 M of the 1.30 B tokens in that slice were the same
tokens counted again — about 11 % of the all-time total.

### 9.2 A match silently switches accounting basis

Matched rows are counted from the gateway record, unmatched ones from the client
record. Harmless while the two agree (DSH: 10,415 of 10,418 pairs identical),
fragile as soon as a client changes how it reports usage.

### 9.3 Historical matched cost loss (fixed in B4)

The view keeps the gateway row. Previously, a client-only amount could
disappear from totals. Reconciliation now copies the complete cost tuple
before subscription classification and stored pricing.

### 9.4 Reconciliation is full-table, every 60 s

Every scan loads all gateway and client rows into Python and rebuilds both
association tables. The 2026-11-29 measurement was 149 ms + 44 ms; growth is
linear in history, with no index on `request_id`.

### 9.5 Balance snapshots are never pruned

29,226 rows of raw JSON at a 15-minute cadence account for most of the 264 MB
database.

### 9.6 Legacy rows are still counted

The `hermes` adapter no longer exists, yet 291 rows (340 M tokens) remain in
`usage_events` and in the totals. `gateway_bounds` is still created and is no
longer read by anything.

### 9.7 A collector can fail silently for weeks

On 2026-11-29, the observed Strata metrics endpoint had returned 502 since
2026-11-06. Each scan logged the failure — about 31 k error lines at that point —
while the dashboard could only show the collector error state or omit a source
with no rows. Current endpoint health was not checked in this documentation pass.

## 10. Reading order

To rebuild the mental model from the code, read in this order:

1. `app/accounting.py` — the whole idea in about 180 lines.
2. `app/db.py`, the `accounted_usage_events` view and `upsert_events()`.
3. `app/ingest.py` — where watermarks and reconciliation hook in.
4. `app/adapters/magpie.py` and `app/adapters/dsh_sessions.py` — the two sides of
   a pair.
5. `tests/test_accounting.py` — the rules above expressed as cases.

Six questions this design should let you answer without looking:

1. Why is magpie not a provider?
2. What makes the totals count a request once?
3. Why do ambiguous records stay visible instead of being hidden?
4. How are forked-session copies detected?
5. Why is reconciliation recomputed in full rather than incrementally?
6. When is `calls` null, and why not zero?
