from pathlib import Path

import pytest

from benchmarks.autoresearchexam import carps_runner
from benchmarks.autoresearchexam.carps_runner import AREPublicCARPSEvaluatorRunner
from benchmarks.autoresearchexam import public_carps_dev
from benchmarks.autoresearchexam.public_carps_dev import (
    PublicCARPSCandidateInvalid,
    PublicCARPSCleanupUnknown,
    PublicCARPSContainerStartTimeout,
    PublicCARPSInvocationTimeout,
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


def test_carps_candidate_failure_penalty_is_negative_and_never_zero(monkeypatch):
    runner = object.__new__(AREPublicCARPSEvaluatorRunner)
    runner._active_public_task_root = Path("/public/carps")
    runner.total_dev_timeout_seconds = 180
    runner.dev_image = "public-image"
    runner.dev_image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(carps_runner, "evaluate_carps_public_dev", lambda *a, **k: {
        "status": "GRADED", "panel_count": 8,
        "mean_exact_linf_star_discrepancy": 1.0,
        "candidate_failures": [{"case_id": "cloud_00.npy", "failure_code": "IMPORT",
                                "classification": "PROVEN_CANDIDATE_INVALID"}],
        "candidate_error_score_policy": "DEV_SENTINEL",
    })

    result = runner._evaluate_public_dev(b"bad candidate", timeout_seconds=60)

    assert result["dev_score"] == -1.0
    assert result["dev_score"] < -0.999
    assert result["candidate_failure_count"] == 1
    assert result["candidate_failures"][0]["classification"] == "PROVEN_CANDIDATE_INVALID"


def test_direct_public_dev_cli_preserves_candidate_failure_receipt():
    from benchmarks.autoresearchexam import public_dev_cli

    response = public_dev_cli._public_response(public_carps_dev.TASK_ID, {
        "dev_score": -1.0, "dev_cells": 8, "candidate_failure_count": 1,
        "candidate_failures": [{"case_id": "cloud_00.npy", "failure_code": "IMPORT",
                                "classification": "PROVEN_CANDIDATE_INVALID"}],
        "candidate_error_score_policy": "DEV_SENTINEL",
    })

    assert response["dev_score"] == -1.0
    assert response["candidate_failure_count"] == 1
    assert response["candidate_failures"][0]["classification"] == "PROVEN_CANDIDATE_INVALID"


def test_full_review_material_contains_exact_bound_aux_cache_records():
    import gzip
    from bananloop.evaluator_verification import _validate_carps_image_rebuild_v2

    root = Path(__file__).resolve().parents[1] / "benchmarks/autoresearchexam/public-evaluator-attestations"
    comparison = (root / "carps-public-image-comparison.json").read_bytes()
    build = (root / "carps-public-image-rebuild-evidence.json").read_bytes()
    audit = (root / "carps-public-image-layer-content-audit.json").read_bytes()
    comparison_value = __import__("json").loads(comparison)
    material = _validate_carps_image_rebuild_v2(
        comparison=comparison_value, comparison_bytes=comparison,
        comparison_sha256=__import__("hashlib").sha256(comparison).hexdigest(),
        build_evidence_bytes=build,
        build_evidence_sha256=__import__("hashlib").sha256(build).hexdigest(),
        image_layer_audit_bytes=gzip.compress(audit, compresslevel=9, mtime=0),
        public_attestation=None, expected_task_id=public_carps_dev.TASK_ID,
        expected_task_version=public_carps_dev.TASK_VERSION,
        expected_source_revision=comparison_value["source"]["revision"],
        expected_pinned_image_id=comparison_value["pinned_image"]["docker_image_id"],
    )

    review = material["aux_cache_review_material"]
    assert review["audit_sha256"] == __import__("json").loads(audit)["audit_sha256"]
    assert len(review["padding_records"]) == 89
    assert review["authority"] == "operator_generated_local_content_review_not_publisher_authenticated"


def test_carps_legacy_timeout_does_not_authorize_a_score(monkeypatch):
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

    with pytest.raises(public_carps_dev.PublicCARPSEvaluatorError):
        runner._evaluate_public_dev(b"candidate", timeout_seconds=60)


def test_carps_invocation_wall_timeout_surfaces_as_fixed_cli_detail(monkeypatch):
    runner = object.__new__(AREPublicCARPSEvaluatorRunner)
    runner._active_public_task_root = Path("/public/carps")
    runner.total_dev_timeout_seconds = 180
    runner.dev_image = "public-image"
    runner.dev_image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(
        carps_runner,
        "evaluate_carps_public_dev",
        lambda *args, **kwargs: {
            "status": "FAILED", "failure": "PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT",
        },
    )

    with pytest.raises(TrustedPublicEvaluatorFailure) as raised:
        runner._evaluate_public_dev(b"candidate", timeout_seconds=60)

    assert raised.value.failure_detail == "PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT"
    assert str(raised.value) == "public evaluator failed"


def test_public_dev_does_not_score_legacy_timeout_without_typed_result(monkeypatch):
    monkeypatch.setattr(
        public_carps_dev, "_load_public_panel",
        lambda _root: (b"manifest", [(f"cloud_{i:02}.npy", 2436, 30, b"cloud", object()) for i in range(8)]),
    )
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *args, **kwargs: type("Inspection", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64,
        })(),
    )

    def timeout(**_kwargs):
        raise public_carps_dev.PublicCARPSEvaluatorError("untyped exit")

    monkeypatch.setattr(public_carps_dev, "_run_one_cloud", timeout)
    response = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=270,
    )

    assert response == {"status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_OR_PANEL_ERROR"}


