from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Iterable

from . import config
from .adapters.base import BalanceSnapshot, UsageEvent
from .adapters.dsh_sessions import map_provider as dsh_provider

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
  event_id      TEXT PRIMARY KEY,
  adapter       TEXT NOT NULL,
  provider      TEXT NOT NULL,
  model         TEXT NOT NULL,
  ts_ms         INTEGER NOT NULL,
  input_tokens  INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read    INTEGER NOT NULL DEFAULT 0,
  cache_write   INTEGER NOT NULL DEFAULT 0,
  reasoning     INTEGER NOT NULL DEFAULT 0,
  cost          REAL,
  currency      TEXT,
  cost_mode     TEXT NOT NULL DEFAULT 'unknown',
  session_id    TEXT,
  source_ref    TEXT,
  gateway       TEXT NOT NULL DEFAULT 'native',
  agent         TEXT,
  request_id    TEXT,
  calls         INTEGER DEFAULT 1 CHECK(calls IS NULL OR calls >= 0)
);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts_ms);
CREATE INDEX IF NOT EXISTS idx_usage_provider ON usage_events(provider, model, ts_ms);

CREATE TABLE IF NOT EXISTS balance_snapshots (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  provider   TEXT NOT NULL,
  ts_ms      INTEGER NOT NULL,
  currency   TEXT,
  total      REAL,
  granted    REAL,
  topped_up  REAL,
  raw_json   TEXT,
  kind       TEXT NOT NULL DEFAULT 'balance',
  note       TEXT
);
CREATE INDEX IF NOT EXISTS idx_balance_provider ON balance_snapshots(provider, ts_ms);

