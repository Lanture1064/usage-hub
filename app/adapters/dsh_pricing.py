from __future__ import annotations

from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
PEAK_WINDOWS = ((9 * 60, 12 * 60), (14 * 60, 18 * 60))

HOLIDAYS_BY_YEAR = {
    2026: {
        "2026-01-01", "2026-01-02", "2026-01-03",
        "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
        "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
        "2026-04-04", "2026-04-05", "2026-04-06",
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
        "2026-06-19", "2026-06-20", "2026-06-21",
        "2026-09-25", "2026-09-26", "2026-09-27",
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
        "2026-10-05", "2026-10-06", "2026-10-07",
    },
    # 国务院办公厅《关于2027年部分节假日安排的通知》国办发明电〔2026〕10号
    # 已核对全部七段放假日期。周末补班沿用非峰值规则，若供应商调整需另行核对。
    2027: {
        "2027-01-01", "2027-01-02", "2027-01-03",
        "2027-02-05", "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09",
        "2027-02-10", "2027-02-11", "2027-02-12", "2027-02-13",
        "2027-04-03", "2027-04-04", "2027-04-05",
        "2027-05-01", "2027-05-02", "2027-05-03", "2027-05-04", "2027-05-05",
        "2027-06-09",
        "2027-09-15",
        "2027-10-01", "2027-10-02", "2027-10-03", "2027-10-04",
        "2027-10-05", "2027-10-06", "2027-10-07",
    },
}

FLASH_MODELS = {
    "flash", "deepseek-flash", "deepseek-v4-flash", "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-fast", "deepseek-v4.1-flash-ultrafast",
}

FLASH_PRICE = {
    "cacheHit": {"offPeak": 0.02, "peak": 0.04},
    "inputMiss": {"offPeak": 1.0, "peak": 2.0},
    "output": {"offPeak": 4.0, "peak": 8.0},
}

PRO_PRICE = {
    "cacheHit": {"offPeak": 0.15, "peak": 0.3},
    "inputMiss": {"offPeak": 4.5, "peak": 9.0},
    "output": {"offPeak": 13.5, "peak": 27.0},
}

V4_PRO_FOLDED_AT_MS = int(
    datetime(2026, 9, 14, 12, 0, tzinfo=BEIJING).timestamp() * 1000
)


def is_peak(ts_ms: int) -> bool:
    moment = datetime.fromtimestamp(ts_ms / 1000, BEIJING)
    if moment.weekday() >= 5:
        return False
    if moment.date().isoformat() in HOLIDAYS_BY_YEAR.get(moment.year, ()):
        return False
    minute = moment.hour * 60 + moment.minute
    return any(start <= minute < end for start, end in PEAK_WINDOWS)


def deepseek_model_spend(
    model: str,
    input_tokens: int,
    cache_read: int,
    cache_write: int,
    output_tokens: int,
    ts_ms: int,
) -> float | None:
    name = model.rsplit("/", 1)[-1].lower()
    if name in {"deepseek-v4-pro", "v4-pro"}:
        price = PRO_PRICE if ts_ms < V4_PRO_FOLDED_AT_MS else FLASH_PRICE
    elif name in FLASH_MODELS:
        price = FLASH_PRICE
    else:
        return None
    column = "peak" if is_peak(ts_ms) else "offPeak"
    spend = (
        cache_read * price["cacheHit"][column]
        + (input_tokens + cache_write) * price["inputMiss"][column]
        + output_tokens * price["output"][column]
    ) / 1_000_000
    return round(spend, 6)
