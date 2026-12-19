from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from . import config, db, ingest
from .adapters.magpie import ADAPTER_AGENT

LOG = logging.getLogger("usage-hub")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if os.environ.get("USAGE_HUB_TRACE_BAD_HTTP") == "1":
    from . import forensics

    forensics.install()

INGEST_INTERVAL_S = 60
BALANCE_INTERVAL_S = 900
STATIC_DIR = config.BASE_DIR / "static"


def _parse_dt(value: str | None, end_of_day: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"invalid datetime: {value}") from exc
    if end_of_day and len(value) <= 10:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999_999)
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _range(from_raw: str | None, to_raw: str | None) -> tuple[int, int, str, str]:
    now = datetime.now().astimezone()
    start = _parse_dt(from_raw) or now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = _parse_dt(to_raw, end_of_day=True) or now
    if start > end:
        raise HTTPException(status_code=400, detail="from must be before to")
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000), start.isoformat(), end.isoformat()


def _token_sums(row: Any) -> dict[str, int]:
    values = {
        "input": int(row["input_tokens"] or 0),
        "output": int(row["output_tokens"] or 0),
        "cache_read": int(row["cache_read"] or 0),
        "cache_write": int(row["cache_write"] or 0),
        "reasoning": int(row["reasoning"] or 0),
    }
    values["total"] = (
        values["input"] + values["output"] + values["cache_read"] + values["cache_write"]
    )
    return values


def _cost_map(rows: Any) -> dict[str, float]:
    result: dict[str, float] = {}
    for row in rows:
        currency = row["currency"]
        if not currency:
            continue
        result[currency] = round(result.get(currency, 0.0) + float(row["cost"] or 0), 8)
    return result


# CommandCode's raw prompt includes both cache fields. Normalize each row
# before aggregation, keeping the raw input available for matching and /events.
_INPUT_SQL = (
    "CASE WHEN adapter = 'commandcode' THEN MAX(0, input_tokens - cache_read - cache_write) "
    "ELSE input_tokens END"
)
_USAGE_SUMS_SQL = (
    f"SUM({_INPUT_SQL}) input_tokens, SUM(output_tokens) output_tokens, "
    "SUM(cache_read) cache_read, SUM(cache_write) cache_write, SUM(reasoning) reasoning, "
    # SUM ignores NULL. Track unknown counts alongside the known subtotal.
    "SUM(calls) calls, SUM(CASE WHEN calls IS NULL THEN 1 ELSE 0 END) unknown_call_rows"
)


def _call_sums(row: Any) -> dict[str, Any]:
    known = int(row["calls"] or 0)
    unknown = int(row["unknown_call_rows"] or 0)
    return {"calls": None if unknown else known, "known_calls": known, "unknown_call_rows": unknown}


