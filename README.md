# usage-hub

> **状态**：`Active`
> **运行位置**：Mac mini（macOS LaunchAgent 模板）
> **最后核对**：2026-12-19（基于当前源码与离线回归）
> **关联文档**：[根导航](../README.md) · [Architecture](docs/ARCHITECTURE.md) · [Codebase](docs/CODEBASE.md) · [DSH integration plan](../PLAN-usage-hub-in-dsh.md)

Aggregates LLM usage from local client logs plus provider balance APIs, exposes a
JSON API and a single-page dashboard. It is meant to run on one machine and be
reached over a private network (a tailnet or VPN) behind a bearer token.

New here? [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) walks through the ingest
pipeline, the request-level gateway reconciliation and what each number in the
dashboard means. [`docs/CODEBASE.md`](docs/CODEBASE.md) indexes every adapter,
database object, route, frontend component and test module.

## Data sources

| Source | Adapter | What it reads |
|---|---|---|
| CommandCode | `commandcode` | `~/.commandcode/projects/*/*.jsonl` (excluding checkpoints) |
| Kimi Code | `kimi` | `~/.kimi-code/sessions/**/wire.jsonl` (`usage.record` rows) |
| OpenCode (Zhipu etc.) | `opencode` | `~/.local/share/opencode/storage/message/ses_*/msg_*.json` |
| Codex CLI | `codex` | `~/.codex/sessions/**/rollout-*.jsonl` (`token_count` events) |
| Codex quota | `codex-quota` | Same rollouts, latest `rate_limits` block (5-hour + weekly windows) |
| DSH sessions (DeepSeek) | `dsh-sessions` | `~/.dsh/sessions/**/session.v4.jsonl.zstd` (per-step `assistant/message` usage) |
| DSH ledger (optional alternative) | `dsh-ledger` | `~/.dsh/dsh-usage/usage-ledger.json` (web-profile plugin, starts at first enablement) |
| DSH remote ledger (optional) | `dsh-remote-ledger` | A configured remote usage ledger pulled over SSH and cached locally |
| AstrBot | `astrbot` | AstrBot `data/data_v4.db` — positive-token `provider_stats` rows |
| magpie gateway | `magpie` | `~/.config/magpie/usage.jsonl` — one row per request through the local gateway |
| magpie quota / delegated balances | `magpie-quota` | `magpie accounts`, `magpie quota` and `magpie quota history`, all with `--json` |
| Strata metrics (optional) | `strata` | Configured inference-host metrics endpoints, polled every 60 seconds |
| DeepSeek balance | `deepseek-balance` | `GET https://api.deepseek.com/user/balance` |
| CommandCode quota | `commandcode-quota` | `GET https://api.commandcode.ai/alpha/whoami` + credits + subscriptions + usage summary |
| Kimi quota | `kimi-quota` | `GET https://api.kimi.com/coding/v1/usages` (requires `User-Agent: KimiCLI/1.6`) |
| Zhipu quota | `zhipu-quota` | `GET https://open.bigmodel.cn/api/monitor/usage/quota/limit` |
| Antigravity | `antigravity` | `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl` (per-step usage) |
| Antigravity quota | `antigravity-quota` | `agy usage --json` — per-model-group weekly and 5-hour AI Pro windows |
| Fireworks billing (reconciliation only) | `fireworks` | `GET https://api.fireworks.ai/v1/accounts/{id}/billingUsage`, trailing 31 days |
| Fireworks spend | `fireworks-spend` | Same billing API, current UTC calendar month total |
| DigitalOcean balance | `digitalocean-balance` | `GET https://api.digitalocean.com/v2/customers/my/balance` |

Coverage is deliberately explicit:

- **DeepSeek**: full — complete DSH session transcripts (every `assistant/message`
  usage record with provider/model/timestamp), AstrBot's per-call rows, plus the
  official balance. Cost is computed per call from DeepSeek's published
  peak/off-peak pricing: Beijing weekdays 09:00–12:00 and 14:00–18:00 are peak
  (double). Weekends and the 2026–2027 public holiday periods are off-peak.
  The rate card covers known Flash and V4-Pro names. Other models stay
  unpriced unless an explicit table entry supplies the amount.
- **AstrBot**: reads `provider_stats` from the local AstrBot SQLite database
  (`ASTRBOT_DB`, default `~/.astrbot/data/data_v4.db`). Verify the deployed path
  separately. Provider ids are resolved through
  AstrBot's `cmd_config.json`, so `deepseek-flash` is attributed to DeepSeek. Rows
  with positive input/cache/output tokens are counted; the selected `status`
  field is not used as a filter. DeepSeek costs use the same peak/off-peak table
  as the DSH transcripts.
