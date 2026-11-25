from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_int, event_id, parse_iso_ms


class CodexAdapter:
    name = "codex"
    kind = "usage"

    def __init__(self, root: Path | None = None) -> None:
        from .. import config

        self.root = Path(root or config.CODEX_ROOT).expanduser()

    def files(self) -> Iterable[Path]:
        if not self.root.is_dir():
            return []
        return sorted(self.root.glob("**/rollout-*.jsonl"))

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        model: str | None = None
        session_id: str | None = None
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for lineno, line in enumerate(handle, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    continue
                record_type = record.get("type")
                if record_type == "session_meta":
                    session_id = str(
                        payload.get("session_id") or payload.get("id") or path.stem
                    )
                    continue
                if record_type == "turn_context":
                    model = str(payload.get("model") or model or "unknown")
                    continue
                if record_type != "event_msg" or payload.get("type") != "token_count":
                    continue
                info = payload.get("info")
                if not isinstance(info, dict):
                    continue
                usage = info.get("last_token_usage")
                if not isinstance(usage, dict):
                    continue
                ts_ms = parse_iso_ms(record.get("timestamp"))
                if ts_ms is None:
                    continue
                cached = as_int(usage.get("cached_input_tokens"))
                cache_write = as_int(usage.get("cache_write_input_tokens"))
                input_total = as_int(usage.get("input_tokens"))
                input_uncached = max(0, input_total - cached - cache_write)
                yield UsageEvent(
                    event_id=event_id("codex", path, record.get("timestamp"), line),
                    adapter=self.name,
                    provider="codex",
                    model=model or "unknown",
                    ts_ms=ts_ms,
                    input_tokens=input_uncached,
                    output_tokens=as_int(usage.get("output_tokens")),
                    cache_read=cached,
                    cache_write=cache_write,
                    reasoning=as_int(usage.get("reasoning_output_tokens")),
                    cost=None,
                    currency=None,
                    cost_mode="included",
                    session_id=session_id or path.stem,
                    source_ref=f"{path}#{lineno}",
                )
