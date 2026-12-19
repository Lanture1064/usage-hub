from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import BalanceSnapshot, as_float, parse_iso_ms


def _window_label(minutes: Any) -> str:
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return "时间窗"
    if value == 300:
        return "5 小时"
    if value == 10080:
        return "本周"
    if value and value % 1440 == 0:
        return f"{value // 1440} 天"
    if value and value % 60 == 0:
        return f"{value // 60} 小时"
    return f"{value} 分钟" if value else "时间窗"


def windows_from_rate_limits(
    payload: dict[str, Any], now_ms: int
) -> list[dict[str, Any]]:
    """Turn Codex's ``rate_limits`` block into dashboard quota windows.

    ``resets_at`` is Unix seconds. Once a window's reset time has passed, the
    snapshot is older than the window and the next window starts from zero
    usage; keep that explicit instead of showing a stale percentage.
    """
    windows: list[dict[str, Any]] = []
    for key in ("primary", "secondary"):
        window = payload.get(key)
        if not isinstance(window, dict):
            continue
        used = as_float(window.get("used_percent"))
        if used is None:
            continue
        minutes = window.get("window_minutes")
        reset = as_float(window.get("resets_at"))
        reset_ms = int(reset * 1000) if reset else None
        stale = bool(reset_ms and reset_ms <= now_ms)
        if stale:
            used = 0.0
        windows.append(
            {
                "label": _window_label(minutes),
                "used_pct": used,
                "remaining_pct": max(0.0, 100.0 - used),
                "reset_at_ms": None if stale else reset_ms,
                "window_minutes": minutes,
                "stale": stale,
                "kind": "percent",
            }
        )
    return windows


def latest_rate_limits(
    root: Path,
) -> tuple[int | None, dict[str, Any], Path] | None:
    best: tuple[int | None, dict[str, Any], Path] | None = None
    for path in sorted(root.glob("**/rollout-*.jsonl")):
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                line = line.strip()
                if not line or "rate_limits" not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                limits = payload.get("rate_limits")
                if not isinstance(limits, dict):
                    continue
                # Calls magpie answers itself (routing groups) come back with
                # every window null. They say nothing about the plan, so they
                # must not hide the last reading that did.
                if not any(isinstance(limits.get(key), dict)
                           for key in ("primary", "secondary")):
                    continue
                ts_ms = parse_iso_ms(record.get("timestamp"))
                if best is None or (ts_ms or 0) > (best[0] or 0):
                    best = (ts_ms, limits, path)
    return best


class CodexQuotaAdapter:
    name = "codex-quota"
    kind = "quota"
    # magpie reads the account itself; this session-log copy is the fallback,
    # dropped whenever magpie's poll produced a Codex snapshot of its own.
    provider = "codex"
    yields_to = "magpie-quota"

    def __init__(self, root: Path | None = None) -> None:
        from .. import config

        self.root = Path(root or config.CODEX_ROOT).expanduser()

    def fetch(self) -> list[BalanceSnapshot]:
        if not self.root.is_dir():
            raise RuntimeError("Codex sessions directory not found")
        found = latest_rate_limits(self.root)
        if found is None:
            raise RuntimeError("no rate_limits found in Codex session logs")
        sample_ms, limits, path = found
        now_ms = int(time.time() * 1000)
        windows = windows_from_rate_limits(limits, now_ms)
        if not windows:
            raise RuntimeError("rate_limits had no usable windows")
        stale = [window["label"] for window in windows if window.get("stale")]

        note = "Codex 套餐 · 最近一次调用快照"
        if sample_ms:
            note += f" {datetime.fromtimestamp(sample_ms / 1000).strftime('%m-%d %H:%M')}"
        if stale:
            note += f" · {'、'.join(stale)}窗口已重置"

        plan_type = limits.get("plan_type")
        plan_label = f"ChatGPT {str(plan_type).title()}" if plan_type else "Codex 套餐"
        raw = {
            "plan_label": plan_label,
            "windows": windows,
            "extra": {
                "limit_id": limits.get("limit_id"),
                "credits": limits.get("credits"),
                "rate_limit_reached_type": limits.get("rate_limit_reached_type"),
                "sample_at_ms": sample_ms,
                "stale_windows": stale,
                "source": str(path),
            },
            "raw": limits,
        }
        return [
            BalanceSnapshot(
                provider=self.provider,
                ts_ms=now_ms,
                currency=None,
                total=None,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(raw, ensure_ascii=False),
                kind="quota",
                note=note,
            )
        ]
