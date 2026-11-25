from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import BalanceSnapshot, parse_iso_ms
from .magpie import map_provider

BINARY = "magpie"

CURRENCY_BY_SYMBOL = {"$": "USD", "¥": "CNY", "€": "EUR", "£": "GBP"}
MONEY_RE = re.compile(r"^\s*([$¥€£])?\s*(-?[\d,]+(?:\.\d+)?)\s*$")

# Providers the hub queries itself, so magpie's copy would only duplicate them.
COVERED_ELSEWHERE = {"deepseek", "commandcode", "codex", "kimi", "zhipu"}


def parse_money(text: object) -> tuple[str | None, float | None]:
    """Read magpie's "$50.27" / "¥83.28" into a currency and an amount."""
    if not isinstance(text, str):
        return None, None
    match = MONEY_RE.match(text)
    if not match:
        return None, None
    symbol, amount = match.groups()
    try:
        value = float(amount.replace(",", ""))
    except ValueError:
        return None, None
    return CURRENCY_BY_SYMBOL.get(symbol or ""), value


def _run(binary: str, args: list[str]) -> Any:
    result = subprocess.run(
        [binary, *args, "--json"],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"magpie {' '.join(args)} failed: {message or 'no output'}")
    return json.loads(result.stdout.decode("utf-8", "replace") or "null")


def _reset_credits(accounts: Any) -> list[dict[str, Any]]:
    credits: list[dict[str, Any]] = []
    for account in accounts or []:
        if not isinstance(account, dict):
            continue
        resets = account.get("resets") or {}
        provider = account.get("provider")
        for item in resets.get("each") or []:
            if not isinstance(item, dict):
                continue
            credits.append(
                {
                    "provider": provider,
                    "until_ms": parse_iso_ms(item.get("until")),
                    "id": item.get("id"),
                }
            )
    return credits


def _windows(accounts: Any) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    for account in accounts or []:
        if not isinstance(account, dict):
            continue
        for window in account.get("windows") or []:
            if not isinstance(window, dict):
                continue
            windows.append(
                {
                    "provider": account.get("provider"),
                    "plan": account.get("plan"),
                    "user": account.get("user"),
                    "label": _window_label(window.get("name")),
                    "used": window.get("used"),
                    "remaining": window.get("remaining"),
                    "display": window.get("display"),
                    "reset_at_ms": parse_iso_ms(window.get("resetsAt")),
                    "read_at_ms": parse_iso_ms(account.get("readAt")),
                }
            )
    return windows


def history_lines(payload: Any) -> list[dict[str, Any]]:
    """Flatten magpie's 45-day window history into per-window readings."""
    readings: list[dict[str, Any]] = []
    for entry in payload or []:
        if not isinstance(entry, dict):
            continue
        provider = entry.get("provider")
        user = entry.get("user")
        for line in entry.get("lines") or []:
            if not isinstance(line, dict):
                continue
            points = [
                {
                    "at_ms": parse_iso_ms(point.get("at")),
                    "left": point.get("left"),
                    "window_start_ms": parse_iso_ms(point.get("start")),
                    "reset_at_ms": parse_iso_ms(point.get("resetsAt")),
                }
                for point in line.get("points") or []
                if isinstance(point, dict)
            ]
            if not points:
                continue
            readings.append(
                {
                    "provider": provider,
                    "user": user,
                    "label": line.get("name"),
                    "points": points,
                }
            )
    return readings


def _window_label(name: object) -> str:
    """magpie names windows in English; the dashboard reads them in Chinese."""
    text = str(name or "").strip().lower()
    known = {
        "5 hours": "5 小时",
        "7 days": "本周",
        "month": "本月",
        "credits": "额度",
        "weekly": "本周",
        "extra usage": "额外用量",
        "image generation": "图像生成",
    }
    return known.get(text, str(name or "窗口"))


