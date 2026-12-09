from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_int, event_id, parse_iso_ms


def _session_id(path: Path) -> str:
    """Return the conversation UUID for `<brain>/<conv_id>/.system_generated/logs/transcript.jsonl`."""
    if (
        len(path.parents) >= 3
        and path.parent.name == "logs"
        and path.parents[1].name == ".system_generated"
    ):
        return path.parents[2].name
    return path.parent.name or path.stem


class AntigravityAdapter:
    """Read per-step token usage from Antigravity's local transcript logs.

    Both `agy` CLI and ACP sessions mirror each conversation into
    `~/.gemini/antigravity-cli/brain/<conversation_id>/.system_generated/logs/transcript.jsonl`.
    `input_tokens` is uncached input only (the next step's `cache_read_tokens`
    matches the previous step's `input_tokens + cache_read_tokens`), and
    `output_tokens` already includes thinking tokens. Subagents write their own
    conversation directories, so scanning the brain tree covers them without
    double-counting.
    """

    name = "antigravity"
    kind = "usage"

    def __init__(self, root: Path | None = None) -> None:
        from .. import config

        self.root = Path(root or config.ANTIGRAVITY_BRAIN).expanduser()

    def files(self) -> Iterable[Path]:
        if not self.root.is_dir():
            return []
        return sorted(self.root.glob("*/.system_generated/logs/transcript.jsonl"))

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        session_id = _session_id(path)
        last_model: str | None = None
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
                record_model = str(record.get("model") or "").strip()
                if record_model:
                    last_model = record_model
                status = str(record.get("status") or "").strip().upper()
                if status and status != "DONE":
                    continue
                input_tokens = as_int(record.get("input_tokens"))
                cache_read = as_int(record.get("cache_read_tokens"))
                cache_write = as_int(record.get("cache_write_tokens"))
                output_tokens = as_int(record.get("output_tokens"))
                if input_tokens <= 0 and cache_read <= 0 and cache_write <= 0 and output_tokens <= 0:
                    continue
                ts_ms = parse_iso_ms(record.get("created_at"))
                if ts_ms is None:
                    continue
                step_index = record.get("step_index")
                step_key = step_index if step_index is not None else lineno
                # Compaction `CHECKPOINT` steps carry token counts without a
                # `model` field; fall back to the session's last seen model.
                model = record_model or last_model or "unknown"
                yield UsageEvent(
                    event_id=event_id("antigravity", session_id, step_key),
                    adapter=self.name,
                    provider="antigravity",
                    model=model,
                    ts_ms=ts_ms,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    reasoning=as_int(
                        record.get("reasoning_tokens") or record.get("thinking_tokens")
                    ),
                    cost=None,
                    currency=None,
                    cost_mode="included",
                    session_id=session_id,
                    source_ref=f"{path}#{lineno}",
                )
