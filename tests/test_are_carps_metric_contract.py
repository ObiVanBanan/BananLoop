from pathlib import Path

import pytest

from benchmarks.autoresearchexam import carps_runner
from benchmarks.autoresearchexam.carps_runner import AREPublicCARPSEvaluatorRunner
from benchmarks.autoresearchexam import public_carps_dev
from benchmarks.autoresearchexam.public_carps_dev import (
    PublicCARPSCandidateTimeout,
    PublicCARPSCleanupUnknown,
    PublicCARPSContainerStartTimeout,
)
from bananloop.trusted_evaluator import TrustedPublicEvaluatorFailure


def test_carps_protocol_negates_the_raw_public_discrepancy_once(monkeypatch):
    runner = object.__new__(AREPublicCARPSEvaluatorRunner)
    runner._active_public_task_root = Path("/public/carps")
    runner.total_dev_timeout_seconds = 180
    runner.dev_image = "public-image"
    runner.dev_image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(
        carps_runner,
        "evaluate_carps_public_dev",
        lambda *args, **kwargs: {
            "status": "GRADED", "panel_count": 8,
            "mean_exact_linf_star_discrepancy": 0.25,
        },
    )

    result = runner._evaluate_public_dev(b"candidate", timeout_seconds=60)

    assert result == {"status": "GRADED", "dev_score": -0.25, "dev_cells": 8}
    assert carps_runner.METRIC_DIRECTION == "MAXIMIZE"


def test_carps_candidate_timeout_failure_surfaces_as_fixed_cli_detail(monkeypatch):
    runner = object.__new__(AREPublicCARPSEvaluatorRunner)
    runner._active_public_task_root = Path("/public/carps")
    runner.total_dev_timeout_seconds = 180
    runner.dev_image = "public-image"
    runner.dev_image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(
        carps_runner,
        "evaluate_carps_public_dev",
        lambda *args, **kwargs: {
            "status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
        },
    )

    with pytest.raises(TrustedPublicEvaluatorFailure) as raised:
        runner._evaluate_public_dev(b"candidate", timeout_seconds=60)

    assert raised.value.failure_detail == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
    assert str(raised.value) == "public evaluator failed"
    assert PublicCARPSCandidateTimeout.__bases__[0].__name__ == "PublicCARPSEvaluatorError"


def test_public_dev_maps_only_candidate_wall_cap_to_typed_failure(monkeypatch):
    monkeypatch.setattr(
        public_carps_dev, "_load_public_panel",
        lambda _root: (b"manifest", [("cloud_00.npy", 2436, 30, b"cloud", object())]),
    )
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *args, **kwargs: type("Inspection", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64,
        })(),
    )

    def timeout(**_kwargs):
        raise PublicCARPSCandidateTimeout("opaque internal detail")

    monkeypatch.setattr(public_carps_dev, "_run_one_cloud", timeout)
    response = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=150,
    )

    assert response == {"status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_TIMEOUT"}


@pytest.mark.parametrize(
    ("exception", "failure"),
    [
        (PublicCARPSContainerStartTimeout("opaque"), "PUBLIC_DEV_CONTAINER_START_TIMEOUT"),
        (PublicCARPSCleanupUnknown("opaque"),
         "PUBLIC_DEV_CLEANUP_UNKNOWN_UNCLASSIFIED"),
    ],
)
def test_public_dev_distinguishes_container_start_and_cleanup_failures(
        monkeypatch, exception, failure):
    monkeypatch.setattr(
        public_carps_dev, "_load_public_panel",
        lambda _root: (b"manifest", [("cloud_00.npy", 2436, 30, b"cloud", object())]),
    )
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *args, **kwargs: type("Inspection", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64,
        })(),
    )
    monkeypatch.setattr(public_carps_dev, "_run_one_cloud",
                        lambda **_kwargs: (_ for _ in ()).throw(exception))

    response = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=150,
    )

    assert response == {"status": "FAILED", "failure": failure}


def test_docker_cleanup_requires_confirmed_container_absence(monkeypatch):
    from benchmarks.autoresearchexam.public_carps_dev import _stop_container

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1] == "rm":
            return type("Result", (), {"returncode": 0, "stdout": ""})()
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(public_carps_dev.subprocess, "run", fake_run)
    assert _stop_container("docker", "private-carps") is True
    assert calls[0][0][1:] == ["rm", "-f", "private-carps"]
    assert calls[1][0][1:] == ["ps", "-aq", "--filter", "name=^/private-carps$"]


def test_docker_cleanup_api_unavailable_stays_unknown(monkeypatch):
    from benchmarks.autoresearchexam.public_carps_dev import _stop_container

    def fake_run(argv, **kwargs):
        if argv[1] == "rm":
            return type("Result", (), {"returncode": 0, "stdout": ""})()
        return type("Result", (), {"returncode": 1, "stdout": ""})()

    monkeypatch.setattr(public_carps_dev.subprocess, "run", fake_run)
    with pytest.raises(PublicCARPSCleanupUnknown) as caught:
        _stop_container("docker", "private-carps")
    assert caught.value.cause_code == "DOCKER_ABSENCE_VERIFY_FAILED"


def test_container_still_present_has_distinct_cleanup_cause(monkeypatch):
    from benchmarks.autoresearchexam.public_carps_dev import _stop_container

    def fake_run(argv, **kwargs):
        if argv[1] == "rm":
            return type("Result", (), {"returncode": 0, "stdout": ""})()
        return type("Result", (), {"returncode": 0, "stdout": "123abc\\n"})()

    monkeypatch.setattr(public_carps_dev.subprocess, "run", fake_run)
    with pytest.raises(PublicCARPSCleanupUnknown) as caught:
        _stop_container("docker", "private-carps")
    assert caught.value.cause_code == "CONTAINER_REMAINS"


