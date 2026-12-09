from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.adapters.antigravity import AntigravityAdapter
from app.adapters.antigravity_quota import (
    build_snapshot,
    parse_usage,
    windows_from_usage,
)

NOW_MS = 1796800000000  # 2026-12-09T14:26:40Z


def usage_payload(
    weekly_remaining: float = 0.6354847550392151,
    weekly_reset: str = "2026-12-13T12:48:10Z",
    five_hour_remaining: float = 0.7076510190963745,
    five_hour_reset: str = "2026-12-09T15:39:41Z",
    three_p_reset: str = "1970-01-01T00:00:00Z",
) -> dict:
    return {
        "conversation_id": "",
        "status": "SUCCESS",
        "response": "Gemini Models\tWeekly Limit Remaining\t64%\t2026-12-13T12:48:10Z\n",
        "duration_seconds": 0,
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "description": "Within each group, models share a weekly limit and a 5-hour limit.",
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": weekly_remaining,
                                "reset_time": weekly_reset,
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": five_hour_remaining,
                                "reset_time": five_hour_reset,
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 1,
                                "reset_time": three_p_reset,
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1,
                                "reset_time": three_p_reset,
                            },
                        ],
                    },
                ],
            },
        },
    }


def test_windows_from_usage_reads_every_group() -> None:
    windows = windows_from_usage(usage_payload(), NOW_MS)

    assert [window["label"] for window in windows] == [
        "Gemini · 本周",
        "Gemini · 5 小时",
        "Claude/GPT · 本周",
        "Claude/GPT · 5 小时",
    ]
    weekly = windows[0]
    assert weekly["used_pct"] == pytest.approx(36.45, abs=0.01)
    assert weekly["remaining_pct"] == pytest.approx(63.55, abs=0.01)
    assert weekly["reset_at_ms"] is not None
    assert weekly["kind"] == "percent"
    # 1970-01-01 means "no window started": no reset time to show, nothing used.
    assert windows[2]["reset_at_ms"] is None
    assert windows[2]["used_pct"] == 0.0


def test_windows_from_usage_orders_weekly_before_five_hour() -> None:
    windows = windows_from_usage(usage_payload(), NOW_MS)

    # The dashboard headlines the first percent window, so the weekly one must
    # stay first: a five-hour window resets far too often to be the summary.
    assert "本周" in windows[0]["label"]


def test_expired_window_reads_as_reset() -> None:
    payload = usage_payload(
        weekly_remaining=0.05,
        weekly_reset="2026-12-08T10:00:00Z",
        five_hour_remaining=0.0,
        five_hour_reset="2026-12-08T11:00:00Z",
    )
    windows = windows_from_usage(payload, NOW_MS)

    assert all(window["stale"] for window in windows[:2])
    assert windows[0]["used_pct"] == 0.0
    assert windows[0]["reset_at_ms"] is None
    assert windows[0]["remaining_fraction"] is None


def test_windows_from_usage_skips_buckets_without_a_fraction() -> None:
    payload = usage_payload()
    payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = None

    windows = windows_from_usage(payload, NOW_MS)

    assert "Gemini · 本周" not in [window["label"] for window in windows]
    assert len(windows) == 3


def test_parse_usage_picks_the_json_line() -> None:
    payload = usage_payload()
    stdout = "I1209 language server starting\n" + json.dumps(payload) + "\n"

    assert parse_usage(stdout) == payload
    assert parse_usage("") is None
    assert parse_usage('{"status": "SUCCESS"}') is None


def test_build_snapshot_carries_plan_label_and_windows() -> None:
    snapshot = build_snapshot(usage_payload(), NOW_MS, "Google AI Pro")

    assert snapshot.provider == "antigravity"
    assert snapshot.kind == "quota"
    assert snapshot.ts_ms == NOW_MS
    raw = json.loads(snapshot.raw_json)
    assert raw["plan_label"] == "Google AI Pro"
    assert len(raw["windows"]) == 4
    assert raw["extra"]["groups"][1]["name"] == "Claude/GPT"
    assert "AI Pro" in (snapshot.note or "")


def test_build_snapshot_rejects_an_empty_payload() -> None:
    with pytest.raises(RuntimeError):
        build_snapshot({"status": "SUCCESS", "command": {"data": {"groups": []}}}, NOW_MS)


def _write_transcript(root: Path, conv_id: str, rows: list[dict | str]) -> Path:
    logs_dir = root / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / "transcript.jsonl"
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_antigravity_adapter_discovers_only_compact_transcripts(tmp_path: Path) -> None:
    conv_a = "50d90342-39e0-4fc2-a3db-971b414da992"
    transcript = _write_transcript(tmp_path, conv_a, [])
    (transcript.parent / "transcript_full.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "empty-conv" / "scratch").mkdir(parents=True)

    adapter = AntigravityAdapter(root=tmp_path)
    assert list(adapter.files()) == [transcript]


def test_antigravity_adapter_parses_planner_and_checkpoint_steps(tmp_path: Path) -> None:
    conv_id = "beeba919-bd7c-411d-ab09-156571ab7b70"
    path = _write_transcript(
        tmp_path,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-09T04:43:40Z",
                "content": "hello",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-09T04:43:44Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 7753,
                "cache_read_tokens": 11029,
                "output_tokens": 369,
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-09T04:43:50Z",
                "content": "tool output",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "RUNNING",
                "created_at": "2026-12-09T04:43:55Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 100,
                "cache_read_tokens": 200,
                "output_tokens": 50,
            },
            "not valid json",
            {
                "step_index": 4,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "created_at": "2026-12-09T04:44:10Z",
                "input_tokens": 8343,
                "cache_read_tokens": 500658,
                "output_tokens": 6815,
                "content": "# Resuming from a compaction",
            },
        ],
    )

    events = list(AntigravityAdapter(root=tmp_path).parse_file(path))
    assert len(events) == 2

    planner, checkpoint = events
    assert planner.adapter == "antigravity"
    assert planner.provider == "antigravity"
    assert planner.model == "gemini-4-neon-high"
    # input_tokens is already uncached; cache_read must not be subtracted from it.
    assert planner.input_tokens == 7753
    assert planner.cache_read == 11029
    assert planner.output_tokens == 369
    assert planner.cost is None
    assert planner.cost_mode == "included"
    assert planner.session_id == conv_id
    assert planner.calls == 1

    # Compaction checkpoints omit `model` and inherit the session's last model.
    assert checkpoint.model == "gemini-4-neon-high"
    assert checkpoint.input_tokens == 8343
    assert checkpoint.cache_read == 500658
    assert checkpoint.output_tokens == 6815
    assert checkpoint.event_id != planner.event_id


def test_antigravity_adapter_event_id_is_stable_across_rewrites(tmp_path: Path) -> None:
    conv_id = "2061298d-a851-4ea1-b870-4f3067254897"
    row = {
        "step_index": 6,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-12-09T03:46:29Z",
        "model": "gemini-4-hydrogen-tiered-high",
        "input_tokens": 3613,
        "cache_read_tokens": 4566,
        "output_tokens": 482,
        "thinking": "first version",
    }
    path = _write_transcript(tmp_path, conv_id, [row])
    adapter = AntigravityAdapter(root=tmp_path)
    first_id = list(adapter.parse_file(path))[0].event_id

    row["thinking"] = "truncated differently"
    _write_transcript(tmp_path, conv_id, [row])
    second_id = list(adapter.parse_file(path))[0].event_id

    assert first_id == second_id
