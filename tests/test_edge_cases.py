from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, ingest, main
from app.accounting import gateway_matches, reconcile_gateway
from app.adapters.astrbot import AstrBotAdapter
from app.adapters.base import BalanceSnapshot, UsageEvent
from app.adapters.codex_quota import windows_from_rate_limits
from app.adapters.commandcode import CommandCodeAdapter
from app.adapters.dsh_pricing import BEIJING, deepseek_model_spend, is_peak
from app.adapters.dsh_sessions import events_from_lines
from app.adapters.magpie import MagpieAdapter
from app.adapters.opencode import OpenCodeAdapter

BASE_MS = int(datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
ALL_DATES = {"from": "1970-01-01", "to": "2099-12-31"}


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "usage.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(config, "ALLOW_UNAUTHENTICATED", True)
    db.init_db()
    return path


def event(name: str = "native", **overrides: object) -> UsageEvent:
    fields: dict[str, object] = {
        "event_id": name,
        "adapter": "commandcode",
        "provider": "commandcode",
        "model": "model-a",
        "ts_ms": BASE_MS,
        "input_tokens": 100,
        "output_tokens": 20,
    }
    fields.update(overrides)
    return UsageEvent(**fields)


def gateway(name: str = "gateway", **overrides: object) -> UsageEvent:
    fields: dict[str, object] = {
        "adapter": "magpie",
        "gateway": "magpie",
        "agent": "commandcode",
    }
    fields.update(overrides)
    return event(name, **fields)


def accounted_ids(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT event_id FROM accounted_usage_events")}


def local_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0,
             second: int = 0, microsecond: int = 0) -> int:
    value = datetime(year, month, day, hour, minute, second, microsecond).astimezone()
    return int(value.timestamp() * 1000)


def beijing_ms(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=BEIJING).timestamp() * 1000)


def test_missing_token_fails_closed_but_liveness_and_dashboard_stay_open(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(config, "ALLOW_UNAUTHENTICATED", False)
    client = TestClient(main.app)

    assert client.get("/v1/providers").status_code == 503
    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 200


def test_explicit_anonymous_switch_only_applies_when_token_is_empty(database: Path) -> None:
    client = TestClient(main.app)
    response = client.get("/v1/providers")
    assert response.status_code == 200
    assert response.json()["providers"]


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer wrong",
        "bearer exact-token",
        "Bearer  exact-token",
        "Bearer exact-token ",
        " Bearer exact-token",
        "Bearer exact-token\t",
    ],
)
def test_bearer_comparison_rejects_missing_wrong_and_whitespace_variants(
    database: Path, monkeypatch: pytest.MonkeyPatch, authorization: str | None
) -> None:
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "exact-token")
    headers = {} if authorization is None else {"Authorization": authorization}
    assert TestClient(main.app).get("/v1/providers", headers=headers).status_code == 401


def test_exact_bearer_is_accepted_and_public_routes_do_not_require_it(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "exact-token")
    client = TestClient(main.app)
    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 200
    response = client.get(
        "/v1/providers", headers={"Authorization": "Bearer exact-token"}
    )
    assert response.status_code == 200


def insert_mixed_currency_events(conn: sqlite3.Connection) -> None:
    db.upsert_events(
        conn,
        [
            event("cny", provider="deepseek", adapter="dsh-sessions", input_tokens=10,
                  output_tokens=0, cost=1.25, currency="CNY", cost_mode="computed", calls=1),
            event("usd", input_tokens=20, output_tokens=0, cost=2.5,
                  currency="USD", cost_mode="reported", calls=2),
            event("eur", provider="other", input_tokens=30, output_tokens=0,
                  cost=3.75, currency="EUR", cost_mode="reported", calls=None),
            event("unpriced", provider="deepseek", adapter="dsh-sessions",
                  input_tokens=40, output_tokens=0, cost=None, currency=None, calls=0),
        ],
    )


def test_summary_preserves_arbitrary_currencies_and_three_state_call_counts(
    database: Path,
) -> None:
    with db.connect() as conn:
        insert_mixed_currency_events(conn)

    body = TestClient(main.app).get("/v1/summary", params=ALL_DATES).json()
    assert body["totals"]["cost"] == {"CNY": 1.25, "USD": 2.5, "EUR": 3.75}
    assert body["totals"]["tokens"]["total"] == 100
    assert body["totals"]["calls"] is None
    assert body["totals"]["known_calls"] == 3
    assert body["totals"]["unknown_call_rows"] == 1
    costs = {row["provider"]: row["cost"] for row in body["by_provider"]}
    assert costs["deepseek"] == {"CNY": 1.25}
    assert costs["other"] == {"EUR": 3.75}


