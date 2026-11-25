"""Reversible request-level reconciliation of gateway and client records."""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from .adapters.magpie import ADAPTER_AGENT

# Per-request local sources only. A remote daily ledger cannot be matched to
# individual requests made by this machine.
LOCAL_ADAPTERS = {"commandcode", "kimi", "opencode", "codex", "dsh-sessions"}
MATCH_TOLERANCE_MS = 5_000
ROUTED_MATCH_TOLERANCE_MS = 120_000


def _signature(row: sqlite3.Row, agent: str) -> tuple:
    # Clients may retain magpie/provider prefixes on the requested model.
    input_tokens = row["input_tokens"]
    # CommandCode records prompt totals (including cache), unlike magpie.
    if row["adapter"] == "commandcode" and row["model"].startswith("magpie/"):
        input_tokens = max(0, input_tokens - row["cache_read"] - row["cache_write"])
    return (agent, row["model"].split("/")[-1], input_tokens,
            row["output_tokens"], row["cache_read"], row["cache_write"])


def _dedupe_natives(natives: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Collapse one response copied into several forked session files.

    A forked session keeps the history it branched from, so the same response
    lands in more than one file with an identical request ID and token counts.
    They are one request; keep the first and let the view suppress the rest.
    """
    seen: set[tuple] = set()
    unique: list[sqlite3.Row] = []
    for row in natives:
        if not row["request_id"]:
            unique.append(row)
            continue
        key = (row["adapter"], row["request_id"],
               _signature(row, ADAPTER_AGENT[row["adapter"]]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def gateway_matches(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Return unique native/gateway pairs; leave uncertain records visible.

    A shared response ID is authoritative. Older logs without that ID require
    identical model/token counts, compatible sessions, a small time difference,
    and a unique candidate in both directions. Time alone never suppresses a row.
    """
    gateways = conn.execute("SELECT * FROM usage_events WHERE gateway = 'magpie'").fetchall()
    natives = _dedupe_natives([row for row in conn.execute(
        "SELECT * FROM usage_events WHERE gateway = 'native'")
        if row["adapter"] in LOCAL_ADAPTERS])
    by_id: dict[tuple, list] = defaultdict(list)
    by_signature: dict[tuple, list] = defaultdict(list)
    for row in gateways:
        if row["request_id"]:
            by_id[(row["agent"], row["request_id"])].append(row)
        by_signature[_signature(row, row["agent"])].append(row)

    def unique_pairs(candidates: dict[str, list[str]]) -> list[tuple[str, str]]:
        reverse: dict[str, list[str]] = defaultdict(list)
        for native, matches in candidates.items():
            for gateway in matches:
                reverse[gateway].append(native)
        return [(native, matches[0]) for native, matches in candidates.items()
                if len(matches) == 1 and len(reverse[matches[0]]) == 1]

    exact = {}
    for row in natives:
        if row["request_id"]:
            exact[row["event_id"]] = [g["event_id"] for g in
                by_id.get((ADAPTER_AGENT[row["adapter"]], row["request_id"]), [])]
    pairs = unique_pairs(exact)
    matched_native = {n for n, _ in pairs}
    matched_gateway = {g for _, g in pairs}
    fallback = {}
    for row in natives:
        if row["event_id"] in matched_native:
            continue
        if sum(row[k] for k in ("input_tokens", "output_tokens", "cache_read", "cache_write")) <= 0:
            continue
        candidates = []
        for g in by_signature.get(_signature(row, ADAPTER_AGENT[row["adapter"]]), []):
            if g["event_id"] in matched_gateway:
                continue
            # Conflicting explicit IDs cannot be the same request.
            if row["request_id"] and g["request_id"]:
                continue
            if row["session_id"] and g["session_id"] and row["session_id"] != g["session_id"]:
                continue
            routed = row["model"].startswith("magpie/") or row["provider"] == "magpie"
            if not routed and row["provider"] != g["provider"]:
                continue
            tolerance = ROUTED_MATCH_TOLERANCE_MS if routed else MATCH_TOLERANCE_MS
            if abs(row["ts_ms"] - g["ts_ms"]) <= tolerance:
                candidates.append(g["event_id"])
        fallback[row["event_id"]] = candidates
    return pairs + unique_pairs(fallback)


def duplicate_natives(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Every copy of a response a forked session carried over, with its keeper.

    The keeper is left to be counted (or suppressed by its gateway row); the
    copies are listed so the view can drop them without rescanning everything.
    """
    rows = conn.execute(
        "SELECT event_id, adapter, request_id, model, input_tokens, output_tokens, "
        "cache_read, cache_write FROM usage_events "
        "WHERE gateway = 'native' AND request_id IS NOT NULL "
        "ORDER BY event_id"
    ).fetchall()
    seen: dict[tuple, str] = {}
    duplicates: list[tuple[str, str]] = []
    for row in rows:
        if row["adapter"] not in LOCAL_ADAPTERS:
            continue
        key = (row["adapter"], row["request_id"],
               _signature(row, ADAPTER_AGENT[row["adapter"]]))
        keeper = seen.get(key)
        if keeper is None:
            seen[key] = row["event_id"]
        else:
            duplicates.append((row["event_id"], keeper))
    return duplicates


def reconcile_gateway(conn: sqlite3.Connection) -> int:
    pairs = gateway_matches(conn)
    duplicates = duplicate_natives(conn)
    with conn:
        conn.execute("DELETE FROM gateway_matches")
        conn.executemany("INSERT INTO gateway_matches VALUES (?, ?)", pairs)
        conn.execute("DELETE FROM duplicate_native_events")
        conn.executemany(
            "INSERT INTO duplicate_native_events VALUES (?, ?)", duplicates
        )
        # A client that logs a routing group cannot name the vendor it reached.
        # The gateway row saw the vendor, so it settles the provider.
        conn.execute(
            "UPDATE usage_events AS n SET provider = g.provider "
            "FROM usage_events AS g "
            "WHERE g.gateway = 'magpie' AND g.request_id = n.request_id "
            "AND n.gateway = 'native' AND n.provider IN ('unknown', 'magpie') "
            "AND n.provider != g.provider"
        )
    return len(pairs)
