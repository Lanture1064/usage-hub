from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Protocol


@dataclass
class UsageEvent:
    event_id: str
    adapter: str
    provider: str
    model: str
    ts_ms: int
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    cost: float | None = None
    currency: str | None = None
    cost_mode: str = "unknown"
    session_id: str | None = None
    source_ref: str | None = None
    request_id: str | None = None
    mutable: bool = False
    aggregate: bool = False
    gateway: str = "native"
    agent: str | None = None
    calls: int | None = 1


@dataclass
class BalanceSnapshot:
    provider: str
    ts_ms: int
    currency: str | None
    total: float | None
    granted: float | None
    topped_up: float | None
    raw_json: str
    kind: str = "balance"
    note: str | None = None


class FileAdapter(Protocol):
    name: str
    kind: str

    def files(self) -> Iterable[Path]: ...

    def parse_file(self, path: Path) -> Iterable[UsageEvent]: ...


def event_id(*parts: object) -> str:
    payload = "\x1f".join(str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def parse_iso_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def as_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return 0
    return 0


def as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def as_call_count(value: object) -> int | None:
    """Missing or invalid aggregate counts are unknown, never one request."""
    if isinstance(value, bool):
        return None
    count = as_float(value)
    if count is None or count < 0 or not count.is_integer():
        return None
    return int(count)