def test_usage_group_preserves_arbitrary_currencies(database: Path) -> None:
    with db.connect() as conn:
        insert_mixed_currency_events(conn)

    rows = TestClient(main.app).get(
        "/v1/usage", params={**ALL_DATES, "group_by": "provider"}
    ).json()["rows"]
    by_provider = {row["bucket"]: row for row in rows}
    assert by_provider["other"]["cost"] == {"EUR": 3.75}
    assert by_provider["other"]["calls"] is None
    assert by_provider["other"]["known_calls"] == 0
    assert by_provider["other"]["unknown_call_rows"] == 1


@pytest.mark.parametrize("group", ["day", "provider", "model", "gateway", "agent", "client"])
def test_usage_costs_share_filters_and_full_group_key(database: Path, group: str) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("eur", currency="EUR", cost=1.25),
            event("eur-2", currency="EUR", cost=0.25),
            event("jpy", currency="JPY", cost=0),
            event("null", currency="AUD", cost=None),
            event("missing-currency", currency=None, cost=99),
            event("other", adapter="kimi", provider="kimi", cost=3, currency="GBP"),
            event("excluded-model", model="other", currency="GBP", cost=12),
            event("excluded-day", ts_ms=0, currency="EUR", cost=15),
        ])
    client = TestClient(main.app)
    params = {"group_by": group, "model": "model-a", "from": "2026-10-31", "to": "2026-11-02"}
    rows = client.get("/v1/usage", params=params).json()["rows"]
    expected = {"EUR": 1.5, "JPY": 0.0}
    if group == "gateway":
        assert [(r["calls"], r["cost"]) for r in rows] == [(6, {**expected, "GBP": 3})]
    else:
        assert len(rows) == 2
        assert {r["calls"]: r["cost"] for r in rows} == {5: expected, 1: {"GBP": 3}}
    filtered = client.get("/v1/usage", params={**params, "provider": "commandcode"}).json()
    assert [r["cost"] for r in filtered["rows"]] == [expected]


