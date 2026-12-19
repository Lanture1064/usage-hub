from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import config, db, ingest, main
from app.adapters.base import UsageEvent, as_call_count
from app.adapters.dsh_ledger import DshLedgerAdapter
from app.adapters.dsh_remote_ledger import DshRemoteLedgerAdapter
from app.adapters.fireworks import events_from_payload


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / 'usage.db'
    monkeypatch.setattr(config, 'DB_PATH', path)
    monkeypatch.setattr(config, 'USAGE_API_TOKEN', '')
    monkeypatch.setattr(config, 'ALLOW_UNAUTHENTICATED', True)
    monkeypatch.setattr(main, '_range', lambda *args, **kwargs: (0, 2**62, 'from', 'to'))
    db.init_db()
    return path


def ledger_file(tmp_path, **overrides):
    entry = {'inputTokens': 100, 'outputTokens': 20, 'calls': 12}
    entry.update(overrides)
    path = tmp_path / 'ledger.json'
    path.write_text(json.dumps({'days': {'2026-11-01': {'deepseek': {'m': entry}}}}))
    return path


def test_ledger_count_and_count_only_updates_across_every_api_group(database, tmp_path):
    path = ledger_file(tmp_path)
    adapter = DshLedgerAdapter(path)
    with db.connect() as conn:
        db.upsert_events(conn, adapter.parse_file(path))
        # Same tokens, growing call count: count changes must trigger an upsert.
        ledger_file(tmp_path, calls=15)
        assert db.upsert_events(conn, adapter.parse_file(path)) == 1
        assert db.upsert_events(conn, adapter.parse_file(path)) == 0
        summary = main._summary(conn, 0, 2**62)
        assert summary['totals']['calls'] == 15
        assert summary['totals']['tokens']['total'] == 120
        assert summary['by_provider'][0]['calls'] == 15
        assert summary['by_gateway'][0]['calls'] == 15
    client = TestClient(main.app)
    assert client.get('/v1/summary').json()['totals']['calls'] == 15
    for group in ('day', 'provider', 'model', 'gateway', 'agent'):
        rows = client.get('/v1/usage', params={'group_by': group}).json()['rows']
        assert rows[0]['calls'] == 15
        assert rows[0]['known_calls'] == 15
        assert rows[0]['unknown_call_rows'] == 0
    assert client.get('/v1/events').json()['events'][0]['calls'] == 15


def test_unknown_aggregate_preserves_known_subtotal_and_tokens(database, tmp_path):
    path = ledger_file(tmp_path, calls=None)
    with db.connect() as conn:
        db.upsert_events(conn, DshLedgerAdapter(path).parse_file(path))
        unknown = main._summary(conn, 0, 2**62)['totals']
        assert unknown['calls'] is None
        assert unknown['known_calls'] == 0
        single = UsageEvent(event_id='single', adapter='dsh-sessions', provider='deepseek',
                            model='m', ts_ms=100_000, input_tokens=10)
        db.upsert_events(conn, [single])
        mixed = main._summary(conn, 0, 2**62)['totals']
        assert mixed['calls'] is None
        assert mixed['known_calls'] == 1
        assert mixed['unknown_call_rows'] == 1
        assert mixed['tokens']['total'] == 130
    client = TestClient(main.app)
    row = client.get('/v1/usage?group_by=provider').json()['rows'][0]
    assert row['calls'] is None
    assert row['known_calls'] == 1
    assert row['unknown_call_rows'] == 1


def test_remote_ledger_inherits_call_count(database, tmp_path):
    path = ledger_file(tmp_path)
    remote = DshRemoteLedgerAdapter(ssh_target='test-host', remote_path='/ledger.json', cache=path)
    with db.connect() as conn:
        db.upsert_events(conn, remote.parse_file(path))
        summary = main._summary(conn, 0, 2**62)
        assert summary['totals']['calls'] == 12
        assert conn.execute('SELECT adapter FROM usage_events').fetchone()[0] == 'dsh-remote-ledger'


@pytest.mark.parametrize('raw,expected', [(12, 12), ('12', 12), (12.0, 12), (0, 0),
                                          (None, None), ('bad', None), (-1, None),
                                          (1.5, None), (True, None)])
def test_aggregate_count_validation(raw, expected):
    assert as_call_count(raw) == expected


def test_legacy_counts_migrate_as_unknown_then_replay_without_manual_force(tmp_path, monkeypatch):
    path = tmp_path / 'legacy.db'
    legacy_schema = db.SCHEMA.replace(',\n  calls         INTEGER DEFAULT 1 CHECK(calls IS NULL OR calls >= 0)', '')
    conn = sqlite3.connect(path)
    conn.executescript(legacy_schema)
    conn.executemany('INSERT INTO usage_events (event_id,adapter,provider,model,ts_ms) VALUES (?,?,?,?,?)', [
        ('aggregate', 'dsh-remote-ledger', 'deepseek', 'm', 1),
        ('billing', 'fireworks', 'fireworks', 'm', 1),
        ('request', 'codex', 'codex', 'm', 1),
    ])
    ledger = ledger_file(tmp_path)
    stat = ledger.stat()
    conn.execute('INSERT INTO file_state VALUES (?,?,?,?)', (str(ledger), stat.st_mtime_ns // 1_000_000, stat.st_size, 1))
    conn.executescript("CREATE TABLE schema_migrations (name TEXT PRIMARY KEY); INSERT INTO schema_migrations VALUES ('request_gateway_dedupe_v1');")
    conn.close()
    monkeypatch.setattr(config, 'DB_PATH', path)
    db.init_db()
    with db.connect() as conn:
        counts = dict(conn.execute('SELECT event_id,calls FROM usage_events'))
        assert counts == {'aggregate': None, 'billing': None, 'request': 1}
        assert conn.execute('SELECT COUNT(*) FROM file_state').fetchone()[0] == 0
    monkeypatch.setattr(ingest, 'log_adapters', lambda: [DshLedgerAdapter(ledger)])
    assert ingest.run_usage()['dsh-ledger']['files'] == 1
    with db.connect() as conn:
        assert conn.execute("SELECT calls FROM usage_events WHERE adapter='dsh-ledger'").fetchone()[0] == 12
    assert ingest.run_usage()['dsh-ledger']['files'] == 0


def test_unknown_billing_does_not_make_known_usage_unknown(database):
    billed = list(events_from_payload({'serverlessCosts': [{
        'modelName': 'm', 'startTime': '2026-11-01T10:00:00Z',
        'promptTokens': 100, 'completionTokens': 20,
    }]}, 'account'))
    assert billed[0].calls is None
    with db.connect() as conn:
        single = UsageEvent(event_id='single', adapter='dsh-sessions', provider='fireworks', model='m', ts_ms=1)
        db.upsert_events(conn, billed + [single])
        assert main._summary(conn, 0, 2**62)['totals']['calls'] == 1
