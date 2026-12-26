from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import runner
from benchmarks.autonomous_v01 import series_protocol_admission
from benchmarks.autonomous_v01 import single_full
from benchmarks.autonomous_v01.arm_watchdog import ArmDeadline


def _checkout(tmp_path: Path) -> tuple[Path, str]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.email", "test@example.invalid"], check=True)
    (checkout / "solution.py").write_text("pass\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(checkout), "add", "solution.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-q", "-m", "base"], check=True)
    sha = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    return checkout, sha


def _manifest(task: dict, sha: str, *, deadline_seconds: int = 600) -> dict:
    return single_full.build_single_full_manifest(
        task=task, source_sha=sha, model="gpt-6-luna", reasoning="medium",
        codex_version="codex-cli 0.178.0", deadline_seconds=deadline_seconds,
    )


def _files(tmp_path: Path, *, deadline_seconds: int = 600):
    checkout, sha = _checkout(tmp_path)
    task = {"task_id": "public-task", "task_sha256": "a" * 64,
            "instruction_sha256": "b" * 64, "public_dev_image_id": "sha256:" + "c" * 64,
            "adapter": {"adapter_id": "public-v1", "candidate_path": "solution.py",
                        "public_output_path": "/app/output/solution.py",
                        "metric_id": "quality", "metric_field": "score",
                        "direction": "MAXIMIZE", "aggregation": "MEAN"}}
    manifest = _manifest(task, sha, deadline_seconds=deadline_seconds)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    now = datetime.now(timezone.utc)
    preflight_path = tmp_path / "preflight.json"
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    descriptor_path = runtime_root / "public-task.json"
    descriptor_path.write_text("{}\n", encoding="utf-8")
    preflight_path.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_SINGLE_FULL_DEV", "scope": "PUBLIC_DEV_ONLY_SINGLE_FULL",
        "blockers": [], "manifest_sha256": manifest["manifest_sha256"],
        "candidate_source_sha": sha, "generated_at": now.isoformat(),
        "task_id": "public-task", "public_dev_image_id": task["public_dev_image_id"],
        "runtime_descriptor_path": str(descriptor_path),
        "runtime_descriptor_sha256": hashlib.sha256(descriptor_path.read_bytes()).hexdigest(),
        "sandbox_smoke": "PASS", "model_calls_started": False,
        "evaluator_calls_started": False,
    }), encoding="utf-8")
    return checkout, sha, task, manifest, manifest_path, preflight_path, runtime_root, now


def test_manifest_freezes_one_full_dev_task_and_never_direct_or_holdout():
    task = {"task_id": "public-task", "task_sha256": "a" * 64,
            "instruction_sha256": "b" * 64, "public_dev_image_id": "sha256:" + "c" * 64,
            "adapter": {"adapter_id": "public-v1", "candidate_path": "solution.py"}}
    manifest = _manifest(task, "d" * 40)
    assert manifest["kind"] == "SINGLE_FULL_DEV"
    assert manifest["scope"] == "PUBLIC_DEV_ONLY"
    assert len(manifest["tasks"]) == 1
    assert manifest["tasks"][0]["arms"] == [{
        "system": "bananloop_full", "deadline_seconds": 600, "usage_policy": "OBSERVE_ONLY",
    }]
    assert manifest["manifest_sha256"] == runner.canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )


def test_one_hour_single_full_manifest_passes_fresh_gate_and_reserves_full_time(tmp_path):
    (checkout, sha, task, manifest, manifest_path, preflight_path,
     _runtime_root, now) = _files(tmp_path, deadline_seconds=3600)
    assert manifest["tasks"][0]["arms"][0]["deadline_seconds"] == 3600
    gate = single_full.validate_single_arm_gate(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=checkout, expected_manifest_sha256=manifest["manifest_sha256"],
        task_id=task["task_id"], candidate_source_sha=sha,
        arm_id=f"single-{task['task_id']}-bananloop_full", now=lambda: now,
    )
    assert gate["status"] == "GATE_PASSED"
    assert single_full._exploration_stage_seconds(3600, 3599.8) == 600
    assert single_full._exploration_stage_seconds(3600, 1200) == 600
    assert single_full._exploration_stage_seconds(3600, 601) == 1
    with pytest.raises(single_full.SingleFullAdmissionError, match="insufficient campaign time"):
        single_full._exploration_stage_seconds(3600, 600)


def test_single_full_manifest_rejects_unapproved_deadline_budget():
    task = {"task_id": "public-task", "task_sha256": "a" * 64,
            "instruction_sha256": "b" * 64, "public_dev_image_id": "sha256:" + "c" * 64,
            "adapter": {"adapter_id": "public-v1", "candidate_path": "solution.py"}}
    with pytest.raises(single_full.SingleFullAdmissionError, match="exactly 600 or 3600"):
        _manifest(task, "d" * 40, deadline_seconds=3599)