def test_usage_known_and_unknown_calls_keep_known_subtotal(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(
            conn,
            [
                event("one", input_tokens=10, output_tokens=0, cost=1.0,
                      currency="USD", calls=4),
                event("two", input_tokens=20, output_tokens=0, cost=2.0,
                      currency="CNY", calls=None),
                event("three", input_tokens=30, output_tokens=0, cost=None, calls=0),
            ],
        )

    row = TestClient(main.app).get(
        "/v1/usage", params={**ALL_DATES, "group_by": "provider"}
    ).json()["rows"][0]
    assert row["cost"] == {"CNY": 2.0, "USD": 1.0}
    assert row["calls"] is None
    assert row["known_calls"] == 4
    assert row["unknown_call_rows"] == 1
    assert row["tokens"]["total"] == 60


def test_accounted_view_basic_exclusions_preserve_raw_events(database: Path) -> None:
    rows = [
        event("a-keeper", request_id="response"),
        event("z-fork-copy", request_id="response", session_id="fork"),
        gateway(request_id="response"),
        event("billing", adapter="fireworks", provider="fireworks", aggregate=True,
              calls=None, cost=9.0, currency="USD"),
        event("direct", model="other", input_tokens=999, ts_ms=BASE_MS + 300_000),
    ]
    with db.connect() as conn:
        db.upsert_events(conn, rows)
        reconcile_gateway(conn)
        assert accounted_ids(conn) == {"gateway", "direct"}
        assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 5

    raw = TestClient(main.app).get("/v1/events").json()["events"]
    assert {row["event_id"] for row in raw} == {
        "a-keeper", "z-fork-copy", "gateway", "billing", "direct"
    }


def test_accounted_view_excludes_matched_duplicate_and_fireworks_but_events_keeps_raw(
    database: Path,
) -> None:
    rows = [
        event("keeper", request_id="response"),
        event("fork-copy", request_id="response", session_id="fork"),
        gateway(request_id="response"),
        event("billing", adapter="fireworks", provider="fireworks", aggregate=True,
              calls=None, cost=9.0, currency="USD"),
        event("direct", model="other", input_tokens=999, ts_ms=BASE_MS + 300_000),
    ]
    with db.connect() as conn:
        db.upsert_events(conn, rows)
        reconcile_gateway(conn)
        assert accounted_ids(conn) == {"gateway", "direct"}
        assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 5

    raw = TestClient(main.app).get("/v1/events").json()["events"]
    assert {row["event_id"] for row in raw} == {
        "keeper", "fork-copy", "gateway", "billing", "direct"
    }


def test_unique_response_id_pair_survives_latency_and_model_change(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(
            conn,
            [
                event(request_id="response", model="requested"),
                gateway(request_id="response", model="served", ts_ms=BASE_MS + 900_000),
            ],
        )
        reconcile_gateway(conn)
        assert accounted_ids(conn) == {"gateway"}


def test_late_fork_changes_keeper_in_both_tables(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [gateway(request_id="id"), event("z", request_id="id")])
        for name in ("m", "a"):
            db.upsert_events(conn, [event(name, request_id="id", session_id=name)])
            reconcile_gateway(conn)
            assert gateway_matches(conn) == [(name, "gateway")]
            assert {r[1] for r in conn.execute("SELECT * FROM duplicate_native_events")} == {name}
            assert accounted_ids(conn) == {"gateway"}


@pytest.mark.parametrize("shape", ["one_native_two_gateways", "two_natives_one_gateway"])
def test_non_unique_response_id_matches_keep_every_raw_row_counted(
    database: Path, shape: str
) -> None:
    if shape == "one_native_two_gateways":
        rows = [
            event("native", request_id="shared"),
            gateway("gateway-a", request_id="shared"),
            gateway("gateway-b", request_id="shared"),
        ]
    else:
        rows = [
            event("native-a", request_id="shared"),
            event("native-b", request_id="shared", input_tokens=101),
            gateway("gateway", request_id="shared"),
        ]
    with db.connect() as conn:
        db.upsert_events(conn, rows)
        reconcile_gateway(conn)
        assert gateway_matches(conn) == []
        assert accounted_ids(conn) == {row.event_id for row in rows}


def test_cross_agent_response_id_collision_does_not_settle_provider(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(
            conn,
            [
                event("native", adapter="dsh-sessions", provider="unknown",
                      request_id="collision"),
                gateway("gateway", agent="commandcode", provider="deepseek",
                        request_id="collision"),
            ],
        )
        reconcile_gateway(conn)
        assert gateway_matches(conn) == []
        provider = conn.execute(
            "SELECT provider FROM usage_events WHERE event_id = 'native'"
        ).fetchone()[0]
        assert provider == "unknown"


def test_only_unique_agent_with_reused_id_settles(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("dsh", adapter="dsh-sessions", provider="unknown", request_id="shared"),
            event("cc", provider="magpie", request_id="shared", cost=2, currency="EUR"),
            gateway("dsh-g", agent="dsh", request_id="shared", provider="kimi"),
            gateway("cc-g1", request_id="shared", provider="deepseek"),
            gateway("cc-g2", request_id="shared", provider="codex"),
        ])
        assert reconcile_gateway(conn) == 1
        assert dict(conn.execute(
            "SELECT event_id, provider FROM usage_events WHERE gateway = 'native'"
        )) == {"dsh": "kimi", "cc": "magpie"}
        assert not conn.execute(
            "SELECT 1 FROM usage_events WHERE gateway = 'magpie' AND cost IS NOT NULL"
        ).fetchone()


def test_matching_gateway_preserves_native_reported_cost(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(
            conn,
            [
                event(request_id="response", cost=0.25, currency="USD",
                      cost_mode="reported"),
                gateway(request_id="response", cost=None, currency=None),
            ],
        )
        reconcile_gateway(conn)
        summary = main._summary(conn, 0, 2**62)
        assert accounted_ids(conn) == {"gateway"}
        assert summary["totals"]["cost"] == {"USD": 0.25}


@pytest.mark.parametrize("native_cost,gateway_cost", [(0, None), (1.5, None), (1.5, 0), (1.5, 2)])
def test_gateway_cost_transfer_is_atomic_and_idempotent(
    database: Path, native_cost: float, gateway_cost: float | None
) -> None:
    native = (native_cost, "EUR", "reported")
    routed = (gateway_cost, "CNY", "computed")
    expected = native if gateway_cost is None else routed
    with db.connect() as conn:
        db.upsert_events(conn, [
            event(cost=native_cost, currency="EUR", cost_mode="reported"),
            gateway(cost=gateway_cost, currency="CNY", cost_mode="computed"),
        ])
        for _ in range(2):
            assert reconcile_gateway(conn) == 1  # Signature fallback without request IDs.
            rows = conn.execute("SELECT cost, currency, cost_mode FROM accounted_usage_events")
            assert [tuple(row) for row in rows] == [expected]
            assert main._summary(conn, 0, 2**62)["totals"]["cost"] == {expected[1]: expected[0]}


def test_unmatched_commandcode_cached_tokens_are_not_double_counted(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [event(cache_read=30)])
        tokens = main._summary(conn, 0, 2**62)["totals"]["tokens"]
        assert tokens["total"] == 120


def test_mixed_adapters_normalize_once_per_row_everywhere(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "_month_bounds", lambda: (0, 2**62))
    monkeypatch.setattr(config, "PLANS", {"commandcode": {}})
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("cc", cache_read=30, cache_write=10),
            event("clamped", input_tokens=5, cache_read=8, cache_write=2),
            event("other", adapter="opencode", cache_read=30, cache_write=10),
            event("routed", model="magpie/model-a", cache_read=30, cache_write=10),
            gateway(input_tokens=60, cache_read=30, cache_write=10),
        ])
        assert reconcile_gateway(conn) == 1
        assert gateway_matches(conn) == [("routed", "gateway")]
    client = TestClient(main.app)
    summary = client.get("/v1/summary", params=ALL_DATES).json()
    expected = {"input": 220, "output": 80, "cache_read": 98,
                "cache_write": 32, "reasoning": 0, "total": 430}
    assert summary["totals"]["tokens"] == summary["by_provider"][0]["tokens"] == expected
    assert {r["gateway"]: r["tokens"]["total"] for r in summary["by_gateway"]} == {
        "native": 310, "magpie": 120,
    }
    rows = client.get("/v1/usage", params={**ALL_DATES, "group_by": "provider"}).json()["rows"]
    assert [r["tokens"] for r in rows] == [expected]
    assert client.get("/v1/balances").json()["plans"]["commandcode"]["used_tokens_month"] == 430
    raw = client.get("/v1/events").json()["events"]
    assert next(r["input_tokens"] for r in raw if r["event_id"] == "routed") == 100


@pytest.mark.parametrize("provider_id,cost,mode", [
    ("moonshot-ai", None, "included"),
    ("zhipuai-coding-plan", 0, "included"),
    ("zhipuai", None, "unknown"),
    ("other", -1, "unknown"),
    ("zhipuai-coding-plan", 1.25, "reported"),
])
def test_opencode_plan_evidence_and_reported_cost(
    tmp_path: Path, provider_id: str, cost: float | None, mode: str
) -> None:
    path = tmp_path / "msg.json"
    path.write_text(json.dumps({
        "role": "assistant", "time": {"created": BASE_MS}, "tokens": {"input": 20},
        "providerID": provider_id, "cost": cost,
    }))
    parsed, = OpenCodeAdapter(root=tmp_path).parse_file(path)
    assert parsed.cost_mode == mode
    assert (parsed.cost, parsed.currency) == ((cost, "CNY") if mode == "reported" else (None, None))


def test_opencode_no_cost_unknown_provider_is_not_assumed_included(tmp_path: Path) -> None:
    path = tmp_path / "ses_unknown" / "msg_1.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "id": "msg_1",
        "role": "assistant",
        "time": {"created": BASE_MS},
        "providerID": "paid-provider-without-plan",
        "modelID": "model-a",
        "cost": 0,
        "tokens": {"input": 10, "output": 2},
    }), encoding="utf-8")

    parsed = list(OpenCodeAdapter(root=tmp_path).parse_file(path))[0]
    assert parsed.cost is None
    assert parsed.currency is None
    assert parsed.cost_mode == "unknown"


