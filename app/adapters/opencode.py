from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .. import config
from .base import UsageEvent, as_float, as_int, event_id


def map_provider(provider_id: str) -> str:
    if provider_id.startswith("zhipuai"):
        return "zhipu"
    if provider_id.startswith("moonshot") or provider_id.startswith("kimi"):
        return "kimi"
    if provider_id.startswith("minimax"):
        return "minimax"
    return provider_id or "unknown"


class OpenCodeAdapter:
    name = "opencode"
    kind = "usage"

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or config.OPENCODE_ROOT).expanduser()

    def files(self) -> Iterable[Path]:
        if not self.root.is_dir():
            return []
        return sorted(self.root.glob("ses_*/msg_*.json"))

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(record, dict) or record.get("role") != "assistant":
            return
        tokens = record.get("tokens")
        if not isinstance(tokens, dict):
            return
        created = (record.get("time") or {}).get("created")
        try:
            ts_ms = int(created)
        except (TypeError, ValueError):
            return
        provider_id = str(record.get("providerID") or "unknown")
        provider = map_provider(provider_id)
        is_plan = provider in config.SUBSCRIPTION_PROVIDERS or "coding-plan" in provider_id.lower()
        model = str(record.get("modelID") or "unknown")
        cache = tokens.get("cache") or {}
        cost = as_float(record.get("cost"))
        if cost is not None and cost <= 0:
            cost = None
        yield UsageEvent(
            mutable=True,
            request_id=record.get("responseID"),
            event_id=event_id("opencode", path, record.get("id") or path.stem),
            adapter=self.name,
            provider=provider,
            model=model,
            ts_ms=ts_ms,
            input_tokens=as_int(tokens.get("input")),
            output_tokens=as_int(tokens.get("output")),
            cache_read=as_int(cache.get("read")),
            cache_write=as_int(cache.get("write")),
            reasoning=as_int(tokens.get("reasoning")),
            cost=cost,
            currency=config.currency_for(provider) if cost is not None else None,
            cost_mode="reported" if cost is not None else ("included" if is_plan else "unknown"),
            session_id=str(record.get("sessionID") or path.parent.name),
            source_ref=str(path),
        )
