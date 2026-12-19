from __future__ import annotations

import concurrent.futures
import time
from typing import Any

from . import config, db
from .adapters import api_usage_adapters, balance_adapters, log_adapters
from .adapters.base import UsageEvent
from .adapters.dsh_pricing import deepseek_model_spend
from .accounting import classify_subscriptions, reconcile_gateway


def _price(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int,
    cache_write: int,
) -> tuple[float, str] | None:
    """Return (amount, currency) for one request, or None when unpriced."""
    price = config.PRICING.get(model)
    if not isinstance(price, dict) and "/" in model:
        # Logs keep the prefix the caller routed through ("auto/…",
        # "ablitaration-ai/…"); the table names the bare model.
        price = config.PRICING.get(model.rsplit("/", 1)[-1])
    if not isinstance(price, dict):
        return None
    currency = price.get("currency")
    if not isinstance(currency, str):
        return None
    total = (
        input_tokens * float(price.get("input") or 0)
        + output_tokens * float(price.get("output") or 0)
        + cache_read * float(price.get("cache_read") or 0)
        + cache_write * float(price.get("cache_write") or 0)
    ) / 1_000_000
    return round(total, 8), currency


def _apply_pricing(event: UsageEvent) -> UsageEvent:
    if event.cost is not None or event.cost_mode not in ("unknown",):
        return event
    priced = _price(
        event.model,
        event.input_tokens,
        event.output_tokens,
        event.cache_read,
        event.cache_write,
    )
    if priced is None:
        return event
    event.cost, event.currency = priced
    event.cost_mode = "computed"
    return event


def _stored_price(row: Any) -> tuple[float, str] | None:
    """Price one stored row from the table, else from DeepSeek's own rate card."""
    tokens = ("input_tokens", "output_tokens", "cache_read", "cache_write")
    if not any(row[key] for key in tokens):
        # Nothing to price: a row without token counts is unknown, not $0.
        return None
    priced = _price(
        row["model"],
        row["input_tokens"],
        row["output_tokens"],
        row["cache_read"],
        row["cache_write"],
    )
    if priced is not None:
        return priced
    if row["provider"] != "deepseek":
        return None
    # DeepSeek is priced per call from the published peak/off-peak table, not
    # from pricing.yaml: rows written before that rule existed are repaired here.
    cost = deepseek_model_spend(
        row["model"],
        row["input_tokens"],
        row["cache_read"],
        row["cache_write"],
        row["output_tokens"],
        row["ts_ms"],
    )
    return (cost, "CNY") if cost is not None else None


def price_stored_events(conn: Any) -> int:
    """Price rows stored before a price for them was known.

    A table price is derived, not observed, so editing `pricing.yaml` re-prices
    history on the next scan instead of only affecting new events. Rows a log
    reported, a plan included, or an adapter computed stay put.
    """
    rows = conn.execute(
        "SELECT event_id, provider, model, ts_ms, input_tokens, output_tokens, "
        "cache_read, cache_write FROM usage_events "
        "WHERE cost IS NULL AND cost_mode = 'unknown'"
    ).fetchall()
    updates = []
    for row in rows:
        priced = _stored_price(row)
        if priced is not None:
            updates.append((priced[0], priced[1], row["event_id"]))
    if not updates:
        return 0
    with conn:
        conn.executemany(
            "UPDATE usage_events SET cost = ?, currency = ?, cost_mode = 'computed' "
            "WHERE event_id = ?",
            updates,
        )
    return len(updates)