def snapshot(provider: str, ts_ms: int, currency: str | None, total: float | None,
             kind: str = "balance", raw: dict | None = None, note: str | None = None) -> BalanceSnapshot:
    return BalanceSnapshot(
        provider=provider,
        ts_ms=ts_ms,
        currency=currency,
        total=total,
        granted=None,
        topped_up=None,
        raw_json=json.dumps(raw or {}),
        kind=kind,
        note=note,
    )


def test_balances_select_latest_per_null_safe_currency_and_kind(database: Path) -> None:
    with db.connect() as conn:
        db.insert_balances(
            conn,
            [
                snapshot("multi", 1_000, "USD", 10),
                snapshot("multi", 2_000, "USD", 20),
                snapshot("multi", 2_000, "CNY", 5),
                snapshot("null-currency", 2_000, None, 7),
                snapshot("null-quota", 2_000, None, None, kind="quota",
                         raw={"windows": [{"label": "本周", "used_pct": 10}]}),
            ],
        )

    body = TestClient(main.app).get("/v1/balances").json()
    balances = {(row["provider"], row["currency"]): row for row in body["balances"]}
    assert balances[("multi", "USD")]["total"] == 20
    assert balances[("multi", "CNY")]["total"] == 5
    assert balances[("null-currency", None)]["total"] == 7
    assert len([key for key in balances if key[0] == "multi"]) == 2
    assert body["quotas"][0]["provider"] == "null-quota"
    assert body["quotas"][0]["windows"][0]["used_pct"] == 10


