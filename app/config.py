from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
HOME = Path.home()


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


if os.environ.get("USAGE_HUB_SKIP_DOTENV") != "1":
    _load_dotenv(BASE_DIR / ".env")


def _path(env: str, default: Path) -> Path:
    raw = os.path.expandvars(os.environ.get(env, str(default)))
    return Path(raw).expanduser()


DB_PATH = _path("USAGE_HUB_DB", HOME / "Library/Application Support/usage-hub/usage.db")
USAGE_API_TOKEN = os.environ.get("USAGE_API_TOKEN", "").strip()
# 未配置 token 时 /v1 一律拒绝；只有本地调试才打开这个开关。
ALLOW_UNAUTHENTICATED = (
    os.environ.get("USAGE_HUB_ALLOW_UNAUTHENTICATED", "").strip() == "1"
)
FX_USD_CNY = float(os.environ.get("FX_USD_CNY", "7.1"))

COMMANDCODE_ROOT = _path("COMMANDCODE_PROJECTS", HOME / ".commandcode/projects")
KIMI_ROOT = _path("KIMI_SESSIONS", HOME / ".kimi-code/sessions")
CODEX_ROOT = _path("CODEX_SESSIONS", HOME / ".codex/sessions")
OPENCODE_ROOT = _path("OPENCODE_STORAGE", HOME / ".local/share/opencode/storage/message")
DSH_LEDGER = _path("DSH_USAGE_LEDGER", HOME / ".dsh/dsh-usage/usage-ledger.json")
DSH_SESSIONS = _path("DSH_SESSIONS", HOME / ".dsh/sessions")
DSH_CREDENTIALS = _path("DSH_CREDENTIALS", HOME / ".dsh/.credentials.yaml")
DSH_REMOTE_LEDGER_SSH = os.environ.get("DSH_REMOTE_LEDGER_SSH", "")
DSH_REMOTE_LEDGER_PATH = os.environ.get("DSH_REMOTE_LEDGER_PATH", "")
STRATA_API_KEY = os.environ.get("STRATA_API_KEY", "")
# Comma-separated metrics endpoints of your own inference hosts; empty means the
# Strata collector stays idle. Set STRATA_METRICS_URLS in .env to enable it.
STRATA_METRICS_URLS = [
    url.strip()
    for url in os.environ.get("STRATA_METRICS_URLS", "").split(",")
    if url.strip()
]
ASTRBOT_DB = _path("ASTRBOT_DB", HOME / ".astrbot/data/data_v4.db")
MAGPIE_USAGE = _path("MAGPIE_USAGE", HOME / ".config/magpie/usage.jsonl")
# The Antigravity CLI (`agy`) is the only way to read the AI Pro quota: the
# language server holds the OAuth token and answers it. launchd gives the hub a
# bare PATH, so the adapter also probes Homebrew's bin.
ANTIGRAVITY_CLI = os.environ.get("ANTIGRAVITY_CLI", "").strip() or "agy"
ANTIGRAVITY_BRAIN = _path("ANTIGRAVITY_BRAIN", HOME / ".gemini/antigravity-cli/brain")
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"

PROVIDER_CURRENCY = {
    "zhipu": "CNY",
    "deepseek": "CNY",
    "kimi": "CNY",
    "minimax": "CNY",
    "commandcode": "USD",
    "codex": "USD",
    "fireworks": "USD",
    "digitalocean": "USD",
    "opencode": "USD",
    "opencode-zen": "USD",
    "opencode-go": "USD",
    "apiconnect": "USD",
    "ablitaration-ai": "USD",
    "google": "USD",
    "antigravity": "USD",
}

