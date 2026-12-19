from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from app import db
from app.adapters.astrbot import AstrBotAdapter
from app.adapters.base import BalanceSnapshot, UsageEvent
from app.adapters.codex_quota import (
    CodexQuotaAdapter,
    latest_rate_limits,
    windows_from_rate_limits,
)
from app.adapters.codex import CodexAdapter
from app.adapters.commandcode import CommandCodeAdapter
from app.adapters.commandcode_quota import build_quota_snapshot
from app.adapters.dsh_ledger import DshLedgerAdapter
from app.adapters.dsh_pricing import BEIJING, deepseek_model_spend
from app.adapters.dsh_sessions import events_from_lines as dsh_events
from app.adapters.fireworks import events_from_payload
from app.adapters.kimi import KimiAdapter
from app.adapters.kimi_quota import windows_from_payload as kimi_windows
from app.adapters.magpie import MagpieAdapter, agent_windows, map_provider
from app.adapters.magpie_quota import history_lines
from app.adapters.opencode import OpenCodeAdapter
from app.adapters.zhipu_quota import windows_from_payload as zhipu_windows


def test_commandcode_parser(tmp_path: Path) -> None:
    root = tmp_path / "projects" / "proj"
    root.mkdir(parents=True)
    line = {
        "type": "message",
        "id": "msg-1",
        "timestamp": "2026-10-19T11:42:47.298Z",
        "message": {"role": "assistant"},
        "model": "deepseek/deepseek-v4.1-flash",
        "usage": {
            "inputTokens": 100,
            "outputTokens": 20,
            "cacheReadTokens": 30,
            "cacheWriteTokens": 0,
            "costUsd": 0.0012,
        },
    }
    (root / "sess.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    (root / "sess.checkpoints.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")

    adapter = CommandCodeAdapter(root=tmp_path / "projects")
    events = list(adapter.parse_file(root / "sess.jsonl"))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "commandcode"
    assert event.model == "deepseek/deepseek-v4.1-flash"
    assert event.input_tokens == 100
    assert event.output_tokens == 20
    assert event.cache_read == 30
    assert event.cost == 0.0012
    assert event.cost_mode == "reported"
    assert [path.name for path in adapter.files()] == ["sess.jsonl"]


def test_kimi_parser(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "wd_x" / "session_abc" / "agents" / "main" / "wire.jsonl"
    path.parent.mkdir(parents=True)
    line = {
        "type": "usage.record",
        "model": "kimi-code/kimi-for-coding",
        "usage": {
            "inputOther": 1008,
            "output": 159,
            "inputCacheRead": 18944,
            "inputCacheCreation": 12,
        },
        "time": 1791892085401,
    }
    path.write_text(json.dumps(line) + "\n", encoding="utf-8")

    adapter = KimiAdapter(root=tmp_path / "sessions")
    events = list(adapter.parse_file(path))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "kimi"
    assert event.model == "kimi-for-coding"
    assert event.input_tokens == 1008
    assert event.cache_read == 18944
    assert event.cache_write == 12
    assert event.cost_mode == "included"
    assert event.session_id == "session_abc"
    assert event.ts_ms == 1791892085401


def test_opencode_parser(tmp_path: Path) -> None:
    path = tmp_path / "ses_abc" / "msg_1.json"
    path.parent.mkdir(parents=True)
    record = {
        "id": "msg_1",
        "sessionID": "ses_abc",
        "role": "assistant",
        "time": {"created": 1772017371875},
        "modelID": "glm-4.7",
        "providerID": "zhipuai-coding-plan",
        "cost": 0,
        "tokens": {
            "input": 10468,
            "output": 122,
            "reasoning": 79,
            "cache": {"read": 42, "write": 0},
        },
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    (path.parent / "msg_2.json").write_text(
        json.dumps({**record, "id": "msg_2", "role": "user"}), encoding="utf-8"
    )

    adapter = OpenCodeAdapter(root=tmp_path)
    events = list(adapter.parse_file(path))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "zhipu"
    assert event.model == "glm-4.7"
    assert event.input_tokens == 10468
    assert event.reasoning == 79
    assert event.cache_read == 42
    assert event.cost_mode == "included"
    assert len(list(adapter.files())) == 2


def test_dsh_ledger_parser(tmp_path: Path) -> None:
    path = tmp_path / "usage-ledger.json"
    path.write_text(
        json.dumps(
            {
                "days": {
                    "2026-10-17": {
                        "deepseek-official": {
                            "deepseek-flash": {
                                "inputTokens": 20122,
                                "outputTokens": 10459,
                                "cacheReadTokens": 1495424,
                                "cacheWriteTokens": 0,
                                "reasoningTokens": 0,
                                "calls": 12,
                                "cost": 0.091868,
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    events = list(DshLedgerAdapter(path=path).parse_file(path))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "deepseek"
    assert event.cost == 0.091868
    assert event.currency == "CNY"
    assert event.aggregate is True
    expected = int(datetime(2026, 10, 17, 12).timestamp() * 1000)
    assert event.ts_ms == expected


def test_codex_parser(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "2026" / "10" / "18" / "rollout-x.jsonl"
    path.parent.mkdir(parents=True)
    lines = [
        {
            "timestamp": "2026-10-18T10:18:00.507Z",
            "type": "session_meta",
            "payload": {"session_id": "codex-session-1"},
        },
        {
            "timestamp": "2026-10-18T10:18:01.551Z",
            "type": "turn_context",
            "payload": {"model": "gpt-6.1-sol"},
        },
        {
            "timestamp": "2026-10-18T10:20:49.658Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 14281,
                        "cached_input_tokens": 12160,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 2006,
                        "reasoning_output_tokens": 331,
                        "total_tokens": 16287,
                    }
                },
            },
        },
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")

    events = list(CodexAdapter(root=tmp_path / "sessions").parse_file(path))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "codex"
    assert event.model == "gpt-6.1-sol"
    assert event.input_tokens == 2121
    assert event.cache_read == 12160
    assert event.output_tokens == 2006
    assert event.reasoning == 331
    assert event.input_tokens + event.cache_read + event.output_tokens == 16287
    assert event.cost_mode == "included"
    assert event.session_id == "codex-session-1"


def test_commandcode_quota_snapshot() -> None:
    payload = {
        "whoami": {"user": {"userName": "u"}},
        "credits": {
            "credits": {
                "monthlyCredits": 66.697079746,
                "purchasedCredits": 0,
                "freeCredits": 0,
            },
            "windowLimits": {
                "fiveHour": {"used": 0.876624479, "cap": 14, "exceeded": False},
                "weekly": {"used": 2.186677359, "cap": 35, "exceeded": False},
            },
        },
        "subscription": {
            "data": {
                "planId": "individual-goat",
                "currentPeriodStart": "2026-09-20T06:04:39.000Z",
                "currentPeriodEnd": "2026-10-20T06:04:39.000Z",
            }
        },
        "usage": {"totalCost": 3.185, "totalCount": 1271},
    }
    snapshot = build_quota_snapshot(payload, 123456, 70)
    assert snapshot.kind == "quota"
    assert snapshot.provider == "commandcode"
    assert snapshot.total == 66.697079746
    assert snapshot.currency == "USD"
    assert "GOAT" in snapshot.note
    raw = json.loads(snapshot.raw_json)
    assert raw["plan_id"] == "individual-goat"
    assert raw["monthly_cap"] == 70


def test_fireworks_usage_mapping() -> None:
    payload = {
        "serverlessCosts": [
            {
                "modelName": "accounts/fireworks/models/deepseek-v4p1-flash",
                "promptTokens": "31",
                "cachedPromptTokens": "10",
                "uncachedPromptTokens": "21",
                "completionTokens": "5",
                "costNanoUsd": 1500,
                "startTime": "2026-10-19T00:00:00Z",
                "usageType": "TEXT_COMPLETION_INFERENCE_USAGE",
            }
        ]
    }
    events = list(events_from_payload(payload, "acct"))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "fireworks"
    assert event.model == "deepseek-v4p1-flash"
    assert event.input_tokens == 21
    assert event.cache_read == 10
    assert event.output_tokens == 5
    assert event.cost == 0.0000015
    assert event.cost_mode == "reported"
    assert event.aggregate is True


def test_zhipu_quota_windows() -> None:
    payload = {
        "code": 200,
        "data": {
            "limits": [
                {
                    "type": "TIME_LIMIT",
                    "unit": 5,
                    "number": 1,
                    "usage": 1000,
                    "currentValue": 0,
                    "remaining": 1000,
                    "percentage": 0,
                    "nextResetTime": 1794624244998,
                },
                {
                    "type": "TOKENS_LIMIT",
                    "unit": 3,
                    "number": 5,
                    "percentage": 1,
                    "nextResetTime": 1792419785982,
                },
                {
                    "type": "TOKENS_LIMIT",
                    "unit": 6,
                    "number": 1,
                    "percentage": 1,
                    "nextResetTime": 1792896244984,
                },
            ],
            "level": "pro",
        },
        "success": True,
    }
    windows = zhipu_windows(payload)
    assert [window["label"] for window in windows] == ["本月 MCP", "5 小时", "本周"]
    assert windows[1]["used_pct"] == 1
    assert windows[1]["remaining_pct"] == 99
    assert windows[0]["limit"] == 1000


def test_kimi_quota_windows() -> None:
    payload = {
        "usage": {
            "limit": "100",
            "used": "10",
            "remaining": "90",
            "resetTime": "2026-10-20T12:49:43.907598Z",
        },
        "limits": [
            {
                "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                "detail": {
                    "limit": "100",
                    "remaining": "100",
                    "resetTime": "2026-10-19T16:49:43.907598Z",
                },
            }
        ],
    }
    windows = kimi_windows(payload)
    assert [window["label"] for window in windows] == ["周配额", "5 小时"]
    weekly = windows[0]
    assert weekly["used"] == "10"
    assert weekly["limit"] == "100"
    assert weekly["remaining"] == "90"
    assert windows[1]["used"] == 0.0
    assert windows[1]["reset_at_ms"] is not None


def test_balance_snapshot_kind(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    db.init_db(db_path)
    with db.connect(db_path) as conn:
        db.insert_balances(
            conn,
            [
                BalanceSnapshot(
                    provider="commandcode",
                    ts_ms=1,
                    currency="USD",
                    total=66.7,
                    granted=0,
                    topped_up=0,
                    raw_json="{}",
                    kind="quota",
                    note="GOAT",
                )
            ],
        )
        row = conn.execute("SELECT kind, note, total FROM balance_snapshots").fetchone()
        assert row["kind"] == "quota"
        assert row["note"] == "GOAT"
        assert row["total"] == 66.7


def _bj_ms(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=BEIJING).timestamp() * 1000)


def test_deepseek_pricing_periods() -> None:
    tokens = (1_000_000, 0, 0, 1_000_000)
    assert deepseek_model_spend("deepseek-flash", *tokens, _bj_ms(2026, 10, 19, 10)) == 10.0
    assert deepseek_model_spend("deepseek-flash", *tokens, _bj_ms(2026, 10, 19, 13)) == 5.0
    assert deepseek_model_spend("deepseek-flash", *tokens, _bj_ms(2026, 10, 1, 10)) == 5.0
    assert deepseek_model_spend("deepseek-flash", *tokens, _bj_ms(2026, 10, 17, 10)) == 5.0


def test_deepseek_pricing_ledger_sample() -> None:
    cost = deepseek_model_spend(
        "deepseek-flash", 20122, 1495424, 0, 10459, _bj_ms(2026, 10, 17, 12)
    )
    assert cost == 0.091866


def test_dsh_session_events() -> None:
    line = {
        "type": "assistant/message",
        "seq": 19,
        "time": _bj_ms(2026, 10, 18, 18, 10),
        "data": {
            "message": {
                "id": "msg-1",
                "source": {"provider": "deepseek-official", "model": "deepseek-flash"},
            },
            "usage": {
                "inputTokens": 579,
                "outputTokens": 285,
                "cacheReadTokens": 6016,
                "cacheWriteTokens": 0,
                "totalTokens": 6880,
            },
        },
    }
    events = list(dsh_events([json.dumps(line)], "session-1", "fixture"))
    assert len(events) == 1
    event = events[0]
    assert event.provider == "deepseek"
    assert event.model == "deepseek-flash"
    assert event.input_tokens == 579
    assert event.output_tokens == 285
    assert event.cache_read == 6016
    assert event.cost == 0.001839
    assert event.currency == "CNY"
    assert event.cost_mode == "computed"
    assert event.session_id == "session-1"

    other = dict(line)
    other["data"] = {
        **line["data"],
        "message": {
            "id": "msg-2",
            "source": {"provider": "moonshotai", "model": "kimi-k2.7"},
        },
    }
    other_event = list(dsh_events([json.dumps(other)], "session-1", "fixture"))[0]
    assert other_event.provider == "kimi"
    assert other_event.cost is None
    assert other_event.cost_mode == "unknown"


def test_dedupe_and_aggregate_upsert(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    db.init_db(db_path)
    ledger = _write_ledger(tmp_path, cost=0.1)
    with db.connect(db_path) as conn:
        events = list(DshLedgerAdapter(path=ledger).parse_file(ledger))
        assert db.upsert_events(conn, events) == 1
        assert db.upsert_events(conn, events) == 0

        ledger = _write_ledger(tmp_path, cost=0.2)
        updated = list(DshLedgerAdapter(path=ledger).parse_file(ledger))
        db.upsert_events(conn, updated)
        cost = conn.execute("SELECT cost FROM usage_events").fetchone()[0]
        assert cost == 0.2


def _write_ledger(tmp_path: Path, cost: float) -> Path:
    path = tmp_path / "ledger.json"
    path.write_text(
        json.dumps(
            {
                "days": {
                    "2026-10-18": {
                        "deepseek-official": {
                            "deepseek-flash": {
                                "inputTokens": 100,
                                "outputTokens": 10,
                                "cost": cost,
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def test_dsh_remote_ledger_prefixes_event_ids(tmp_path: Path) -> None:
    from app.adapters.dsh_remote_ledger import DshRemoteLedgerAdapter

    cache = _write_ledger(tmp_path, cost=0.1)
    adapter = DshRemoteLedgerAdapter(ssh_target="", remote_path="", cache=cache)
    events = list(adapter.parse_file(cache))
    assert events
    for event in events:
        assert event.event_id.startswith("dsh-remote:")
        assert event.adapter == "dsh-remote-ledger"
        assert event.source_ref.startswith("ssh://")


def test_dsh_remote_ledger_skips_when_unconfigured(tmp_path: Path) -> None:
    from app.adapters.dsh_remote_ledger import DshRemoteLedgerAdapter

    adapter = DshRemoteLedgerAdapter(ssh_target="", remote_path="", cache=tmp_path / "c.json")
    assert list(adapter.files()) == []


def test_strata_metrics_parser() -> None:
    from app.adapters.strata import events_from_metrics

    payload = {
        "engine": {"model": "qwen3.8-flash-next"},
        "requests": [
            {
                "id": "abc123",
                "time": 1793976888.735,
                "prompt_tokens": 73,
                "prompt_read": 5,
                "reused": 68,
                "output_tokens": 484,
            },
            {"id": "def456", "time": 1793976880.87, "prompt_tokens": 73, "reused": 0, "output_tokens": 100},
            {"id": "", "time": 1.0},
            "bad-row",
        ],
    }
    events = list(events_from_metrics(payload, "127.0.0.1:8081"))
    assert len(events) == 2
    first = events[0]
    assert first.provider == "strata"
    assert first.model == "qwen3.8-flash-next"
    assert first.ts_ms == 1793976888735
    assert first.input_tokens == 5
    assert first.cache_read == 68
    assert first.output_tokens == 484
    assert first.cost is None and first.currency is None
    second = events[1]
    assert second.input_tokens == 73 and second.cache_read == 0


def test_astrbot_parser(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "data_v4.db"
    (data_dir / "cmd_config.json").write_text(
        json.dumps(
            {"provider": [{"id": "deepseek-flash", "provider_source_id": "deepseek"}]}
        ),
        encoding="utf-8-sig",
    )
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE provider_stats (id INTEGER PRIMARY KEY, start_time REAL, "
        "end_time REAL, provider_id TEXT, provider_model TEXT, status TEXT, "
        "token_input_other INTEGER, token_input_cached INTEGER, token_output INTEGER, "
        "umo TEXT, conversation_id TEXT)"
    )
    conn.execute(
        "INSERT INTO provider_stats VALUES (1, 1792500000.0, 1792500005.0, "
        "'deepseek-flash', 'deepseek-flash', 'completed', 1000, 2000, 50, 'umo', 'conv-1')"
    )
    conn.execute(
        "INSERT INTO provider_stats VALUES (2, 1792500000.0, 1792500005.0, "
        "'deepseek-flash', 'deepseek-flash', 'completed', 0, 0, 0, 'umo', 'conv-1')"
    )
    conn.commit()
    conn.close()

    adapter = AstrBotAdapter(db=db_path)
    events = list(adapter.parse_file(db_path))
    assert len(events) == 1
    event = events[0]
    assert event.adapter == "astrbot"
    assert event.provider == "deepseek"
    assert event.model == "deepseek-flash"
    assert event.input_tokens == 1000
    assert event.cache_read == 2000
    assert event.output_tokens == 50
    assert event.cost == deepseek_model_spend(
        "deepseek-flash", 1000, 2000, 0, 50, event.ts_ms
    )
    assert event.cost_mode == "computed"
    assert event.currency == "CNY"
    assert event.session_id == "conv-1"
    assert [path.name for path in adapter.files()] == ["data_v4.db"]


def test_codex_quota_windows_and_stale_reset() -> None:
    now_s = 1792760000
    payload = {
        "limit_id": "codex",
        "primary": {"used_percent": 25.0, "window_minutes": 300, "resets_at": now_s + 3600},
        "secondary": {"used_percent": 40.0, "window_minutes": 10080, "resets_at": now_s + 86400},
    }
    windows = windows_from_rate_limits(payload, now_s * 1000)
    assert [w["label"] for w in windows] == ["5 小时", "本周"]
    assert windows[0]["used_pct"] == 25.0
    assert windows[0]["remaining_pct"] == 75.0
    assert windows[0]["reset_at_ms"] == (now_s + 3600) * 1000
    assert windows[0]["stale"] is False

    stale = windows_from_rate_limits(
        {**payload, "primary": {**payload["primary"], "resets_at": now_s - 60}},
        now_s * 1000,
    )
    assert stale[0]["used_pct"] == 0.0
    assert stale[0]["remaining_pct"] == 100.0
    assert stale[0]["reset_at_ms"] is None
    assert stale[0]["stale"] is True


def test_codex_quota_adapter_reads_latest_rollout(tmp_path: Path) -> None:
    now_s = int(time.time())
    sessions = tmp_path / "sessions" / "2026" / "10" / "23"
    sessions.mkdir(parents=True)
    rollout = sessions / "rollout-2026-10-23T07-00-00-test.jsonl"
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"last_token_usage": {"input_tokens": 10, "output_tokens": 2}},
            "rate_limits": {
                "limit_id": "codex",
                "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": now_s + 3600},
                "secondary": {"used_percent": 2.0, "window_minutes": 10080, "resets_at": now_s + 86400},
                "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                "plan_type": None,
            },
        },
    }
    rollout.write_text(json.dumps(record) + "\n", encoding="utf-8")

    found = latest_rate_limits(tmp_path)
    assert found is not None
    assert found[2] == rollout

    snapshot = CodexQuotaAdapter(root=tmp_path).fetch()[0]
    assert snapshot.provider == "codex"
    assert snapshot.kind == "quota"
    assert "最近一次调用快照" in snapshot.note
    raw = json.loads(snapshot.raw_json)
    assert raw["plan_label"] == "Codex 套餐"
    assert raw["windows"][0]["label"] == "5 小时"
    assert raw["windows"][0]["used_pct"] == 10.0
    assert raw["extra"]["credits"]["balance"] == "0"


def _magpie_line(**overrides: object) -> dict:
    record = {
        "route_id": 1794408774038,
        "t": "2026-11-11T22:52:53.915663+08:00",
        "agent": "dsh",
        "provider": "commandcode-plan",
        "providerAccount": "goat-account",
        "model": "deepseek/deepseek-v4.1-flash-ultrafast",
        "served": "deepseek/deepseek-v4.1-flash-ultrafast",
        "in": 150,
        "out": 116,
        "cache_read": 24,
        "cache_write": 0,
        "reasoning": 109,
        "status": 200,
        "session": "003260c7",
    }
    record.update(overrides)
    return record


def _write_magpie(path: Path, records: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )
    return path


def test_magpie_parser(tmp_path: Path) -> None:
    path = _write_magpie(tmp_path / "usage.jsonl", [_magpie_line()])
    events = list(MagpieAdapter(path=path).parse_file(path))
    assert len(events) == 1
    event = events[0]
    assert event.adapter == "magpie"
    assert event.gateway == "magpie"
    assert event.agent == "dsh"
    assert event.provider == "commandcode"
    assert event.model == "deepseek/deepseek-v4.1-flash-ultrafast"
    assert event.input_tokens == 150
    assert event.cache_read == 24
    assert event.output_tokens == 116
    assert event.reasoning == 109
    assert event.session_id == "003260c7"
    assert event.ts_ms == int(
        datetime.fromisoformat("2026-11-11T22:52:53.915663+08:00").timestamp() * 1000
    )


def test_magpie_event_id_is_idempotent(tmp_path: Path) -> None:
    path = _write_magpie(
        tmp_path / "usage.jsonl", [_magpie_line(), _magpie_line(route_id=99)]
    )
    adapter = MagpieAdapter(path=path)
    first = [event.event_id for event in adapter.parse_file(path)]
    second = [event.event_id for event in adapter.parse_file(path)]
    assert first == second
    assert len(set(first)) == 2


def test_magpie_unpriced_records_unknown_cost(tmp_path: Path) -> None:
    from app.ingest import _apply_pricing

    path = _write_magpie(tmp_path / "usage.jsonl", [_magpie_line()])
    event = list(MagpieAdapter(path=path).parse_file(path))[0]
    assert event.cost is None
    assert event.cost_mode == "unknown"
    assert event.currency is None

    priced = _apply_pricing(event)
    assert priced.cost_mode in ("computed", "unknown")
    if priced.cost_mode == "computed":
        assert priced.cost is not None and priced.cost >= 0


def test_magpie_provider_mapping() -> None:
    assert map_provider("commandcode-plan") == "commandcode"
    assert map_provider("zhipuai-coding-plan") == "zhipu"
    assert map_provider("strata-4090") == "strata"
    assert map_provider("zai-org") == "zhipu"
    assert map_provider("kimi-for-coding") == "kimi"
    assert map_provider("moonshotai") == "kimi"
    assert map_provider("minimax-cn-coding-plan") == "minimax"
    assert map_provider("codex") == "codex"
    assert map_provider("") == "unknown"
    assert map_provider("something-new") == "something-new"
    assert map_provider("magpie/commandcode-plan") == "commandcode"


def test_dsh_maps_gateway_provider_names() -> None:
    from app.adapters.dsh_ledger import map_provider as ledger_provider
    from app.adapters.dsh_sessions import map_provider as session_provider

    assert session_provider("commandcode-plan") == "commandcode"
    assert ledger_provider("commandcode-plan") == "commandcode"
    assert session_provider("deepseek-official") == "deepseek"
    assert ledger_provider("deepseek-official") == "deepseek"


def test_dsh_does_not_bill_the_gateway_as_a_provider() -> None:
    from app.adapters.dsh_sessions import map_provider as session_provider

    assert session_provider("magpie", "commandcode-plan/deepseek/deepseek-v4.1-flash") == "commandcode"
    assert session_provider("magpie", "deepseek/deepseek-flash") == "deepseek"
    assert session_provider("magpie", "kimi/k3.1-pro") == "kimi"
    # A routing group names no vendor, so it must not be guessed.
    assert session_provider("magpie", "auto/deepseek-v4.1-flash") == "unknown"
    assert session_provider("magpie", "group/auto-deepseek-v4-1-flash") == "unknown"
    assert session_provider("magpie", "") == "unknown"


def test_magpie_quota_snapshots_cover_new_providers() -> None:
    from app.adapters.magpie_quota import provider_snapshots

    quota = [
        {"provider": "apiconnect", "kind": "balance", "balance": "$50.27",
         "readAt": "2026-11-25T18:04:45+08:00"},
        {"provider": "ablitaration-ai", "kind": "balance", "balance": "$10.97"},
        {"provider": "deepseek", "kind": "balance", "balance": "¥83.28"},
        {"provider": "opencode-zen", "kind": "balance",
         "error": "no balance API for an API key"},
        {"provider": "opencode-go", "kind": "plan", "windows": [
            {"name": "5 hours", "used": 0, "remaining": 100},
            {"name": "Month", "used": 25, "remaining": 75},
        ]},
        {"provider": "codex", "kind": "subscription", "windows": [
            {"name": "5 hours", "used": 0, "remaining": 100},
        ]},
    ]
    snaps = provider_snapshots(quota, 1_000)
    got = {s.provider: s for s in snaps}
    # deepseek is read by its own adapter; magpie sits out. Codex is magpie's:
    # the session-log adapter only falls back when magpie has nothing.
    assert set(got) == {"apiconnect", "ablitaration-ai", "opencode-go", "codex"}
    codex = json.loads(got["codex"].raw_json)
    assert codex["plan_label"] == "Codex 套餐"
    assert codex["windows"][0]["label"] == "5 小时"
    assert (got["apiconnect"].currency, got["apiconnect"].total) == ("USD", 50.27)
    assert got["ablitaration-ai"].currency == "USD"
    assert got["opencode-go"].kind == "quota"
    windows = json.loads(got["opencode-go"].raw_json)["windows"]
    assert windows[0]["label"] == "5 小时"
    assert windows[1]["label"] == "本月"
    assert windows[1]["used_pct"] == 25.0


def test_magpie_money_parsing_keeps_currency() -> None:
    from app.adapters.magpie_quota import parse_money

    assert parse_money("$50.27") == ("USD", 50.27)
    assert parse_money("¥83.28") == ("CNY", 83.28)
    assert parse_money("$1,204.50") == ("USD", 1204.50)
    assert parse_money("Unknown") == (None, None)
    assert parse_money(None) == (None, None)


def test_agent_windows(tmp_path: Path) -> None:
    path = _write_magpie(
        tmp_path / "usage.jsonl",
        [
            _magpie_line(t="2026-11-11T22:52:53+08:00", agent="dsh"),
            _magpie_line(t="2026-11-11T22:54:14+08:00", agent="commandcode"),
            _magpie_line(t="2026-11-11T23:10:00+08:00", agent="dsh"),
        ],
    )
    windows = agent_windows(path)
    assert set(windows) == {"dsh", "commandcode"}
    dsh_first, dsh_last = windows["dsh"]
    assert dsh_first == int(datetime.fromisoformat("2026-11-11T22:52:53+08:00").timestamp() * 1000)
    assert dsh_last == int(datetime.fromisoformat("2026-11-11T23:10:00+08:00").timestamp() * 1000)
    assert windows["commandcode"][0] == windows["commandcode"][1]


def test_agent_windows_missing_file(tmp_path: Path) -> None:
    assert agent_windows(tmp_path / "nope.jsonl") == {}


def test_gateway_column_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE usage_events (
          event_id TEXT PRIMARY KEY, adapter TEXT NOT NULL, provider TEXT NOT NULL,
          model TEXT NOT NULL, ts_ms INTEGER NOT NULL,
          input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
          cache_read INTEGER NOT NULL DEFAULT 0, cache_write INTEGER NOT NULL DEFAULT 0,
          reasoning INTEGER NOT NULL DEFAULT 0, cost REAL, currency TEXT,
          cost_mode TEXT NOT NULL DEFAULT 'unknown', session_id TEXT, source_ref TEXT
        );
        INSERT INTO usage_events (event_id, adapter, provider, model, ts_ms)
        VALUES ('old-1', 'commandcode', 'commandcode', 'm', 1);
        """
    )
    conn.commit()
    conn.close()

    db.init_db(db_path)
    with db.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(usage_events)")}
        assert {"gateway", "agent"} <= columns
        row = conn.execute("SELECT gateway, agent FROM usage_events").fetchone()
        assert row["gateway"] == "native"
        assert row["agent"] is None


def test_gateway_and_agent_are_stored(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    db.init_db(db_path)
    event = list(
        MagpieAdapter(path=_write_magpie(tmp_path / "u.jsonl", [_magpie_line()])).parse_file(
            tmp_path / "u.jsonl"
        )
    )[0]

    with db.connect(db_path) as conn:
        assert db.upsert_events(conn, [event]) == 1
        assert db.upsert_events(conn, [event]) == 0
        row = conn.execute("SELECT gateway, agent, provider FROM usage_events").fetchone()
        assert row["gateway"] == "magpie"
        assert row["agent"] == "dsh"
        assert row["provider"] == "commandcode"


def test_agent_grouping_merges_gateway_and_native_names(tmp_path: Path, monkeypatch) -> None:
    """``dsh`` (magpie) and ``dsh-sessions`` (native) are one agent."""
    from fastapi.testclient import TestClient

    from app import main

    db_path = tmp_path / "usage.db"
    db.init_db(db_path)
    magpie_event = list(
        MagpieAdapter(
            path=_write_magpie(tmp_path / "u.jsonl", [_magpie_line(agent="dsh")])
        ).parse_file(tmp_path / "u.jsonl")
    )[0]
    native_event = UsageEvent(
        event_id="native-1",
        adapter="dsh-sessions",
        provider="deepseek",
        model="deepseek-flash",
        ts_ms=magpie_event.ts_ms + 1000,
        gateway="native",
    )
    with db.connect(db_path) as conn:
        db.upsert_events(conn, [magpie_event, native_event])

    monkeypatch.setattr(main.config, "DB_PATH", db_path)
    monkeypatch.setattr(main.config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(main.config, "ALLOW_UNAUTHENTICATED", True)
    monkeypatch.setattr(
        main, "_range", lambda *a, **k: (0, 2**62, "2026-01-01", "2026-12-31")
    )

    response = TestClient(main.app).get("/v1/usage?group_by=agent")
    assert response.status_code == 200, response.text
    rows = response.json()["rows"]
    assert [row["bucket"] for row in rows] == ["dsh"]
    assert rows[0]["calls"] == 2


def test_usage_group_by_gateway_and_agent(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app import main

    db_path = tmp_path / "usage.db"
    db.init_db(db_path)
    with db.connect(db_path) as conn:
        db.upsert_events(
            conn,
            list(
                MagpieAdapter(
                    path=_write_magpie(
                        tmp_path / "u.jsonl",
                        [
                            _magpie_line(agent="dsh"),
                            _magpie_line(agent="commandcode", route_id=2),
                        ],
                    )
                ).parse_file(tmp_path / "u.jsonl")
            ),
        )

    monkeypatch.setattr(main.config, "DB_PATH", db_path)
    monkeypatch.setattr(main.config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(main.config, "ALLOW_UNAUTHENTICATED", True)
    monkeypatch.setattr(
        main, "_range", lambda *a, **k: (0, 2**62, "2026-01-01", "2026-12-31")
    )

    client = TestClient(main.app)
    for group_by, expected in (("gateway", {"magpie"}), ("agent", {"dsh", "commandcode"})):
        response = client.get(f"/v1/usage?group_by={group_by}")
        assert response.status_code == 200, response.text
        keys = {row["bucket"] for row in response.json()["rows"]}
        assert keys == expected
        for row in response.json()["rows"]:
            assert row["provider"] is None


def test_magpie_quota_history_lines() -> None:
    payload = [
        {
            "provider": "codex",
            "user": "a@b.c",
            "lines": [
                {
                    "name": "5 hours",
                    "points": [
                        {"at": "2026-11-11T14:23:42Z", "left": 100},
                        {"at": "2026-11-11T15:48:55Z", "left": 99.5},
                    ],
                },
                {"name": "empty", "points": []},
            ],
        }
    ]
    readings = history_lines(payload)
    assert len(readings) == 1
    assert readings[0]["provider"] == "codex"
    assert readings[0]["label"] == "5 hours"
    assert [point["left"] for point in readings[0]["points"]] == [100, 99.5]
    assert readings[0]["points"][0]["at_ms"] is not None




def test_pricing_table_prices_prefixed_models_and_history(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime

    from app import config
    from app.adapters.base import UsageEvent
    from app.adapters.dsh_pricing import BEIJING
    from app.ingest import price_stored_events

    monkeypatch.setattr(config, "PRICING", {
        "sample-model": {"currency": "USD", "input": 1.0, "output": 2.0, "cache_read": 0.1},
    })
    db_path = tmp_path / "usage.db"
    db.init_db(db_path)
    # A Saturday evening in Beijing: off-peak on the DeepSeek rate card.
    off_peak = int(datetime(2026, 11, 21, 20, 0, tzinfo=BEIJING).timestamp() * 1000)
    with db.connect(db_path) as conn:
        db.upsert_events(conn, [
            UsageEvent(
                event_id="prefixed", adapter="dsh-sessions", provider="ablitaration-ai",
                model="ablitaration-ai/sample-model", ts_ms=1_000,
                input_tokens=1_000_000, output_tokens=1_000_000, cache_read=1_000_000,
            ),
            # Stored before the DeepSeek rate card was applied at parse time.
            UsageEvent(
                event_id="deepseek", adapter="dsh-sessions", provider="deepseek",
                model="deepseek/deepseek-flash", ts_ms=off_peak, input_tokens=1_000_000,
            ),
            # No token counts at all: stays unknown rather than reporting $0.
            UsageEvent(
                event_id="empty", adapter="magpie", provider="deepseek",
                model="deepseek-flash", ts_ms=off_peak,
            ),
        ])
        assert price_stored_events(conn) == 2
        assert price_stored_events(conn) == 0
        rows = {row["event_id"]: row for row in conn.execute(
            "SELECT event_id, cost, currency, cost_mode FROM usage_events")}
    assert rows["prefixed"]["cost"] == 3.1  # 1.0 input + 0.1 cache read + 2.0 output
    assert rows["prefixed"]["currency"] == "USD"
    assert rows["deepseek"]["cost"] == 1.0  # off-peak flash input
    assert rows["deepseek"]["currency"] == "CNY"
    assert rows["deepseek"]["cost_mode"] == "computed"
    assert rows["empty"]["cost_mode"] == "unknown"


def test_codex_quota_skips_empty_rate_limits_from_routed_calls(tmp_path: Path) -> None:
    now_s = int(time.time())
    sessions = tmp_path / "2026" / "12" / "12"
    sessions.mkdir(parents=True)

    def line(ts: str, limits: dict) -> str:
        return json.dumps({"timestamp": ts, "type": "event_msg",
                           "payload": {"type": "token_count", "rate_limits": limits}})

    filled = {"limit_id": "codex", "plan_type": "plus",
              "primary": {"used_percent": 63.0, "window_minutes": 300, "resets_at": now_s + 3600},
              "secondary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": now_s + 86400}}
    empty = {"limit_id": "codex", "primary": None, "secondary": None, "plan_type": None}
    (sessions / "rollout-a.jsonl").write_text(
        line("2026-12-11T06:27:00Z", filled) + "\n"
        + line("2026-12-12T06:27:00Z", empty) + "\n", encoding="utf-8")

    found = latest_rate_limits(tmp_path)
    assert found is not None and found[1]["primary"]["used_percent"] == 63.0
    snapshot = CodexQuotaAdapter(root=tmp_path).fetch()[0]
    raw = json.loads(snapshot.raw_json)
    assert raw["plan_label"] == "ChatGPT Plus"
    assert raw["windows"][0]["used_pct"] == 63.0


def test_magpie_codex_quota_note_and_plan_label() -> None:
    from app.adapters.magpie_quota import provider_snapshots

    snap, = provider_snapshots([{
        "provider": "codex", "kind": "subscription", "plan": "plus",
        "readAt": "2026-12-14T08:37:42+08:00",
        "windows": [{"name": "5 hours", "used": 4, "remaining": 96,
                     "resetsAt": "2026-12-14T13:07:06+08:00"},
                    {"name": "7 days", "used": 31, "remaining": 69}],
    }], 1_000)
    assert snap.provider == "codex" and snap.kind == "quota"
    assert "magpie 读取账号额度" in snap.note
    raw = json.loads(snap.raw_json)
    assert raw["plan_label"] == "ChatGPT Plus"
    assert [w["label"] for w in raw["windows"]] == ["5 小时", "本周"]
    assert raw["windows"][1]["used_pct"] == 31.0