- **DSH ledger caveat**: `usage-ledger.json` is written by the web-profile
  `@linxin666/dsh-usage` plugin. It folds live events only, starts when the
  plugin is first enabled, and does not backfill history. It is therefore not a
  complete record of TUI sessions; use it only via `DSH_SOURCE=ledger` when you
  specifically want the plugin's own accounting. The optional remote ledger uses
  the same daily aggregate format over SSH and is not request-matched.
- **CommandCode**: full quota — plan id, remaining monthly credits, 5-hour and
  weekly windows from the same alpha endpoints the CLI `/usage` command uses.
- **Fireworks**: local and gateway request logs supply usage totals. Billing API
  aggregates are retained in raw events for reconciliation and excluded from
  usage totals, because they overlap those requests. The current UTC
  calendar-month spend card comes from the billing API and is authoritative for
  account spend. Calls without a supported local/gateway log are absent from
  token totals. The prepaid
  credit balance has no public API.
- **Strata**: disabled until `STRATA_METRICS_URLS` is configured. It reads
  per-request metrics from your own inference hosts; an unavailable endpoint is
  a collector error, not evidence of zero usage.
- **magpie delegated quota**: `magpie-quota` supplements providers the hub does
  not query directly and preserves account-specific windows/reset credits. It
  deliberately skips providers covered by their own direct adapter.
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

For the command above, open <http://127.0.0.1:8787/> and enter the API token.
The template and [strata-switch](../tools/strata-switch/README.md) both default
to `127.0.0.1:8787`. The [Mac mini snapshot](../TOPOLOGY.md) on 2026-12-12
at 20:21 Shanghai time showed usage-hub on a private interface only. Check the
actual bind before using the examples or changing either port.

## Dashboard date ranges

The default is the last 30 days. Choose today, 7, 30 or 90 days, this month,
the last 365 days, or select **自定义** for an inclusive date range. The chart,
its totals and both usage tables follow the selection. The today/month cards,
balance snapshots and seven-day magpie statistics keep their own periods.

Single days show 24 hourly slots and the peak hour. Ranges of 2–90 days use
daily bars, 91–366 days use Monday-based weeks and longer ranges use calendar
months. Partial weeks and months count only the selected dates. Daily DSH
ledgers contribute to the total and appear in a separate note on hourly charts.

## API

With a configured token, all `/v1/*` routes require the exact header
`Authorization: Bearer $USAGE_API_TOKEN`. A missing or incorrect header returns
401. `/healthz` and `/` are open. With no configured token, `/v1/*` returns 503
unless `USAGE_HUB_ALLOW_UNAUTHENTICATED=1`. That override has no client address
check. Use it only on a loopback listener.

| Method | Path | Description |
|---|---|---|
| GET | `/healthz` | Liveness, event count, last collector run |
| GET | `/v1/providers` | Per-provider coverage and per-source status |
| GET | `/v1/summary?from=&to=` | Totals plus today/month and per-provider breakdown |
| GET | `/v1/usage?from=&to=&provider=&model=&group_by=day\|provider\|model\|gateway\|agent\|client` | Grouped usage. `day` (providers) and `client` (agents) accept `interval=hour\|day\|week\|month`, default `day`. |
| GET | `/v1/gateway?period=today\|7d\|30d\|all` | Read-only proxy of magpie's gateway accounting (latency, failures, per-agent), plus `magpie_accounts`: the accounts magpie holds and their reset credits, read from the newest local snapshot |
| GET | `/v1/balances` | Latest balances, quota windows and current UTC calendar-month spend |
| GET | `/v1/events?limit=&offset=` | Recent raw events for debugging |
| POST | `/v1/ingest` | Rescan local files regardless of watermarks, poll due remote usage adapters and refresh balances. Writes SQLite and may issue network requests |

Dates accept `YYYY-MM-DD` (local time, inclusive through 23:59:59.999 for
`to`) or full ISO8601. Summary and all six usage groupings return known
amounts by currency without conversion, including explicit zero amounts.
Hourly `bucket` values use local `YYYY-MM-DDTHH:00`. DSH ledger rows retain
`YYYY-MM-DD` because their source records only a daily total. Week and month
keys are the date of the Monday or first day of the month, even when the
selection starts mid-period.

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
- Events are deduplicated by a deterministic `event_id`, usually a SHA-256 hash.
  DSH session events use session/message identity; the optional DSH ledgers use
  readable daily keys and upsert their aggregates so the current day can grow.