def test_exploration_usage_unknown_requires_complete_usage_or_explicit_no_call():
    assert single_full._exploration_usage_unknown({"request_history": [
        {"usage": {"input_tokens": 61784, "output_tokens": 1994}},
    ]}) is False
    assert single_full._exploration_usage_unknown({"request_history": [
        {"usage": "UNKNOWN"},
    ]}) is True
    assert single_full._exploration_usage_unknown({"status": "REJECTED"}) is True
    assert single_full._exploration_usage_unknown({
        "status": "REJECTED", "live_model_called": False,
    }) is False


def test_authorized_single_full_claim_is_consumed_once(tmp_path, monkeypatch):
    (checkout, sha, task, manifest, manifest_path, preflight_path,
     runtime_root, now) = _files(tmp_path)
    state_root = tmp_path / "state"
    repo_path = str(checkout.resolve())
    state_path = str(state_root.resolve())
    continuation = {
        "repo_path": repo_path, "state_root": state_path,
        "original_deadline_epoch": time.time() + 300,
        "approval_digest": "d" * 64, "child_campaign_id": "child",
        "child_spec_hash": "e" * 64,
    }
    continuation["continuation_sha256"] = runner.canonical_sha(continuation)
    proof = {
        "authority": "DURABLE_VERIFIER_APPROVAL", "campaign_id": "parent",
        "spec_hash": "1" * 64, "proposal_digest": "2" * 64,
        "receipt_digest": "3" * 64, "approval_digest": "d" * 64,
        "child_campaign_id": "child", "child_spec_hash": "e" * 64,
        "protocol_id": "public-task-protocol", "protocol_version": 1,
        "protocol_digest": "4" * 64, "evaluator_bundle_sha256": "5" * 64,
        "evaluator_fixture_sha256": "6" * 64, "source_snapshot_id": sha,
        "continuation": continuation,
    }
    monkeypatch.setattr(series_protocol_admission, "_verify_full_approval",
                        lambda *args, **kwargs: proof)
    binding = {"evaluator_bundle_sha256": "5" * 64,
               "evaluator_fixture_sha256": "6" * 64}
    deadline = ArmDeadline.start(120)
    authorization_path = tmp_path / "authorization.json"
    authorization = single_full.authorize_single_full(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=checkout, runtime_root=runtime_root,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id=task["task_id"],
        candidate_source_sha=sha, launcher_arm_id="single-public-task-bananloop_full",
        approval_binding=binding, deadline_epoch=deadline.epoch,
        output_path=authorization_path, now=now,
    )
    assert authorization["protocol_authority"]["receipt_digest"] == "3" * 64
    assert authorization["approved_child_continuation"] == continuation

    dispatches = []
    def fake_launch(**kwargs):
        dispatches.append(kwargs)
        return {"status": "COMPLETED", "cleanup_status": "CLEANED"}
    monkeypatch.setattr("benchmarks.autonomous_v01.full_arm_launch.launch_full_arm", fake_launch)
    harbor = tmp_path / "harbor"
    harbor.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    harbor.chmod(0o755)
    call = dict(
        authorization_path=authorization_path, manifest_path=manifest_path,
        preflight_path=preflight_path, candidate_checkout=checkout,
        runtime_root=runtime_root, expected_manifest_sha256=manifest["manifest_sha256"],
        task_id=task["task_id"], candidate_source_sha=sha,
        launcher_arm_id="single-public-task-bananloop_full", model="gpt-6-luna",
        harbor_binary=harbor, python_binary="python",
        state_root=state_root, arm_root=tmp_path / "arm",
        deadline=deadline, candidate_path=checkout / "solution.py",
    )
    reset_deadline = ArmDeadline.start(120)
    assert reset_deadline.epoch > deadline.epoch
    call["deadline"] = reset_deadline
    with pytest.raises(single_full.SingleFullAdmissionError, match="deadline/repository"):
        single_full.launch_authorized_single_full(**call)
    assert not list((state_root / "single-full-consumption").glob("*.json"))
    call["deadline"] = deadline
    receipt = single_full.launch_authorized_single_full(**call)
    assert receipt["cleanup_status"] == "CLEANED"
    assert len(dispatches) == 1
    passed_claim = dispatches[0]["backend_config"]["backend_kwargs"]["single_full_claim"]
    assert Path(passed_claim["path"]).is_file()
    assert passed_claim["token"] == authorization["authorization_sha256"]
    call["arm_root"] = tmp_path / "different-result-root" / "arm"
    with pytest.raises(single_full.SingleFullAdmissionError, match="already consumed|already consumed|replay denied"):
        single_full.launch_authorized_single_full(**call)
    assert len(dispatches) == 1


