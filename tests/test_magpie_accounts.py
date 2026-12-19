"""The gateway snapshot: accounts and reset credits, never flattened windows."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import config, db, main
from app.adapters.magpie_quota import build_snapshots


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "usage.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(config, 'ALLOW_UNAUTHENTICATED', True)
    db.init_db()
    return path


ACCOUNTS = [
    {
        "agent": "codex",
        "user": "someone@example.com",
        "plan": "plus",
        "active": True,
        "on": True,
        "readAt": "2026-11-29T18:26:37+08:00",
        "windows": [
            {"name": "5 hours", "used": 0, "remaining": 100,
             "resetsAt": "2026-11-29T23:26:36+08:00"},
            {"name": "7 days", "used": 7, "remaining": 93,
             "resetsAt": "2026-12-05T13:45:42+08:00"},
        ],
        "resets": {
            "count": 2,
            "each": [
                {"until": "2026-12-26T05:18:38.468292Z", "id": "RateLimitResetCredit_late"},
                {"until": "2026-11-30T20:24:34.63514Z", "id": "RateLimitResetCredit_soon"},
            ],
        },
    },
    {
        "agent": "commandcode-plan",
        "user": "goat-account",
        "plan": "GOAT",
        "active": True,
        "on": True,
        "windows": [
            {"name": "5 hours", "used": 0, "remaining": 100},
            {"name": "Credits", "used": 42.922287620571424, "remaining": 57.077712379428576,
             "resetsAt": "2026-12-20T06:04:39Z", "display": "30.05 / 70.00 credits",
             "unit": "credits"},
            {"name": "Weekly", "used": 3.1711625188571424,
             "remaining": 96.82883748114286, "resetsAt": "2026-12-04T12:45:28.165Z"},
        ],
    },
]


def test_each_account_keeps_its_own_windows() -> None:
    snap = build_snapshots(ACCOUNTS, [], [], 1_800_000_000_000)[0]
    raw = json.loads(snap.raw_json)

    assert snap.provider == "magpie"
    # Two five-hour windows from two accounts must not merge into one list.
    assert "windows" not in raw
    assert [account["user"] for account in raw["accounts"]] == [
        "someone@example.com",
        "goat-account",
    ]
    codex, goat = raw["accounts"]
    assert [window["label"] for window in codex["windows"]] == ["5 小时", "本周"]
    assert [window["used_pct"] for window in goat["windows"]] == [
        pytest.approx(0.0),
        pytest.approx(42.92, abs=0.01),
        pytest.approx(3.17, abs=0.01),
    ]
    # The money display survives, so the card can explain the percentage.
    assert goat["windows"][1]["display"] == "30.05 / 70.00 credits"
    assert goat["windows"][1]["unit"] == "credits"


def test_reset_credits_name_their_account_and_soonest_expiry() -> None:
    snap = build_snapshots(ACCOUNTS, [], [], 1_800_000_000_000)[0]
    raw = json.loads(snap.raw_json)

    assert {credit["provider"] for credit in raw["reset_credits"]} == {"codex"}
    soonest = min(credit["until_ms"] for credit in raw["reset_credits"])
    assert raw["reset_credits"][1]["until_ms"] == soonest
    assert snap.note.startswith("magpie 网关 · 2 个账号 · 2 张重置券 · 最早 ")
    assert snap.note.endswith("过期")


def test_gateway_endpoint_serves_accounts_when_magpie_is_down(database, monkeypatch) -> None:
    with db.connect() as conn:
        db.insert_balances(conn, build_snapshots(ACCOUNTS, [], [], 1_800_000_000_000))
    monkeypatch.setattr(main, "GATEWAY_URL", "http://127.0.0.1:1")
    client = TestClient(main.app)

    body = client.get("/v1/gateway").json()

    assert body["available"] is False
    assert [account["provider"] for account in body["magpie_accounts"]["accounts"]] == [
        "codex",
        "commandcode",
    ]
    assert body["magpie_accounts"]["as_of_ms"] == 1_800_000_000_000

    # The grid is left to real usage windows; this snapshot has none.
    quotas = client.get("/v1/balances").json()["quotas"]
    magpie = [item for item in quotas if item["provider"] == "magpie"][0]
    assert magpie["windows"] == []
