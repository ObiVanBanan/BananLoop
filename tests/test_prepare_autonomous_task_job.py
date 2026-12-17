from __future__ import annotations

import hashlib

import pytest

from benchmarks.autoresearchexam.prepare_autonomous_task_job import (
    PreparationError,
    _optimizer_visible_instruction,
    optimizer_visible_paths,
)


def test_optimizer_instruction_accepts_pinned_tracked_continuation(tmp_path):
    repo = tmp_path / "repo"
    instruction = repo / (
        "benchmarks/autoresearchexam/public-task-material/selected/"
        "sketched-newton-cov-estimator/instruction.md"
    )
    instruction.parent.mkdir(parents=True)
    instruction.write_text("Pinned public instruction.\n", encoding="utf-8")
    digest = hashlib.sha256(instruction.read_bytes()).hexdigest()

    visible = _optimizer_visible_instruction(
        repo, "sketched-newton-cov-estimator", digest,
    )

    assert visible == (
        "benchmarks/autoresearchexam/public-task-material/selected/"
        "sketched-newton-cov-estimator/instruction.md"
    )
    assert optimizer_visible_paths("candidate.py", visible) == [visible, "candidate.py"]


def test_optimizer_instruction_rejects_unpinned_material(tmp_path):
    repo = tmp_path / "repo"
    hidden = repo / ".benchmark-task-instruction.md"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("changed instruction\n", encoding="utf-8")
    tracked = repo / (
        "benchmarks/autoresearchexam/public-task-material/selected/"
        "sketched-newton-cov-estimator/instruction.md"
    )
    tracked.parent.mkdir(parents=True)
    tracked.write_text("correct instruction\n", encoding="utf-8")
    digest = hashlib.sha256(tracked.read_bytes()).hexdigest()

    with pytest.raises(PreparationError, match="differs from its frozen pin"):
        _optimizer_visible_instruction(repo, "sketched-newton-cov-estimator", digest)
