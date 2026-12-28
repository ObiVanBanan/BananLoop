import json
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import classic_series as series, host_evaluator_worker as worker


def fixtures(tmp_path):
    rows = []
    for i in range(12):
        tid = f"test-{i}"
        row = dict(
            task=dict(task_id=tid, adapter=dict(direction="MINIMIZE" if i % 2 else "MAXIMIZE")),
            source_task_root="public",
        )
        rows.append(row)
        folder = tmp_path / tid
        folder.mkdir()
        manifest = series.record(folder / "manifest.json", dict(series="plan"))
        hashes = {}
        for side in ("engine", "direct"):
            path = folder / side / "frozen-candidate.py"
            path.parent.mkdir()
            path.write_text(side)
            hashes[side] = series.digest(path)
        series.record(folder / "frozen.json", dict(manifest=manifest, hashes=hashes))
    return rows


def test_freeze_is_required_and_score_direction_preserved(tmp_path, monkeypatch):
    rows = fixtures(tmp_path)
    calls = []

    def grade(req):
        assert (tmp_path / "global-freeze.json").is_file()
        calls.append(req["task"]["task_id"])
        return dict(status="GRADED", dev_score=len(calls), dev_cells=1, task_id=calls[-1])

    monkeypatch.setattr(worker, "score_request", grade)
    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series, "_active_containers", lambda: [])
    series.assess(tmp_path, rows, "plan")
    scores = json.loads((tmp_path / "comparison.json").read_text())
    assert len(calls) == 24
    assert scores["test-0"]["gain"] == 1
    assert scores["test-1"]["gain"] == -1
    (tmp_path / "comparison.json").unlink()
    series.assess(tmp_path, rows, "plan")
    assert len(calls) == 24
    (tmp_path / "test-3/direct/frozen-candidate.py").write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="changed"):
        series.freeze_all(tmp_path, rows, "plan")


def test_unknown_direct_is_recorded_without_replaying_or_starting_engine(tmp_path, monkeypatch):
    task = dict(task_id="carps-test", adapter=dict(candidate_path="candidate.py"))
    row = dict(task=task, source_task_root="public")
    folder = tmp_path / task["task_id"]
    folder.mkdir()
    (folder / "carps-test.json").write_text('{"dev_command": []}')
    calls = []

    class Usage:
        def summary(self):
            return {"input_tokens": 9, "output_tokens": 2}

    class Backend:
        def run(self, *args):
            calls.append(args[0])
            return dict(
                status="INTERRUPTED_UNKNOWN",
                host_evaluator=dict(status="UNKNOWN", cleanup_status="RETAINED"),
            )

    monkeypatch.setattr(series, "CodexDirectBackend", lambda **kwargs: Backend())
    monkeypatch.setattr(series, "UsageLedger", lambda path: Usage())
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])
    assert series.run_direct(folder, row, "manifest", "preflight", "base") is None
    result = json.loads((folder / "direct/result.json").read_text())
    assert result["result"]["status"] == "INTERRUPTED_UNKNOWN"
    assert calls == ["carps-test--codex_direct"]
    assert not (folder / "engine").exists()


def test_unknown_score_cannot_be_replayed(tmp_path, monkeypatch):
    calls = []
    rows = fixtures(tmp_path)
    monkeypatch.setattr(series, "capacity", lambda *args: 15000)

    def interrupted(req):
        calls.append(req)
        raise TimeoutError()

    monkeypatch.setattr(worker, "score_request", interrupted)
    with pytest.raises(TimeoutError):
        series.assess(tmp_path, rows, "plan")
    with pytest.raises(FileExistsError):
        series.assess(tmp_path, rows, "plan")
    assert len(calls) == 1


def test_bad_public_input_blocks_before_dispatch(tmp_path):
    task = series.read(Path(series.__file__).with_name("task-catalogue.json"))["tasks"][0]
    folder = tmp_path / task["task_id"]
    folder.mkdir()
    (folder / "task.toml").write_bytes(b"wrong")
    with pytest.raises(RuntimeError, match="changed"):
        series.inventory(task, tmp_path)
    assert not (folder / "direct").exists()


def test_extended_series_keeps_prior_cost_and_prevents_replay(tmp_path):
    from benchmarks.autonomous_v01.daily_budget import (
        CLASSIC_SERIES_LIMIT_SECONDS,
        DailyBudgetLedger,
    )
    from datetime import datetime
    from zoneinfo import ZoneInfo

    path = tmp_path / "ledger.sqlite3"
    now = datetime(2026, 12, 27, 12, tzinfo=ZoneInfo("Asia/Yekaterinburg")).timestamp()
    daily = DailyBudgetLedger(path, clock=lambda: now)
    daily.charge("preparation", 100, category="preparation")
    daily.close()
    ledger = DailyBudgetLedger(path, clock=lambda: now, limit_seconds=CLASSIC_SERIES_LIMIT_SECONDS)
    kwargs = dict(
        profile_id=series.PROFILE, cleanup_reserve_seconds=180, scoring_reserve_seconds=600
    )
    for i in range(12):
        assert ledger.reserve_pair(f"engine-{i}", **kwargs)["created"]
        assert not ledger.reserve_pair(f"engine-{i}", **kwargs)["created"]
    assert ledger.snapshot()["used_seconds"] == 100 + 12 * 1980
    ledger.close()


@pytest.mark.parametrize(
    ("kind", "remaining", "evaluator_reserve", "expected"),
    [
        ("agent", 41, 32, True),
        ("agent", 92, 32, True),
        ("agent", 93, 32, False),
        ("agent", 60, 0, True),
        ("agent", 61, 0, False),
        ("evaluator", 31, 32, True),
        ("evaluator", 32, 32, True),
        ("evaluator", 33, 32, False),
    ],
)
def test_timed_engine_deadline_reserve(kind, remaining, evaluator_reserve, expected):
    reserve = series.TimedEngine._deadline_reserve_seconds(kind, evaluator_reserve)
    assert (remaining <= reserve) is expected


def test_timed_engine_blocks_model_call_at_41_seconds_and_records_budget_stop(monkeypatch):
    from bananloop.engine import Engine

    monkeypatch.setattr(Engine, "_budget_or_stop", lambda self, kind, stage=None: False)
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 141.0
    engine.minimum = 30
    stopped = []
    monkeypatch.setattr(engine, "_stop", lambda reason: stopped.append(reason))

    blocked = engine._budget_or_stop("agent", "EXECUTE")

    assert blocked is True
    assert stopped == [series.StopReason.BUDGET_EXHAUSTED]


def test_timed_engine_does_not_block_model_call_above_combined_reserve(monkeypatch):
    from bananloop.engine import Engine

    monkeypatch.setattr(Engine, "_budget_or_stop", lambda self, kind, stage=None: False)
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 193.0
    engine.minimum = 30
    stopped = []
    monkeypatch.setattr(engine, "_stop", lambda reason: stopped.append(reason))

    blocked = engine._budget_or_stop("agent", "EXECUTE")

    assert blocked is False
    assert stopped == []


def test_timed_engine_agent_timeout_preserves_evaluator_reserve(monkeypatch):
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 193.0
    engine.minimum = 30

    assert engine._agent_timeout(900) == 61
