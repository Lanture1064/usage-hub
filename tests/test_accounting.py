from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, ingest, main
from app.accounting import gateway_matches, reconcile_gateway
from app.adapters.base import UsageEvent
from app.adapters.commandcode import CommandCodeAdapter
from app.adapters.dsh_sessions import events_from_lines
from app.adapters.fireworks import events_from_payload
from app.adapters.magpie import MagpieAdapter
from app.adapters.opencode import OpenCodeAdapter


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / 'usage.db'
    monkeypatch.setattr(config, 'DB_PATH', path)
    monkeypatch.setattr(config, 'USAGE_API_TOKEN', '')
    db.init_db()
    return path


def event(name='native', **kwargs):
    fields = dict(event_id=name, adapter='commandcode', provider='commandcode',
                  model='m', ts_ms=100_000, input_tokens=100, output_tokens=20)
    fields.update(kwargs)
    return UsageEvent(**fields)


def gateway(**kwargs):
    fields = dict(adapter='magpie', gateway='magpie', agent='commandcode')
    fields.update(kwargs)
    return event('gateway', **fields)


def totals(conn):
    return main._summary(conn, 0, 2**62)['totals']


@pytest.mark.parametrize('gateway_first', [True, False])
def test_late_records_reconcile_in_either_order(database, gateway_first):
    native = event()
    routed = gateway(ts_ms=100_500)
    with db.connect() as conn:
        first, second = (routed, native) if gateway_first else (native, routed)
        db.upsert_events(conn, [first])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        db.upsert_events(conn, [second])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        assert totals(conn)['tokens']['total'] == 120
        assert conn.execute('SELECT COUNT(*) FROM usage_events').fetchone()[0] == 2
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1


def test_gateway_gap_and_immediate_direct_call_survive(database):
    with db.connect() as conn:
        db.upsert_events(conn, [gateway(), gateway(event_id='later', ts_ms=300_000),
                               event('gap', ts_ms=200_000), event('direct', ts_ms=310_000)])
        reconcile_gateway(conn)
        assert gateway_matches(conn) == []
        assert totals(conn)['calls'] == 4


def test_response_id_matches_across_latency_and_model_swap(database):
    with db.connect() as conn:
        db.upsert_events(conn, [event(request_id='resp_1', model='requested'),
                               gateway(request_id='resp_1', model='served', ts_ms=900_000)])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        assert conn.execute('SELECT model FROM accounted_usage_events').fetchone()[0] == 'served'


@pytest.mark.parametrize('overrides', [
    {'request_id': 'different'}, {'session_id': 'different'},
    {'input_tokens': 101}, {'agent': 'codex'}, {'ts_ms': 110_000},
    {'provider': 'different'},
])
def test_similar_but_different_requests_are_not_suppressed(database, overrides):
    with db.connect() as conn:
        db.upsert_events(conn, [event(request_id='response', session_id='session'),
                               gateway(**dict({'session_id': 'session'}, **overrides))])
        assert gateway_matches(conn) == []


def test_ambiguous_fingerprint_and_remote_ledger_are_not_suppressed(database):
    with db.connect() as conn:
        db.upsert_events(conn, [event(), event('other'), gateway(),
                               event('remote', adapter='dsh-remote-ledger')])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 4


