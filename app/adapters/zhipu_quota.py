from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from .base import BalanceSnapshot

DEFAULT_URL = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"


def _key_from_opencode() -> str:
    path = Path.home() / ".config/opencode/opencode.json"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    try:
        config = json.loads(text)
    except json.JSONDecodeError:
        return ""
    provider = (config.get("provider") or {}).get("zhipuai-coding-plan") or {}
    options = provider.get("options") or {}
    return str(options.get("apiKey") or "")


def api_key() -> str:
    return (
        os.environ.get("ZHIPU_API_KEY", "").strip()
        or os.environ.get("ZAI_API_KEY", "").strip()
        or _key_from_opencode()
    )


def windows_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    windows: list[dict[str, Any]] = []
    for item in data.get("limits") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "TOKENS_LIMIT":
            unit = item.get("unit")
            label = "5 小时" if unit == 3 else "本周" if unit == 6 else "Token 窗口"
            percentage = item.get("percentage")
            windows.append(
                {
                    "label": label,
                    "used_pct": percentage,
                    "remaining_pct": 100 - percentage if isinstance(percentage, (int, float)) else None,
                    "reset_at_ms": item.get("nextResetTime"),
                    "kind": "percent",
                }
            )
        elif kind == "TIME_LIMIT":
            windows.append(
                {
                    "label": "本月 MCP",
                    "used": item.get("currentValue"),
                    "limit": item.get("usage"),
                    "remaining": item.get("remaining"),
                    "used_pct": item.get("percentage"),
                    "reset_at_ms": item.get("nextResetTime"),
                    "kind": "count",
                }
            )
    return windows


def plan_label(level: str | None) -> str:
    if not level:
        return "GLM Coding Plan"
    return f"GLM Coding {level[:1].upper()}{level[1:]}"


class ZhipuQuotaAdapter:
    name = "zhipu-quota"
    kind = "quota"

    def __init__(self, key: str | None = None, url: str | None = None) -> None:
        self.key = key if key is not None else api_key()
        self.url = url or os.environ.get("ZHIPU_QUOTA_URL", DEFAULT_URL)

    def fetch(self) -> list[BalanceSnapshot]:
        if not self.key:
            raise RuntimeError("Zhipu API key not configured")
        response = httpx.get(
            self.url,
            headers={
                "Authorization": f"Bearer {self.key}",
                "Accept-Language": "en-US,en",
                "Content-Type": "application/json",
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        level = data.get("level")
        label = plan_label(level)
        raw = {
            "plan_label": label,
            "level": level,
            "windows": windows_from_payload(payload),
            "raw": payload,
        }
        return [
            BalanceSnapshot(
                provider="zhipu",
                ts_ms=int(time.time() * 1000),
                currency=None,
                total=None,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(raw, ensure_ascii=False),
                kind="quota",
                note=f"{label} · 套餐用量",
            )
        ]