CREATE TABLE IF NOT EXISTS file_state (
  path       TEXT PRIMARY KEY,
  mtime_ms   INTEGER NOT NULL,
  size       INTEGER NOT NULL,
  last_scan  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_status (
  adapter         TEXT PRIMARY KEY,
  kind            TEXT NOT NULL,
  status          TEXT NOT NULL,
  last_run_ms     INTEGER NOT NULL,
  last_success_ms INTEGER,
  message         TEXT,
  events          INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gateway_bounds (
  adapter  TEXT PRIMARY KEY,
  first_ms INTEGER NOT NULL,
  last_ms  INTEGER NOT NULL
);
"""

_EVENT_COLUMNS = (
    "event_id, adapter, provider, model, ts_ms, input_tokens, output_tokens, "
    "cache_read, cache_write, reasoning, cost, currency, cost_mode, session_id, source_ref, "
    "gateway, agent, request_id, calls"
)
_EVENT_VALUES = "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
_EVENT_UPDATE = (
    "input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens, "
    "cache_read=excluded.cache_read, cache_write=excluded.cache_write, "
    "reasoning=excluded.reasoning, cost=excluded.cost, currency=excluded.currency, "
    "cost_mode=excluded.cost_mode, ts_ms=excluded.ts_ms, "
    "gateway=excluded.gateway, agent=excluded.agent, request_id=excluded.request_id, "
    "provider=excluded.provider, model=excluded.model, session_id=excluded.session_id, "
    "source_ref=excluded.source_ref, calls=excluded.calls"
)
_EVENT_CHANGED = (
    "excluded.input_tokens != usage_events.input_tokens "
    "OR excluded.output_tokens != usage_events.output_tokens "
    "OR excluded.cache_read != usage_events.cache_read "
    "OR excluded.cache_write != usage_events.cache_write "
    "OR excluded.reasoning != usage_events.reasoning "
    "OR excluded.cost IS NOT usage_events.cost "
    "OR excluded.currency IS NOT usage_events.currency "
    "OR excluded.cost_mode != usage_events.cost_mode "
    "OR excluded.gateway != usage_events.gateway "
    "OR excluded.agent IS NOT usage_events.agent "
    "OR excluded.ts_ms != usage_events.ts_ms "
    "OR excluded.request_id IS NOT usage_events.request_id "
    "OR excluded.provider != usage_events.provider "
    "OR excluded.model != usage_events.model "
    "OR excluded.session_id IS NOT usage_events.session_id "
    "OR excluded.source_ref IS NOT usage_events.source_ref "
    "OR excluded.calls IS NOT usage_events.calls"
)


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = Path(path or config.DB_PATH).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(path: Path | None = None) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(balance_snapshots)")
        }
        if "kind" not in columns:
            conn.execute(
                "ALTER TABLE balance_snapshots ADD COLUMN kind TEXT NOT NULL DEFAULT 'balance'"
            )
        if "note" not in columns:
            conn.execute("ALTER TABLE balance_snapshots ADD COLUMN note TEXT")
        event_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(usage_events)")
        }
        if "gateway" not in event_columns:
            conn.execute(
                "ALTER TABLE usage_events ADD COLUMN gateway TEXT NOT NULL DEFAULT 'native'"
            )
        if "agent" not in event_columns:
            conn.execute("ALTER TABLE usage_events ADD COLUMN agent TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_gateway ON usage_events(gateway, ts_ms)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_agent ON usage_events(agent, ts_ms)"
        )
        if "request_id" not in event_columns:
            conn.execute("ALTER TABLE usage_events ADD COLUMN request_id TEXT")
        if "calls" not in event_columns:
            conn.execute("ALTER TABLE usage_events ADD COLUMN calls INTEGER DEFAULT 1 "
                         "CHECK(calls IS NULL OR calls >= 0)")
            # Until replay supplies their real counts, legacy aggregate rows
            # must not inherit the per-request default of one call.
            conn.execute("UPDATE usage_events SET calls = NULL WHERE adapter IN "
                         "('dsh-ledger', 'dsh-remote-ledger', 'fireworks')")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS gateway_matches (
                native_event_id TEXT PRIMARY KEY,
                gateway_event_id TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS duplicate_native_events (
                native_event_id TEXT PRIMARY KEY,
                canonical_event_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY);
            DROP VIEW IF EXISTS accounted_usage_events;
            CREATE VIEW accounted_usage_events AS
            SELECT e.* FROM usage_events e
            WHERE e.adapter != 'fireworks'
              AND NOT EXISTS (
                SELECT 1 FROM gateway_matches m
                JOIN usage_events g ON g.event_id = m.gateway_event_id AND g.gateway = 'magpie'
                WHERE m.native_event_id = e.event_id
              )
              AND NOT EXISTS (
                SELECT 1 FROM duplicate_native_events d
                WHERE d.native_event_id = e.event_id
              );
        """)
        # Old watermark caches include files whose events were suppressed by a
        # broad gateway span. Replay them once, preserving all existing rows.
        migration = "request_gateway_dedupe_v1"
        applied = conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (?)", (migration,))
        if applied.rowcount:
            conn.execute("DELETE FROM file_state")
        applied = conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (?)", ("call_counts_v1",))
        if applied.rowcount:
            conn.execute("DELETE FROM file_state")
        # dsh used to leave the gateway's name as the provider. Their records are
        # immutable, so a replay would not rewrite it: fix the stored rows once.
        applied = conn.execute(
            "INSERT OR IGNORE INTO schema_migrations VALUES (?)",
            ("dsh_gateway_provider_v1",),
        )
        if applied.rowcount:
            for row in conn.execute(
                "SELECT event_id, model FROM usage_events "
                "WHERE adapter = 'dsh-sessions' AND provider = 'magpie'"
            ).fetchall():
                head = str(row["model"]).split("/", 1)[0]
                provider = "unknown"
                if head and head not in ("auto", "group"):
                    provider = dsh_provider(head)
                conn.execute(
                    "UPDATE usage_events SET provider = ? WHERE event_id = ?",
                    (provider, row["event_id"]),
                )
        # magpie and dsh used to keep magpie's "strata-4090" provider name while
        # the /metrics collector says "strata". Stored rows are immutable, so a
        # replay would not rename them: unify them once.
        applied = conn.execute(
            "INSERT OR IGNORE INTO schema_migrations VALUES (?)",
            ("strata_provider_v1",),
        )
        if applied.rowcount:
            conn.execute(
                "UPDATE usage_events SET provider = 'strata' WHERE provider = 'strata-4090'"
            )
        conn.commit()


def _row(event: UsageEvent) -> tuple:
    return (
        event.event_id,
        event.adapter,
        event.provider,
        event.model,
        event.ts_ms,
        event.input_tokens,
        event.output_tokens,
        event.cache_read,
        event.cache_write,
        event.reasoning,
        event.cost,
        event.currency,
        event.cost_mode,
        event.session_id,
        event.source_ref,
        event.gateway,
        event.agent,
        event.request_id,
        event.calls,
    )


def upsert_events(conn: sqlite3.Connection, events: Iterable[UsageEvent]) -> int:
    inserted = 0
    for event in events:
        before = conn.total_changes
        if event.aggregate or event.mutable:
            sql = (
                f"INSERT INTO usage_events ({_EVENT_COLUMNS}) VALUES ({_EVENT_VALUES}) "
                f"ON CONFLICT(event_id) DO UPDATE SET {_EVENT_UPDATE} "
                f"WHERE {_EVENT_CHANGED}"
            )
        else:
            sql = (
                f"INSERT INTO usage_events ({_EVENT_COLUMNS}) VALUES ({_EVENT_VALUES}) "
                "ON CONFLICT(event_id) DO UPDATE SET request_id=excluded.request_id "
                "WHERE excluded.request_id IS NOT NULL "
                "AND excluded.request_id IS NOT usage_events.request_id"
            )
        conn.execute(sql, _row(event))
        inserted += conn.total_changes - before
    conn.commit()
    return inserted


def insert_balances(conn: sqlite3.Connection, snapshots: Iterable[BalanceSnapshot]) -> int:
    rows = [
        (
            snap.provider,
            snap.ts_ms,
            snap.currency,
            snap.total,
            snap.granted,
            snap.topped_up,
            snap.raw_json,
            snap.kind,
            snap.note,
        )
        for snap in snapshots
    ]
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO balance_snapshots "
        "(provider, ts_ms, currency, total, granted, topped_up, raw_json, kind, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)


def file_unchanged(conn: sqlite3.Connection, path: Path, mtime_ms: int, size: int) -> bool:
    row = conn.execute(
        "SELECT mtime_ms, size FROM file_state WHERE path = ?", (str(path),)
    ).fetchone()
    return bool(row and row["mtime_ms"] == mtime_ms and row["size"] == size)


def mark_file(conn: sqlite3.Connection, path: Path, mtime_ms: int, size: int) -> None:
    conn.execute(
        "INSERT INTO file_state (path, mtime_ms, size, last_scan) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET mtime_ms=excluded.mtime_ms, "
        "size=excluded.size, last_scan=excluded.last_scan",
        (str(path), mtime_ms, size, int(time.time() * 1000)),
    )
    conn.commit()


def set_status(
    conn: sqlite3.Connection,
    adapter: str,
    kind: str,
    status: str,
    message: str = "",
    events: int = 0,
) -> None:
    now = int(time.time() * 1000)
    success = now if status == "ok" else None
    conn.execute(
        "INSERT INTO collector_status "
        "(adapter, kind, status, last_run_ms, last_success_ms, message, events) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(adapter) DO UPDATE SET kind=excluded.kind, status=excluded.status, "
        "last_run_ms=excluded.last_run_ms, "
        "last_success_ms=COALESCE(excluded.last_success_ms, collector_status.last_success_ms), "
        "message=excluded.message, events=excluded.events",
        (adapter, kind, status, now, success, message, events),
    )
    conn.commit()
