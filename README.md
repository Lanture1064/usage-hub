# usage-hub

Aggregates LLM usage from local client logs plus provider balance APIs, exposes a
JSON API and a single-page dashboard. It is meant to run on one machine and be
reached over a private network (a tailnet or VPN) behind a bearer token.

New here? [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) walks through the ingest
pipeline, the request-level gateway reconciliation and what each number in the
dashboard means.

## Data sources

| Source | Adapter | What it reads |
|---|---|---|
| CommandCode | `commandcode` | `~/.commandcode/projects/*/*.jsonl` (excluding checkpoints) |
| Kimi Code | `kimi` | `~/.kimi-code/sessions/**/wire.jsonl` (`usage.record` rows) |
| OpenCode (Zhipu etc.) | `opencode` | `~/.local/share/opencode/storage/message/ses_*/msg_*.json` |
| Codex CLI | `codex` | `~/.codex/sessions/**/rollout-*.jsonl` (`token_count` events) |
| Codex quota | `codex-quota` | Same rollouts, latest `rate_limits` block (5-hour + weekly windows) |
| DSH sessions (DeepSeek) | `dsh-sessions` | `~/.dsh/sessions/**/session.v4.jsonl.zstd` (per-step `assistant/message` usage) |
| DSH ledger (optional) | `dsh-ledger` | `~/.dsh/dsh-usage/usage-ledger.json` (web-profile plugin, starts at first enablement) |
| AstrBot | `astrbot` | AstrBot `data/data_v4.db` — `provider_stats`, one row per LLM call |
| magpie gateway | `magpie` | `~/.config/magpie/usage.jsonl` — one row per request through the local gateway |
| DeepSeek balance | `deepseek-balance` | `GET https://api.deepseek.com/user/balance` |
| CommandCode quota | `commandcode-quota` | `GET https://api.commandcode.ai/alpha/billing/credits` + subscriptions + usage summary |
| Kimi quota | `kimi-quota` | `GET https://api.kimi.com/coding/v1/usages` (requires `User-Agent: KimiCLI/1.6`) |
| Zhipu quota | `zhipu-quota` | `GET https://open.bigmodel.cn/api/monitor/usage/quota/limit` |
| Antigravity | `antigravity` | `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl` (per-step usage) |
| Antigravity quota | `antigravity-quota` | `agy usage --json` — per-model-group weekly and 5-hour AI Pro windows |
| Fireworks billing (reconciliation only) | `fireworks` | `GET https://api.fireworks.ai/v1/accounts/{id}/billingUsage` |
| Fireworks spend | `fireworks-spend` | Same billing API, current billing period total |
| DigitalOcean balance | `digitalocean-balance` | `GET https://api.digitalocean.com/v2/customers/my/balance` |

Coverage is deliberately explicit:

- **DeepSeek**: full — complete DSH session transcripts (every `assistant/message`
  usage record with provider/model/timestamp), AstrBot's per-call rows, plus the
  official balance. Cost is computed per call from DeepSeek's published
  peak/off-peak pricing: Beijing weekdays 09:00–12:00 and 14:00–18:00 are peak
  (double), everything else including weekends and 2026 public holidays is
  off-peak.
