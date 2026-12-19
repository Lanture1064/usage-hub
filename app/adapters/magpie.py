from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent, as_int, event_id, parse_iso_ms

PROVIDER_PREFIXES = (
    ("commandcode", "commandcode"),
    ("zhipu", "zhipu"),
    ("zai", "zhipu"),
    ("minimax", "minimax"),
    ("kimi", "kimi"),
    ("moonshot", "kimi"),
    ("fireworks", "fireworks"),
    ("digitalocean", "digitalocean"),
    # magpie's provider entry for the 4090 is "strata-4090"; the host's own
    # /metrics collector reports it as "strata". One name, one dashboard row.
    ("strata", "strata"),
)

AGENT_ADAPTERS = {
    "commandcode": ("commandcode",),
    "codex": ("codex",),
    "opencode": ("opencode",),
    "kimi": ("kimi",),
    "dsh": ("dsh-sessions", "dsh-ledger", "dsh-remote-ledger"),
}

ADAPTER_AGENT = {
    adapter: agent for agent, adapters in AGENT_ADAPTERS.items() for adapter in adapters
}


def map_provider(name: object) -> str:
    raw = str(name or "").strip()
    if not raw:
        return "unknown"
    lowered = raw.lower()
    if lowered.startswith("magpie/"):
        return map_provider(raw[len("magpie/"):])
    for prefix, provider in PROVIDER_PREFIXES:
        if lowered.startswith(prefix):
            return provider
    return raw


def _records(path: Path) -> Iterator[tuple[int, dict]]:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield lineno, record


def agent_windows(path: Path) -> dict[str, tuple[int, int]]:
    """First and last moment magpie saw each agent, in epoch milliseconds."""
    windows: dict[str, list[int]] = {}
    if not path.is_file():
        return {}
    for _, record in _records(path):
        agent = str(record.get("agent") or "").strip()
        ts_ms = parse_iso_ms(record.get("t"))
        if not agent or ts_ms is None:
            continue
        current = windows.get(agent)
        if current is None:
            windows[agent] = [ts_ms, ts_ms]
        else:
            current[0] = min(current[0], ts_ms)
            current[1] = max(current[1], ts_ms)
    return {agent: (span[0], span[1]) for agent, span in windows.items()}


def magpie_agents(path: Path) -> list[str]:
    """Every agent name magpie logged, one entry per call."""
    if not path.is_file():
        return []
    return [
        str(record.get("agent"))
        for _, record in _records(path)
        if record.get("agent")
    ]


class MagpieAdapter:
    name = "magpie"
    kind = "usage"

    def __init__(self, path: Path | None = None) -> None:
        from .. import config

        self.path = Path(path or config.MAGPIE_USAGE).expanduser()

    def files(self) -> Iterable[Path]:
        return [self.path] if self.path.is_file() else []

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        for lineno, record in _records(path):
            ts_ms = parse_iso_ms(record.get("t"))
            if ts_ms is None:
                continue
            route_id = record.get("route_id")
            if route_id is None:
                continue
            model = str(record.get("served") or record.get("model") or "unknown")
            yield UsageEvent(
                event_id=event_id("magpie", route_id),
                adapter=self.name,
                provider=map_provider(record.get("provider")),
                model=model,
                ts_ms=ts_ms,
                input_tokens=as_int(record.get("in")),
                output_tokens=as_int(record.get("out")),
                cache_read=as_int(record.get("cache_read")),
                cache_write=as_int(record.get("cache_write")),
                reasoning=as_int(record.get("reasoning")),
                cost=None,
                currency=None,
                cost_mode="unknown",
                session_id=record.get("native_session") or record.get("session"),
                request_id=str(record.get("response_id") or "") or None,
                source_ref=f"{path}#{lineno}",
                gateway="magpie",
                agent=str(record.get("agent") or "") or None,
            )
