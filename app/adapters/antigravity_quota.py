from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config
from .base import BalanceSnapshot, as_float, parse_iso_ms

DEFAULT_BINARY = "agy"
DEFAULT_PLAN_LABEL = "Google AI Pro"

# Antigravity bills one AI Pro subscription across model groups; each group has
# its own weekly and five-hour window. The CLI names the groups in prose, so
# keep the mapping here instead of paraphrasing whatever it says today.
GROUP_LABELS = {
    "gemini models": "Gemini",
    "claude and gpt models": "Claude/GPT",
}
WINDOW_LABELS = {
    "weekly": "本周",
    "5h": "5 小时",
}


def resolve_binary(binary: str | None = None) -> str:
    """Find `agy`: explicit argument, then env, then PATH, then Homebrew.

    The hub runs as a launchd user agent, which gets a bare PATH; the absolute
    fallbacks are what keep the collector working there.
    """
    for candidate in (
        binary,
        os.environ.get("ANTIGRAVITY_CLI"),
        DEFAULT_BINARY,
        "/opt/homebrew/bin/agy",
        str(Path.home() / ".local/bin/agy"),
    ):
        if not candidate:
            continue
        found = shutil.which(str(candidate))
        if found:
            return found
    return DEFAULT_BINARY


def _command_data(payload: dict[str, Any]) -> dict[str, Any] | None:
    command = payload.get("command")
    if not isinstance(command, dict):
        return None
    data = command.get("data")
    return data if isinstance(data, dict) else None


def parse_usage(stdout: str) -> dict[str, Any] | None:
    """Pick the JSON object out of `agy usage --json` output.

    The language server logs to stderr, but a wrapper or a future build may
    interleave lines, so read the last line that is a usage payload rather than
    assuming stdout is a single document.
    """
    for line in reversed(str(stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and _command_data(payload) is not None:
            return payload
    return None


def _group_label(name: object) -> str:
    text = str(name or "").strip()
    return GROUP_LABELS.get(text.lower(), text or "Antigravity")


def _window_label(value: object) -> str:
    text = str(value or "").strip()
    return WINDOW_LABELS.get(text.lower(), text or "窗口")


def windows_from_usage(payload: dict[str, Any], now_ms: int) -> list[dict[str, Any]]:
    """One window per group and length, in the shape the dashboard meters take.

    `remaining_fraction` is the only number the CLI reports: quota is consumed
    by token cost, not by request count, so there is no used/limit pair to show.
    """
    data = _command_data(payload) or {}
    windows: list[dict[str, Any]] = []
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        group_label = _group_label(group.get("name"))
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            remaining = as_float(bucket.get("remaining_fraction"))
            if remaining is None:
                continue
            remaining = min(1.0, max(0.0, remaining))
            reset_ms = parse_iso_ms(bucket.get("reset_time"))
            # A reset time already behind us means the window rolled over and the
            # next one starts empty; showing the old percentage would be a lie.
            stale = bool(reset_ms and reset_ms <= now_ms)
            used = 0.0 if stale else round((1.0 - remaining) * 100, 2)
            windows.append(
                {
                    "label": f"{group_label} · {_window_label(bucket.get('window') or bucket.get('id'))}",
                    "used_pct": used,
                    "remaining_pct": round(100.0 - used, 2),
                    "remaining_fraction": None if stale else round(remaining, 6),
                    "reset_at_ms": None if stale or not reset_ms else reset_ms,
                    "window": bucket.get("window"),
                    "bucket": bucket.get("id"),
                    "stale": stale,
                    "kind": "percent",
                }
            )
    return windows


def build_snapshot(
    payload: dict[str, Any], now_ms: int, plan_label: str = DEFAULT_PLAN_LABEL
) -> BalanceSnapshot:
    windows = windows_from_usage(payload, now_ms)
    if not windows:
        raise RuntimeError("agy usage returned no quota windows")
    data = _command_data(payload) or {}
    groups = [
        {"name": _group_label(group.get("name")), "models": group.get("description")}
        for group in data.get("groups") or []
        if isinstance(group, dict)
    ]
    stale = [window["label"] for window in windows if window["stale"]]
    raw = {
        "plan_label": plan_label,
        "windows": windows,
        "extra": {
            "sample_at_ms": now_ms,
            "groups": groups,
            "stale_windows": stale,
            "source": "agy usage --json",
        },
    }
    note = f"{plan_label} · Antigravity 订阅窗口"
    next_reset = min(
        (window["reset_at_ms"] for window in windows if window["reset_at_ms"]),
        default=None,
    )
    if next_reset:
        soonest = datetime.fromtimestamp(next_reset / 1000).strftime("%m-%d %H:%M")
        note += f" · 最近 {soonest} 重置"
    return BalanceSnapshot(
        provider="antigravity",
        ts_ms=now_ms,
        currency=None,
        total=None,
        granted=None,
        topped_up=None,
        raw_json=json.dumps(raw, ensure_ascii=False),
        kind="quota",
        note=note,
    )


class AntigravityQuotaAdapter:
    """Read the AI Pro quota `agy` keeps for the signed-in account.

    There is no quota HTTP endpoint to call directly: the language server holds
    the OAuth token and answers the CLI. `agy usage --json` costs ~10 s because
    it boots that server, which is why the balance poll (15 min) suits it.
    """

    name = "antigravity-quota"
    kind = "quota"

    def __init__(self, binary: str | None = None, timeout: float = 120.0) -> None:
        self.binary = resolve_binary(binary or config.ANTIGRAVITY_CLI)
        self.timeout = timeout

    def fetch(self) -> list[BalanceSnapshot]:
        result = subprocess.run(
            [self.binary, "usage", "--json"],
            capture_output=True,
            timeout=self.timeout,
            check=False,
        )
        stdout = result.stdout.decode("utf-8", "replace")
        payload = parse_usage(stdout)
        if payload is None:
            stderr = result.stderr.decode("utf-8", "replace").strip()
            detail = stderr.splitlines()[-1] if stderr else "no output"
            raise RuntimeError(
                f"{self.binary} usage produced no JSON (exit {result.returncode}): {detail[:300]}"
            )
        status = str(payload.get("status") or "").upper()
        if status and status != "SUCCESS":
            response = str(payload.get("response") or "").strip()
            raise RuntimeError(f"{self.binary} usage failed: {status} {response[:200]}")
        plan = config.PLANS.get("antigravity") or {}
        plan_label = str(plan.get("label") or DEFAULT_PLAN_LABEL)
        return [build_snapshot(payload, int(time.time() * 1000), plan_label)]