- **AstrBot**: reads `provider_stats` from the local AstrBot SQLite database
  (`ASTRBOT_DB`, default `~/.astrbot/data/data_v4.db`; this machine points it at
  the AstrBot checkout's `data/data_v4.db`). Provider ids are resolved through
  AstrBot's `cmd_config.json`, so `deepseek-flash` is attributed to DeepSeek. Only
  calls that reached the LLM and recorded tokens are counted; DeepSeek costs use
  the same peak/off-peak table as the DSH transcripts.
- **DSH ledger caveat**: `usage-ledger.json` is written by the web-profile
  `@linxin666/dsh-usage` plugin. It folds live events only, starts when the
  plugin is first enabled, and does not backfill history. It is therefore not a
  complete record of TUI sessions; use it only via `DSH_SOURCE=ledger` when you
  specifically want the plugin's own accounting.
- **CommandCode**: full quota — plan id, remaining monthly credits, 5-hour and
  weekly windows from the same alpha endpoints the CLI `/usage` command uses.
- **Fireworks**: local and gateway request logs supply usage totals. Billing API
  aggregates are retained in raw events for reconciliation and excluded from
  usage totals, because they overlap those requests. The current-period spend
  card comes from the billing API and is authoritative for account spend. Calls
  without a supported local/gateway log are absent from token totals. The prepaid
  credit balance has no public API.
- **DigitalOcean**: account balance is available via a `dop_v1_...` personal
  access token with `billing:read`, either as `DIGITALOCEAN_TOKEN` or
  `DIGITALOCEAN_HARNESS_READ_ONLY`. The `doo_v1_...` model access key returns
  403. A negative balance means account credit/prepayment, not debt.
- **OpenCode Zen**: no public balance API (upstream feature requests #10447 and
  #10448); only local OpenCode usage is tracked.
- **Kimi**: Coding Plan usage (weekly quota, 5-hour window, booster wallet) via
  the Kimi Code client endpoint `/coding/v1/usages`. It is undocumented and
  requires the `KimiCLI/1.6` User-Agent, so it may change without notice.
- **Codex**: remaining plan quota comes from the `rate_limits` block that the
  CLI writes into its latest `token_count` event (5-hour primary plus weekly
  secondary, with `used_percent` and `resets_at`). There is no public quota API,
  so the card is a snapshot from the last Codex call rather than a live poll.
  If a window's reset time has already passed, the adapter reports that window
  as reset (0% used) instead of showing a stale percentage.
- **Zhipu**: Coding Plan quota via the same endpoint used by the official
  `glm-plan-usage` Claude Code plugin (`/api/monitor/usage/quota/limit`). It
  returns used percentages for the 5-hour and weekly token windows plus the
  monthly MCP quota, and only supports personal plans. This is an official
  plugin endpoint but not a documented public API.
- **Antigravity**: per-step token usage is read from local transcript logs under
  `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl`
  (`ANTIGRAVITY_BRAIN` overrides the directory; `input_tokens` is uncached input
  only, `output_tokens` includes thinking tokens, and subagents emit their own
  conversation transcripts without double-counting). Google AI Pro quota windows
  come from `agy usage --json` — there is no quota HTTP API because the language
  server holds the OAuth token — reading the remaining fraction of every model
  group's weekly and 5-hour window (Gemini, plus Claude/GPT when the plan
  includes them). That call boots a language server (~10 s), so it rides the
  15-minute balance cycle rather than the 60-second scan. Set `ANTIGRAVITY_CLI`
  if `agy` lives outside PATH and `/opt/homebrew/bin`.
- **Kimi / Zhipu local usage**: token counts still come from the local CLI
  logs; the quota endpoints only report subscription windows.
- Zhipu usage now covers OpenCode local logs; other clients
  (including direct `curl` calls) are not captured unless they write one of the
  supported local logs.

## Setup

```bash
cd usage-hub
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
brew install zstd   # needed by the DSH session transcript reader
cp .env.example .env
chmod 600 .env
# edit .env: set USAGE_API_TOKEN, optionally DEEPSEEK_API_KEY
```

`DEEPSEEK_API_KEY` is optional: when empty, the service reads
`refs.DEEPSEEK_API_KEY` from `~/.dsh/.credentials.yaml`.

`ASTRBOT_DB` points at the AstrBot database and defaults to
`~/.astrbot/data/data_v4.db`, but a source checkout usually keeps it
under `<checkout>/data/data_v4.db`, so set `ASTRBOT_DB` explicitly in that case.

`MAGPIE_USAGE` points at magpie's request log and defaults to
`~/.config/magpie/usage.jsonl`. `MAGPIE_GATEWAY_URL` (default
`http://127.0.0.1:3425`) is where `/v1/gateway` proxies from.

## Run

```bash
# one-shot ingest, useful for verifying parsers
.venv/bin/python -m app.ingest --once
.venv/bin/python -m app.ingest --once --force

# server (binds loopback only)
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8787
```

Open <http://127.0.0.1:8787/> and enter the API token when prompted.

## API

All `/v1/*` routes require `Authorization: Bearer $USAGE_API_TOKEN`.
`/healthz` and `/` are open.

| Method | Path | Description |
|---|---|---|
| GET | `/healthz` | Liveness, event count, last collector run |
| GET | `/v1/providers` | Per-provider coverage and per-source status |
| GET | `/v1/summary?from=&to=` | Totals plus today/month and per-provider breakdown |
| GET | `/v1/usage?from=&to=&group_by=day\|provider\|model\|gateway\|agent` | Time series / grouped usage |
| GET | `/v1/gateway?period=today\|7d\|30d\|all` | Read-only proxy of magpie's gateway accounting (latency, failures, per-agent), plus `magpie_accounts`: the accounts magpie holds and their reset credits, read from the newest local snapshot |
| GET | `/v1/balances` | Latest balances, quota windows and current-period spend |
| GET | `/v1/events?limit=&offset=` | Recent raw events for debugging |
| POST | `/v1/ingest` | Force an immediate scan |

Dates accept `YYYY-MM-DD` (interpreted as local time) or full ISO8601.

```bash
curl -s -H "Authorization: Bearer $USAGE_API_TOKEN" \
  "http://127.0.0.1:8787/v1/summary" | jq
curl -s -H "Authorization: Bearer $USAGE_API_TOKEN" \
  "http://127.0.0.1:8787/v1/usage?from=2026-10-01&group_by=day" | jq
```

## Behavior

- `DSH_SOURCE=sessions` (default) reads the complete per-step session
  transcripts; set `DSH_SOURCE=ledger` to use the web plugin's daily ledger
  instead. The transcript reader requires the `zstd` CLI (`brew install zstd`).
- Scans every 60 seconds; polls balances every 15 minutes.
- Files whose `(mtime, size)` is unchanged are skipped.
- Events are deduplicated by a stable hash. Session events are keyed by
  message id; the optional DSH ledger's daily aggregates are upserted so the
  current day's row can grow.
- A failed balance poll is isolated: usage ingestion and other providers keep
  working.
- Costs are never invented. `reported` means the log carried an amount,
  `computed` means it was derived from a documented price table (DeepSeek
  peak/off-peak), `included` means a subscription with no marginal cost,
  and `unknown` means we have no price for that route.
- **magpie gateway**: the gateway is a *separate dimension*, not a provider.
  Every event carries `gateway` (`native` or `magpie`) and `agent` (the CLI that
  produced it) alongside the normal `provider`, so per-vendor reconciliation
  stays intact while gateway traffic can be viewed on its own (`/v1/usage?group_by=gateway` or
  `?group_by=agent` and the 「客户端用量」 dashboard panel, which sums the
  same totals per client, so DSH traffic routed through a subscription still
  shows up as DSH even when the spend is booked against that subscription;
  `?group_by=client` is that same split per day, backing the chart's
  供应商/客户端 toggle).
  `magpie`'s own
  `/v1/magpie/usage` is proxied read-only at `GET /v1/gateway` for latency,
  failure rate and model swaps; a dead gateway reports `available: false`
  instead of breaking other panels.
- **gateway accounts**: `magpie accounts` also reports which accounts the
  gateway holds and, for Codex, the rate-limit resets it can still spend
  (each with an expiry). Those live in the 「magpie 网关」 panel next to the
  gateway health, as `magpie_accounts` on `GET /v1/gateway` (served from the
  local snapshot, so they survive a dead gateway). They are deliberately *not*
  a card under 「余额与额度」: their usage windows repeat the Codex and
  CommandCode cards with the same numbers as percentages, and a reset credit
  expiring is a gateway fact rather than a usage measurement.
- **magpie de-duplication**: all native and gateway records are retained. A
  shared response ID links the two records of the same request. Older logs
  without shared IDs require the same agent, model basename and token counts,
  compatible session ids, timestamps within 5 seconds, and a unique match in
  both directions. Explicitly magpie-routed native records allow up to 2 minutes
  of timestamp lag. CommandCode's inclusive prompt total is normalized for
  matching. Ambiguous records remain visible; time alone never hides
  a native request. Remote/daily ledgers do not participate in request matching.
  Matches live in `gateway_matches`; API totals read `accounted_usage_events`,
  which counts the gateway record of a matched pair. Reconciliation runs after
  every local scan, including when a gateway record arrives later or a file
  is unchanged. Stored gateway records continue to match after log rotation.
  The old `gateway_bounds` table and `MAGPIE_GRACE_MS` setting are no longer used.
- **Upgrade/replay**: on the first run of this version, file watermarks are
  invalidated once so available native logs previously skipped by broad gateway
  bounds are replayed. Existing events are preserved. Source files that were
  deleted cannot be recovered by a replay. A separate one-time watermark reset
  backfills aggregate call counts; old ledger counts remain unknown until their
  source files are read successfully.
- **magpie costs**: `usage.jsonl` carries no `cost` field (that only exists on
  the gateway's HTTP API), so gateway events are ingested as `cost_mode =
  unknown` and priced from `config/pricing.yaml` when a price is known. Never
  recorded as a $0 report.
- **History**: `scripts/magpie_cutover.py` previews request pairs and, with
  `--apply`, refreshes their reversible associations. It never deletes events.
- **Call counts**: per-request records count as one call; DSH local and remote
  ledger rows use their recorded `calls` value. Aggregates without a valid
  request count have `calls: null`. Summary and grouped usage responses include
  `known_calls` (the known subtotal) and `unknown_call_rows` (unresolved aggregate
  rows). If any count is unknown, the combined `calls` is null; the dashboard
  displays the known subtotal as a lower bound, or "未知" if none is known.
  Token and cost totals still include those records. The raw event count in
  `/healthz` remains a database row count.
- **OpenCode updates**: a message may be saved before its usage is final. The
  same event id updates its tokens, cost and metadata on subsequent scans;
  replaying unchanged data does not create another call.
- **CommandCode cost is not a charge.** Its session log carries a `costUsd`
  value that the CLI computes from token counts at CommandCode's published
  per-model rates (cache reads are discounted). On the GOAT plan this draws
  from the monthly credit allowance ($10/month → up to $70-$80 of model
  credits, with $14/5h and $35/week limits), not from your card. The dashboard
  labels it `GOAT 额度` and prefixes the amount with `≈`. Use `/usage` in the
  CommandCode CLI or Studio billing for the authoritative remaining quota.

## Configuration files

- `config/pricing.yaml`: optional per-million-token prices for models whose logs
  carry no cost.
- `config/plans.yaml`: subscription labels and an optional `monthly_tokens`
  budget; when set, the dashboard shows a progress bar.

## Deployment

The service is meant to sit behind a private network (a tailnet or VPN) rather
than on the public interface: bind it to an address only that network reaches,
and keep every `/v1/*` route behind the bearer token.

`deploy/local.usage-hub.plist` is a LaunchAgent template. Replace the
`__REPO_DIR__` and `__LOG_DIR__` placeholders and, if other devices should
reach it, the `--host` argument (the template binds `127.0.0.1`):

```bash
mkdir -p ~/Library/Logs/usage-hub
cp deploy/local.usage-hub.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.usage-hub.plist
launchctl list | grep usage-hub
curl http://127.0.0.1:8787/healthz
```

Where Tailscale serves HTTPS (MagicDNS plus `tailscale serve`), keep the
loopback bind and expose it through the proxy:

```bash
tailscale serve --bg --https=443 http://127.0.0.1:8787
```

## Tests

```bash
.venv/bin/pytest -q
```

## Adding a source

Implement an adapter in `app/adapters/` with `name`, `kind`, `files()` and
`parse_file(path)`, then register it in `app/adapters/__init__.py`. Emit
`UsageEvent` with a deterministic `event_id`; the rest of the pipeline handles
dedupe, file watermarks, pricing fallback and status reporting.

## magpie reconciliation

The collector refreshes request associations after each local scan. To inspect
or refresh them manually:

```bash
.venv/bin/python -m scripts.magpie_cutover            # preview request pairs
.venv/bin/python -m scripts.magpie_cutover --apply    # refresh associations
```

Both native and gateway records remain accessible through `/v1/events`.
`/v1/summary`, `/v1/usage` and monthly plan usage exclude matched native rows
and Fireworks billing aggregates. The spend card remains independent.

To activate code changes in the LaunchAgent deployment:

```bash
launchctl kickstart -k gui/$(id -u)/local.usage-hub
```

Startup applies schema migrations automatically. The first background scan
replays available logs and refreshes request matches/counts; refresh the dashboard
after that scan completes. No manual database reset or cutover deletion is needed.

## Repository

Mirrored to two hosts, both tracking `main`:

| Remote | URL | Notes |
|---|---|---|
| Forgejo | `ssh://git@<forgejo-host>:222/<user>/usage-hub.git` | self-hosted, reachable over a private network only |
| GitHub | `https://github.com/Lanture1064/usage-hub` | public mirror |

`origin` is the Forgejo repo and carries **both** push URLs, so a single push
updates both hosts:

```bash
git remote -v          # origin lists 2 push URLs, github is fetch-only
git push               # writes to Forgejo, then GitHub
git fetch origin       # reads from Forgejo only
```

If the two ever drift, push explicitly with `git push origin main` and check
`git ls-remote origin refs/heads/main` against `git ls-remote github`.

## CI

Two workflows run the same suite:

| Workflow | Host | Runner |
|---|---|---|
| `.github/workflows/ci.yml` | GitHub | GitHub-hosted `ubuntu-latest`, Python 3.12 |
| `.forgejo/workflows/ci.yml` | Forgejo | self-hosted `ubuntu-latest` label (WSL2 + Docker) |

Both install `requirements.txt` into a fresh virtualenv and run `pytest -q`.
The Forgejo job skips `setup-python`, since that runner image only carries the
system interpreter.
