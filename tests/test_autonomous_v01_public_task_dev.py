from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest

from benchmarks.autonomous_v01 import public_task_dev as scorer


def _act_root(root: Path) -> Path:
    root.mkdir()
    for i in range(8):
        panel = np.array([[0.0, 0.0], [1.0, 0.0]])
        np.savez(root / f"instance_{i:02d}.npz", panel=panel,
                 eval_mask=np.array([[False, True], [False, True]]),
                 eval_true=np.array([0.0, 1.0]), seed=np.array(i))
    return root


def _cate_root(root: Path) -> Path:
    root.mkdir()
    for i in range(100):
        np.savez(root / f"realization_{i:03d}.npz", X_train=np.zeros((2, 1)),
                 t_train=np.array([0.0, 1.0]), y_train=np.array([0.0, 1.0]),
                 X_test=np.zeros((75, 1)), tau_test=np.zeros(75))
    return root


def _hicard_root(root: Path) -> Path:
    root.mkdir()
    for i in range(24):
        np.savez(root / f"instance_{i:02d}.npz", X=np.array([[0.], [1.], [2.], [3.], [4.], [5.]]),
                 G=np.array([[0], [1], [0], [1], [0], [1]]), y=np.array([0., 1., 0., 1., 0., 1.]),
                 train_idx=np.array([0, 1, 2, 3]), test_idx=np.array([4, 5]),
                 n_categories=np.array(2), onehot_mse=np.array(1.0))
    return root


@pytest.mark.parametrize("bad", [
    np.zeros((1, 1), dtype=np.float64),
    np.array([[np.nan, 0.0], [1.0, 0.0]], dtype=np.float64),
    np.array([[2.0, 0.0], [1.0, 0.0]], dtype=np.float64),
])
def test_act_invalid_candidate_output_fails_instead_of_grading_zero(tmp_path, monkeypatch, bad):
    root = _act_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: {"pred": bad})
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer.score_act(tmp_path / "candidate.py", root)


def test_act_valid_outputs_keep_metric_semantics(tmp_path, monkeypatch):
    root = _act_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: {
        "pred": np.array([[0.0, 0.0], [1.0, 1.0]])})
    result = scorer.score_act(tmp_path / "candidate.py", root)
    assert result["status"] == "GRADED"
    assert result["metric_id"] == "imputation_r2"
    assert result["metric"] == 1.0
    assert result["dev_cases"] == 8


@pytest.mark.parametrize("preds", [
    np.zeros((99, 75), dtype=np.float64),
    np.full((100, 75), np.nan, dtype=np.float64),
])
def test_cate_invalid_predictions_fail_instead_of_baseline_fallback(tmp_path, monkeypatch, preds):
    root = _cate_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: {"preds": preds})
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer.score_cate(tmp_path / "candidate.py", root)


def test_cate_worker_candidate_exception_is_not_converted_to_numeric_score(tmp_path, monkeypatch):
    root = _cate_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: (_ for _ in ()).throw(
        scorer.PublicTaskEvaluationError("candidate worker failed")))
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer.score_cate(tmp_path / "candidate.py", root)


def test_cate_valid_predictions_keep_pehe_semantics(tmp_path, monkeypatch):
    root = _cate_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: {
        "preds": np.zeros((100, 75), dtype=np.float64)})
    result = scorer.score_cate(tmp_path / "candidate.py", root)
    assert result["status"] == "GRADED"
    assert result["metric_id"] == "mean_pehe"
    assert result["metric"] == 0.0
    assert result["dev_cases"] == 100


@pytest.mark.parametrize("bad", [
    {"E_train": np.zeros((4, 1), dtype=np.float64), "E_test": np.zeros((2, 2), dtype=np.float64)},
    {"E_train": np.full((4, 1), np.inf, dtype=np.float64), "E_test": np.zeros((2, 1), dtype=np.float64)},
    {"E_train": np.zeros((4, 9), dtype=np.float64), "E_test": np.zeros((2, 9), dtype=np.float64)},
])
def test_hicard_invalid_candidate_embeddings_fail_without_zero_grade(tmp_path, monkeypatch, bad):
    root = _hicard_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: bad)
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer.score_hicard(tmp_path / "candidate.py", root)


def test_hicard_worker_exception_propagates_as_evaluator_failure(tmp_path, monkeypatch):
    root = _hicard_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: (_ for _ in ()).throw(
        scorer.PublicTaskEvaluationError("candidate worker timed out")))
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer.score_hicard(tmp_path / "candidate.py", root)


def test_hicard_valid_embeddings_keep_reduction_metric_semantics(tmp_path, monkeypatch):
    root = _hicard_root(tmp_path / "dev")
    monkeypatch.setattr(scorer, "_run_worker", lambda *a, **k: {
        "E_train": np.zeros((4, 1), dtype=np.float64),
        "E_test": np.zeros((2, 1), dtype=np.float64),
    })
    result = scorer.score_hicard(tmp_path / "candidate.py", root)
    assert result["status"] == "GRADED"
    assert result["metric_id"] == "onehot_mse_reduction_pct"
    assert result["dev_cases"] == 24
    assert np.isfinite(result["metric"])


@pytest.mark.parametrize("failure", [
    subprocess.TimeoutExpired("python", 1),
    OSError("worker unavailable"),
])
def test_worker_execution_failure_is_typed_evaluator_failure(tmp_path, monkeypatch, failure):
    def fail(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(scorer.subprocess, "run", fail)
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer._run_worker(scorer.ACT, tmp_path / "candidate.py", {"x": np.array(1)}, timeout=1)


def test_worker_nonzero_exit_or_unreadable_output_is_typed_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(scorer.subprocess, "run", lambda *a, **k:
                        subprocess.CompletedProcess(a[0], 1, stdout="", stderr="candidate error"))
    with pytest.raises(scorer.PublicTaskEvaluationError):
        scorer._run_worker(scorer.ACT, tmp_path / "candidate.py", {"x": np.array(1)}, timeout=1)