def test_latest_snapshot_tie_uses_newest_inserted_row(database: Path) -> None:
    with db.connect() as conn:
        db.insert_balances(conn, [snapshot("tie", 1_000, "USD", 10, note="old")])
        db.insert_balances(conn, [snapshot("tie", 1_000, "USD", 20, note="new")])

    rows = TestClient(main.app).get("/v1/balances").json()["balances"]
    assert len(rows) == 1
    assert rows[0]["total"] == 20
    assert rows[0]["note"] == "new"


def test_snapshot_ties_are_local_to_kind_and_nullable_currency(database: Path) -> None:
    with db.connect() as conn:
        db.insert_balances(conn, [
            snapshot("p", ts, currency, amount, kind=kind, note=note)
            for kind, currency in [("balance", None), ("quota", None), ("spend", "EUR")]
            for ts, amount, note in [(2, 10, "first"), (2, 20, "last"), (1, 30, "older")]
        ])
    body = TestClient(main.app).get("/v1/balances").json()
    for collection in ("balances", "quotas", "spends"):
        assert [r["note"] for r in body[collection]] == ["last"]


def test_magpie_account_snapshot_uses_same_tie_breaker(database: Path) -> None:
    with db.connect() as conn:
        db.insert_balances(conn, [
            snapshot("magpie", 100, None, None, kind="quota", raw={"accounts": [{"name": name}]})
            for name in ("first", "last")
        ])
    assert main._magpie_accounts()["accounts"] == [{"name": "last"}]


def test_balances_preserves_codex_expired_window_as_reset(database: Path) -> None:
    now_ms = 1_800_000_000_000
    now_s = now_ms // 1000
    windows = windows_from_rate_limits(
        {
            "primary": {"used_percent": 75, "window_minutes": 300,
                        "resets_at": now_s - 1},
            "secondary": {"used_percent": 40, "window_minutes": 10080,
                          "resets_at": now_s + 3600},
        },
        now_ms,
    )
    with db.connect() as conn:
        db.insert_balances(conn, [
            snapshot("codex", now_ms, None, None, kind="quota", raw={"windows": windows})
        ])

    quota = TestClient(main.app).get("/v1/balances").json()["quotas"][0]
    assert quota["currency"] is None
    assert quota["windows"][0]["used_pct"] == 0.0
    assert quota["windows"][0]["remaining_pct"] == 100.0
    assert quota["windows"][0]["reset_at_ms"] is None
    assert quota["windows"][0]["stale"] is True
    assert quota["windows"][1]["used_pct"] == 40.0
    assert quota["windows"][1]["stale"] is False


@pytest.mark.parametrize("group,dimension", [("day", "provider"), ("client", "client")])
def test_hourly_usage_keeps_daily_ledgers_separate(database: Path, group: str, dimension: str) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("midnight", ts_ms=local_ms(2026, 6, 15), currency="USD", cost=1),
            event("same-hour", ts_ms=local_ms(2026, 6, 15, 0, 59), currency="USD", cost=2),
            event("noon", ts_ms=local_ms(2026, 6, 15, 12), currency="EUR", cost=4),
            event("daily", adapter="dsh-remote-ledger", ts_ms=local_ms(2026, 6, 15, 12)),
            event("last", ts_ms=local_ms(2026, 6, 16) - 1),
            event("excluded", ts_ms=local_ms(2026, 6, 16)),
        ])
    client = TestClient(main.app)
    params = {"from": "2026-06-15", "to": "2026-06-15", "group_by": group}
    rows = client.get("/v1/usage", params={**params, "interval": "hour"}).json()["rows"]
    assert [(r["bucket"], r["tokens"]["total"]) for r in rows] == [
        ("2026-06-15", 120), ("2026-06-15T00:00", 240),
        ("2026-06-15T12:00", 120), ("2026-06-15T23:00", 120),
    ]
    assert rows[1][dimension] == "commandcode"
    assert rows[1]["cost"] == {"USD": 3}
    assert rows[2]["cost"] == {"EUR": 4}
    daily = client.get("/v1/usage", params=params).json()["rows"]
    assert sum(r["calls"] for r in daily) == sum(r["calls"] for r in rows) == 5


