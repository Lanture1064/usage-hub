from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

from .base import BalanceSnapshot, parse_iso_ms

DEFAULT_URL = "https://api.kimi.com/coding/v1/usages"
USER_AGENT = "KimiCLI/1.6"


def _key_from_opencode() -> str:
    path = Path.home() / ".local/share/opencode/auth.json"
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    for name in ("kimi-for-coding", "moonshotai-cn", "moonshotai"):
        entry = data.get(name)
        if isinstance(entry, dict):
            key = str(entry.get("key") or "").strip()
            if key:
                return key
    return ""


def api_key() -> str:
    return os.environ.get("KIMI_API_KEY", "").strip() or _key_from_opencode()


def _window_label(window: dict[str, Any]) -> str:
    duration = window.get("duration")
    unit = window.get("timeUnit")
    if not isinstance(duration, (int, float)):
        return "时间窗"
    if unit == "TIME_UNIT_MINUTE":
        minutes = duration
    elif unit == "TIME_UNIT_HOUR":
        minutes = duration * 60
    elif unit == "TIME_UNIT_DAY":
        minutes = duration * 1440
    else:
        minutes = duration
    if minutes % 1440 == 0:
        return f"{int(minutes // 1440)} 天"
    if minutes % 60 == 0:
        return f"{int(minutes // 60)} 小时"
    return f"{int(minutes)} 分钟"


def windows_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    usage = payload.get("usage")
    if isinstance(usage, dict):
        windows.append(
            {
                "label": "周配额",
                "used": usage.get("used"),
                "limit": usage.get("limit"),
                "remaining": usage.get("remaining"),
                "reset_at_ms": parse_iso_ms(usage.get("resetTime")),
                "kind": "count",
            }
        )
    for item in payload.get("limits") or []:
        if not isinstance(item, dict):
            continue
        detail = item.get("detail") or {}
        limit = detail.get("limit")
        remaining = detail.get("remaining")
        used = detail.get("used")
        if used is None and limit is not None and remaining is not None:
            try:
                used = float(limit) - float(remaining)
            except (TypeError, ValueError):
                used = None
        windows.append(
            {
                "label": _window_label(item.get("window") or {}),
                "used": used,
                "limit": limit,
                "remaining": remaining,
                "reset_at_ms": parse_iso_ms(detail.get("resetTime")),
                "kind": "count",
            }
        )
    return windows


def _extra(payload: dict[str, Any]) -> dict[str, Any]:
    wallet = payload.get("booster_wallet") or {}
    balance = wallet.get("balance") or {}
    monthly = wallet.get("monthlyUsed") or {}
    monthly_cny = None
    if monthly.get("priceInCents") is not None:
        try:
            monthly_cny = float(monthly["priceInCents"]) / 100
        except (TypeError, ValueError):
            monthly_cny = None
    return {
        "booster_remaining": balance.get("amountLeft"),
        "booster_total": balance.get("amount"),
        "booster_unit": balance.get("unit"),
        "monthly_used_cny": monthly_cny,
        "limit_5h_used_ratio": (payload.get("usages") or {}).get("limit_5h", {}).get("used_ratio"),
        "limit_7d_used_ratio": (payload.get("usages") or {}).get("limit_7d", {}).get("used_ratio"),
    }


class KimiQuotaAdapter:
    name = "kimi-quota"
    kind = "quota"

    def __init__(self, key: str | None = None, url: str | None = None) -> None:
        self.key = key if key is not None else api_key()
        self.url = url or os.environ.get("KIMI_USAGE_URL", DEFAULT_URL)

    def fetch(self) -> list[BalanceSnapshot]:
        if not self.key:
            raise RuntimeError("Kimi API key not configured")
        response = httpx.get(
            self.url,
            headers={
                "Authorization": f"Bearer {self.key}",
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        raw = {
            "plan_label": "Kimi Coding Plan",
            "windows": windows_from_payload(payload),
            "extra": _extra(payload),
            "raw": payload,
        }
        return [
            BalanceSnapshot(
                provider="kimi",
                ts_ms=int(time.time() * 1000),
                currency=None,
                total=None,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(raw, ensure_ascii=False),
                kind="quota",
                note="Kimi Coding Plan · 套餐用量",
            )
        ]
