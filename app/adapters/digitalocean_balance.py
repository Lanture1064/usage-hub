from __future__ import annotations

import json
import os
import time

import httpx

from .base import BalanceSnapshot


class DigitalOceanBalanceAdapter:
    name = "digitalocean-balance"
    kind = "balance"

    def __init__(self, token: str | None = None) -> None:
        self.token = token

    @staticmethod
    def _token() -> str:
        token = (
            os.environ.get("DIGITALOCEAN_TOKEN", "").strip()
            or os.environ.get("DO_API_TOKEN", "").strip()
            or os.environ.get("DIGITALOCEAN_HARNESS_READ_ONLY", "").strip()
        )
        if token:
            return token
        if os.environ.get("DIGITALOCEAN_MODEL_ACCESS_KEY"):
            raise RuntimeError(
                "DIGITALOCEAN_MODEL_ACCESS_KEY lacks billing:read; "
                "set DIGITALOCEAN_TOKEN or DIGITALOCEAN_HARNESS_READ_ONLY"
            )
        raise RuntimeError("DIGITALOCEAN_TOKEN not configured")

    def fetch(self) -> list[BalanceSnapshot]:
        token = self.token or self._token()
        response = httpx.get(
            "https://api.digitalocean.com/v2/customers/my/balance",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
        usage = data.get("month_to_date_usage")
        month_balance = data.get("month_to_date_balance")
        account_balance = (
            float(data["account_balance"])
            if data.get("account_balance") is not None
            else None
        )
        note = None
        if usage is not None:
            note = f"本月使用 ${float(usage):.2f}"
            if month_balance is not None:
                note += f" · 含本月用量余额 ${float(month_balance):.2f}"
            if account_balance is not None and account_balance < 0:
                note += " · 负数表示账户预存/抵扣额度"
        return [
            BalanceSnapshot(
                provider="digitalocean",
                ts_ms=int(time.time() * 1000),
                currency="USD",
                total=account_balance,
                granted=None,
                topped_up=None,
                raw_json=json.dumps(data, ensure_ascii=False),
                kind="balance",
                note=note,
            )
        ]
