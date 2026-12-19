from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_call_count, as_float, as_int


def map_provider(name: str) -> str:
    if name.startswith("deepseek"):
        return "deepseek"
    if name.startswith("moonshot") or name.startswith("kimi"):
        return "kimi"
    if name.startswith("zai") or name.startswith("zhipu"):
        return "zhipu"
    if name.startswith("commandcode"):
        return "commandcode"
    if name.startswith("strata"):
        return "strata"
    return name


class DshLedgerAdapter:
    name = "dsh-ledger"
    kind = "usage"

    def __init__(self, path: Path | None = None) -> None:
        from .. import config

        self.path = Path(path or config.DSH_LEDGER).expanduser()

    def files(self) -> Iterable[Path]:
        return [self.path] if self.path.is_file() else []

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        days = data.get("days") if isinstance(data, dict) else None
        if not isinstance(days, dict):
            return
        for day, providers in sorted(days.items()):
            if not isinstance(providers, dict):
                continue
            try:
                ts_ms = int(datetime.strptime(day, "%Y-%m-%d").replace(hour=12).timestamp() * 1000)
            except ValueError:
                continue
            for raw_provider, models in providers.items():
                if not isinstance(models, dict):
                    continue
                provider = map_provider(str(raw_provider))
                for model, entry in models.items():
                    if not isinstance(entry, dict):
                        continue
                    cost = as_float(entry.get("cost"))
                    yield UsageEvent(
                        event_id=f"dsh:{day}:{provider}:{model}",
                        adapter=self.name,
                        provider=provider,
                        model=str(model),
                        ts_ms=ts_ms,
                        input_tokens=as_int(entry.get("inputTokens")),
                        output_tokens=as_int(entry.get("outputTokens")),
                        cache_read=as_int(entry.get("cacheReadTokens")),
                        cache_write=as_int(entry.get("cacheWriteTokens")),
                        reasoning=as_int(entry.get("reasoningTokens")),
                        cost=cost,
                        currency="CNY" if cost is not None else None,
                        cost_mode="reported" if cost is not None else "unknown",
                        source_ref=f"{path}#{day}:{raw_provider}:{model}",
                        aggregate=True,
                        calls=as_call_count(entry.get("calls")),
                    )
