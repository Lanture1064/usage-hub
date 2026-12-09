from __future__ import annotations

import os

from .antigravity import AntigravityAdapter
from .antigravity_quota import AntigravityQuotaAdapter
from .astrbot import AstrBotAdapter
from .codex import CodexAdapter
from .codex_quota import CodexQuotaAdapter
from .commandcode import CommandCodeAdapter
from .commandcode_quota import CommandCodeQuotaAdapter
from .deepseek_balance import DeepSeekBalanceAdapter
from .digitalocean_balance import DigitalOceanBalanceAdapter
from .dsh_ledger import DshLedgerAdapter
from .dsh_remote_ledger import DshRemoteLedgerAdapter
from .dsh_sessions import DshSessionAdapter
from .fireworks import FireworksSpendAdapter, FireworksUsageAdapter
from .kimi import KimiAdapter
from .kimi_quota import KimiQuotaAdapter
from .magpie import MagpieAdapter
from .magpie_quota import MagpieQuotaAdapter
from .opencode import OpenCodeAdapter
from .strata import StrataAdapter
from .zhipu_quota import ZhipuQuotaAdapter


def log_adapters():
    if os.environ.get("DSH_SOURCE", "sessions").strip().lower() == "ledger":
        dsh = DshLedgerAdapter()
    else:
        dsh = DshSessionAdapter()
    return [
        CommandCodeAdapter(),
        KimiAdapter(),
        OpenCodeAdapter(),
        CodexAdapter(),
        AntigravityAdapter(),
        dsh,
        DshRemoteLedgerAdapter(),
        AstrBotAdapter(),
        MagpieAdapter(),
    ]


def api_usage_adapters():
    return [FireworksUsageAdapter(), StrataAdapter()]


def balance_adapters():
    return [
        DeepSeekBalanceAdapter(),
        CommandCodeQuotaAdapter(),
        ZhipuQuotaAdapter(),
        KimiQuotaAdapter(),
        CodexQuotaAdapter(),
        AntigravityQuotaAdapter(),
        FireworksSpendAdapter(),
        DigitalOceanBalanceAdapter(),
        MagpieQuotaAdapter(),
    ]
