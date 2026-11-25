from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_float, as_int, event_id, parse_iso_ms


class CommandCodeAdapter:
    name = "commandcode"
    kind = "usage"

    def __init__(self, root: Path | None = None) -> None:
        from .. import config

        self.root = Path(root or config.COMMANDCODE_ROOT).expanduser()

    def files(self) -> Iterable[Path]:
        if not self.root.is_dir():
            return []
        return sorted(
            path
            for path in self.root.glob("*/*.jsonl")
            if not path.name.endswith(".checkpoints.jsonl")
        )

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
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
                message = record.get("message")
                if not isinstance(message, dict):
                    message = {}
                usage = record.get("usage") or message.get("usage")
                if not isinstance(usage, dict):
                    continue
                ts_ms = parse_iso_ms(record.get("timestamp"))
                if ts_ms is None:
                    continue
                model = str(record.get("model") or message.get("model") or "unknown")
                cost = as_float(usage.get("costUsd"))
                yield UsageEvent(
                    event_id=event_id(
                        "commandcode",
                        path,
                        record.get("id") or message.get("id") or lineno,
                        record.get("timestamp"),
                        line,
                    ),
                    adapter=self.name,
                    provider="commandcode",
                    model=model,
                    ts_ms=ts_ms,
                    input_tokens=as_int(usage.get("inputTokens")),
                    output_tokens=as_int(usage.get("outputTokens")),
                    cache_read=as_int(usage.get("cacheReadTokens")),
                    cache_write=as_int(usage.get("cacheWriteTokens")),
                    reasoning=as_int(usage.get("reasoningTokens")),
                    cost=cost,
                    currency="USD" if cost is not None else None,
                    cost_mode="reported" if cost is not None else "unknown",
                    session_id=path.stem,
                    source_ref=f"{path}#{lineno}",
                )