def test_container_state_reports_created_without_process(monkeypatch):
    from benchmarks.autoresearchexam.public_carps_dev import _read_container_state

    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *_args, **_kwargs: type("Inspection", (), {
            "returncode": 0, "stdout": "created|0001-01-01T00:00:00Z\n",
        })(),
    )
    assert _read_container_state("docker", "private-carps") == "CREATED_NOT_STARTED"


def test_carps_public_panel_rejects_small_total_budget_before_image_or_container(monkeypatch):
    monkeypatch.setattr(public_carps_dev, "_load_public_panel", lambda *_: pytest.fail(
        "a short panel budget must reject before loading any scoring inputs"))

    with pytest.raises(ValueError, match="from 150 to 300"):
        public_carps_dev.evaluate_carps_public_dev(
            b"candidate", public_task_root=Path("/public/carps"), image="carps",
            expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=30,
        )


def test_public_dev_cli_refuses_short_carps_panel_budget_before_scorer():
    from benchmarks.autoresearchexam import public_dev_cli

    with pytest.raises(public_dev_cli.PublicDevScoringError,
                       match="at least 150 seconds"):
        public_dev_cli._require_carps_panel_budget(30)


def test_public_dev_cli_rejects_failed_carps_result_before_metric_lookup():
    from benchmarks.autoresearchexam import public_dev_cli

    with pytest.raises(public_dev_cli.PublicDevScoringError,
                       match="PUBLIC_DEV_CANDIDATE_OR_PANEL_ERROR"):
        public_dev_cli._require_graded(
            {"status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_OR_PANEL_ERROR"},
            task_id="carps-star-discrepancy-subset-select",
            required_fields=("mean_exact_linf_star_discrepancy", "panel_count"),
        )


def test_public_dev_cli_rejects_incomplete_graded_carps_aggregate():
    from benchmarks.autoresearchexam import public_dev_cli

    with pytest.raises(public_dev_cli.PublicDevScoringError,
                       match="aggregate is incomplete"):
        public_dev_cli._require_graded(
            {"status": "GRADED", "panel_count": 8},
            task_id="carps-star-discrepancy-subset-select",
            required_fields=("mean_exact_linf_star_discrepancy", "panel_count"),
        )


def test_public_dev_cli_reports_only_fixed_failure_code(monkeypatch, capsys):
    import sys
    from benchmarks.autoresearchexam import public_dev_cli

    def fail(**_kwargs):
        raise public_dev_cli.PublicDevScoringError(
            "safe message", failure_code="PUBLIC_DEV_CONTAINER_START_TIMEOUT")

    monkeypatch.setattr(public_dev_cli, "score", fail)
    monkeypatch.setattr(sys, "argv", [
        "public_dev_cli", "score", "--task-id", "carps-star-discrepancy-subset-select",
        "--candidate", "/candidate.py", "--source-task", "/public/task",
        "--image", "public:1", "--image-id", "sha256:" + "a" * 64,
    ])

    assert public_dev_cli.main() == 2
    assert capsys.readouterr().out.strip() == (
        '{"failure": "PUBLIC_DEV_CONTAINER_START_TIMEOUT", '
        '"failure_type": "PublicDevScoringError", "status": "FAILED", '
        '"task_id": "carps-star-discrepancy-subset-select"}')


def test_carps_runner_does_not_surface_unknown_public_failure_codes(monkeypatch):
    runner = object.__new__(AREPublicCARPSEvaluatorRunner)
    runner._active_public_task_root = Path("/public/carps")
    runner.total_dev_timeout_seconds = 180
    runner.dev_image = "public-image"
    runner.dev_image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(
        carps_runner,
        "evaluate_carps_public_dev",
        lambda *args, **kwargs: {
            "status": "FAILED", "failure": "untrusted detail must stay hidden",
        },
    )

    with pytest.raises(carps_runner.PublicCARPSEvaluatorError) as raised:
        runner._evaluate_public_dev(b"candidate", timeout_seconds=60)

    assert "untrusted detail" not in str(raised.value)


def test_carps_score_keeps_execution_identity_and_updates_digest(monkeypatch):
    import hashlib
    import json

    from benchmarks.autoresearchexam.optimization_runner import AREPublicEvaluatorRunner
    from bananloop.trusted_evaluator import EvaluatorExecutionV1

    initial = EvaluatorExecutionV1(
        campaign_id="campaign", spec_hash="spec", approval_digest="approval",
        protocol_id="protocol", protocol_version=1, protocol_digest="protocol-digest",
        source_snapshot_id="baseline", candidate_snapshot_id="candidate", tier="dev",
        evaluator_bundle_sha256="bundle", tier_manifest_sha256="manifest",
        case_count=1, result_digest="old-digest", repeatability_runs=1,
        output_artifact_digests=(), private_result_bytes=b'{"diagnostics":{"split":"public_dev"}}',
    )
    monkeypatch.setattr(
        AREPublicEvaluatorRunner, "_execution_from_score", staticmethod(lambda **_: initial),
    )
    execution = AREPublicCARPSEvaluatorRunner._execution_from_score(
        protocol=None, approval_digest="approval", campaign_id="campaign",
        spec_hash="spec", candidate_snapshot_id="candidate", tier_manifest=b"",
        tier="dev", split="public_dev", score=-0.25,
    )
    diagnostics = json.loads(execution.private_result_bytes)["diagnostics"]
    assert diagnostics["metric_source"] == carps_runner.DEV_METRIC_SOURCE
    assert execution.scope_identity() == initial.scope_identity()
    assert execution.result_digest == hashlib.sha256(execution.private_result_bytes).hexdigest()
