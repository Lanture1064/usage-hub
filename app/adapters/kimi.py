from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_int, event_id


def _session_id(path: Path) -> str | None:
    for parent in path.parents:
        if parent.name.startswith("session_"):
            return parent.name
    return None


class KimiAdapter:
    name = "kimi"
    kind = "usage"

    def __init__(self, root: Path | None = None) -> None:
        from .. import config

        self.root = Path(root or config.KIMI_ROOT).expanduser()

    def files(self) -> Iterable[Path]:
        if not self.root.is_dir():
            return []
        return sorted(self.root.glob("**/wire.jsonl"))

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
                if not isinstance(record, dict) or record.get("type") != "usage.record":
                    continue
                usage = record.get("usage")
                if not isinstance(usage, dict):
                    continue
                try:
                    ts_ms = int(record["time"])
                except (KeyError, TypeError, ValueError):
                    continue
                model = str(record.get("model") or "unknown")
                if model.startswith("kimi-code/"):
                    model = model[len("kimi-code/") :]
                yield UsageEvent(
                    event_id=event_id("kimi", path, line),
                    adapter=self.name,
                    provider="kimi",
                    model=model,
                    ts_ms=ts_ms,
                    input_tokens=as_int(usage.get("inputOther")),
                    output_tokens=as_int(usage.get("output")),
                    cache_read=as_int(usage.get("inputCacheRead")),
                    cache_write=as_int(usage.get("inputCacheCreation")),
                    cost=None,
                    currency=None,
                    cost_mode="included",
                    session_id=_session_id(path),
                    source_ref=f"{path}#{lineno}",
                )