@pytest.mark.parametrize("group", ["day", "client"])
def test_calendar_intervals_clip_to_selected_dates(database: Path, group: str) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("outside", ts_ms=local_ms(2025, 12, 30)),
            event("wed", ts_ms=local_ms(2025, 12, 31)),
            event("sun", ts_ms=local_ms(2026, 1, 4)),
            event("mon", ts_ms=local_ms(2026, 1, 5)),
            event("outside-end", ts_ms=local_ms(2026, 1, 6)),
        ])
    client = TestClient(main.app)
    params = {"from": "2025-12-31", "to": "2026-01-05", "group_by": group}
    for interval, expected in [
        ("week", [("2025-12-29", 2), ("2026-01-05", 1)]),
        ("month", [("2025-12-01", 1), ("2026-01-01", 2)]),
    ]:
        rows = client.get("/v1/usage", params={**params, "interval": interval}).json()["rows"]
        assert [(r["bucket"], r["calls"]) for r in rows] == expected
    assert client.get("/v1/usage?interval=other").status_code == 422
    assert client.get("/v1/usage?interval=hour&group_by=agent").status_code == 400


def test_date_only_range_includes_midnight_and_whole_seconds_but_excludes_next_day(
    database: Path,
) -> None:
    start = local_ms(2026, 6, 15)
    end_second = local_ms(2026, 6, 15, 23, 59, 59)
    next_day = local_ms(2026, 6, 16)
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("start", ts_ms=start),
            event("end-second", ts_ms=end_second),
            event("next-day", ts_ms=next_day),
        ])

    body = TestClient(main.app).get(
        "/v1/summary", params={"from": "2026-06-15", "to": "2026-06-15"}
    ).json()
    assert body["totals"]["calls"] == 2
    assert body["totals"]["tokens"]["total"] == 240


def test_date_only_range_includes_final_999_milliseconds(database: Path) -> None:
    final_ms = local_ms(2026, 6, 15, 23, 59, 59, 999_000)
    next_day = local_ms(2026, 6, 16)
    with db.connect() as conn:
        db.upsert_events(conn, [event("final-ms", ts_ms=final_ms),
                                event("next-day", ts_ms=next_day)])

    body = TestClient(main.app).get(
        "/v1/summary", params={"from": "2026-06-15", "to": "2026-06-15"}
    ).json()
    assert body["totals"]["calls"] == 1


@pytest.mark.parametrize("upper,count", [
    ("2026-06-15", 2),
    ("2026-06-15T23:59:59.001", 1),
])
def test_usage_respects_date_only_and_explicit_millisecond_limits(
    database: Path, upper: str, count: int
) -> None:
    midnight = local_ms(2026, 6, 16)
    with db.connect() as conn:
        db.upsert_events(conn, [
            event(str(delta), ts_ms=midnight - delta, cost=1, currency="EUR")
            for delta in (999, 1, 0)
        ])
    rows = TestClient(main.app).get(
        "/v1/usage", params={"from": "2026-06-15", "to": upper}
    ).json()["rows"]
    assert [(r["bucket"], r["calls"], r["cost"]) for r in rows] == [
        ("2026-06-15", count, {"EUR": count})
    ]


def test_iso8601_offsets_and_z_are_inclusive_at_both_instants(database: Path) -> None:
    target = int(datetime(2026, 6, 15, 12, tzinfo=timezone.utc).timestamp() * 1000)
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("before", ts_ms=target - 1),
            event("target", ts_ms=target),
            event("after", ts_ms=target + 1),
        ])

    body = TestClient(main.app).get(
        "/v1/summary",
        params={"from": "2026-06-15T20:00:00+08:00", "to": "2026-06-15T12:00:00Z"},
    ).json()
    assert body["totals"]["calls"] == 1


@pytest.mark.parametrize(
    "params",
    [
        {"from": "not-a-date"},
        {"to": "2026-02-30"},
        {"from": "2026-06-16", "to": "2026-06-15"},
    ],
)
def test_invalid_or_reversed_dates_return_400(database: Path, params: dict[str, str]) -> None:
    response = TestClient(main.app).get("/v1/summary", params=params)
    assert response.status_code == 400