@pytest.mark.parametrize(("code", "index", "expected"), [
    ("TIME_BUDGET", 0, (1 + 7 * 0.25) / 8),
    ("RAISED", 0, (1 + 7 * 0.25) / 8),
    ("IMPORT", 0, 1.0),
    ("IMPORT", 7, 1.0),
])
def test_public_dev_scores_only_proven_candidate_invalid_as_worst_case(monkeypatch, code, index, expected):
    monkeypatch.setattr(
        public_carps_dev, "_load_public_panel",
        lambda _root: (b"manifest", [(f"cloud_{i:02}.npy", 2436, 30, b"cloud", object()) for i in range(8)]),
    )
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *args, **kwargs: type("Inspection", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64,
        })(),
    )
    outcomes = [[0] * 30 for _ in range(7)]
    outcomes.insert(index, PublicCARPSCandidateInvalid(code))
    calls = iter(outcomes)

    def run_one(**_kwargs):
        value = next(calls)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(public_carps_dev, "_run_one_cloud", run_one)
    monkeypatch.setattr(public_carps_dev, "exact_star_discrepancy", lambda *_args: 0.25)

    response = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=270,
    )

    assert response["status"] == "GRADED"
    assert response["mean_exact_linf_star_discrepancy"] == pytest.approx(expected)
    assert response["candidate_failure_count"] == 1
    assert response["candidate_failures"][0]["failure_code"] == code
    assert response["panel_count"] == 8


def test_public_dev_keeps_infrastructure_errors_unscored(monkeypatch):
    monkeypatch.setattr(
        public_carps_dev, "_load_public_panel",
        lambda _root: (b"manifest", [(f"cloud_{i:02}.npy", 2436, 30, b"cloud", object()) for i in range(8)]),
    )
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *args, **kwargs: type("Inspection", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64,
        })(),
    )
    monkeypatch.setattr(public_carps_dev, "_run_one_cloud",
                        lambda **_kwargs: (_ for _ in ()).throw(
                            public_carps_dev.PublicCARPSEvaluatorError("image unavailable")))

    response = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=270,
    )

    assert response == {"status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_OR_PANEL_ERROR"}