def test_ingestion_restores_gap_and_reconciles_late_gateway(database, tmp_path, monkeypatch):
    projects = tmp_path / 'projects' / 'project'
    projects.mkdir(parents=True)
    path = projects / 'sess.jsonl'
    stamp = '2026-11-01T10:00:00Z'
    path.write_text(json.dumps({'id': 'message', 'timestamp': stamp, 'model': 'm',
                               'usage': {'inputTokens': 100, 'outputTokens': 20}}) + '\n')
    routed_path = tmp_path / 'gateway.jsonl'
    monkeypatch.setattr(ingest, 'log_adapters', lambda: [CommandCodeAdapter(projects.parent), MagpieAdapter(routed_path)])
    ingest.run_usage()
    routed_path.write_text(json.dumps({'route_id': 1, 't': stamp, 'model': 'm', 'agent': 'commandcode',
                                      'provider': 'commandcode', 'in': 100, 'out': 20}) + '\n')
    ingest.run_usage()
    with db.connect() as conn:
        assert totals(conn)['calls'] == 1
        assert conn.execute('SELECT COUNT(*) FROM usage_events').fetchone()[0] == 2
        # Simulate a legacy file watermark that suppressed otherwise valid events.
        conn.execute('DELETE FROM schema_migrations')
        conn.execute('INSERT OR REPLACE INTO gateway_bounds VALUES (?, ?, ?)',
                     ('commandcode', 0, 2**62))
    # A call within the historical broad bounds must be replayed and retained.
    extra = {'id': 'direct', 'timestamp': '2026-11-01T10:30:00Z', 'model': 'm',
             'usage': {'inputTokens': 100, 'outputTokens': 20}}
    with path.open('a') as handle:
        handle.write(json.dumps(extra) + '\n')
    stat = path.stat()
    with db.connect() as conn:
        db.mark_file(conn, path, stat.st_mtime_ns // 1_000_000, stat.st_size)
    ingest.run_usage()
    with db.connect() as conn:
        assert totals(conn)['calls'] == 2
        assert conn.execute('SELECT COUNT(*) FROM usage_events').fetchone()[0] == 3
    # The migration only invalidates watermarks once.
    assert ingest.run_usage()['commandcode']['files'] == 0


def test_one_response_copied_into_forked_sessions_counts_once(database):
    """A fork keeps its history, so the same response lands in several files.

    dsh records the gateway's name as the provider, so without collapsing the
    copies the gateway row loses its 1:1 partner and the copies stay counted.
    """
    copies = [
        event(event_id=f'fork-{i}', request_id='resp_fork',
              session_id=f'session-{i}', provider='magpie',
              model='auto/deepseek-v4.1-flash', ts_ms=100_000)
        for i in range(3)
    ]
    with db.connect() as conn:
        db.upsert_events(conn, copies + [
            gateway(request_id='resp_fork', provider='commandcode',
                    model='deepseek/deepseek-v4.1-flash-fast'),
        ])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        assert totals(conn)['tokens']['total'] == 120
        rows = conn.execute(
            'SELECT provider FROM accounted_usage_events').fetchall()
        assert [row['provider'] for row in rows] == ['commandcode']


def test_forked_copies_still_count_once_when_the_gateway_row_is_absent(database):
    """Duplicates are the same request whether or not a gateway row backs them."""
    copies = [
        event(event_id=f'orphan-{i}', request_id='resp_orphan',
              session_id=f'session-{i}', provider='commandcode', ts_ms=100_000)
        for i in range(3)
    ]
    with db.connect() as conn:
        db.upsert_events(conn, copies)
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        assert totals(conn)['tokens']['total'] == 120


def test_stored_dsh_gateway_provider_is_corrected_in_place(database):
    stale = event(event_id='stale', adapter='dsh-sessions', provider='magpie',
                  model='commandcode-plan/deepseek/deepseek-v4.1-flash')
    unroutable = event(event_id='unroutable', adapter='dsh-sessions',
                       provider='magpie', model='auto/deepseek-v4.1-flash')
    with db.connect() as conn:
        db.upsert_events(conn, [stale, unroutable])
        conn.execute('DELETE FROM schema_migrations')
    db.init_db()
    with db.connect() as conn:
        providers = dict(conn.execute(
            'SELECT event_id, provider FROM usage_events').fetchall())
        assert providers == {'stale': 'commandcode', 'unroutable': 'unknown'}


def test_gateway_row_names_the_vendor_a_routing_group_hides(database):
    """A client logs group/auto-…; only the gateway row knows who served it."""
    native = event(adapter='dsh-sessions', provider='unknown',
                   model='auto/deepseek-v4.1-flash', request_id='resp_group')
    with db.connect() as conn:
        db.upsert_events(conn, [native, gateway(request_id='resp_group',
                                                provider='commandcode', agent='dsh')])
        reconcile_gateway(conn)
        providers = [row['provider'] for row in conn.execute(
            'SELECT provider FROM accounted_usage_events')]
        assert providers == ['commandcode']
        assert totals(conn)['calls'] == 1


def test_gateway_row_does_not_rename_a_known_vendor(database):
    native = event(adapter='dsh-sessions', provider='deepseek',
                   request_id='resp_known')
    with db.connect() as conn:
        db.upsert_events(conn, [native, gateway(request_id='resp_known',
                                                provider='commandcode', agent='dsh')])
        reconcile_gateway(conn)
        stored = conn.execute(
            'SELECT provider FROM usage_events WHERE gateway = ?', ('native',)
        ).fetchone()[0]
        assert stored == 'deepseek'


def test_dsh_and_gateway_extract_same_response_id(tmp_path):
    path = tmp_path / 'gateway.jsonl'
    path.write_text(json.dumps({'route_id': 1, 't': '2026-11-01T10:00:00Z', 'response_id': 'resp_1',
                               'session': 'short', 'native_session': 'full'}) + '\n')
    routed = next(MagpieAdapter(path).parse_file(path))
    line = json.dumps({'type': 'assistant/message', 'time': 100_000,
                       'data': {'usage': {}, 'message': {'id': 'local-id', 'source': {
                           'replayState': {'response': {'responseId': 'resp_1'}}}}}})
    native = next(events_from_lines([line], 'full', 'file'))
    assert native.request_id == routed.request_id == 'resp_1'
    assert routed.session_id == 'full'


def test_fireworks_billing_is_retained_but_not_added_to_any_usage_total(database, monkeypatch):
    billed = list(events_from_payload({'serverlessCosts': [{
        'modelName': 'm', 'startTime': '2026-11-01T10:00:00Z',
        'promptTokens': 100, 'completionTokens': 20, 'costNanoUsd': 1000,
    }]}, 'account'))
    call = event(adapter='dsh-sessions', provider='fireworks', ts_ms=billed[0].ts_ms)
    with db.connect() as conn:
        db.upsert_events(conn, billed + [call])
        assert totals(conn)['calls'] == 1
        assert totals(conn)['tokens']['total'] == 120
        assert conn.execute('SELECT COUNT(*) FROM usage_events').fetchone()[0] == 2
    monkeypatch.setattr(main, '_range', lambda *args, **kwargs: (0, 2**62, 'from', 'to'))
    monkeypatch.setattr(main, '_month_bounds', lambda: (0, 2**62))
    monkeypatch.setattr(config, 'PLANS', {'fireworks': {'monthly_tokens': 1000}})
    client = TestClient(main.app)
    assert client.get('/v1/summary').json()['totals']['tokens']['total'] == 120
    for group in ('day', 'provider', 'model', 'gateway', 'agent'):
        rows = client.get('/v1/usage', params={'group_by': group}).json()['rows']
        assert sum(row['tokens']['total'] for row in rows) == 120
    assert client.get('/v1/balances').json()['plans']['fireworks']['used_tokens_month'] == 120
    assert len(client.get('/v1/events').json()['events']) == 2


def test_opencode_message_updates_tokens_cost_and_metadata(database, tmp_path, monkeypatch):
    folder = tmp_path / 'ses_a'
    folder.mkdir()
    path = folder / 'msg_a.json'
    record = {'id': 'msg_a', 'sessionID': 'ses_a', 'role': 'assistant',
              'time': {'created': 100_000}, 'providerID': 'zhipuai-coding-plan',
              'modelID': 'unknown', 'tokens': {'input': 0, 'output': 0}}
    path.write_text(json.dumps(record))
    monkeypatch.setattr(ingest, 'log_adapters', lambda: [OpenCodeAdapter(tmp_path)])
    ingest.run_usage()
    record.update({'modelID': 'glm', 'cost': 0.25, 'tokens': {'input': 100, 'output': 20,
                   'cache': {'read': 30, 'write': 4}, 'reasoning': 5}})
    path.write_text(json.dumps(record))
    ingest.run_usage()
    with db.connect() as conn:
        assert totals(conn)['tokens']['total'] == 154
        row = conn.execute('SELECT * FROM usage_events').fetchone()
        assert row['model'] == 'glm'
        assert row['cost'] == 0.25
        assert row['reasoning'] == 5
        assert conn.execute('SELECT COUNT(*) FROM usage_events').fetchone()[0] == 1
    assert ingest.run_usage(force=True)['opencode']['inserted'] == 0


def test_immutable_events_can_backfill_response_id_without_changing_usage(database):
    with db.connect() as conn:
        original = event()
        db.upsert_events(conn, [original])
        db.upsert_events(conn, [replace(original, request_id='resp', input_tokens=999)])
        row = conn.execute('SELECT * FROM usage_events').fetchone()
        assert row['input_tokens'] == 100
        assert row['request_id'] == 'resp'


def test_commandcode_routed_prompt_total_is_normalized_for_matching(database):
    with db.connect() as conn:
        db.upsert_events(conn, [
            event(model='magpie/commandcode-plan/deepseek/m', input_tokens=1100, cache_read=1000,
                  ts_ms=140_000),
            gateway(model='deepseek/m', input_tokens=100, cache_read=1000),
        ])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        assert totals(conn)['tokens']['total'] == 1120


def test_changing_a_mutable_message_recomputes_matches(database):
    with db.connect() as conn:
        native = event(adapter='opencode', mutable=True)
        db.upsert_events(conn, [native, gateway(agent='opencode')])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
        db.upsert_events(conn, [replace(native, output_tokens=21)])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 2


def test_gateway_log_rotation_does_not_reintroduce_matched_native(database, tmp_path, monkeypatch):
    native = event()
    with db.connect() as conn:
        db.upsert_events(conn, [native, gateway()])
        reconcile_gateway(conn)
        assert totals(conn)['calls'] == 1
    missing_path = tmp_path / 'rotated.jsonl'
    monkeypatch.setattr(ingest, 'log_adapters', lambda: [MagpieAdapter(missing_path)])
    ingest.run_usage()
    with db.connect() as conn:
        assert totals(conn)['calls'] == 1