def _window_entry(item: dict[str, Any]) -> dict[str, Any]:
    """One magpie window, in the shape the dashboard's quota windows take."""
    used = item.get("used")
    remaining = item.get("remaining")
    currency, amount = parse_money(item.get("display"))
    unit = item.get("unit")
    entry: dict[str, Any] = {
        "label": _window_label(item.get("name")),
        "used": used,
        "remaining": remaining,
        "display": item.get("display"),
        "reset_at_ms": parse_iso_ms(item.get("resetsAt")),
    }
    if currency and amount is not None:
        # "9.52 / 70.00 credits" leaves only the remaining amount known here;
        # the raw display still carries the pair for the card to show.
        entry["unit"] = currency
        entry["used_pct"] = None
    elif used is not None and remaining is not None:
        total = float(used) + float(remaining)
        entry["used_pct"] = (float(used) / total * 100) if total else 0.0
    if unit:
        entry["unit"] = unit
    return entry


def provider_snapshots(quota: Any, now_ms: int) -> list[BalanceSnapshot]:
    """One snapshot per provider magpie reports, so the page lists them all.

    magpie already asks every provider it knows for its own balance or plan,
    so this is the one place that covers accounts the hub has no adapter for.
    Providers whose own adapter reads the vendor's API directly are left out:
    two snapshots for one provider would be decided by whichever wrote last.
    """
    snapshots: list[BalanceSnapshot] = []
    for entry in quota or []:
        if not isinstance(entry, dict):
            continue
        name = map_provider(entry.get("provider"))
        if not name or name == "unknown":
            continue
        kind = entry.get("kind")
        if name in COVERED_ELSEWHERE:
            continue
        if kind == "balance":
            currency, amount = parse_money(entry.get("balance"))
            if amount is None and entry.get("error"):
                continue
            snapshots.append(
                BalanceSnapshot(
                    provider=name,
                    ts_ms=now_ms,
                    currency=currency,
                    total=amount,
                    granted=None,
                    topped_up=None,
                    raw_json=json.dumps(entry, ensure_ascii=False),
                    kind="balance",
                    note=f"magpie 读取 · {entry.get('readAt') or '时间未知'}",
                )
            )
            continue
        windows = [
            _window_entry(item)
            for item in entry.get("windows") or []
            if isinstance(item, dict)
        ]
        if not windows:
            continue
        note = "magpie 网关 · 套餐用量"
        if entry.get("plan"):
            note += f" · {entry['plan']}"
        snapshots.append(
            BalanceSnapshot(
                provider=name,
                ts_ms=now_ms,
                currency=None,
                total=None,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(
                    {"plan_label": entry.get("plan"), "windows": windows}, ensure_ascii=False
                ),
                kind="quota",
                note=note,
            )
        )
    return snapshots


class MagpieQuotaAdapter:
    name = "magpie-quota"
    kind = "quota"

    def __init__(self, binary: str = BINARY) -> None:
        self.binary = binary

    def fetch(self) -> list[BalanceSnapshot]:
        # Each call is a separate magpie process: `quota` asks every vendor for
        # its balance and takes ~16s here, so ask all three at once.
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            accounts_f = pool.submit(_run, self.binary, ["accounts"])
            quota_f = pool.submit(_run, self.binary, ["quota"])
            history_f = pool.submit(_run, self.binary, ["quota", "history"])

            def settle(future: concurrent.futures.Future, default: Any) -> Any:
                try:
                    return future.result()
                except (RuntimeError, json.JSONDecodeError):
                    return default

            accounts = settle(accounts_f, [])
            quota = settle(quota_f, [])
            history = settle(history_f, [])
        now_ms = int(time.time() * 1000)
        resets = _reset_credits(accounts)
        raw = {
            "gateway_note": "网关侧补充；额度权威值以各官方接口为准",
            "accounts": accounts,
            "windows": _windows(accounts),
            "reset_credits": resets,
            "history": history_lines(history),
            "quota": quota,
        }
        next_reset = min(
            (item["until_ms"] for item in resets if item["until_ms"]), default=None
        )
        note = "magpie 网关 · 账户与重置额度"
        if next_reset:
            note += f" · 下次重置 {datetime.fromtimestamp(next_reset / 1000).strftime('%m-%d %H:%M')}"
        return [
            BalanceSnapshot(
                provider="magpie",
                ts_ms=now_ms,
                currency=None,
                total=None,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(raw, ensure_ascii=False),
                kind="quota",
                note=note,
            ),
            *provider_snapshots(quota, now_ms),
        ]
