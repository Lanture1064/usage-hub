# Architecture and reconciliation

This is the map I wanted on day one: what each file does, why the gateway is
modelled as a dimension instead of a provider, and how two records of the same
request end up in the totals exactly once.

Everything below describes the code in this commit. Paths are relative to the
repository root.

## 1. What the service does

usage-hub is a single-machine bookkeeping service for personal LLM usage.

- **Collectors** read client logs (DSH, Codex, Kimi, CommandCode, OpenCode,
  AstrBot, the magpie gateway) and a few remote ledgers, plus balance, quota and
  billing APIs.
- **SQLite** stores every ingested event verbatim, plus a reconciliation layer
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
client logs ──► adapter.parse_file() ─┐
remote APIs ──► adapter.fetch()      ─┼──► UsageEvent ──► _apply_pricing()
                                      │                        │
                                      │                        ▼
                                      │              upsert_events(event_id)
                                      │                        │
magpie usage.jsonl ───────────────────┘                        ▼
                                                    usage_events (raw facts)
                                                               │
                                     reconcile_gateway() every scan
                                                               ▼
                                          gateway_matches / duplicate_native_events
                                                               ▼
                                    accounted_usage_events (the accounting view)
                                                               ▼
                                              /v1/summary, /v1/usage, /v1/balances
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
| immutable (most logs) | only `request_id` may be filled in later |
| `mutable` (OpenCode) | tokens, cost and metadata are rewritten when they change |
| `aggregate` (DSH ledger days, Fireworks billing) | the whole row is replaced |

### 4.3 Pricing fallback

A log with no reported cost enters as `cost_mode=unknown`. `_apply_pricing()`
then looks the model up **by exact string** in `config/pricing.yaml` and computes
a cost from per-million prices if a rule exists. Anything unmatched stays
`unknown`: the service never records a $0 report for an unpriced call.

Cost modes in use: `reported` (the log carried an amount), `computed` (derived
from a price table, e.g. DeepSeek peak/off-peak), `included` (a subscription
with no marginal cost), `unknown` (no price).

## 5. Gateway reconciliation

This is the part worth reading twice.

### 5.1 Why there are two records

A request that goes through magpie is written twice: once by the client that
made it, once by the gateway that forwarded it. Both are true. Deleting either
loses information — the client row knows the session and the model the user
asked for, the gateway row knows the vendor that actually served it, the latency
and the failure. So both are stored and an association is declared between them.

### 5.2 Matching order

`gateway_matches()` (`app/accounting.py`) builds pairs in two passes.

**Pass 1 — shared response id.** The gateway logs a `response_id`; clients that
record one store it in `request_id`. A pair with the same `(agent, request_id)`
is accepted outright, with no time constraint at all. (In this database it is
the only path that fires for DSH: all 10,428 matched DSH pairs share an id.)

**Pass 2 — signature fallback.** For logs that predate shared ids, or where the
client never recorded one, two rows may only match if all of these hold:

- same agent (`ADAPTER_AGENT` maps `dsh-sessions`, `dsh-ledger` and
  `dsh-remote-ledger` to `dsh`, and so on);
- same model basename (`model.split("/")[-1]`, so `magpie/foo/bar` matches
  `deepseek/bar`);
- identical `input`, `output`, `cache_read`, `cache_write`;
- session ids compatible (equal if both are present);
- not both carrying a *different* explicit request id;
- same provider, unless the native row is explicitly routed (`model` starts
  with `magpie/`);
- timestamp within 5 s, or within 120 s for an explicitly routed row.

**Verdict — uniqueness.** A candidate pair is accepted only if it is the only
candidate in *both* directions (`unique_pairs()`). If two rows could plausibly
belong to each other, neither association is declared.

### 5.3 Signature normalisation

`_signature()` adjusts one client before comparing: **CommandCode reports a
prompt total that already includes cached tokens**, so for its routed records
`input_tokens` is reduced by `cache_read + cache_write` first. Without this the
fallback would never fire for CommandCode — and today it is the *only* path that
matches CommandCode at all, since none of its rows carry a shared response id.