def _summary(conn: Any, start_ms: int, end_ms: int) -> dict[str, Any]:
    totals_rows = conn.execute(
        f"SELECT provider, {_USAGE_SUMS_SQL} "
        "FROM accounted_usage_events WHERE ts_ms >= ? AND ts_ms <= ? GROUP BY provider",
        (start_ms, end_ms),
    ).fetchall()
    cost_rows = conn.execute(
        "SELECT provider, currency, SUM(cost) cost FROM accounted_usage_events "
        "WHERE ts_ms >= ? AND ts_ms <= ? AND cost IS NOT NULL AND currency IS NOT NULL "
        "GROUP BY provider, currency",
        (start_ms, end_ms),
    ).fetchall()
    costs_by_provider: dict[str, list[Any]] = {}
    for row in cost_rows:
        costs_by_provider.setdefault(row["provider"], []).append(row)

    by_provider = []
    totals = {
        "tokens": {
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "total": 0,
        },
        "cost": {},
        "calls": 0,
        "known_calls": 0,
        "unknown_call_rows": 0,
    }
    for row in totals_rows:
        tokens = _token_sums(row)
        provider_costs = _cost_map(costs_by_provider.get(row["provider"], []))
        for key, value in tokens.items():
            totals["tokens"][key] += value
        counts = _call_sums(row)
        totals["known_calls"] += counts["known_calls"]
        totals["unknown_call_rows"] += counts["unknown_call_rows"]
        for currency, value in provider_costs.items():
            totals["cost"][currency] = round(totals["cost"].get(currency, 0.0) + value, 8)
        modes = {
            item["cost_mode"]
            for item in conn.execute(
                "SELECT DISTINCT cost_mode FROM accounted_usage_events WHERE provider = ? AND ts_ms >= ? AND ts_ms <= ?",
                (row["provider"], start_ms, end_ms),
            )
        }
        by_provider.append(
            {
                "provider": row["provider"],
                "label": config.provider_label(row["provider"]),
                **_call_sums(row),
                "tokens": tokens,
                "cost": provider_costs or None,
                "cost_mode": sorted(modes)[0] if len(modes) == 1 else "mixed",
            }
        )
    totals["calls"] = None if totals["unknown_call_rows"] else totals["known_calls"]
    by_provider.sort(key=lambda item: item["tokens"]["total"], reverse=True)

    by_gateway = []
    for row in conn.execute(
        f"SELECT gateway, {_USAGE_SUMS_SQL} "
        "FROM accounted_usage_events WHERE ts_ms >= ? AND ts_ms <= ? GROUP BY gateway",
        (start_ms, end_ms),
    ).fetchall():
        gateway_costs = {
            item["currency"]: round(float(item["cost"] or 0), 8)
            for item in conn.execute(
                "SELECT currency, SUM(cost) cost FROM accounted_usage_events "
                "WHERE gateway = ? AND ts_ms >= ? AND ts_ms <= ? "
                "AND cost IS NOT NULL AND currency IS NOT NULL GROUP BY currency",
                (row["gateway"], start_ms, end_ms),
            )
        }
        by_gateway.append(
            {
                "gateway": row["gateway"],
                **_call_sums(row),
                "tokens": _token_sums(row),
                "cost": gateway_costs or None,
            }
        )
    by_gateway.sort(key=lambda item: item["tokens"]["total"], reverse=True)
    return {"totals": totals, "by_provider": by_provider, "by_gateway": by_gateway}


def _day_bounds() -> tuple[int, int]:
    now = datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000), int(now.timestamp() * 1000)


def _month_bounds() -> tuple[int, int]:
    now = datetime.now().astimezone()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000), int(now.timestamp() * 1000)


