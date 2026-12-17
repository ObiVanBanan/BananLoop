"""Boundary tests for the proposed public runner retry policy."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

TASK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TASK / "environment/app/harness"))
import runner  # noqa: E402


def _report(*, dispatched: bool, abort: str | None,
            origin: str | None, failed: bool = False) -> dict:
    return {
        "seed": 7,
        "episodes": ([{"delivered": 0.0 if failed else 1.0, "failed": failed,
                       "reason": "candidate failure" if failed else "goal"}]
                     if dispatched else []),
        "cpu_seconds": 0.0,
        "wall_seconds": 0.01,
        "abort": abort,
        "abort_origin": origin,
        "stderr_tail": "",
        "candidate_dispatched": dispatched,
    }


def _grade(monkeypatch: pytest.MonkeyPatch, responses: list[dict]):
    calls = []

    def fake_run_instance(*args, **kwargs):
        calls.append(None)
        return responses.pop(0)

    monkeypatch.setattr(runner, "run_instance", fake_run_instance)
    summary = runner.grade_panel(
        [{"instance": {}, "noise": np.zeros(1), "draw": 0}],
        runner.Sandbox(timeout=100), "candidate", "worker", episodes=1,
    )
    return calls, summary


def test_pre_dispatch_failure_may_be_retried(monkeypatch: pytest.MonkeyPatch):
    calls, summary = _grade(monkeypatch, [
        _report(dispatched=False, abort="OSError: worker could not be launched",
                origin="evaluator"),
        _report(dispatched=True, abort=None, origin=None),
    ])

    assert len(calls) == 2
    assert summary["retried_instances"] == [{
        "instance": 0,
        "first_abort": "OSError: worker could not be launched",
    }]
    assert summary["metric"] == 1.0


@pytest.mark.parametrize("abort", [
    "candidate process closed the channel",
    "candidate process is not reading: BrokenPipeError",
])
def test_post_dispatch_candidate_pipe_failure_is_scored_once(
    monkeypatch: pytest.MonkeyPatch, abort: str,
):
    calls, summary = _grade(monkeypatch, [
        _report(dispatched=True, abort=abort, origin="candidate", failed=True),
    ])

    assert len(calls) == 1
    assert summary["retried_instances"] == []
    assert summary["aborted_instances"] == 1
    assert summary["reports"][0]["episodes"][0]["failed"] is True
    assert summary["metric"] == 0.0


def test_post_dispatch_evaluator_error_remains_unknown_without_score(
    monkeypatch: pytest.MonkeyPatch,
):
    calls = []

    def fake_run_instance(*args, **kwargs):
        calls.append(None)
        return _report(dispatched=True, abort="RuntimeError: evaluator failure",
                       origin="evaluator")

    monkeypatch.setattr(runner, "run_instance", fake_run_instance)
    with pytest.raises(RuntimeError, match="DEV result is UNKNOWN"):
        runner.grade_panel(
            [{"instance": {}, "noise": np.zeros(1), "draw": 0}],
            runner.Sandbox(timeout=100), "candidate", "worker", episodes=1,
        )
    assert len(calls) == 1


def test_valid_single_run_preserves_score(monkeypatch: pytest.MonkeyPatch):
    calls, summary = _grade(monkeypatch, [
        _report(dispatched=True, abort=None, origin=None),
    ])

    assert len(calls) == 1
    assert summary["retried_instances"] == []
    assert summary["aborted_instances"] == 0
    assert summary["metric"] == 1.0
    assert summary["reports"][0]["episodes"] == [{
        "delivered": 1.0, "failed": False, "reason": "goal",
    }]


def test_exhausted_pre_dispatch_retry_is_unknown_without_scoring(
    monkeypatch: pytest.MonkeyPatch,
):
    calls = []
    metric_calls = []
    responses = [
        _report(dispatched=False, abort="OSError: launch failed", origin="evaluator"),
        _report(dispatched=False, abort="OSError: launch failed again", origin="evaluator"),
    ]

    def fake_run_instance(*args, **kwargs):
        calls.append(None)
        return responses.pop(0)

    original_metric = runner.sopcc.panel_metric

    def tracked_metric(*args, **kwargs):
        metric_calls.append(None)
        return original_metric(*args, **kwargs)

    monkeypatch.setattr(runner, "run_instance", fake_run_instance)
    monkeypatch.setattr(runner.sopcc, "panel_metric", tracked_metric)
    with pytest.raises(RuntimeError, match="DEV result is UNKNOWN"):
        runner.grade_panel(
            [{"instance": {}, "noise": np.zeros(1), "draw": 0}],
            runner.Sandbox(timeout=100), "candidate", "worker", episodes=1,
            retry_budget=1,
        )

    assert len(calls) == 2
    assert metric_calls == []


@pytest.mark.parametrize("popen_succeeds, expected_dispatched", [
    (False, False),
    (True, True),
])
def test_candidate_dispatched_tracks_successful_popen_not_error_text(
    monkeypatch: pytest.MonkeyPatch, popen_succeeds: bool,
    expected_dispatched: bool,
):
    import subprocess

    class FakeStream:
        def fileno(self):
            raise OSError("candidate process closed the channel")

    class FakeProcess:
        pid = 12345
        stdin = FakeStream()
        stdout = FakeStream()

    def fake_popen(*args, **kwargs):
        if not popen_succeeds:
            raise OSError("candidate process closed the channel before launch")
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(runner, "_become_subreaper", lambda: None)
    monkeypatch.setattr(runner, "_end_instance", lambda proc: 0.0)
    report = runner.run_instance(
        runner.Sandbox(timeout=1), "candidate", "worker", sys.executable,
        {"start": 0, "goal": 1, "budget": 1.0, "p_fail": 0.0,
         "cost_model": "unit"},
        np.zeros(1), seed=7, episodes=1,
    )

    assert report["candidate_dispatched"] is expected_dispatched
    assert "candidate process closed the channel" in report["abort"]