@pytest.mark.parametrize("adapter_name", ["commandcode", "magpie"])
def test_jsonl_parsers_skip_corrupt_and_non_object_lines(
    tmp_path: Path, adapter_name: str
) -> None:
    path = tmp_path / f"{adapter_name}.jsonl"
    if adapter_name == "commandcode":
        valid = {
            "id": "message",
            "timestamp": "2026-11-01T12:00:00Z",
            "model": "model-a",
            "usage": {"inputTokens": 10, "outputTokens": 2},
        }
        adapter = CommandCodeAdapter(root=tmp_path)
    else:
        valid = {
            "route_id": 1,
            "t": "2026-11-01T12:00:00Z",
            "model": "model-a",
            "in": 10,
            "out": 2,
        }
        adapter = MagpieAdapter(path=path)
    path.write_text(
        "{broken json\n[]\n" + json.dumps(valid) + "\n", encoding="utf-8"
    )

    events = list(adapter.parse_file(path))
    assert len(events) == 1
    assert events[0].source_ref == f"{path}#3"


def test_missing_files_empty_sqlite_and_corrupt_json_fail_safe(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    assert list(CommandCodeAdapter(root=missing).files()) == []
    assert list(MagpieAdapter(path=missing / "usage.jsonl").files()) == []
    assert list(AstrBotAdapter(db=missing / "data_v4.db").files()) == []
    assert list(AstrBotAdapter(db=missing / "data_v4.db").parse_file(missing / "data_v4.db")) == []

    empty_db = tmp_path / "empty.db"
    sqlite3.connect(empty_db).close()
    assert list(AstrBotAdapter(db=empty_db).parse_file(empty_db)) == []

    corrupt_json = tmp_path / "ses_bad" / "msg_bad.json"
    corrupt_json.parent.mkdir()
    corrupt_json.write_text("{broken", encoding="utf-8")
    assert list(OpenCodeAdapter(root=tmp_path).parse_file(corrupt_json)) == []


def test_empty_database_api_returns_empty_totals_and_collections(database: Path) -> None:
    client = TestClient(main.app)
    assert client.get("/healthz").json()["events"] == 0
    summary = client.get("/v1/summary", params=ALL_DATES).json()
    assert summary["totals"]["calls"] == 0
    assert summary["totals"]["tokens"]["total"] == 0
    assert summary["totals"]["cost"] == {}
    assert client.get("/v1/usage", params=ALL_DATES).json()["rows"] == []
    assert client.get("/v1/events").json() == {"events": [], "next_offset": None}
    balances = client.get("/v1/balances").json()
    assert balances["balances"] == []
    assert balances["quotas"] == []
    assert balances["spends"] == []


def test_deepseek_v4_pro_cutoff_switches_rate_and_peak_column() -> None:
    tokens = (1_000_000, 0, 0, 1_000_000)
    before = beijing_ms(2026, 9, 14, 11, 59)
    after = beijing_ms(2026, 9, 14, 12, 0)
    assert deepseek_model_spend("deepseek-v4-pro", *tokens, before) == 36.0
    assert deepseek_model_spend("deepseek-v4-pro", *tokens, after) == 5.0


@pytest.mark.parametrize(
    "moment,expected",
    [
        ((2026, 10, 19, 8, 59), False),
        ((2026, 10, 19, 9, 0), True),
        ((2026, 10, 19, 11, 59), True),
        ((2026, 10, 19, 12, 0), False),
        ((2026, 10, 19, 13, 59), False),
        ((2026, 10, 19, 14, 0), True),
        ((2026, 10, 19, 17, 59), True),
        ((2026, 10, 19, 18, 0), False),
        ((2026, 10, 17, 10, 0), False),
        ((2026, 10, 1, 10, 0), False),
    ],
)
def test_deepseek_peak_weekend_and_holiday_boundaries(
    moment: tuple[int, int, int, int, int], expected: bool
) -> None:
    assert is_peak(beijing_ms(*moment)) is expected


def test_deepseek_unknown_model_is_left_unpriced() -> None:
    cost = deepseek_model_spend(
        "deepseek-not-a-model", 1_000_000, 0, 0, 0,
        beijing_ms(2026, 10, 19, 13),
    )
    assert cost is None


@pytest.mark.parametrize("model", ["deepseek-mystery", "deepseek-future-flash", "other/v4-pro-test"])
def test_unknown_deepseek_dsh_astrbot_and_stored_repricing(
    database: Path, tmp_path: Path, model: str
) -> None:
    line = json.dumps({
        "type": "assistant/message", "time": BASE_MS,
        "data": {"message": {"source": {"provider": "deepseek", "model": model}},
                 "usage": {"inputTokens": 100}},
    })
    dsh, = events_from_lines([line], "session", "test")
    path = tmp_path / "astr.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE provider_stats (id, start_time, end_time, provider_id, provider_model, "
            "status, token_input_other, token_input_cached, token_output, umo, conversation_id)"
        )
        conn.execute(
            "INSERT INTO provider_stats VALUES (1, ?, NULL, 'deepseek', ?, 'ok', 100, 0, 0, '', '')",
            (BASE_MS / 1000, model),
        )
    astr, = AstrBotAdapter(db=path).parse_file(path)
    for parsed in (dsh, astr):
        assert parsed.provider == "deepseek"
        assert (parsed.cost, parsed.currency, parsed.cost_mode) == (None, None, "unknown")
    with db.connect() as conn:
        db.upsert_events(conn, [dsh, astr, gateway(provider="deepseek", model=model)])
        assert ingest.price_stored_events(conn) == 0
        rows = conn.execute("SELECT cost, currency, cost_mode FROM usage_events")
        assert [tuple(r) for r in rows] == [(None, None, "unknown")] * 3