@pytest.mark.parametrize(("source", "failure_code"), [
    ("def select(points, k, seed, time_budget_s): raise RuntimeError('candidate')\n", "RAISED"),
    ("this is not valid python !!!\n", "IMPORT"),
])
def test_real_public_candidate_wrapper_emits_typed_failure_receipt(tmp_path, source, failure_code):
    import subprocess
    import sys
    import numpy as np

    candidate = tmp_path / "select_subset.py"
    candidate.write_text(source)
    cloud = tmp_path / "cloud_00.npy"
    np.save(cloud, np.zeros((2436, 3), dtype=np.float64), allow_pickle=False)
    completed = subprocess.run(
        [sys.executable, "-c", public_carps_dev._CONTAINER_RUNNER,
         str(candidate), str(cloud), public_carps_dev.TASK_ID, public_carps_dev.TASK_VERSION],
        capture_output=True, text=True, timeout=15, check=False,
    )

    assert completed.returncode == 70
    assert f"CARPS_PUBLIC_CANDIDATE_INVALID={failure_code}" in completed.stdout


def test_public_dev_distinguishes_docker_invocation_wall_timeout(monkeypatch):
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
    monkeypatch.setattr(
        public_carps_dev, "_run_one_cloud",
        lambda **_kwargs: (_ for _ in ()).throw(PublicCARPSInvocationTimeout("startup plus run")),
    )

    response = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=270,
    )

    assert response == {"status": "FAILED", "failure": "PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT"}