- A failed balance poll is isolated: usage ingestion and other providers keep
  working.
- Costs are never invented. `reported` means the log carried an amount,
  `computed` means it was derived from a documented price table (DeepSeek
  peak/off-peak), `included` means a subscription with no marginal cost,
  and `unknown` means we have no price for that route.
- **magpie gateway**: the gateway is a *separate dimension*, not a provider.
  Every event carries `gateway` (`native` or `magpie`); gateway rows carry
  `agent`, while native agent names are derived from the adapter during API
  grouping. Alongside the normal `provider`, this keeps per-vendor reconciliation
  intact while gateway traffic can be viewed on its own (`/v1/usage?group_by=gateway` or
  `?group_by=agent` and the 「客户端用量」 dashboard panel, which sums the
  same totals per client, so DSH traffic routed through a subscription still
  shows up as DSH even when the spend is booked against that subscription;
  `?group_by=client` is that same split per time interval, backing the chart's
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
- **magpie de-duplication**: the first pass requires a unique `(agent, request_id)`
  pair in both directions. When at least one ID is missing, fallback requires
  the same agent, model basename and token counts, a positive token sum,
  compatible session IDs and a unique match in both directions. The default
  window is five seconds with equal providers. An explicit `magpie/` model or
  `magpie` provider allows different providers and up to two minutes of lag.
  Only `magpie/` CommandCode models get cache subtraction during matching.
  Ambiguous records remain visible. Time alone never hides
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
- **magpie costs**: the adapter emits `unknown`. File ingest applies matching
  model prices first. After reconciliation, unpriced subscription rows become
  `included`. Stored unknown rows with tokens may receive table or DeepSeek
  pricing. Reconciliation preserves an existing gateway amount, including
  zero. A matched gateway missing an amount inherits the native cost,
  currency and mode together.
- **auto routing**: an `auto/…` model names a routing group, not a vendor. The
  client row is settled only by its uniquely paired gateway with the same
  nonempty `response_id`, which is how
  GOAT and OpenCode Go traffic gets attributed; the dashboard counts the gateway
  record. What those plans actually draw down is shown by their quota windows
  (`commandcode-quota`, `magpie-quota`), not by a per-token amount.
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
  replaying unchanged data does not create another call. Missing or nonpositive
  cost starts as `included` for configured subscriptions and `coding-plan`
  providers, otherwise `unknown`.
- **CommandCode tokens**: the raw prompt includes cache reads and writes.
  Summary, grouped usage and monthly plans subtract both from input per row
  with a zero floor before adding the cache fields once.
- **CommandCode cost is not a charge.** Its session log carries a `costUsd`
  value that the CLI computes from token counts at CommandCode's published
  per-model rates (cache reads are discounted). On the GOAT plan this draws
  from the monthly credit allowance ($10/month → up to $70-$80 of model
  credits, with $14/5h and $35/week limits), not from your card. The dashboard
  labels it `GOAT 额度` and prefixes the amount with `≈`. Use `/usage` in the
  CommandCode CLI or Studio billing for the authoritative remaining quota.

## Configuration files

- `config/pricing.yaml`: per-million-token prices for models whose logs carry no
  cost. It currently contains four Abliteration models. After configuration
  reload, a local scan can fill stored rows with tokens, `cost IS NULL` and
  `cost_mode='unknown'`. The backfill skips previously computed amounts.
- `config/plans.yaml`: subscription labels and an optional `monthly_tokens`
  budget; when set, the dashboard shows a progress bar. All current token budgets
  are null. CommandCode's separate `monthly_credits_usd: 70` drives its monthly
  credit window.

### Environment variables

`app/config.py` loads `.env` without overriding variables already present in the
process environment. Paths accept `~` and environment-variable expansion.

| Variables | Default | Purpose |
|---|---|---|
| `USAGE_API_TOKEN` | empty | Bearer token for `/v1/*`; empty fails closed unless the explicit switch below is set. |
| `USAGE_HUB_SKIP_DOTENV` | off | `1` skips the local `.env` file. Tests set this before importing the app. |
| `USAGE_HUB_ALLOW_UNAUTHENTICATED` | off | `1` permits unauthenticated `/v1/*` when no token is configured; intended for loopback debugging only. |
| `USAGE_HUB_DB` | `~/Library/Application Support/usage-hub/usage.db` | SQLite database path. |
| `FX_USD_CNY` | `7.1` | Display/reference value returned by summary; costs remain separate by currency. |
| `DSH_SOURCE` | `sessions` | `ledger` selects the local daily aggregate instead of full DSH session transcripts. |
| `COMMANDCODE_PROJECTS`, `KIMI_SESSIONS`, `CODEX_SESSIONS`, `OPENCODE_STORAGE` | `~/.commandcode/projects`, `~/.kimi-code/sessions`, `~/.codex/sessions`, `~/.local/share/opencode/storage/message` | Local client discovery roots. |
| `DSH_SESSIONS`, `DSH_USAGE_LEDGER`, `DSH_CREDENTIALS` | `~/.dsh/sessions`, `~/.dsh/dsh-usage/usage-ledger.json`, `~/.dsh/.credentials.yaml` | DSH transcript, optional ledger and DeepSeek credential-fallback paths. |
| `DSH_REMOTE_LEDGER_SSH`, `DSH_REMOTE_LEDGER_PATH` | empty | Enable the remote ledger only when both SSH target and remote path are set. |
| `ASTRBOT_DB` | `~/.astrbot/data/data_v4.db` | AstrBot SQLite database; its WAL sidecar is also tracked. |
| `MAGPIE_USAGE` | `~/.config/magpie/usage.jsonl` | Gateway request log. |
| `MAGPIE_GATEWAY_URL` | `http://127.0.0.1:3425` | Base URL for the read-only `/v1/gateway` proxy. |
| `STRATA_METRICS_URLS`, `STRATA_API_KEY` | empty | Comma-separated metrics endpoints and optional bearer key; no URLs means Strata stays idle. |
| `ANTIGRAVITY_BRAIN`, `ANTIGRAVITY_CLI` | `~/.gemini/antigravity-cli/brain`, `agy` | Transcript root and quota CLI override; PATH/Homebrew/user-local CLI fallbacks also apply. |
| `DEEPSEEK_API_KEY` | empty | Official balance API key; otherwise the configured DSH credential fallback is read. |
| `FIREWORKS_API_KEY`, `FIREWORKS_HARNESS_APIKEY`, `FIREWORKS_ACCOUNT_ID` | empty / discover account | Billing credentials and optional account-id override. |
| `COMMANDCODE_API_KEY`, `COMMANDCODE_HARNESS_KEY` | empty | Quota credentials; local CommandCode CLI auth is tried between them. |
| `KIMI_API_KEY`, `KIMI_USAGE_URL` | empty, official coding usage URL | Quota credential and endpoint override; OpenCode auth is a credential fallback. |
| `ZHIPU_API_KEY`, `ZAI_API_KEY`, `ZHIPU_QUOTA_URL` | empty, official plugin endpoint | Quota credentials and endpoint override; OpenCode config is a credential fallback. |
| `DIGITALOCEAN_TOKEN`, `DO_API_TOKEN`, `DIGITALOCEAN_HARNESS_READ_ONLY` | empty | Billing-read token candidates, in that order. `DIGITALOCEAN_MODEL_ACCESS_KEY` is not accepted for billing. |
| `USAGE_HUB_TRACE_BAD_HTTP` | off | `1` adds peer and request-prefix diagnostics to uvicorn invalid-HTTP logs. |

The full source-to-field mapping and current accounting edge cases are indexed in
[`docs/CODEBASE.md`](docs/CODEBASE.md).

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
node --test tests/dashboard.test.js
```

## Adding a source

Implement an adapter in `app/adapters/` with `name`, `kind`, `files()` and
`parse_file(path)`, then register it in `app/adapters/__init__.py`. Emit
`UsageEvent` with a deterministic `event_id`; the rest of the pipeline handles
dedupe, file watermarks, pricing fallback and status reporting.

## magpie reconciliation

The collector refreshes request associations after each local scan. Both
commands below call `db.init_db()` and may apply migrations. `--apply` also
rebuilds associations and can update native providers and missing gateway costs.

```bash
.venv/bin/python -m scripts.magpie_cutover            # preview request pairs
.venv/bin/python -m scripts.magpie_cutover --apply    # refresh associations
```

Both native and gateway records remain accessible through `/v1/events`.
`/v1/summary`, `/v1/usage` and monthly plan usage exclude matched native rows,
duplicate native copies and Fireworks billing aggregates. The spend card
remains independent.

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