def test_deepseek_new_year_outside_2026_is_off_peak() -> None:
    assert is_peak(beijing_ms(2027, 1, 1, 10)) is False


@pytest.mark.parametrize("date,peak", [
    ((2026, 12, 31), True), ((2027, 1, 1), False), ((2027, 1, 4), True),
    ((2027, 2, 5), False), ((2027, 2, 12), False), ((2027, 2, 15), True),
    ((2027, 4, 5), False), ((2027, 5, 5), False), ((2027, 5, 6), True),
    ((2027, 6, 9), False), ((2027, 6, 10), True), ((2027, 9, 15), False),
    ((2027, 10, 7), False), ((2027, 10, 8), True), ((2027, 10, 9), False),
])
def test_deepseek_holiday_prices_and_adjacent_workdays(
    date: tuple[int, int, int], peak: bool
) -> None:
    moment = beijing_ms(*date, 10)
    assert is_peak(moment) is peak
    assert deepseek_model_spend(
        "deepseek/deepseek-v4.1-flash", 1_000_000, 0, 0, 0, moment
    ) == (2.0 if peak else 1.0)


def test_usage_exact_filters_client_grouping_and_invalid_group(database: Path) -> None:
    day_one = local_ms(2026, 11, 1, 12)
    day_two = local_ms(2026, 11, 2, 12)
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("dsh", adapter="dsh-sessions", provider="deepseek", model="flash",
                  ts_ms=day_one),
            event("commandcode", provider="commandcode", model="pro", ts_ms=day_one),
            event("other", adapter="dsh-sessions", provider="deepseek", model="pro",
                  ts_ms=day_two),
        ])
    client = TestClient(main.app)

    rows = client.get("/v1/usage", params={
        **ALL_DATES, "provider": "deepseek", "model": "flash", "group_by": "model"
    }).json()["rows"]
    assert len(rows) == 1
    assert rows[0]["bucket"] == "deepseek / flash"
    assert rows[0]["calls"] == 1

    clients = client.get("/v1/usage", params={
        **ALL_DATES, "group_by": "client"
    }).json()["rows"]
    assert {(row["bucket"], row["client"]) for row in clients} == {
        ("2026-11-01", "dsh"),
        ("2026-11-01", "commandcode"),
        ("2026-11-02", "dsh"),
    }
    assert all(row["provider"] is None for row in clients)
    assert client.get("/v1/usage", params={"group_by": "raw-sql"}).status_code == 422


def test_events_pagination_and_limit_validation(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [
            event("old", ts_ms=BASE_MS),
            event("middle", ts_ms=BASE_MS + 1),
            event("new", ts_ms=BASE_MS + 2),
        ])
    client = TestClient(main.app)

    first = client.get("/v1/events", params={"limit": 2, "offset": 0}).json()
    assert [row["event_id"] for row in first["events"]] == ["new", "middle"]
    assert first["next_offset"] == 2
    last = client.get("/v1/events", params={"limit": 2, "offset": 2}).json()
    assert [row["event_id"] for row in last["events"]] == ["old"]
    assert last["next_offset"] is None
    assert client.get("/v1/events", params={"limit": 0}).status_code == 422
    assert client.get("/v1/events", params={"limit": 501}).status_code == 422


def test_empty_request_ids_are_never_fork_evidence(database: Path) -> None:
    with db.connect() as conn:
        db.upsert_events(conn, [event("a", request_id=""), event("b", request_id="")])
        assert reconcile_gateway(conn) == 0
        assert accounted_ids(conn) == {"a", "b"}