### 5.4 Forked sessions

Resuming or forking a DSH session copies the history into a new
`session.v4.jsonl.zstd`, so the same response — same message id, same token
counts — appears in several files. `duplicate_natives()` keeps one keeper per
`(adapter, request_id, signature)` and records the rest in
`duplicate_native_events`. The keeper is then matched (or counted) normally; the
copies are suppressed by the view.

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
2. A native row is suppressed only if its partner row exists and is itself
   counted. No suppression by time alone.
3. An association is unique in both directions, or not made at all.
4. Re-running reconciliation is idempotent: it deletes and rebuilds the two
   association tables and never touches event rows, except to correct `provider`
   from a matched gateway row when the client only knew a routing group.
5. Re-running reconciliation after a new file arrives (or a log rotates) still
   finds the pairs, because it is a full recomputation, not an increment.

## 6. What a number means

- **tokens**: `input + output + cache_read + cache_write`. `reasoning` is stored
  and reported separately, not added to the total.
- **calls**: one per request row. Aggregate rows that cannot state how many
  requests they represent have `calls = NULL`; a total containing one of those
  reports `calls: null` and a `known_calls` lower bound rather than inventing a
  count.
- **cost**: per currency, from the cost modes above. Requests that never
  carried a price stay `unknown`.
- **excluded from totals on purpose**: Fireworks billing aggregates (they
  overlap the request rows) and matched native rows (their gateway twin is
  counted instead).

## 7. Running it

| Thing | Value |
|---|---|
| Usage scan | every 60 s |
| Balance/quota poll | every 15 min |
| Remote usage poll | per adapter: Strata 60 s, Fireworks 900 s |
| Auth | `Authorization: Bearer $USAGE_API_TOKEN` on `/v1/*` |
| Migrations | applied at startup; some one-time migrations clear `file_state` to force a replay |

Endpoints: `/healthz`, `/`, `/v1/providers`, `/v1/summary`, `/v1/usage`,
`/v1/balances`, `/v1/events`, `/v1/gateway`, `POST /v1/ingest`.

Manual tools:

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
| Unmatched gateway rows | 1,782 |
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

Found while writing this document; tracked here rather than fixed in the same
commit.

### 9.1 CommandCode cache is counted twice when a pair is missing

Every matched CommandCode pair satisfies `native.input − native.cache_read ==
gateway.input`, i.e. the client's prompt total includes cached tokens. The
4,063 CommandCode rows without a gateway twin are still summed as
`input + cache_read`, so 640 M of the 1.30 B tokens in that slice are the same
tokens counted again — about 11 % of the all-time total.

### 9.2 A match silently switches accounting basis

Matched rows are counted from the gateway record, unmatched ones from the client
record. Harmless while the two agree (DSH: 10,415 of 10,418 pairs identical),
fragile as soon as a client changes how it reports usage.

### 9.3 Cost can disappear when a pair is matched

The view keeps the gateway row. If only the client row carried a `cost`, that
number is dropped. Latent today, because `config/pricing.yaml` is empty and
magpie rows carry no cost — but it is the first thing that breaks when prices
are filled in.

### 9.4 Reconciliation is full-table, every 60 s

Every scan loads all gateway and client rows into Python and rebuilds both
association tables. 149 ms + 44 ms at the current size; linear in history, with
no index on `request_id`.

### 9.5 Balance snapshots are never pruned

29,226 rows of raw JSON at a 15-minute cadence account for most of the 264 MB
database.

### 9.6 Legacy rows are still counted

The `hermes` adapter no longer exists, yet 291 rows (340 M tokens) remain in
`usage_events` and in the totals. `gateway_bounds` is still created and is no
longer read by anything.

### 9.7 A collector can fail silently for weeks

The Strata metrics endpoint has returned 502 since 2026-11-06. Each scan logs
the failure, which is only visible in the logs — 31 k error lines so far — and
not on the dashboard, where the panel simply lacks that source.

## 10. Reading order

To rebuild the mental model from the code, read in this order:

1. `app/accounting.py` — the whole idea in 150 lines.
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
