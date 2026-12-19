"""No token means /v1 is closed, not open."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config, db, main


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "usage.db")
    db.init_db()
    return tmp_path


def test_v1_closed_without_token(database, monkeypatch):
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(config, "ALLOW_UNAUTHENTICATED", False)
    client = TestClient(main.app)
    assert client.get("/v1/providers").status_code == 503


def test_v1_open_when_explicitly_allowed(database, monkeypatch):
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "")
    monkeypatch.setattr(config, "ALLOW_UNAUTHENTICATED", True)
    client = TestClient(main.app)
    assert client.get("/v1/providers").status_code == 200


def test_v1_requires_matching_bearer(database, monkeypatch):
    monkeypatch.setattr(config, "USAGE_API_TOKEN", "open-sesame")
    client = TestClient(main.app)
    assert client.get("/v1/providers").status_code == 401
    assert (
        client.get("/v1/providers", headers={"Authorization": "Bearer nope"}).status_code
        == 401
    )
    assert (
        client.get(
            "/v1/providers", headers={"Authorization": "Bearer open-sesame"}
        ).status_code
        == 200
    )
