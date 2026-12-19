"""Reversible request-level reconciliation of gateway and client records."""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from . import config
from .adapters.magpie import ADAPTER_AGENT

# Per-request local sources only. A remote daily ledger cannot be matched to
# individual requests made by this machine.
LOCAL_ADAPTERS = {"commandcode", "kimi", "opencode", "codex", "dsh-sessions"}
MATCH_TOLERANCE_MS = 5_000
ROUTED_MATCH_TOLERANCE_MS = 120_000
# Strata's /metrics stamps a request when it finishes; magpie stamps it when it
# starts. The server row therefore trails the gateway row by the request's
# latency (observed up to ~3 minutes for long generations).
STRATA_EARLY_MS = 10_000
STRATA_LATE_MS = 180_000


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
    # Both passes must keep the same fork, independent of insertion order.
    natives = _dedupe_natives([row for row in conn.execute(
        "SELECT * FROM usage_events WHERE gateway = 'native' ORDER BY event_id")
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
        "WHERE gateway = 'native' AND request_id != '' "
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


def strata_gateway_duplicates(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Strata server rows for requests magpie already logged, with their keeper.

    A request magpie routes to the 4090 is seen twice: by magpie on the way out
    and by the inference host's /metrics. They share no ID, so a server row is
    paired only when its token counts equal a magpie row's exactly, it lands in
    the latency window after it, and the pairing is unique both ways. The magpie
    row is kept (it knows the agent and session); unpaired server rows are
    direct calls that bypassed magpie and still count. Model names are not
    compared: Strata labels every buffered request with whatever model the
    engine serves at poll time, which is wrong right after a model switch.
    """
    gateways = conn.execute(
        "SELECT event_id, ts_ms, input_tokens, output_tokens, cache_read, cache_write "
        "FROM usage_events WHERE gateway = 'magpie' AND provider = 'strata'"
    ).fetchall()
    servers = conn.execute(
        "SELECT event_id, ts_ms, input_tokens, output_tokens, cache_read, cache_write "
        "FROM usage_events WHERE adapter = 'strata' AND gateway = 'native'"
    ).fetchall()

    def tokens(row: sqlite3.Row) -> tuple:
        return (row["input_tokens"], row["output_tokens"], row["cache_read"], row["cache_write"])

    by_tokens: dict[tuple, list[sqlite3.Row]] = defaultdict(list)
    for row in gateways:
        by_tokens[tokens(row)].append(row)
    candidates: dict[str, list[str]] = {}
    reverse: dict[str, list[str]] = defaultdict(list)
    for row in servers:
        if sum(tokens(row)) <= 0:
            continue
        matches = [g["event_id"] for g in by_tokens.get(tokens(row), [])
                   if -STRATA_EARLY_MS <= row["ts_ms"] - g["ts_ms"] <= STRATA_LATE_MS]
        candidates[row["event_id"]] = matches
        for gateway in matches:
            reverse[gateway].append(row["event_id"])
    return [(server, matches[0]) for server, matches in candidates.items()
            if len(matches) == 1 and len(reverse[matches[0]]) == 1]


def reconcile_gateway(conn: sqlite3.Connection) -> int:
    pairs = gateway_matches(conn)
    # A magpie row may already be the gateway side of a client pair, so the
    # server copy is recorded as a duplicate rather than a second gateway match.
    duplicates = duplicate_natives(conn) + strata_gateway_duplicates(conn)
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
            "JOIN gateway_matches AS m ON m.gateway_event_id = g.event_id "
            "WHERE m.native_event_id = n.event_id AND g.gateway = 'magpie' "
            "AND g.request_id = n.request_id AND n.request_id != '' "
            "AND n.gateway = 'native' AND n.provider IN ('unknown', 'magpie') "
            "AND n.provider != g.provider"
        )
        # The counted row inherits a known client amount only once. Zero is
        # also a known amount, and the currency and mode belong to that amount.
        conn.execute(
            "UPDATE usage_events AS g "
            "SET cost = n.cost, currency = n.currency, cost_mode = n.cost_mode "
            "FROM usage_events AS n "
            "JOIN gateway_matches AS m ON m.native_event_id = n.event_id "
            "WHERE g.event_id = m.gateway_event_id AND g.gateway = 'magpie' "
            "AND g.cost IS NULL AND n.cost IS NOT NULL"
        )
    return len(pairs)


def classify_subscriptions(conn: sqlite3.Connection) -> int:
    """Mark unpriced rows from an already-paid plan as `included`.

    A subscription costs nothing at the margin, but its rows still carry no
    amount: `unknown` would read as a price we lost and `included` says what
    actually happened. Only rows without a cost move, so an amount a log did
    report keeps its `reported` label. Idempotent: rows already classified are
    not counted again.
    """
    providers = sorted(config.SUBSCRIPTION_PROVIDERS)
    if not providers:
        return 0
    marks = ", ".join("?" for _ in providers)
    with conn:
        cursor = conn.execute(
            "UPDATE usage_events SET cost_mode = 'included' "
            "WHERE cost IS NULL AND cost_mode = 'unknown' "
            f"AND provider IN ({marks})",
            providers,
        )
    return cursor.rowcount
