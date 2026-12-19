from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_int, event_id
from .dsh_pricing import deepseek_model_spend

ZSTD = shutil.which("zstd")


GATEWAY_NAMES = {"magpie"}


def map_provider(name: str, model: str = "") -> str:
    if name.startswith("deepseek"):
        return "deepseek"
    if name.startswith("moonshot") or name.startswith("kimi"):
        return "kimi"
    if name.startswith("zhipu") or name.startswith("zai"):
        return "zhipu"
    if name.startswith("commandcode"):
        return "commandcode"
    if name.startswith("strata"):
        return "strata"
    if name in GATEWAY_NAMES:
        # magpie is the gateway dsh went through, not the vendor it billed.
        # The model's first segment names a provider (commandcode-plan/…), a
        # routing group (auto/…, group/…) or nothing; groups say no vendor.
        head, sep, _ = model.partition("/")
        if sep and head and head != "auto" and head != "group":
            return map_provider(head)
        return "unknown"
    return name or "unknown"


def events_from_lines(
    lines: Iterable[str],
    session_id: str,
    source_ref: str,
) -> Iterator[UsageEvent]:
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant/message":
            continue
        data = record.get("data")
        if not isinstance(data, dict):
            continue
        usage = data.get("usage")
        if not isinstance(usage, dict):
            continue
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        source = message.get("source") if isinstance(message.get("source"), dict) else {}
        try:
            ts_ms = int(record.get("time"))
        except (TypeError, ValueError):
            continue
        provider = map_provider(str(source.get("provider") or "unknown"), str(source.get("model") or ""))
        model = str(source.get("model") or "unknown")
        input_tokens = as_int(usage.get("inputTokens"))
        cache_read = as_int(usage.get("cacheReadTokens"))
        cache_write = as_int(usage.get("cacheWriteTokens"))
        output_tokens = as_int(usage.get("outputTokens"))
        cost = None
        currency = None
        cost_mode = "unknown"
        if provider == "deepseek":
            cost = deepseek_model_spend(
                model, input_tokens, cache_read, cache_write, output_tokens, ts_ms
            )
            if cost is not None:
                currency = "CNY"
                cost_mode = "computed"
        message_id = message.get("id") or line
        replay = source.get("replayState")
        response = replay.get("response") if isinstance(replay, dict) else None
        response_id = response.get("responseId") if isinstance(response, dict) else None
        yield UsageEvent(
            event_id=event_id("dsh-session", session_id, message_id),
            adapter="dsh-sessions",
            provider=provider,
            model=model,
            ts_ms=ts_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read=cache_read,
            cache_write=cache_write,
            cost=cost,
            currency=currency,
            cost_mode=cost_mode,
            request_id=str(response_id) if response_id else None,
            session_id=session_id,
            source_ref=f"{source_ref}#{lineno}",
        )


def _session_id(lines: list[str], fallback: str) -> str:
    for line in lines[:5]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("type") == "session":
            value = record.get("id")
            if value:
                return str(value)
    return fallback


class DshSessionAdapter:
    name = "dsh-sessions"
    kind = "usage"

    def __init__(self, root: Path | None = None) -> None:
        from .. import config

        self.root = Path(root or config.DSH_SESSIONS).expanduser()

    def files(self) -> Iterable[Path]:
        if not self.root.is_dir():
            return []
        return sorted(self.root.glob("**/session.v4.jsonl.zstd"))

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        if not ZSTD:
            raise RuntimeError("zstd not found in PATH")
        result = subprocess.run(
            [ZSTD, "-d", "-c", str(path)],
            capture_output=True,
            timeout=300,
            check=False,
        )
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(f"zstd failed: {message}")
        text = result.stdout.decode("utf-8", "replace")
        lines = text.splitlines()
        session_id = _session_id(lines, path.parent.name)
        yield from events_from_lines(
            lines, session_id, str(path)
        )