async def _background_loop(stop: asyncio.Event) -> None:
    last_balance = 0.0
    while not stop.is_set():
        try:
            usage = await asyncio.to_thread(ingest.run_usage)
            inserted = sum(item["inserted"] for item in usage.values())
            if inserted:
                LOG.info("ingested %d new usage rows", inserted)
            remote = await asyncio.to_thread(ingest.run_remote_usage)
            remote_inserted = sum(item["inserted"] for item in remote.values())
            if remote_inserted or any(item.get("error") for item in remote.values()):
                LOG.info("remote usage: %s", remote)
            if time.time() - last_balance >= BALANCE_INTERVAL_S:
                balances = await asyncio.to_thread(ingest.run_balances)
                LOG.info("balance poll: %s", balances)
                last_balance = time.time()
        except Exception:
            LOG.exception("background ingest failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=INGEST_INTERVAL_S)
        except asyncio.TimeoutError:
            continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.USAGE_API_TOKEN:
        if config.ALLOW_UNAUTHENTICATED:
            LOG.warning(
                "USAGE_API_TOKEN is not set and USAGE_HUB_ALLOW_UNAUTHENTICATED=1; "
                "/v1 accepts unauthenticated requests. Only use this on loopback."
            )
        else:
            LOG.warning(
                "USAGE_API_TOKEN is not set; /v1 is closed (503). "
                "Set it in .env, or USAGE_HUB_ALLOW_UNAUTHENTICATED=1 for local-only use."
            )
    db.init_db()
    stop = asyncio.Event()
    task = asyncio.create_task(_background_loop(stop))
    try:
        yield
    finally:
        stop.set()
        await task


app = FastAPI(title="usage-hub", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def require_token(request: Request, call_next):
    path = request.url.path
    if path.startswith("/v1/"):
        if not config.USAGE_API_TOKEN:
            if not config.ALLOW_UNAUTHENTICATED:
                return JSONResponse(
                    {"detail": "USAGE_API_TOKEN is not configured; /v1 is closed"},
                    status_code=503,
                )
        else:
            header = request.headers.get("authorization", "")
            if header != f"Bearer {config.USAGE_API_TOKEN}":
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/")
async def dashboard():
    return FileResponse(STATIC_DIR / "dashboard.html")


@app.get("/healthz")
async def healthz():
    with db.connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
        last = conn.execute(
            "SELECT MAX(last_run_ms) FROM collector_status"
        ).fetchone()[0]
    return {"status": "ok", "events": count, "last_run_ms": last}


@app.get("/v1/providers")
async def providers():
    with db.connect() as conn:
        statuses = {
            row["adapter"]: dict(row)
            for row in conn.execute("SELECT * FROM collector_status ORDER BY adapter").fetchall()
        }
        groups = {
            "deepseek": ["dsh-sessions", "dsh-ledger", "dsh-remote-ledger", "deepseek-balance", "astrbot"],
            "commandcode": ["commandcode", "commandcode-quota"],
            "kimi": ["kimi", "kimi-quota", "opencode"],
            "zhipu": ["zhipu-quota", "opencode"],
            "codex": ["codex", "codex-quota"],
            "antigravity": ["antigravity", "antigravity-quota"],
            "fireworks": ["fireworks", "fireworks-spend"],
            "strata": ["strata"],
            "digitalocean": ["digitalocean-balance"],
            "opencode": ["opencode"],
            "magpie": ["magpie", "magpie-quota"],
        }
        result = []
        for provider, sources in groups.items():
            meta = config.PROVIDER_COVERAGE.get(provider, {})
            result.append(
                {
                    "provider": provider,
                    "label": config.provider_label(provider),
                    "coverage": meta.get("coverage", "usage-only"),
                    "note": meta.get("note", ""),
                    "plan": config.PLANS.get(provider),
                    "sources": [statuses[name] for name in sources if name in statuses],
                }
            )
    return {"providers": result}


@app.get("/v1/summary")
async def summary(
    from_raw: str | None = Query(default=None, alias="from"),
    to_raw: str | None = Query(default=None, alias="to"),
):
    start_ms, end_ms, start_iso, end_iso = _range(from_raw, to_raw)
    day_start, day_end = _day_bounds()
    month_start, month_end = _month_bounds()
    with db.connect() as conn:
        current = _summary(conn, start_ms, end_ms)
        today = _summary(conn, day_start, day_end)
        month = _summary(conn, month_start, month_end)
    return {
        "range": {"from": start_iso, "to": end_iso},
        **current,
        "today": today["totals"],
        "month": month["totals"],
        "fx_usd_cny": config.FX_USD_CNY,
    }


# Keep the time scale independent of the provider/client split. Daily DSH
# ledgers use a synthetic noon timestamp. Preserve their date-only key so a
# chart never attributes a whole day's usage to the noon hour.
_LOCAL_TS = "ts_ms / 1000, 'unixepoch', 'localtime'"
_BUCKET_SQL = {
    "hour": (
        "CASE WHEN adapter IN ('dsh-ledger', 'dsh-remote-ledger') "
        f"THEN date({_LOCAL_TS}) ELSE strftime('%Y-%m-%dT%H:00', {_LOCAL_TS}) END"
    ),
    "day": f"date({_LOCAL_TS})",
    "week": f"date({_LOCAL_TS}, 'weekday 0', '-6 days')",
    "month": f"date({_LOCAL_TS}, 'start of month')",
}


@app.get("/v1/usage")
async def usage(
    from_raw: str | None = Query(default=None, alias="from"),
    to_raw: str | None = Query(default=None, alias="to"),
    provider: str | None = None,
    model: str | None = None,
    group_by: str = Query(
        default="day", pattern="^(day|provider|model|gateway|agent|client)$"
    ),
    interval: str = Query(default="day", pattern="^(hour|day|week|month)$"),
):
    start_ms, end_ms, start_iso, end_iso = _range(from_raw, to_raw)
    if interval != "day" and group_by not in ("day", "client"):
        raise HTTPException(status_code=400, detail="interval requires group_by=day or client")
    where = ["ts_ms >= ?", "ts_ms <= ?"]
    params: list[Any] = [start_ms, end_ms]
    if provider:
        where.append("provider = ?")
        params.append(provider)
    if model:
        where.append("model = ?")
        params.append(model)

    client_expr = None
    if group_by == "day":
        bucket = _BUCKET_SQL[interval]
    elif group_by == "provider":
        bucket = "provider"
    elif group_by == "gateway":
        bucket = "gateway"
    elif group_by in ("agent", "client"):
        pairs = " ".join(
            f"WHEN '{adapter}' THEN '{agent}'" for adapter, agent in ADAPTER_AGENT.items()
        )
        client_expr = f"COALESCE(agent, CASE adapter {pairs} ELSE adapter END)"
        # agent totals cover the entire range, client totals cover one bucket.
        bucket = _BUCKET_SQL[interval] if group_by == "client" else client_expr
    else:
        bucket = "provider || ' / ' || model"

    dimensions = {"bucket": bucket}
    if group_by in ("day", "model"):
        dimensions["provider"] = "provider"
    elif group_by == "client":
        dimensions["client"] = client_expr
    columns = ", ".join(f"{expr} AS {name}" for name, expr in dimensions.items())
    groups = ", ".join(dimensions)
    source = f"FROM accounted_usage_events WHERE {' AND '.join(where)}"
    costs: dict[tuple, list[Any]] = {}
    with db.connect() as conn:
        # Use the same snapshot and complete grouping key for counts and amounts.
        conn.execute("BEGIN")
        rows = conn.execute(
            f"SELECT {columns}, {_USAGE_SUMS_SQL} {source} GROUP BY {groups} ORDER BY {groups}",
            params,
        ).fetchall()
        for row in conn.execute(
            f"SELECT {columns}, currency, SUM(cost) cost {source} "
            f"AND cost IS NOT NULL AND currency IS NOT NULL GROUP BY {groups}, currency",
            params,
        ):
            costs.setdefault(tuple(row[name] for name in dimensions), []).append(row)
    result = []
    for row in rows:
        key = tuple(row[name] for name in dimensions)
        result.append({
            "provider": None,
            **{name: row[name] for name in dimensions},
            "tokens": _token_sums(row),
            "cost": _cost_map(costs.get(key, [])),
            **_call_sums(row),
        })
    return {"range": {"from": start_iso, "to": end_iso}, "group_by": group_by, "rows": result}


@app.get("/v1/balances")
async def balances():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT b.* FROM balance_snapshots b JOIN ("
            "SELECT provider, currency, kind, MAX(ts_ms) ts FROM balance_snapshots "
            "GROUP BY provider, currency, kind) latest "
            "ON b.provider = latest.provider AND b.currency IS latest.currency "
            "AND b.kind = latest.kind AND b.ts_ms = latest.ts "
            "ORDER BY b.provider, b.kind, b.currency, b.id DESC"
        ).fetchall()
        seen = set()
        balance_items = []
        quota_items = []
        spend_items = []
        for row in rows:
            key = (row["provider"], row["currency"], row["kind"], row["ts_ms"])
            if key in seen:
                continue
            seen.add(key)
            base = {
                "provider": row["provider"],
                "label": config.provider_label(row["provider"]),
                "currency": row["currency"],
                "as_of_ms": row["ts_ms"],
                "note": row["note"],
            }
            if row["kind"] == "balance":
                balance_items.append(
                    {
                        **base,
                        "total": row["total"],
                        "granted": row["granted"],
                        "topped_up": row["topped_up"],
                    }
                )
            elif row["kind"] == "quota":
                raw = json.loads(row["raw_json"] or "{}")
                credits_root = raw.get("credits") or {}
                credits = credits_root.get("credits") or {}
                windows = credits_root.get("windowLimits") or {}
                subscription = (raw.get("subscription") or {}).get("data") or {}
                usage = raw.get("usage") or {}

                def window(name: str) -> dict[str, Any]:
                    item = windows.get(name) or {}
                    return {
                        "used": item.get("used"),
                        "cap": item.get("cap"),
                        "exceeded": item.get("exceeded"),
                        "reset_at_ms": item.get("resetAt"),
                    }

                quota_items.append(
                    {
                        **base,
                        "plan": raw.get("plan_id") or subscription.get("planId"),
                        "plan_label": raw.get("plan_label"),
                        "remaining_credits": credits.get("monthlyCredits"),
                        "monthly_cap": raw.get("monthly_cap"),
                        "five_hour": window("fiveHour"),
                        "weekly": window("weekly"),
                        "windows": raw.get("windows") or [],
                        "extra": raw.get("extra"),
                        "period_start": subscription.get("currentPeriodStart"),
                        "period_end": subscription.get("currentPeriodEnd"),
                        "total_cost": usage.get("totalCost"),
                        "total_calls": usage.get("totalCount"),
                    }
                )
            elif row["kind"] == "spend":
                spend_items.append({**base, "total": row["total"]})

        month_start, month_end = _month_bounds()
        used = {
            row["provider"]: int(row["tokens"] or 0)
            for row in conn.execute(
                f"SELECT provider, SUM({_INPUT_SQL} + output_tokens + cache_read + cache_write) tokens "
                "FROM accounted_usage_events WHERE ts_ms >= ? AND ts_ms <= ? GROUP BY provider",
                (month_start, month_end),
            )
        }
    plans = {}
    for provider, plan in config.PLANS.items():
        entry = dict(plan or {})
        entry["used_tokens_month"] = used.get(provider, 0)
        plans[provider] = entry
    return {
        "balances": balance_items,
        "quotas": quota_items,
        "spends": spend_items,
        "plans": plans,
    }


@app.get("/v1/events")
async def events(limit: int = Query(default=100, ge=1, le=500), offset: int = 0):
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT event_id, adapter, provider, model, ts_ms, input_tokens, output_tokens, "
            "cache_read, cache_write, reasoning, cost, currency, cost_mode, session_id, source_ref, calls "
            "FROM usage_events ORDER BY ts_ms DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return {
        "events": [dict(row) for row in rows],
        "next_offset": offset + limit if len(rows) == limit else None,
    }


@app.post("/v1/ingest")
async def ingest_now():
    result = await asyncio.to_thread(ingest.run_once, True)
    return {"result": result, "summary": ingest.format_result(result)}


GATEWAY_URL = os.environ.get("MAGPIE_GATEWAY_URL", "http://127.0.0.1:3425")
GATEWAY_PERIODS = {"today", "7d", "30d", "all"}


def _magpie_accounts() -> dict[str, Any]:
    """The accounts magpie knows, from the newest magpie-quota snapshot.

    Read from the hub's own database instead of the gateway, so the account
    list and reset-credit expiry stay visible while magpie itself is down.
    """
    with db.connect() as conn:
        row = conn.execute(
            "SELECT ts_ms, raw_json FROM balance_snapshots "
            "WHERE provider = 'magpie' AND kind = 'quota' "
            "ORDER BY ts_ms DESC, id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return {}
    try:
        raw = json.loads(row["raw_json"] or "{}")
    except json.JSONDecodeError:
        return {}
    accounts = raw.get("accounts") or []
    resets = raw.get("reset_credits") or []
    if not accounts and not resets:
        return {}
    return {"as_of_ms": row["ts_ms"], "accounts": accounts, "reset_credits": resets}


@app.get("/v1/gateway")
async def gateway(period: str = Query(default="7d")):
    """Live view of magpie's own gateway accounting.

    Read-only passthrough: latency, failures and model swaps live here, kept
    apart from the cost ledger in /v1/usage. A dead gateway is reported, not
    raised, so the rest of the dashboard keeps working.
    """
    if period not in GATEWAY_PERIODS:
        raise HTTPException(status_code=400, detail=f"period must be one of {sorted(GATEWAY_PERIODS)}")
    accounts = _magpie_accounts()
    try:
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=5) as client:
            response = await client.get("/v1/magpie/usage", params={"period": period})
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {
            "available": False,
            "period": period,
            "error": f"{type(exc).__name__}: {exc}",
            "magpie_accounts": accounts,
        }
    return {"available": True, "period": period, **payload, "magpie_accounts": accounts}


def run() -> None:
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8787)


if __name__ == "__main__":
    run()
