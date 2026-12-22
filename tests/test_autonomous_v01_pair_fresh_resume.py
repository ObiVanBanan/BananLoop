from __future__ import annotations

from pathlib import Path

import pytest

from benchmarks.autonomous_v01.pair_diagnostic_runner import (
    PairLaunchError, _fresh_unstarted_resume_receipt, _tree_digest,
)
from benchmarks.autonomous_v01 import pair_diagnostic_admission as admission
from tests.test_autonomous_v01_pair_diagnostic_admission import case, fresh_case


def test_fresh_admission_resumes_only_same_unstarted_claim(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    first = admission.admit_fresh_pair(**kwargs)

    resumed = admission.admit_fresh_pair(**kwargs, resume_unstarted=True)
    assert resumed["status"] == "PAIR_ADMITTED_ONCE"
    assert resumed["resumed_unstarted_claim"] is True
    assert resumed["claim_path"] == first["claim_path"]
    assert not (Path(first["ledger_path"]) / "carps-pair-execution.json").exists()

    (Path(first["ledger_path"]) / "carps-pair-execution.json").write_text("{}\n")
    with pytest.raises(admission.PairAdmissionError, match="not safely resumable"):
        admission.admit_fresh_pair(**kwargs, resume_unstarted=True)


def test_fresh_resume_receipt_does_not_invent_a_previous_failure_cause():
    receipt = _fresh_unstarted_resume_receipt(
        authorization_task_id="task_example12345", dispatch_id="ctx_example12345",
        grant_sha256="a" * 64, pair_claim_sha256="b" * 64,
    )
    assert receipt["previous_attempt_error"] == (
        "prior launcher invocation stopped before pair execution claim"
    )
    assert receipt["previous_attempt_failing_check"] == (
        "pre-dispatch safety gate; see primary stderr for the exact check"
    )
    assert receipt["model_dispatch_started"] is False
    assert receipt["evaluator_dispatch_started"] is False
    assert receipt["historical_unknown_replayed"] is False


def test_protected_tree_digest_records_symlink_text_without_following(tmp_path):
    root = tmp_path / "protected"
    external = tmp_path / "external"
    root.mkdir()
    external.mkdir()
    (external / "file").write_text("external bytes", encoding="utf-8")
    link = root / "runtime-link"
    link.symlink_to(external, target_is_directory=True)

    initial = _tree_digest(root)
    (external / "file").write_text("changed outside the protected root", encoding="utf-8")
    assert _tree_digest(root) == initial
    link.unlink()
    link.symlink_to(tmp_path / "another-external", target_is_directory=True)
    assert _tree_digest(root) != initial
