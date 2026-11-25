from __future__ import annotations

import json
import time
from typing import Iterable

import httpx

from .. import config
from .base import BalanceSnapshot, as_float


class DeepSeekBalanceAdapter:
    name = "deepseek-balance"
    kind = "balance"

    def __init__(self, api_key: str | None = None, url: str | None = None) -> None:
        self.api_key = api_key if api_key is not None else config.deepseek_api_key()
        self.url = url or config.DEEPSEEK_BALANCE_URL

    def fetch(self) -> Iterable[BalanceSnapshot]:
        if not self.api_key:
            raise RuntimeError("DEEPSEEK_API_KEY not configured")
        response = httpx.get(
            self.url,
            headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        ts_ms = int(time.time() * 1000)
        infos = payload.get("balance_infos") or []
        snapshots = [
            BalanceSnapshot(
                provider="deepseek",
                ts_ms=ts_ms,
                currency=info.get("currency"),
                total=as_float(info.get("total_balance")),
                granted=as_float(info.get("granted_balance")),
                topped_up=as_float(info.get("topped_up_balance")),
                raw_json=json.dumps(info, ensure_ascii=False),
            )
            for info in infos
            if isinstance(info, dict)
        ]
        if not snapshots:
            snapshots.append(
                BalanceSnapshot(
                    provider="deepseek",
                    ts_ms=ts_ms,
                    currency=None,
                    total=None,
                    granted=None,
                    topped_up=None,
                    raw_json=json.dumps(payload, ensure_ascii=False),
                )
            )
        return snapshots