PROVIDER_LABELS = {
    "deepseek": "DeepSeek",
    "kimi": "Kimi",
    "zhipu": "智谱",
    "minimax": "MiniMax",
    "commandcode": "CommandCode",
    "codex": "Codex",
    "fireworks": "Fireworks",
    "digitalocean": "DigitalOcean",
    "opencode": "OpenCode",
    "opencode-zen": "OpenCode Zen",
    "opencode-go": "OpenCode Go",
    "apiconnect": "APIConnect",
    "ablitaration-ai": "Ablitaration AI",
    "google": "Google Gemini",
    "antigravity": "Antigravity",
    "strata": "Strata (4090)",
    "magpie": "magpie 网关",
}

PROVIDER_COVERAGE = {
    "deepseek": {"coverage": "full", "note": "DSH 完整会话日志 + 4090 远程 ledger + AstrBot 调用统计 + 官方余额"},
    "commandcode": {"coverage": "usage-only", "note": "官方额度接口 + 本机 CLI 日志"},
    "kimi": {"coverage": "usage-only", "note": "Coding Plan 用量接口 + 本地日志"},
    "zhipu": {"coverage": "usage-only", "note": "官方插件额度接口 + OpenCode 日志"},
    "codex": {"coverage": "usage-only", "note": "本机 CLI 会话日志 + 套餐余量快照"},
    "fireworks": {"coverage": "usage-only", "note": "用量来自调用日志；账单汇总仅供对账和消费卡片；prepaid 余额无公开 API"},
    "digitalocean": {"coverage": "balance", "note": "账户余额，需要 billing:read token"},
    "opencode": {"coverage": "usage-only", "note": "Zen 官方无余额 API；仅本地日志用量"},
    "opencode-zen": {"coverage": "usage-only", "note": "Zen 无余额 API，需在 OpenCode 控制台查看；用量来自本地日志"},
    "opencode-go": {"coverage": "quota", "note": "订阅窗口（5 小时/7 天/月）由 magpie 读取；本地日志提供用量"},
    "apiconnect": {"coverage": "balance", "note": "余额由 magpie 读取；无公开余额接口文档"},
    "ablitaration-ai": {"coverage": "balance", "note": "余额由 magpie 读取（total_credits − total_usage）"},
    "google": {"coverage": "usage-only", "note": "Gemini 无余额接口；仅本地日志用量"},
    "antigravity": {"coverage": "quota", "note": "AI Pro 订阅窗口（各模型组的本周/5 小时）由 agy CLI 读取；本机 transcript.jsonl 提供逐次调用 token 用量"},
    "strata": {"coverage": "usage-only", "note": "4090 本地推理，/metrics 逐请求采集；无费用"},
    "magpie": {"coverage": "usage-only", "note": "本机网关（127.0.0.1:3425）逐请求日志；agent 走网关后由它接管，原生日志只保留接管前历史"},
}

# Providers whose marginal cost per token is zero: a plan is already paid for,
# so their rows are recorded as "included" rather than left "unknown" (which
# reads as a lost price) or reported as a $0 charge. Rows whose log did carry an
# amount keep it — CommandCode's CLI writes an estimate of the credit it drew.
SUBSCRIPTION_PROVIDERS = frozenset({
    "commandcode",  # GOAT plan
    "opencode-go",  # OpenCode Go windows
    "codex",        # ChatGPT plan
    "kimi",         # Kimi coding plan
    "antigravity",  # Google AI Pro
})


def _load_yaml(relative: str) -> dict[str, Any]:
    path = BASE_DIR / relative
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


PRICING = _load_yaml("config/pricing.yaml").get("models") or {}
PLANS = _load_yaml("config/plans.yaml").get("plans") or {}


def deepseek_api_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key
    if not DSH_CREDENTIALS.is_file():
        return ""
    try:
        data = yaml.safe_load(DSH_CREDENTIALS.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return ""
    refs = data.get("refs") or {}
    value = refs.get("DEEPSEEK_API_KEY")
    return value.strip() if isinstance(value, str) else ""


def provider_label(provider: str) -> str:
    return PROVIDER_LABELS.get(provider, provider)


def currency_for(provider: str) -> str:
    return PROVIDER_CURRENCY.get(provider, "USD")
