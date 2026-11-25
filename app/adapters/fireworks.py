from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import httpx

from .base import BalanceSnapshot, UsageEvent, as_int, event_id, parse_iso_ms

API_BASE = "https://api.fireworks.ai"


def api_key() -> str:
    return (
        os.environ.get("FIREWORKS_API_KEY", "").strip()
        or os.environ.get("FIREWORKS_HARNESS_APIKEY", "").strip()
    )


def events_from_payload(
    payload: dict[str, Any], account: str, adapter: str = "fireworks"
) -> Iterable[UsageEvent]:
    for row in payload.get("serverlessCosts") or []:
        if not isinstance(row, dict):
            continue
        ts_ms = parse_iso_ms(row.get("startTime"))
        if ts_ms is None:
            continue
        model_name = str(row.get("modelName") or "unknown")
        model = model_name.split("/")[-1]
        cached = as_int(row.get("cachedPromptTokens"))
        prompt_total = as_int(row.get("promptTokens"))
        uncached = as_int(row.get("uncachedPromptTokens"))
        if not uncached:
            uncached = max(0, prompt_total - cached)
        usage_type = str(row.get("usageType") or "serverless")
        yield UsageEvent(
            event_id=event_id(
                "fireworks", account, model_name, row.get("startTime"), usage_type
            ),
            adapter=adapter,
            provider="fireworks",
            model=model,
            ts_ms=ts_ms,
            input_tokens=uncached,
            output_tokens=as_int(row.get("completionTokens")),
            cache_read=cached,
            cache_write=0,
            cost=as_int(row.get("costNanoUsd")) / 1_000_000_000,
            currency="USD",
            cost_mode="reported",
            session_id=account,
            source_ref=f"fireworks-api#{account}:{model_name}:{row.get('startTime')}",
            aggregate=True,
            calls=None,
        )


def _headers() -> dict[str, str]:
    key = api_key()
    if not key:
        raise RuntimeError("FIREWORKS_API_KEY not configured")
    return {"Authorization": f"Bearer {key}", "Accept": "application/json"}


def account_id(client: httpx.Client) -> str:
    configured = os.environ.get("FIREWORKS_ACCOUNT_ID", "").strip()
    if configured:
        return configured
    response = client.get("/v1/accounts")
    response.raise_for_status()
    accounts = response.json().get("accounts") or []
    if not accounts:
        raise RuntimeError("Fireworks account not found for this API key")
    name = str(accounts[0].get("name") or "")
    if not name:
        raise RuntimeError("Fireworks account id missing in response")
    return name.split("/")[-1]


def billing_usage(
    client: httpx.Client, account: str, start: datetime, end: datetime
) -> dict[str, Any]:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    response = client.get(
        f"/v1/accounts/{account}/billingUsage",
        params={
            "startTime": start.strftime(fmt),
            "endTime": end.strftime(fmt),
            "usageType": "SERVERLESS",
        },
    )
    response.raise_for_status()
    return response.json()


class FireworksUsageAdapter:
    name = "fireworks"
    kind = "usage-api"
    poll_interval_s = 900

    def __init__(self, base_url: str = API_BASE) -> None:
        self.base_url = base_url

    def fetch(self) -> list[UsageEvent]:
        end = datetime.now(timezone.utc).replace(microsecond=0)
        start = end - timedelta(days=31)
        with httpx.Client(base_url=self.base_url, headers=_headers(), timeout=30) as client:
            account = account_id(client)
            payload = billing_usage(client, account, start, end)
        return list(events_from_payload(payload, account))


class FireworksSpendAdapter:
    name = "fireworks-spend"
    kind = "spend"

    def __init__(self, base_url: str = API_BASE) -> None:
        self.base_url = base_url

    def fetch(self) -> list[BalanceSnapshot]:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        start = now.replace(day=1, hour=0, minute=0, second=0)
        with httpx.Client(base_url=self.base_url, headers=_headers(), timeout=30) as client:
            account = account_id(client)
            payload = billing_usage(client, account, start, now)
        cost_nano = sum(
            as_int(row.get("costNanoUsd"))
            for row in payload.get("serverlessCosts") or []
            if isinstance(row, dict)
        )
        cost = cost_nano / 1_000_000_000
        return [
            BalanceSnapshot(
                provider="fireworks",
                ts_ms=int(time.time() * 1000),
                currency="USD",
                total=cost,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(
                    {"account": account, "serverless_cost_usd": cost},
                    ensure_ascii=False,
                ),
                kind="spend",
                note="本计费周期 serverless 消费；Fireworks 无公开余额接口",
            )
        ]