def test_bounded_docker_bare_exit_37_is_not_candidate_evidence(monkeypatch):
    class FakeStdout:
        def fileno(self):
            return 10

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self, timeout=None):
            return 37

        def poll(self):
            return 37

    monkeypatch.setattr(public_carps_dev.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(public_carps_dev.select, "select", lambda *a, **k: ([10], [], []))
    monkeypatch.setattr(public_carps_dev.os, "read", lambda *a, **k: b"")
    monkeypatch.setattr(public_carps_dev, "_stop_container", lambda *a: True)
    monkeypatch.setattr(public_carps_dev, "_stop_docker_client_group", lambda _process: True)

    assert public_carps_dev._run_bounded_docker(
        ["docker", "run"], docker_binary="docker", container_name="test",
        timeout_seconds=15,
    ) is None


def test_bounded_docker_starts_candidate_deadline_only_after_runner_marker(monkeypatch):
    class FakeStdout:
        def fileno(self):
            return 10

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    ticks = iter((0.0, 0.9, 0.9, 1.1, 1.1, 1.1))
    chunks = iter((b"CARPS_PUBLIC_CANDIDATE_STARTED\n", b"CARPS_PUBLIC_RESULT={}\n", b""))
    monkeypatch.setattr(public_carps_dev.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(public_carps_dev.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(public_carps_dev.select, "select", lambda *a, **k: ([10], [], []))
    monkeypatch.setattr(public_carps_dev.os, "read", lambda *a, **k: next(chunks))
    monkeypatch.setattr(public_carps_dev, "_stop_container", lambda *a: True)

    result = public_carps_dev._run_bounded_docker(
        ["docker", "run"], docker_binary="docker", container_name="test",
        timeout_seconds=1,
    )

    assert result == "CARPS_PUBLIC_CANDIDATE_STARTED\nCARPS_PUBLIC_RESULT={}\n"


def test_bounded_docker_keeps_post_start_wall_expiry_unscored(monkeypatch):
    class FakeStdout:
        def fileno(self):
            return 10

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self, timeout=None):
            raise AssertionError("a still-running candidate must be cleaned up on timeout")

        def poll(self):
            return None

    ticks = iter((0.0, 0.1, 0.1, 1.2))
    monkeypatch.setattr(public_carps_dev.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(public_carps_dev.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(public_carps_dev.select, "select", lambda *a, **k: ([10], [], []))
    monkeypatch.setattr(public_carps_dev.os, "read",
                        lambda *a, **k: b"CARPS_PUBLIC_CANDIDATE_STARTED\n")
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *a, **k: type("Inspection", (), {
            "returncode": 0, "stdout": "running|2026-12-22T00:00:00Z",
        })(),
    )
    cleaned = []
    monkeypatch.setattr(public_carps_dev, "_stop_container",
                        lambda *a: cleaned.append("container") or True)
    monkeypatch.setattr(public_carps_dev, "_stop_docker_client_group",
                        lambda _process: cleaned.append("client") or True)

    with pytest.raises(PublicCARPSInvocationTimeout, match="post-start wall allowance"):
        public_carps_dev._run_bounded_docker(
            ["docker", "run"], docker_binary="docker", container_name="test",
            timeout_seconds=1,
        )

    assert cleaned == ["container", "client"]


def test_bounded_docker_keeps_pre_marker_expiry_as_invocation_timeout(monkeypatch):
    class FakeStdout:
        def fileno(self):
            return 10

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self, timeout=None):
            raise AssertionError("a still-running Docker invocation must be cleaned up")

        def poll(self):
            return None

    ticks = iter((0.0, 16.0))
    monkeypatch.setattr(public_carps_dev.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(public_carps_dev.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(
        public_carps_dev.subprocess, "run",
        lambda *a, **k: type("Inspection", (), {
            "returncode": 0, "stdout": "running|2026-12-22T00:00:00Z",
        })(),
    )
    monkeypatch.setattr(public_carps_dev, "_stop_container", lambda *a: True)
    monkeypatch.setattr(public_carps_dev, "_stop_docker_client_group", lambda _process: True)

    with pytest.raises(PublicCARPSInvocationTimeout):
        public_carps_dev._run_bounded_docker(
            ["docker", "run"], docker_binary="docker", container_name="test",
            timeout_seconds=1,
        )


def test_carps_panel_budget_includes_startup_and_candidate_caps():
    assert public_carps_dev.MIN_PANEL_TIMEOUT_SECONDS == 270


def test_carps_public_instruction_and_harness_agree_on_candidate_deadline():
    instruction = (
        Path(__file__).resolve().parents[1]
        / "benchmarks/autoresearchexam/public-task-material/selected/"
        / "carps-star-discrepancy-subset-select/instruction.md"
    ).read_text(encoding="utf-8")

    assert "`time_budget_s`: float, `10.0` at grade time. `select` must return within it." in instruction
    assert "SIGKILLed `time_budget_s + 5` seconds after it starts." in instruction
    assert public_carps_dev._PER_CLOUD_WALL_CAP_SECONDS == 15
    assert "result = select(points, k, 0, 10.0)" in public_carps_dev._CONTAINER_RUNNER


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
        expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=270,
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


def test_successful_docker_run_uses_explicit_verified_cleanup(monkeypatch):
    from benchmarks.autoresearchexam.public_carps_dev import _run_bounded_docker

    class Pipe:
        def fileno(self):
            return 42

        def close(self):
            pass

    class Process:
        stdout = Pipe()
        pid = 12345

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    seen = {}
    monkeypatch.setattr(public_carps_dev.subprocess, "Popen",
                        lambda argv, **_kwargs: (seen.update(argv=argv), Process())[1])
    monkeypatch.setattr(public_carps_dev.select, "select", lambda *_args: ([42], [], []))
    chunks = iter((b"ok", b""))
    monkeypatch.setattr(public_carps_dev.os, "read", lambda *_args: next(chunks))
    cleaned = []
    monkeypatch.setattr(public_carps_dev, "_stop_container",
                        lambda _docker, name: cleaned.append(name) or True)

    assert _run_bounded_docker(
        ["docker", "run", "--network", "none"], docker_binary="docker",
        container_name="private-carps", timeout_seconds=5,
    ) == "ok"
    assert "--rm" not in seen["argv"]
    assert cleaned == ["private-carps"]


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
    now = [0.0]
    monkeypatch.setattr(public_carps_dev.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(public_carps_dev.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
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

    with pytest.raises(ValueError, match="from 270 to 300"):
        public_carps_dev.evaluate_carps_public_dev(
            b"candidate", public_task_root=Path("/public/carps"), image="carps",
            expected_image_id="sha256:" + "a" * 64, total_timeout_seconds=30,
        )


def test_public_dev_cli_refuses_short_carps_panel_budget_before_scorer():
    from benchmarks.autoresearchexam import public_dev_cli

    with pytest.raises(public_dev_cli.PublicDevScoringError,
                       match="at least 270 seconds"):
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


def test_carps_masks_build_cache_before_import(monkeypatch):
    def inspect(argv, **kwargs):
        mount = argv.index("/var/cache/ldconfig:ro,nosuid,nodev,noexec,size=1m,mode=0555")
        assert argv[mount - 1] == "--tmpfs"
        assert argv[argv.index("--entrypoint") + 2] == "sha256:" + "a" * 64
        runner_mount = next(item for item in argv if "dst=/bananloop-runner," in item)
        runner_dir = Path(runner_mount.split("src=")[1].split(",dst=")[0])
        assert (runner_dir / "run_candidate.py").read_text() == (
            public_carps_dev._CACHE_GUARD + public_carps_dev._CONTAINER_RUNNER
        )
        return None

    monkeypatch.setattr(public_carps_dev, "_run_bounded_docker", inspect)
    with pytest.raises(public_carps_dev.PublicCARPSEvaluatorError, match="candidate execution failed"):
        public_carps_dev._run_one_cloud(
            candidate=b"", cloud_bytes=b"", filename="cloud_00.npy", image="carps",
            expected_image_id="sha256:" + "a" * 64, docker_binary="docker", timeout_seconds=15,
        )


def test_slow_docker_removal_is_confirmed_without_a_second_rm(monkeypatch):
    now = [0.0]
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv[1])
        if argv[1] == "rm":
            now[0] += kwargs["timeout"]
            raise public_carps_dev.subprocess.TimeoutExpired(argv, kwargs["timeout"])
        assert argv[1:] == ["ps", "-aq", "--filter", "name=^/private-carps$"]
        return public_carps_dev.subprocess.CompletedProcess(argv, 0, "abc" if now[0] < 25.7 else "")

    monkeypatch.setattr(public_carps_dev.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(public_carps_dev.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(public_carps_dev.subprocess, "run", fake_run)
    assert public_carps_dev._stop_container("docker", "private-carps")
    assert calls.count("rm") == 1 and 25.7 <= now[0] <= 30


def test_last_cloud_cleanup_cannot_extend_panel_scoring_deadline(monkeypatch):
    now = [0.0]
    panel = [(f"cloud_{i:02}.npy", 2436, 30, b"cloud", object()) for i in range(8)]
    monkeypatch.setattr(public_carps_dev.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(public_carps_dev, "_load_public_panel", lambda _: (b"manifest", panel))
    image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(public_carps_dev.subprocess, "run",
                        lambda *a, **k: public_carps_dev.subprocess.CompletedProcess([], 0, image_id))

    def run_one(*, filename, **kwargs):
        if filename == "cloud_07.npy":
            now[0] = 271.0
        return list(range(30))

    monkeypatch.setattr(public_carps_dev, "_run_one_cloud", run_one)
    monkeypatch.setattr(public_carps_dev, "exact_star_discrepancy", lambda *_args: 0.25)
    result = public_carps_dev.evaluate_carps_public_dev(
        b"candidate", public_task_root=Path("/public/carps"), image="carps",
        expected_image_id=image_id, total_timeout_seconds=270,
    )
    assert result == {"status": "FAILED", "failure": "PUBLIC_DEV_TOTAL_TIMEOUT"}