def test_single_full_authorization_denies_modified_manifest(tmp_path):
    (checkout, sha, task, manifest, manifest_path, preflight_path,
     runtime_root, now) = _files(tmp_path)
    manifest_path.write_text(json.dumps({**manifest, "model": "tampered"}), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest canonical SHA"):
        single_full.authorize_single_full(
            manifest_path=manifest_path, preflight_path=preflight_path,
            candidate_checkout=checkout, runtime_root=runtime_root,
            expected_manifest_sha256=manifest["manifest_sha256"], task_id=task["task_id"],
            candidate_source_sha=sha, launcher_arm_id="single-public-task-bananloop_full",
            approval_binding={}, deadline_epoch=time.time() + 120,
            output_path=tmp_path / "authorization.json", now=now,
        )


def test_newton_single_full_exploration_uses_registered_120_second_protocol_timeout():
    guidance = single_full._exploration_goal_guidance(
        "pinned benchmark objective", "sketched-newton-cov-estimator",
    )
    assert "timeout_seconds=120" in guidance
    assert "repeatability_runs=1" in guidance
    assert "90-second" in guidance
    assert single_full._exploration_goal_guidance("other task", "public-task") == "other task"


def test_exploration_rechecks_source_and_descriptor_before_provider_dispatch(tmp_path, monkeypatch):
    (checkout, sha, task, manifest, manifest_path, preflight_path,
     runtime_root, _now) = _files(tmp_path)
    dispatched = []

    def forbidden_dispatch(*args, **kwargs):
        dispatched.append((args, kwargs))
        raise AssertionError("provider dispatch must not start on stale preflight pins")

    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", forbidden_dispatch)
    arguments = dict(
        manifest_path=manifest_path, preflight_path=preflight_path,
        expected_manifest_sha256=manifest["manifest_sha256"],
        candidate_checkout=checkout, runtime_root=runtime_root,
        task_id=task["task_id"], candidate_source_sha=sha,
        state_root=tmp_path / "state", exploration_root=tmp_path / "exploration",
        model="gpt-6-luna", python_binary="python",
        deadline=ArmDeadline.start(600),
    )

    (checkout / "solution.py").write_text("changed after preflight\n", encoding="utf-8")
    with pytest.raises(single_full.SingleFullAdmissionError, match="pre-dispatch gate"):
        single_full.run_single_full_exploration(**arguments)
    assert not dispatched

    subprocess.run(["git", "-C", str(checkout), "checkout", "--", "solution.py"], check=True)
    alternate_runtime = tmp_path / "alternate-runtime"
    alternate_runtime.mkdir()
    (alternate_runtime / "public-task.json").write_text(json.dumps({
        "task_id": task["task_id"], "task_sha256": task["task_sha256"],
        "instruction_sha256": task["instruction_sha256"],
    }), encoding="utf-8")
    mismatched_runtime = {**arguments, "runtime_root": alternate_runtime}
    with pytest.raises(single_full.SingleFullAdmissionError, match="runtime root differs"):
        single_full.run_single_full_exploration(**mismatched_runtime)
    assert not dispatched

    descriptor_path = runtime_root / "public-task.json"
    descriptor_path.write_text('{"task_id":"tampered"}\n', encoding="utf-8")
    with pytest.raises(single_full.SingleFullAdmissionError, match="pre-dispatch gate"):
        single_full.run_single_full_exploration(**arguments)
    assert not dispatched


def test_exploration_rechecks_public_fixture_digest_before_provider_dispatch(tmp_path, monkeypatch):
    import base64
    import io
    import zipfile

    from bananloop.evaluator_fixture import (
        EvaluatorFixtureCaseV1, EvaluatorFixtureTierV1, EvaluatorFixtureV1,
    )

    (checkout, sha, task, manifest, manifest_path, preflight_path,
     runtime_root, _now) = _files(tmp_path)
    source_task = tmp_path / "public-source"
    source_task.mkdir()
    bundle_io = io.BytesIO()
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "# public DEV evaluator\n")
    fixture = EvaluatorFixtureV1(
        evaluator_bundle_base64=base64.b64encode(bundle_io.getvalue()).decode("ascii"),
        execution_backend_id="public-evaluator", entrypoint=("python", "{evaluator}/evaluate.py"),
        tiers=(EvaluatorFixtureTierV1(tier="dev", cases=(EvaluatorFixtureCaseV1(
            case_id="dev-1", input_base64=base64.b64encode(b"public input").decode("ascii"),
        ),)),),
    )
    fixture_path = runtime_root / "fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    descriptor_path = runtime_root / "public-task.json"
    descriptor = {
        "task_id": task["task_id"], "task_sha256": task["task_sha256"],
        "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
        "public_dev_image": "public-image:dev", "source_task_root": str(source_task),
        "fixture_path": str(fixture_path), "fixture_sha256": fixture.content_digest(),
    }
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
    preflight["runtime_descriptor_sha256"] = hashlib.sha256(descriptor_path.read_bytes()).hexdigest()
    preflight_path.write_text(json.dumps(preflight), encoding="utf-8")

    # Keep the descriptor pin fixed while the artifact it names changes after
    # READY preflight; exploration must reject it before any provider dispatch.
    changed_fixture = fixture.model_copy(update={
        "tiers": (EvaluatorFixtureTierV1(tier="dev", cases=(EvaluatorFixtureCaseV1(
            case_id="dev-1", input_base64=base64.b64encode(b"different public input").decode("ascii"),
        ),)),),
    })
    fixture_path.write_bytes(changed_fixture.canonical_bytes())
    dispatched = []

    def forbidden_dispatch(*args, **kwargs):
        dispatched.append((args, kwargs))
        raise AssertionError("provider dispatch must not start on changed fixture pins")

    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", forbidden_dispatch)
    with pytest.raises(single_full.SingleFullAdmissionError, match="fixture changed"):
        single_full.run_single_full_exploration(
            manifest_path=manifest_path, preflight_path=preflight_path,
            expected_manifest_sha256=manifest["manifest_sha256"],
            candidate_checkout=checkout, runtime_root=runtime_root,
            task_id=task["task_id"], candidate_source_sha=sha,
            state_root=tmp_path / "state", exploration_root=tmp_path / "exploration",
            model="gpt-6-luna", python_binary="python", deadline=ArmDeadline.start(600),
        )
    assert not dispatched

    # A bad interpreter is a local no-dispatch preflight failure: preserve the
    # single-use claim for a correctly prepared future run.
    fixture_path.write_bytes(fixture.canonical_bytes())
    monkeypatch.setattr(runner, "_read_pinned_tracked_instruction",
                        lambda *args, **kwargs: "Public DEV instruction")
    bad_python = tmp_path / "python-without-runtime-dependencies"
    bad_python.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad_python.chmod(0o700)
    exploration_root = tmp_path / "python-preflight-rejected"
    with pytest.raises(single_full.SingleFullAdmissionError, match="preflight.*before claim"):
        single_full.run_single_full_exploration(
            manifest_path=manifest_path, preflight_path=preflight_path,
            expected_manifest_sha256=manifest["manifest_sha256"],
            candidate_checkout=checkout, runtime_root=runtime_root,
            task_id=task["task_id"], candidate_source_sha=sha,
            state_root=tmp_path / "unused-state", exploration_root=exploration_root,
            model="gpt-6-luna", python_binary=str(bad_python), deadline=ArmDeadline.start(600),
        )
    assert not (exploration_root / "exploration-dispatch-claim.json").exists()
    assert not (exploration_root / "python-preflight.json").exists()


