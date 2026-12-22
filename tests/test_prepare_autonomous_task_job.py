from __future__ import annotations

import hashlib

import pytest

from benchmarks.autoresearchexam.prepare_autonomous_task_job import (
    JSON_PUBLIC_DEV_ADAPTERS,
    PreparationError,
    carps_public_dev_timeout_seconds,
    _optimizer_visible_instruction,
    optimizer_instruction_path,
    optimizer_visible_paths,
    validate_optimizer_visible_config,
)
from benchmarks.autoresearchexam.public_carps_dev import MIN_PANEL_TIMEOUT_SECONDS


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


def test_json_public_dev_adapter_allowlist_is_shared_and_exact():
    assert JSON_PUBLIC_DEV_ADAPTERS == {
        "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
    }


def test_carps_timeout_default_tracks_public_scorer_contract():
    # Preparation and runner defaults must stay on the scorer's required
    # interval; the distinct Harbor task timeout is not this panel budget.
    assert MIN_PANEL_TIMEOUT_SECONDS == 270
    assert carps_public_dev_timeout_seconds() == MIN_PANEL_TIMEOUT_SECONDS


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


def test_harbor_agent_accepts_only_the_instruction_path_for_the_arm(tmp_path):
    repo = tmp_path / "repo"
    relative = (
        "benchmarks/autoresearchexam/public-task-material/selected/"
        "sketched-newton-cov-estimator/instruction.md"
    )
    instruction = repo / relative
    instruction.parent.mkdir(parents=True)
    instruction.write_text("Pinned public instruction.\n", encoding="utf-8")
    digest = hashlib.sha256(instruction.read_bytes()).hexdigest()
    hidden = repo / ".benchmark-task-instruction.md"
    hidden.write_bytes(instruction.read_bytes())
    claim = tmp_path / "claim.json"
    claim.write_text("{}\n", encoding="utf-8")

    assert optimizer_instruction_path(
        repo=repo, task_id="sketched-newton-cov-estimator",
        instruction_sha256=digest, benchmark_time_only=True,
        single_full_claim_path=str(claim), single_full_claim_token="a" * 64,
    ) == relative
    validate_optimizer_visible_config(
        repo=repo, task_id="sketched-newton-cov-estimator",
        instruction_sha256=digest, benchmark_time_only=True,
        single_full_claim_path=str(claim), single_full_claim_token="a" * 64,
        visible_path=optimizer_visible_paths("candidate.py", relative),
        write_path=["candidate.py"], candidate_path="candidate.py",
    )
    assert optimizer_instruction_path(
        repo=repo, task_id="sketched-newton-cov-estimator",
        instruction_sha256=digest, benchmark_time_only=True,
        single_full_claim_path=None, single_full_claim_token=None,
    ) == ".benchmark-task-instruction.md"
    validate_optimizer_visible_config(
        repo=repo, task_id="sketched-newton-cov-estimator",
        instruction_sha256=digest, benchmark_time_only=True,
        single_full_claim_path=None, single_full_claim_token=None,
        visible_path=optimizer_visible_paths("candidate.py"),
        write_path=["candidate.py"], candidate_path="candidate.py",
    )
    validate_optimizer_visible_config(
        repo=repo, task_id="sketched-newton-cov-estimator",
        instruction_sha256=digest, benchmark_time_only=True,
        single_full_claim_path=None, single_full_claim_token=None,
        instruction_required=False, visible_path=["candidate.py"],
        write_path=["candidate.py"], candidate_path="candidate.py",
    )
    with pytest.raises(PreparationError, match="single Full always requires"):
        validate_optimizer_visible_config(
            repo=repo, task_id="sketched-newton-cov-estimator",
            instruction_sha256=digest, benchmark_time_only=True,
            single_full_claim_path=str(claim), single_full_claim_token="a" * 64,
            instruction_required=False, visible_path=["candidate.py"],
            write_path=["candidate.py"], candidate_path="candidate.py",
        )
    alternate = repo / "other-instruction.md"
    alternate.write_bytes(instruction.read_bytes())
    with pytest.raises(PreparationError, match="pinned instruction"):
        validate_optimizer_visible_config(
            repo=repo, task_id="sketched-newton-cov-estimator",
            instruction_sha256=digest, benchmark_time_only=True,
            single_full_claim_path=str(claim), single_full_claim_token="a" * 64,
            visible_path=["other-instruction.md", "candidate.py"],
            write_path=["candidate.py"], candidate_path="candidate.py",
        )
    with pytest.raises(PreparationError, match="allow writes only"):
        validate_optimizer_visible_config(
            repo=repo, task_id="sketched-newton-cov-estimator",
            instruction_sha256=digest, benchmark_time_only=True,
            single_full_claim_path=str(claim), single_full_claim_token="a" * 64,
            visible_path=optimizer_visible_paths("candidate.py", relative),
            write_path=[relative, "candidate.py"], candidate_path="candidate.py",
        )
    with pytest.raises(PreparationError, match="differs from the frozen task pin"):
        optimizer_instruction_path(
            repo=repo, task_id="sketched-newton-cov-estimator",
            instruction_sha256="0" * 64, benchmark_time_only=True,
            single_full_claim_path=str(claim), single_full_claim_token="a" * 64,
        )