def run_usage(force: bool = False) -> dict[str, Any]:
    db.init_db()
    result: dict[str, Any] = {}
    adapters = log_adapters()
    with db.connect() as conn:
        for adapter in adapters:
            stats = {"files": 0, "parsed": 0, "inserted": 0, "errors": [], "empty": 0}
            try:
                paths = list(adapter.files())
            except Exception as exc:
                stats["errors"].append(f"list: {exc}")
                db.set_status(conn, adapter.name, adapter.kind, "error", str(exc))
                result[adapter.name] = stats
                continue

            for path in paths:
                try:
                    stat = path.stat()
                except OSError as exc:
                    stats["errors"].append(f"{path}: {exc}")
                    continue
                if not force and db.file_unchanged(conn, path, stat.st_mtime_ns // 1_000_000, stat.st_size):
                    continue
                stats["files"] += 1
                try:
                    events = [_apply_pricing(event) for event in adapter.parse_file(path)]
                except Exception as exc:
                    stats["errors"].append(f"{path}: {exc}")
                    continue
                if not events:
                    stats["empty"] += 1
                stats["parsed"] += len(events)
                stats["inserted"] += db.upsert_events(conn, events)
                db.mark_file(conn, path, stat.st_mtime_ns // 1_000_000, stat.st_size)

            if stats["errors"]:
                status, message = "error", "; ".join(stats["errors"][:3])
            elif stats["files"] and not stats["parsed"]:
                status, message = (
                    "warn",
                    f"parsed 0 events from {stats['files']} changed file(s); "
                    "the upstream log format may have changed",
                )
            else:
                status, message = "ok", ""
            db.set_status(
                conn, adapter.name, adapter.kind, status, message, stats["inserted"]
            )
            result[adapter.name] = stats
        # Order matters: reconciliation settles the provider an "auto/" call
        # really reached, the subscription pass claims that provider's unpriced
        # rows, and only what is left is a genuinely missing price.
        reconcile_gateway(conn)
        classify_subscriptions(conn)
        price_stored_events(conn)
    return result


def run_remote_usage() -> dict[str, Any]:
    db.init_db()
    result: dict[str, Any] = {}
    now_ms = int(time.time() * 1000)
    with db.connect() as conn:
        for adapter in api_usage_adapters():
            interval = int(getattr(adapter, "poll_interval_s", 0) or 0)
            if interval:
                row = conn.execute(
                    "SELECT last_run_ms FROM collector_status WHERE adapter = ?",
                    (adapter.name,),
                ).fetchone()
                if row and now_ms - int(row["last_run_ms"] or 0) < interval * 1000:
                    continue
            stats: dict[str, Any] = {"parsed": 0, "inserted": 0, "error": None}
            try:
                events = list(adapter.fetch())
                stats["parsed"] = len(events)
                stats["inserted"] = db.upsert_events(conn, events)
                db.set_status(conn, adapter.name, adapter.kind, "ok", "", stats["inserted"])
            except Exception as exc:
                stats["error"] = f"{type(exc).__name__}: {exc}"
                db.set_status(conn, adapter.name, adapter.kind, "error", stats["error"])
            result[adapter.name] = stats
    return result


def run_balances() -> dict[str, Any]:
    db.init_db()
    adapters = balance_adapters()
    result: dict[str, Any] = {}
    # magpie asks every vendor it knows before it answers, which takes longer
    # than all the direct adapters together; ask them all at once instead.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(adapters) or 1) as pool:
        futures = {pool.submit(lambda a=adapter: list(a.fetch())): adapter
                   for adapter in adapters}
        fetched: dict[str, tuple[list[Any], str | None]] = {}
        for future in concurrent.futures.as_completed(futures):
            adapter = futures[future]
            try:
                fetched[adapter.name] = (future.result(), None)
            except Exception as exc:
                fetched[adapter.name] = ([], f"{type(exc).__name__}: {exc}")
    with db.connect() as conn:
        for adapter in adapters:
            snapshots, error = fetched[adapter.name]
            stats: dict[str, Any] = {"snapshots": 0, "error": error}
            message = ""
            # A fallback source sits out whenever its authority covered the
            # same provider in this poll; otherwise the two would trade places
            # as "latest" on every poll. Its own failure then matters nothing.
            authority = getattr(adapter, "yields_to", None)
            if authority:
                covered = {(snap.provider, snap.kind)
                           for snap in fetched.get(authority, ([], None))[0]}
                if (adapter.provider, adapter.kind) in covered:
                    snapshots, error = [], None
                    stats["error"] = None
                    message = f"由 {authority} 提供"
            try:
                if error is None:
                    stats["snapshots"] = db.insert_balances(conn, snapshots)
                    db.set_status(conn, adapter.name, adapter.kind, "ok", message,
                                  stats["snapshots"])
                else:
                    db.set_status(conn, adapter.name, adapter.kind, "error", error)
            except Exception as exc:
                stats["error"] = f"{type(exc).__name__}: {exc}"
                db.set_status(conn, adapter.name, adapter.kind, "error", stats["error"])
            result[adapter.name] = stats
    return result


def run_once(force: bool = False) -> dict[str, Any]:
    usage = run_usage(force=force)
    remote_usage = run_remote_usage()
    balances = run_balances()
    return {"usage": usage, "remote_usage": remote_usage, "balances": balances}


def format_result(result: dict[str, Any]) -> str:
    lines = []
    for name, stats in result["usage"].items():
        lines.append(
            f"{name:16s} files={stats['files']:3d} parsed={stats['parsed']:6d} "
            f"inserted={stats['inserted']:6d} errors={len(stats['errors'])}"
        )
        for error in stats["errors"][:3]:
            lines.append(f"  ! {error}")
    for name, stats in result.get("remote_usage", {}).items():
        lines.append(
            f"{name:16s} parsed={stats['parsed']:6d} inserted={stats['inserted']:6d} "
            f"error={stats['error'] or '-'}"
        )
    for name, stats in result["balances"].items():
        lines.append(
            f"{name:16s} snapshots={stats['snapshots']} error={stats['error'] or '-'}"
        )
    return "\n".join(lines)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run a one-shot usage ingest")
    parser.add_argument("--once", action="store_true", help="scan once and exit")
    parser.add_argument("--force", action="store_true", help="ignore file mtime/size cache")
    parser.add_argument("--no-balances", action="store_true")
    args = parser.parse_args()
    if args.no_balances:
        result = {"usage": run_usage(force=args.force), "remote_usage": {}, "balances": {}}
    else:
        result = run_once(force=args.force)
    print(format_result(result))


if __name__ == "__main__":
    main()