def test_exploration_python_preflight_rejects_foreign_checkout_and_ignores_pythonpath(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    package = checkout / "src" / "bananloop"
    package.mkdir(parents=True)
    (checkout / ".venv").mkdir()
    (package / "__init__.py").write_text("\n", encoding="utf-8")
    (package / "cli.py").write_text("PINNED_CLI = True\n", encoding="utf-8")
    foreign = tmp_path / "foreign"
    foreign_package = foreign / "src" / "bananloop"
    foreign_package.mkdir(parents=True)
    (foreign_package / "__init__.py").write_text("\n", encoding="utf-8")
    (foreign_package / "cli.py").write_text("FOREIGN_CLI = True\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(foreign / "src"))
    python_binary = str(checkout / ".venv" / "bin" / "python")
    observed = {"pydantic": "test-version", "numpy": "test-numpy-version",
                "cli": str(foreign_package / "cli.py"),
                "python_prefix": str(checkout / ".venv")}

    def run(_argv, **kwargs):
        assert "PYTHONPATH" not in kwargs["env"]
        assert "PYTHONHOME" not in kwargs["env"]
        assert "import json, pathlib, sys, pydantic, numpy, bananloop.cli" in _argv[2]
        expected_cli = str((package / "cli.py").resolve())
        expected_prefix = str((checkout / ".venv").resolve())
        if observed["cli"] != expected_cli:
            return subprocess.CompletedProcess(
                _argv, 1, "", f"AssertionError: CLI source is outside pinned checkout: {observed['cli']}")
        if observed["python_prefix"] != expected_prefix:
            return subprocess.CompletedProcess(
                _argv, 1, "", f"AssertionError: Python environment is outside pinned checkout: {observed['python_prefix']}")
        return subprocess.CompletedProcess(_argv, 0, json.dumps(observed), "")

    monkeypatch.setattr(single_full.subprocess, "run", run)
    with pytest.raises(single_full.SingleFullAdmissionError, match="outside pinned checkout"):
        single_full._preflight_exploration_python(python_binary, checkout)

    observed["cli"] = str((package / "cli.py").resolve())
    evidence = single_full._preflight_exploration_python(python_binary, checkout)

    assert evidence["executable"] == python_binary
    assert evidence["pydantic"] == "test-version"
    assert evidence["numpy"] == "test-numpy-version"
    assert evidence["cli"] == str((package / "cli.py").resolve())
    assert evidence["python_prefix"] == str((checkout / ".venv").resolve())

    observed["python_prefix"] = str(foreign.resolve())
    with pytest.raises(single_full.SingleFullAdmissionError, match="Python environment is outside"):
        single_full._preflight_exploration_python(python_binary, checkout)


def test_exploration_claim_is_durable_and_denies_retry_after_unknown_dispatch(tmp_path, monkeypatch):
    import base64
    import io
    import zipfile

    from bananloop.evaluator_fixture import (
        EvaluatorFixtureCaseV1, EvaluatorFixtureTierV1, EvaluatorFixtureV1,
    )

    (checkout, sha, task, manifest, manifest_path, preflight_path,
     runtime_root, _now) = _files(tmp_path)
    source_task = tmp_path / "public-source"
    source_task.mkdir()
    bundle_io = io.BytesIO()
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "# public DEV evaluator\n")
    fixture = EvaluatorFixtureV1(
        evaluator_bundle_base64=base64.b64encode(bundle_io.getvalue()).decode("ascii"),
        execution_backend_id="public-evaluator", entrypoint=("python", "{evaluator}/evaluate.py"),
        tiers=(EvaluatorFixtureTierV1(tier="dev", cases=(EvaluatorFixtureCaseV1(
            case_id="dev-1", input_base64=base64.b64encode(b"public input").decode("ascii"),
        ),)),),
    )
    fixture_path = runtime_root / "fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    descriptor_path = runtime_root / "public-task.json"
    descriptor = {
        "task_id": task["task_id"], "task_sha256": task["task_sha256"],
        "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
        "source_task_root": str(source_task), "fixture_path": str(fixture_path),
        "fixture_sha256": fixture.content_digest(),
    }
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
    preflight["runtime_descriptor_sha256"] = hashlib.sha256(descriptor_path.read_bytes()).hexdigest()
    preflight_path.write_text(json.dumps(preflight), encoding="utf-8")
    monkeypatch.setattr(runner, "_read_pinned_tracked_instruction",
                        lambda *args, **kwargs: "Public DEV instruction")

    dispatched = []

    def unknown_dispatch(command, **kwargs):
        dispatched.append(command)
        raise subprocess.TimeoutExpired(command, timeout=600)

    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", unknown_dispatch)
    monkeypatch.setattr(single_full, "_preflight_exploration_python",
                        lambda binary, checkout: {
                            "executable": binary, "pydantic": "test",
                            "cli": str(checkout / "src/bananloop/cli.py"),
                            "python_prefix": str(checkout / ".venv"),
                        })
    exploration_root = tmp_path / "exploration"
    state_root = tmp_path / "state"
    arguments = dict(
        manifest_path=manifest_path, preflight_path=preflight_path,
        expected_manifest_sha256=manifest["manifest_sha256"],
        candidate_checkout=checkout, runtime_root=runtime_root,
        task_id=task["task_id"], candidate_source_sha=sha,
        state_root=state_root, exploration_root=exploration_root,
        model="gpt-6-luna", python_binary="python", deadline=ArmDeadline.start(600),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        single_full.run_single_full_exploration(**arguments)
    claim = exploration_root / "exploration-dispatch-claim.json"
    assert claim.is_file()
    assert json.loads(claim.read_text(encoding="utf-8"))["state"] == (
        "CONSUMED_BEFORE_PROVIDER_DISPATCH_NO_REPLAY"
    )
    claim_json = json.loads(claim.read_text(encoding="utf-8"))
    assert claim_json["python_preflight_sha256"] == hashlib.sha256(
        (exploration_root / "python-preflight.json").read_bytes()
    ).hexdigest()
    assert len(dispatched) == 1

    # Simulate lost non-authority artifacts after an ambiguous result. The
    # durable O_EXCL claim remains the replay fence.
    (exploration_root / "benchmark-public-dev-fixture.json").unlink()
    (exploration_root / "exploration-command.json").unlink()
    with pytest.raises(single_full.SingleFullAdmissionError, match="already consumed"):
        single_full.run_single_full_exploration(**arguments)
    assert len(dispatched) == 1


def test_durable_evidence_writer_never_overwrites_a_claim(tmp_path):
    path = tmp_path / "claim.json"
    single_full._write_json(path, {"state": "CONSUMED"}, create_new=True)
    with pytest.raises(FileExistsError):
        single_full._write_json(path, {"state": "RETRY"}, create_new=True)
    assert json.loads(path.read_text(encoding="utf-8")) == {"state": "CONSUMED"}


def test_exclusive_claim_keeps_replay_fence_without_o_nofollow(tmp_path, monkeypatch):
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    path = tmp_path / "claims" / "once.json"
    single_full._consume_once(path, {"claim": "first"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"claim": "first"}
    with pytest.raises(single_full.SingleFullAdmissionError, match="already consumed"):
        single_full._consume_once(path, {"claim": "replay"})


def test_v2_child_claim_keeps_replay_fence_without_o_nofollow(tmp_path, monkeypatch):
    from bananloop.v2_optimization_cli import (
        V2OptimizationCLIError, _consume_single_full_child_claim,
    )

    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    child_id = "approved-child-without-nofollow"
    state_root = tmp_path / "state"
    claim_dir = state_root / "single-full-consumption"
    claim_dir.mkdir(parents=True)
    key = hashlib.sha256(child_id.encode()).hexdigest()
    claim = claim_dir / f"{key}.json"
    token = "d" * 64
    claim.write_text(json.dumps({
        "child_campaign_id": child_id, "authorization_sha256": token,
    }), encoding="utf-8")
    _consume_single_full_child_claim(
        state_root=state_root, campaign_id=child_id, claim_path=str(claim), claim_token=token,
    )
    with pytest.raises(V2OptimizationCLIError, match="already consumed"):
        _consume_single_full_child_claim(
            state_root=state_root, campaign_id=child_id, claim_path=str(claim), claim_token=token,
        )


def test_protocol_child_consumption_survives_new_authorization_and_result_root(tmp_path):
    state_root = tmp_path / "state"
    child_id = "approved-child-1"
    key = hashlib.sha256(child_id.encode()).hexdigest()
    claim = state_root / "single-full-consumption" / f"{key}.json"
    single_full._consume_once(claim, {"authorization_sha256": "a" * 64})
    with pytest.raises(single_full.SingleFullAdmissionError, match="already consumed"):
        single_full._consume_once(claim, {"authorization_sha256": "b" * 64})
    assert json.loads(claim.read_text(encoding="utf-8"))["authorization_sha256"] == "a" * 64


def test_v2_optimize_blocks_cross_entrypoint_replay_after_single_full_claim(tmp_path):
    from bananloop.v2_optimization_cli import (
        V2OptimizationCLIError, _consume_single_full_child_claim,
    )

    child_id = "approved-child-2"
    state_root = tmp_path / "state"
    claim_dir = state_root / "single-full-consumption"
    claim_dir.mkdir(parents=True)
    key = hashlib.sha256(child_id.encode()).hexdigest()
    claim = claim_dir / f"{key}.json"
    token = "c" * 64
    claim.write_text(json.dumps({
        "child_campaign_id": child_id, "authorization_sha256": token,
    }), encoding="utf-8")
    with pytest.raises(V2OptimizationCLIError, match="already claimed"):
        _consume_single_full_child_claim(
            state_root=state_root, campaign_id=child_id, claim_path=None, claim_token=None,
        )
    _consume_single_full_child_claim(
        state_root=state_root, campaign_id=child_id,
        claim_path=str(claim), claim_token=token,
    )
    with pytest.raises(V2OptimizationCLIError, match="already consumed"):
        _consume_single_full_child_claim(
            state_root=state_root, campaign_id=child_id,
            claim_path=str(claim), claim_token=token,
        )


def test_v2_optimize_same_claim_token_is_exclusive_under_concurrency(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from bananloop.v2_optimization_cli import (
        V2OptimizationCLIError, _consume_single_full_child_claim,
    )

    child_id = "approved-child-concurrent"
    state_root = tmp_path / "state"
    claim_dir = state_root / "single-full-consumption"
    claim_dir.mkdir(parents=True)
    token = "d" * 64
    claim = claim_dir / f"{hashlib.sha256(child_id.encode()).hexdigest()}.json"
    claim.write_text(json.dumps({
        "child_campaign_id": child_id, "authorization_sha256": token,
    }), encoding="utf-8")
    barrier = Barrier(2)

    def consume():
        barrier.wait()
        try:
            _consume_single_full_child_claim(
                state_root=state_root, campaign_id=child_id,
                claim_path=str(claim), claim_token=token,
            )
            return "started"
        except V2OptimizationCLIError:
            return "denied"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _index: consume(), range(2)))
    assert sorted(outcomes) == ["denied", "started"]
    assert claim.with_name(claim.name + ".started").is_file()


def test_protocol_admission_resolves_campaign_registry_root(tmp_path):
    database = tmp_path / "state" / "campaigns" / "parent" / "campaign.sqlite3"
    database.parent.mkdir(parents=True)
    database.touch()
    assert series_protocol_admission._campaign_state_root(database) == tmp_path / "state"
    with pytest.raises(series_protocol_admission.SeriesAdmissionError):
        series_protocol_admission._campaign_state_root(tmp_path / "state" / "campaign.sqlite3")


def test_full_approval_reads_real_sqlite_receipt_child_and_registry_snapshots(tmp_path):
    import base64
    import hashlib
    import io
    import sqlite3
    import zipfile

    from bananloop.contracts import CapabilityPolicyV2
    from bananloop.evaluator_fixture import (
        EvaluatorFixtureCaseV1, EvaluatorFixtureTierV1, EvaluatorFixtureV1,
    )
    from bananloop.roles import RoleDefinitionV1, RoleRegistryV1
    from bananloop.v2_campaign_cli import _record_current_run_pivot_handoffs
    from test_v2_pivot_saga import _proposal_for_child, _saga, _seed_parent_protocol_approval, _setup
    from bananloop.v2_campaign_cli import _auto_child_pivot_status

    setup = _setup(tmp_path, isolated_state=True)
    repo = setup["repo"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "src").mkdir()
    (repo / "src" / "answer.py").write_text("answer = 42\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "src/answer.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "-qm", "pinned"], check=True)
    source_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    bundle_io = io.BytesIO()
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "# public DEV evaluator\n")
    bundle = bundle_io.getvalue()
    fixture = EvaluatorFixtureV1(
        evaluator_bundle_base64=base64.b64encode(bundle).decode("ascii"),
        execution_backend_id="public-evaluator",
        entrypoint=("python", "{evaluator}/evaluate.py"),
        tiers=(
            EvaluatorFixtureTierV1(tier="dev", cases=(EvaluatorFixtureCaseV1(
                case_id="dev-1", input_base64=base64.b64encode(b"public input").decode("ascii"),
            ),)),
            EvaluatorFixtureTierV1(tier="validation", cases=(EvaluatorFixtureCaseV1(
                case_id="validation-1", input_base64=base64.b64encode(b"validation input").decode("ascii"),
            ),)),
        ),
    )
    fixture_path = tmp_path / "runtime" / "fixture.json"
    fixture_path.parent.mkdir()
    fixture_path.write_bytes(fixture.canonical_bytes())
    effective_fixture_digest = fixture.model_copy(update={"tiers": (fixture.tiers[0],)}).content_digest()
    role = RoleDefinitionV1(
        role_id="researcher", adapter="codex", provider="openai", model="test-model",
        model_version="offline-v1", prompt_digest="1" * 64,
        capability_policy=CapabilityPolicyV2(
            tools=(), read_paths=(), write_paths=(), backend="ISOLATED", network_access=False,
        ), context_fields=("campaign_goal",), min_instances=0, max_instances=1,
        calls_per_instance=1, tokens_per_instance=1,
    )
    role_registry = RoleRegistryV1(registry_id="admission-test", roles=(role,))
    role_path = tmp_path / "runtime" / "roles.json"
    role_path.write_text(role_registry.model_dump_json(), encoding="utf-8")

    task = {
        "task_id": "public-task",
        "task_sha256": "a" * 64,
        "instruction_sha256": "b" * 64,
        "adapter": {"adapter_id": "public-adapter-v1", "candidate_path": "src/answer.py",
                    "public_output_path": "result.json", "metric_id": "quality",
                    "metric_field": "score", "direction": "MAXIMIZE", "aggregation": "MEAN"},
        "public_dev_image_id": "sha256:" + "c" * 64,
    }
    manifest_sha = "d" * 64
    bundle_sha = hashlib.sha256(bundle).hexdigest()
    instruction_path = "benchmarks/autoresearchexam/public-task-material/selected/public-task/instruction.md"
    binding_goal = {
        "schema": "bananloop-autonomous-v01-pivot-binding-v1",
        "manifest_sha256": manifest_sha, "task_id": task["task_id"],
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "adapter_id": task["adapter"]["adapter_id"], "execution_backend_id": "public-evaluator",
        "evaluator_fixture_sha256": effective_fixture_digest,
        "evaluator_bundle_sha256": bundle_sha, "candidate_path": task["adapter"]["candidate_path"],
        "instruction_path": instruction_path, "public_output_path": "result.json",
        "public_dev_image_id": task["public_dev_image_id"], "metric_field": "score",
        "metric_direction": "MAXIMIZE", "model": "gpt-6-luna",
        "permissions": {"read": sorted([task["adapter"]["candidate_path"], instruction_path]),
                        "write": [task["adapter"]["candidate_path"]], "network_access": False},
        "deadline_seconds": 600,
    }
    goal = "BANANLOOP_BENCHMARK_BINDING_V1:" + json.dumps(binding_goal, sort_keys=True, separators=(",", ":")) + "\nImprove public DEV."
    parent_spec = setup["parent_spec"].model_copy(update={
        "goal": goal, "base_commit": source_sha,
        "evaluator_fixture_digest": effective_fixture_digest,
        "role_registry_digest": role_registry.digest(),
    })
    setup["parent_spec"] = parent_spec
    with sqlite3.connect(setup["parent_db"]) as db:
        db.execute("UPDATE campaigns SET spec_json=?,spec_hash=? WHERE id=1", (
            json.dumps(parent_spec.model_dump(mode="json"), sort_keys=True, separators=(",", ":")),
            parent_spec.approved_hash(),
        ))
    protocol, proposal_seed, receipt = _seed_parent_protocol_approval(setup, bundle_bytes=bundle)

    child_payload = dict(setup["child_spec"])
    child_payload["mode"] = "OPTIMIZATION"
    child_payload["base_commit"] = source_sha
    child_payload["role_registry_digest"] = role_registry.digest()
    child_payload["evaluator_fixture_digest"] = effective_fixture_digest
    child_payload["evaluation"] = {
        "protocol_id": protocol.protocol_id, "version": protocol.version,
        "approval_digest": receipt.approval_digest,
        "content_sha256": protocol.content_digest(),
    }
    proposal = _proposal_for_child(setup, child_payload)
    _saga(setup).record_pivot_proposal(proposal)
    child_result = _saga(setup).create_child(
        idempotency_key=f"benchmark-auto-{proposal.proposal_id}",
        proposal=proposal, child_spec=child_payload,
    )
    pivot = {
        "status": _auto_child_pivot_status(child_result),
        "proposal_id": proposal.proposal_id, "proposal_digest": proposal.digest,
        "child_campaign_id": child_result["child_campaign_id"],
        "child_spec_hash": child_result["child_spec_hash"],
        "allocation_id": child_result["allocation_id"],
    }
    _record_current_run_pivot_handoffs(
        database=setup["parent_db"], campaign_id=setup["parent_id"],
        attempt_id="admission-test", request_id="admission-test", pivots=[pivot],
        deadline_epoch=time.time() + 300, approved_calls=2,
    )
    descriptor = {
        "task_id": task["task_id"], "fixture_path": str(fixture_path),
        "fixture_sha256": hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
    }
    source_db = setup["parent_db"]
    child_db = setup["state_root"] / "campaigns" / child_result["child_campaign_id"] / "campaign.sqlite3"
    binding_report = {
        "status": "BENCHMARK_AUTO_CHILD_CREATED",
        "automatic_replay": False,
        "request_history": [{"usage": {"input_tokens": 10, "output_tokens": 10}}],
        "optimization_pivot": [{
            **pivot,
            "child_replayed": False,
            "protocol_approval_digest": receipt.approval_digest,
            "benchmark_binding": {
                "evaluator_bundle_sha256": bundle_sha,
                "evaluator_fixture_sha256": effective_fixture_digest,
            },
            "role_registry_path": str(role_path),
        }],
        "state_dir": str(source_db.parent),
        "campaign_id": receipt.campaign_id,
    }
    approval_binding = single_full.approval_binding_from_exploration(
        report=binding_report, arm_id="public-task--bananloop_full",
    )
    assert approval_binding["campaign_registry_db"] == str(
        setup["state_root"] / "campaign-registry.sqlite3",
    )
    proof = series_protocol_admission._verify_full_approval(
        approval_binding, arm_id="public-task--bananloop_full", task=task,
        source_sha=source_sha, manifest_sha256=manifest_sha,
        runtime_descriptor=descriptor,
    )
    assert proof["authority"] == "DURABLE_VERIFIER_APPROVAL"
    assert proof["receipt_digest"] == receipt.receipt_digest
    assert proof["continuation"]["campaign_registry_sha256"] == hashlib.sha256(
        (setup["state_root"] / "campaign-registry.sqlite3").read_bytes(),
    ).hexdigest()
    unbound_registry = dict(approval_binding)
    unbound_registry.pop("campaign_registry_sha256")
    with pytest.raises(series_protocol_admission.SeriesAdmissionError,
                       match="durable campaign registry handoff pin is missing"):
        series_protocol_admission._verify_full_approval(
            unbound_registry, arm_id="public-task--bananloop_full", task=task,
            source_sha=source_sha, manifest_sha256=manifest_sha,
            runtime_descriptor=descriptor,
        )
    changed_registry_pin = dict(approval_binding, campaign_registry_sha256="0" * 64)
    with pytest.raises(series_protocol_admission.SeriesAdmissionError,
                       match="durable campaign registry handoff hash changed"):
        series_protocol_admission._verify_full_approval(
            changed_registry_pin, arm_id="public-task--bananloop_full", task=task,
            source_sha=source_sha, manifest_sha256=manifest_sha,
            runtime_descriptor=descriptor,
        )
    with sqlite3.connect(setup["state_root"] / "campaign-registry.sqlite3") as registry_db:
        registry_db.execute(
            "UPDATE child_allocations SET parent_id='different-parent' WHERE allocation_id=?",
            (child_result["allocation_id"],),
        )
    with pytest.raises(series_protocol_admission.SeriesAdmissionError,
                       match="exact automatic Optimization child handoff is invalid|durable approval records|active SQLite sidecar"):
        series_protocol_admission._verify_full_approval(
            approval_binding, arm_id="public-task--bananloop_full", task=task,
            source_sha=source_sha, manifest_sha256=manifest_sha,
            runtime_descriptor=descriptor,
        )
    with sqlite3.connect(setup["state_root"] / "campaign-registry.sqlite3") as registry_db:
        registry_db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    changed_registry = setup["state_root"] / "campaign-registry.sqlite3"
    changed_registry_binding = dict(
        approval_binding,
        campaign_registry_sha256=hashlib.sha256(changed_registry.read_bytes()).hexdigest(),
    )
    with pytest.raises(series_protocol_admission.SeriesAdmissionError,
                       match="exact automatic Optimization child handoff is invalid|durable approval records"):
        series_protocol_admission._verify_full_approval(
            changed_registry_binding, arm_id="public-task--bananloop_full", task=task,
            source_sha=source_sha, manifest_sha256=manifest_sha,
            runtime_descriptor=descriptor,
        )


def test_carps_explore_distinguishes_panel_timeout_from_select_limit():
    import inspect
    from benchmarks.autoresearchexam import public_carps_dev as scorer
    from benchmarks.autoresearchexam.carps_runner import AREPublicCARPSEvaluatorRunner

    goal = single_full._exploration_goal_guidance("goal", scorer.TASK_ID)
    assert goal == "goal" + runner.carps_timeout_guidance()
    assert "timeout_seconds=300" in goal and "10-second select()" in goal
    assert str(scorer.MIN_PANEL_TIMEOUT_SECONDS) in goal
    default = inspect.signature(scorer.evaluate_carps_public_dev).parameters["total_timeout_seconds"].default
    assert default == scorer.MIN_PANEL_TIMEOUT_SECONDS == AREPublicCARPSEvaluatorRunner.default_total_dev_timeout_seconds
    assert single_full._exploration_goal_guidance("goal", "other") == "goal"
