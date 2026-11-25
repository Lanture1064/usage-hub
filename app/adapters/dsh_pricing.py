from __future__ import annotations

from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
PEAK_WINDOWS = ((9 * 60, 12 * 60), (14 * 60, 18 * 60))

HOLIDAYS_2026 = {
    "2026-01-01",
    "2026-01-02",
    "2026-01-03",
    "2026-02-15",
    "2026-02-16",
    "2026-02-17",
    "2026-02-18",
    "2026-02-19",
    "2026-02-20",
    "2026-02-21",
    "2026-02-22",
    "2026-02-23",
    "2026-04-04",
    "2026-04-05",
    "2026-04-06",
    "2026-05-01",
    "2026-05-02",
    "2026-05-03",
    "2026-05-04",
    "2026-05-05",
    "2026-06-19",
    "2026-06-20",
    "2026-06-21",
    "2026-09-25",
    "2026-09-26",
    "2026-09-27",
    "2026-10-01",
    "2026-10-02",
    "2026-10-03",
    "2026-10-04",
    "2026-10-05",
    "2026-10-06",
    "2026-10-07",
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
    if moment.strftime("%Y-%m-%d") in HOLIDAYS_2026:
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
) -> float:
    pro_priced = "v4-pro" in model and ts_ms < V4_PRO_FOLDED_AT_MS
    price = PRO_PRICE if pro_priced else FLASH_PRICE
    column = "peak" if is_peak(ts_ms) else "offPeak"
    spend = (
        cache_read * price["cacheHit"][column]
        + (input_tokens + cache_write) * price["inputMiss"][column]
        + output_tokens * price["output"][column]
    ) / 1_000_000
    return round(spend, 6)
