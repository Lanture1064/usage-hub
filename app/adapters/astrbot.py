from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable, Iterator

from .. import config
from .base import UsageEvent, as_int, event_id
from .dsh_pricing import deepseek_model_spend


def _map_source(source: str) -> str:
    name = (source or "").strip().lower()
    if name.startswith("deepseek"):
        return "deepseek"
    if name.startswith("zhipu") or name.startswith("zai"):
        return "zhipu"
    if name.startswith("moonshot") or name.startswith("kimi"):
        return "kimi"
    if name.startswith("minimax"):
        return "minimax"
    return name or "unknown"


def _provider_map(config_path: Path) -> dict[str, str]:
    """Map AstrBot provider id (e.g. ``deepseek-flash``) to its provider source."""
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    result: dict[str, str] = {}
    providers = data.get("provider") if isinstance(data, dict) else None
    if not isinstance(providers, list):
        return result
    for item in providers:
        if not isinstance(item, dict):
            continue
        provider_id = str(item.get("id") or "")
        source = str(item.get("provider_source_id") or item.get("provider") or "")
        if provider_id and source:
            result[provider_id] = _map_source(source)
    return result


def _resolve_db(path: Path) -> Path:
    # A WAL sidecar is tracked as its own file so commits that have not been
    # checkpointed into the main database still trigger a rescan.
    if path.name.endswith("-wal"):
        return path.with_name(path.name[: -len("-wal")])
    return path


class AstrBotAdapter:
    name = "astrbot"
    kind = "usage"

    def __init__(self, db: Path | None = None) -> None:
        self.db = Path(db or config.ASTRBOT_DB).expanduser()

    def files(self) -> Iterable[Path]:
        paths: list[Path] = []
        if self.db.is_file():
            paths.append(self.db)
        wal = self.db.with_name(self.db.name + "-wal")
        if wal.is_file():
            paths.append(wal)
        return paths

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        db = _resolve_db(path)
        if not db.is_file():
            return
        providers = _provider_map(db.parent / "cmd_config.json")
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        except sqlite3.Error:
            return
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, start_time, end_time, provider_id, provider_model, status, "
                "token_input_other, token_input_cached, token_output, umo, conversation_id "
                "FROM provider_stats"
            ).fetchall()
        except sqlite3.Error:
            return
        finally:
            conn.close()

        for row in rows:
            input_tokens = as_int(row["token_input_other"])
            cache_read = as_int(row["token_input_cached"])
            output_tokens = as_int(row["token_output"])
            if input_tokens + cache_read + output_tokens <= 0:
                continue
            try:
                end = float(row["end_time"] or 0)
                start = float(row["start_time"] or 0)
            except (TypeError, ValueError):
                continue
            ts_ms = int((end or start) * 1000)
            if ts_ms <= 0:
                continue
            provider_id = str(row["provider_id"] or "")
            provider = providers.get(provider_id) or _map_source(provider_id)
            model = str(row["provider_model"] or provider_id or "unknown")
            cost = None
            currency = None
            cost_mode = "unknown"
            if provider == "deepseek":
                cost = deepseek_model_spend(
                    model, input_tokens, cache_read, 0, output_tokens, ts_ms
                )
                if cost is not None:
                    currency = "CNY"
                    cost_mode = "computed"
            yield UsageEvent(
                event_id=event_id("astrbot", db, row["id"]),
                adapter=self.name,
                provider=provider,
                model=model,
                ts_ms=ts_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read=cache_read,
                cost=cost,
                currency=currency,
                cost_mode=cost_mode,
                session_id=str(row["conversation_id"] or "") or None,
                source_ref=f"{db}#provider_stats:{row['id']}",
            )
