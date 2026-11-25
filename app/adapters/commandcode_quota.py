from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

from .. import config
from .base import BalanceSnapshot

API_BASE = "https://api.commandcode.ai"
PLAN_LABELS = {
    "individual-goat": "GOAT",
    "individual-go": "Go",
    "individual-pro": "Pro",
    "individual-provider": "Provider",
    "individual-max": "Max",
    "individual-ultra": "Ultra",
    "teams-pro": "Teams Pro",
}


def api_key() -> str:
    value = os.environ.get("COMMANDCODE_API_KEY", "").strip()
    if value:
        return value
    path = Path.home() / ".commandcode" / "auth.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        value = str(data.get("apiKey") or "").strip()
        if value:
            return value
    return os.environ.get("COMMANDCODE_HARNESS_KEY", "").strip()


def build_quota_snapshot(
    payload: dict[str, Any], ts_ms: int, monthly_cap: float | None
) -> BalanceSnapshot:
    credits_root = payload.get("credits") or {}
    credits = credits_root.get("credits") or {}
    windows = credits_root.get("windowLimits") or {}
    subscription = (payload.get("subscription") or {}).get("data") or {}
    usage = payload.get("usage") or {}
    plan_id = subscription.get("planId")
    plan_label = PLAN_LABELS.get(plan_id, plan_id or "CommandCode")
    five_hour = windows.get("fiveHour") or {}
    weekly = windows.get("weekly") or {}
    remaining = credits.get("monthlyCredits")
    quota_windows = []
    if five_hour:
        quota_windows.append(
            {
                "label": "5 小时",
                "used": five_hour.get("used"),
                "limit": five_hour.get("cap"),
                "reset_at_ms": five_hour.get("resetAt"),
                "unit": "USD",
            }
        )
    if weekly:
        quota_windows.append(
            {
                "label": "本周",
                "used": weekly.get("used"),
                "limit": weekly.get("cap"),
                "reset_at_ms": weekly.get("resetAt"),
                "unit": "USD",
            }
        )
    if monthly_cap is not None and remaining is not None:
        quota_windows.append(
            {
                "label": "本月",
                "used": max(0.0, monthly_cap - float(remaining)),
                "limit": monthly_cap,
                "reset_at_ms": None,
                "unit": "USD",
            }
        )
    raw = {
        "credits": credits_root,
        "subscription": payload.get("subscription"),
        "usage": usage,
        "whoami": payload.get("whoami"),
        "monthly_cap": monthly_cap,
        "plan_id": plan_id,
        "plan_label": plan_label,
        "windows": quota_windows,
    }
    return BalanceSnapshot(
        provider="commandcode",
        ts_ms=ts_ms,
        currency="USD",
        total=credits.get("monthlyCredits"),
        granted=credits.get("freeCredits"),
        topped_up=credits.get("purchasedCredits"),
        raw_json=json.dumps(raw, ensure_ascii=False),
        kind="quota",
        note=f"{plan_label} · 剩余月度额度",
    )


class CommandCodeQuotaAdapter:
    name = "commandcode-quota"
    kind = "quota"

    def __init__(self, key: str | None = None, base_url: str = API_BASE) -> None:
        self.key = key if key is not None else api_key()
        self.base_url = base_url

    def fetch(self) -> list[BalanceSnapshot]:
        if not self.key:
            raise RuntimeError("CommandCode API key not configured")
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        with httpx.Client(base_url=self.base_url, headers=headers, timeout=20) as client:
            whoami = client.get("/alpha/whoami", params={"limits": "1"})
            whoami.raise_for_status()
            credits = client.get("/alpha/billing/credits")
            credits.raise_for_status()
            subscriptions = client.get("/alpha/billing/subscriptions")
            subscriptions.raise_for_status()
            usage = client.get("/alpha/usage/summary")
            usage.raise_for_status()
        payload = {
            "whoami": whoami.json(),
            "credits": credits.json(),
            "subscription": subscriptions.json(),
            "usage": usage.json(),
        }
        plan = config.PLANS.get("commandcode") or {}
        cap = plan.get("monthly_credits_usd")
        return [
            build_quota_snapshot(
                payload,
                int(time.time() * 1000),
                float(cap) if cap is not None else None,
            )
        ]
