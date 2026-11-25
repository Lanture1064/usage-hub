from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlparse

import httpx

from .base import UsageEvent, as_int, event_id


def events_from_metrics(payload: dict[str, Any], source: str) -> Iterable[UsageEvent]:
    engine = payload.get("engine") if isinstance(payload.get("engine"), dict) else {}
    model = str(engine.get("model") or "unknown")
    for row in payload.get("requests") or []:
        if not isinstance(row, dict):
            continue
        req_id = str(row.get("id") or "")
        ts = row.get("time")
        if not req_id or not isinstance(ts, (int, float)):
            continue
        reused = as_int(row.get("reused"))
        prompt_total = as_int(row.get("prompt_tokens"))
        prompt_read = as_int(row.get("prompt_read")) or max(0, prompt_total - reused)
        yield UsageEvent(
            event_id=event_id("strata", source, req_id),
            adapter="strata",
            provider="strata",
            model=model,
            ts_ms=int(ts * 1000),
            input_tokens=prompt_read,
            output_tokens=as_int(row.get("output_tokens")),
            cache_read=reused,
            cost=None,
            currency=None,
            cost_mode="unknown",
            source_ref=f"{source}#{req_id}",
        )


class StrataAdapter:
    name = "strata"
    kind = "usage"
    poll_interval_s = 60

    def __init__(self, urls: list[str] | None = None, api_key: str | None = None) -> None:
        from .. import config

        raw = urls if urls is not None else config.STRATA_METRICS_URLS
        self.urls = [url.strip() for url in raw if url.strip()]
        self.api_key = (api_key if api_key is not None else config.STRATA_API_KEY).strip()

    def fetch(self) -> list[UsageEvent]:
        events: list[UsageEvent] = []
        for url in self.urls:
            headers = {"Accept": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            response = httpx.get(url, headers=headers, timeout=10)
            response.raise_for_status()
            source = urlparse(url).netloc
            events.extend(events_from_metrics(response.json(), source))
        return events
