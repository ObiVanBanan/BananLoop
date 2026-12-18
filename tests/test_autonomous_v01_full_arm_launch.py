from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import runner
from benchmarks.autonomous_v01 import full_arm_launch as launch
from benchmarks.autonomous_v01.arm_watchdog import ArmDeadline
from benchmarks.autonomous_v01.arm_watchdog import run_arm_command
from benchmarks.autonomous_v01.runner import _copy_arm_scoped_harbor_task
from benchmarks.autonomous_v01.production_series import (
    _archive_matches_freeze, _copy_batch_arm_to_archive, _freeze_arm_file_map,
    _index_archive, verify_archive_index,
)
from benchmarks.autonomous_v01.harbor_cleanup import arm_project_prefix


pytestmark = pytest.mark.skipif(os.name != "posix", reason="whole-arm supervision requires POSIX")


def test_watchdog_hard_kills_worker_at_deadline_without_provider_or_evaluator(tmp_path):
    root = tmp_path / "arm"
    root.mkdir()
    started = time.monotonic()
    result = run_arm_command(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path, arm_root=root, deadline=ArmDeadline.start(0.2),
    )
    elapsed = time.monotonic() - started
    assert result["status"] == "TIMED_OUT"
    assert result["process_group_absent"] is True
    assert result["active_compose_mutation_at_termination"] is False
    assert elapsed < 5.0


def test_dispatched_evaluator_timeout_is_not_mislabeled_as_deadline():
    class Deadline:
        def remaining(self):
            return 0.1

    worker = {"status": "COMPLETED"}
    failed = {"status": "OPTIMIZATION_FAILED",
              "termination_reason": "PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH",
              "evaluator_stop": {"dispatch_state": "DISPATCHED", "outcome": "UNKNOWN"}}
    assert launch._deadline_outcome(worker, failed, Deadline()) is None
    assert launch._deadline_outcome({"status": "TIMED_OUT"}, failed, Deadline()) == "WATCHDOG_HARD_STOP"


def evidence(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.email", "t@e.test"], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.name", "Test"], check=True)
    # These synthetic snapshots are byte fixtures: Windows autocrlf must not
    # rewrite the Git blobs that the artifact provenance test compares exactly.
    (checkout / ".gitattributes").write_text("* -text\n", encoding="utf-8")
    (checkout / "source.py").write_text("pass\n")
    subprocess.run(["git", "-C", str(checkout), "add", ".gitattributes", "source.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-m", "fixture"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    tasks = []
    for i in range(12):
        task = {"task_id": f"task-{i}", "task_sha256": f"{i:064x}"}
        tasks.append({"pair_id": f"pair-{i}", "task": task,
                      "arms": [{"system": "bananloop_full", "deadline_seconds": runner.ARM_SECONDS}]})
    manifest = {"schema": "bananloop-autonomous-v01-experiment-manifest-v1", "model": "fixture-model",
                "kind": "ARE_PREPARATION_ONLY", "candidate_source_sha": sha, "tasks": tasks}
    manifest["manifest_sha256"] = runner.canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )
    mp = tmp_path / "manifest.json"
    mp.write_text(json.dumps(manifest))
    pp = tmp_path / "preflight.json"
    pp.write_text(json.dumps({"schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "manifest_sha256": manifest["manifest_sha256"], "candidate_source_sha": sha,
        "generated_at": datetime.now(timezone.utc).isoformat()}))
    return checkout, mp, pp, manifest, sha


def config_for(jobs_root, checkout, sha):
    return {"backend_kwargs": {"initial_repo": str(checkout), "base_sha": sha, "model": "fixture-model",
        "runtime_root": "/tmp/runtime", "state_root": "/tmp/state", "jobs_root": str(jobs_root),
        "manifest_sha256": "b" * 64}}


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def test_arm_scoped_harbor_task_binds_compose_project_name_without_changing_pinned_files(tmp_path):
    source = tmp_path / "source-task"
    source.mkdir()
    task_bytes = b"[task]\nversion = '1'\n"
    (source / "task.toml").write_bytes(task_bytes)
    (source / "README.md").write_text("Pinned public task readme\n", encoding="utf-8")
    environment = source / "environment"
    environment.mkdir()
    compose_bytes = b"services: {}\n"
    (environment / "docker-compose.yaml").write_bytes(compose_bytes)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "task.toml").write_bytes(task_bytes)
    (overlay / "README.md").symlink_to(source / "README.md")
    (overlay / "environment").symlink_to(environment, target_is_directory=True)
    result_root = tmp_path / "results"
    arm_id = "pair-4-bananloop_full"
    arm_root = result_root / arm_id
    arm_root.mkdir(parents=True)

    scoped = _copy_arm_scoped_harbor_task(
        overlay, arm_root, arm_id, hashlib.sha256(task_bytes).hexdigest(),
        allowed_symlink_root=source,
    )

    assert scoped.name == arm_project_prefix(arm_id)
    assert scoped.resolve().name == arm_project_prefix(arm_id)
    assert not (scoped / "README.md").is_symlink()
    assert (scoped / "README.md").read_bytes() == (source / "README.md").read_bytes()
    assert not (scoped / "environment").is_symlink()
    assert (scoped / "environment/docker-compose.yaml").read_bytes() == compose_bytes
    assert (scoped / "task.toml").read_bytes() == task_bytes
    (arm_root / "started.json").write_text("{}\n", encoding="utf-8")
    (arm_root / "result.json").write_text("{}\n", encoding="utf-8")
    frozen = _freeze_arm_file_map(result_root, [arm_id])
    archive_root = tmp_path / "archive"
    archive_root.mkdir()
    _copy_batch_arm_to_archive(arm_root, archive_root / arm_id)
    _index_archive(archive_root, "a" * 64)
    assert verify_archive_index(archive_root)
    assert _archive_matches_freeze(archive_root, frozen)


def test_arm_scoped_harbor_task_rejects_symlink_escape_before_publishing_copy(tmp_path):
    source = tmp_path / "pinned-source"
    source.mkdir()
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    task_bytes = b"[task]\nversion = '1'\n"
    (overlay / "task.toml").write_bytes(task_bytes)
    outside = tmp_path / "outside.md"
    outside.write_text("must not be copied", encoding="utf-8")
    (overlay / "README.md").symlink_to(outside)
    arm_root = tmp_path / "arm"
    arm_root.mkdir()

    with pytest.raises(ValueError, match="symlink escapes"):
        _copy_arm_scoped_harbor_task(
            overlay, arm_root, "pair-4-bananloop_full", hashlib.sha256(task_bytes).hexdigest(),
            allowed_symlink_root=source,
        )

    assert not (arm_root / "harbor-task" / arm_project_prefix("pair-4-bananloop_full")).exists()
    assert outside.read_text(encoding="utf-8") == "must not be copied"
    assert not list((arm_root / "harbor-task").glob(".*"))



def test_gate_rejects_bad_manifest_before_creating_arm(tmp_path):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"
    with pytest.raises(ValueError):
        launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
            expected_manifest_sha256="0" * 64, task_id="task-4", candidate_source_sha=sha,
            arm_id="pair-4-bananloop_full", backend_config=config_for(root, checkout, sha), arm_root=root)
    assert not root.exists()


@pytest.mark.parametrize("change", ["initial_repo", "base_sha", "model"])
def test_backend_source_and_model_are_bound_before_launch(tmp_path, change):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"
    config = config_for(root, checkout, sha)
    if change == "initial_repo":
        config["backend_kwargs"]["initial_repo"] = str(tmp_path)
    elif change == "base_sha":
        config["backend_kwargs"]["base_sha"] = "0" * 40
    else:
        config["backend_kwargs"]["model"] = "different-model"
    with pytest.raises(ValueError, match="backend"):
        launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
            expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4",
            candidate_source_sha=sha, arm_id="pair-4-bananloop_full",
            backend_config=config, arm_root=root)
    assert not root.exists()


def test_expired_after_admission_full_worker_writes_rejection_receipt_and_skips_harbor(
        tmp_path, monkeypatch):
    """Exercise parent admission, delayed worker construction, receipt, and no-op cleanup."""
    from benchmarks.autonomous_v01 import arm_watchdog, full_arm_worker
    from benchmarks.autonomous_v01.series_protocol_admission import validate_approved_child_continuation

    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    task = {
        "task_id": "task-0", "task_sha256": "a" * 64,
        "instruction_sha256": "b" * 64, "public_dev_image_id": "sha256:" + "c" * 64,
        "adapter": {"adapter_id": "fixture-public-v1", "candidate_path": "solution.py"},
    }
    (checkout / "solution.py").write_text("# approved baseline\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(checkout), "add", "solution.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-m", "task fixture"],
                   check=True, capture_output=True)
    sha = _git(checkout, "rev-parse", "HEAD")
    manifest["candidate_source_sha"] = sha
    manifest["tasks"][0]["task"] = task
    manifest["manifest_sha256"] = runner.canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )
    mp.write_text(json.dumps(manifest), encoding="utf-8")
    pp.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "manifest_sha256": manifest["manifest_sha256"], "candidate_source_sha": sha,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }), encoding="utf-8")

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "task-0.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": "task-0",
        "adapter_id": task["adapter"]["adapter_id"], "candidate_path": "solution.py",
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
    }), encoding="utf-8")
    state = tmp_path / "state"
    source_db = state / "campaigns" / "parent" / "campaign.sqlite3"
    child_db = state / "campaigns" / "child-1" / "campaign.sqlite3"
    source_db.parent.mkdir(parents=True)
    child_db.parent.mkdir(parents=True)
    source_db.write_bytes(b"parent campaign")
    child_db.write_bytes(b"approved child campaign")
    (state / "campaign-registry.sqlite3").write_bytes(b"campaign registry")
    registry_db = state / "campaign-registry.sqlite3"
    role_registry = state / "roles.json"
    role_registry.write_text("{}\n", encoding="utf-8")
    approval_digest = "d" * 64
    continuation = {
        "approval_digest": approval_digest, "campaign_id": "parent",
        "child_campaign_id": "child-1", "child_spec_hash": "e" * 64,
        "source_sha": sha, "manifest_sha256": manifest["manifest_sha256"],
        "original_deadline_epoch": time.time() + 0.6,
        "state_root": str(state), "repo_path": str(checkout),
        "role_registry_path": str(role_registry),
        "source_campaign_db": str(source_db), "child_campaign_db": str(child_db),
        "campaign_registry_db": str(registry_db),
        "source_campaign_db_sha256": hashlib.sha256(source_db.read_bytes()).hexdigest(),
        "child_campaign_db_sha256": hashlib.sha256(child_db.read_bytes()).hexdigest(),
        "campaign_registry_sha256": hashlib.sha256(registry_db.read_bytes()).hexdigest(),
        "role_registry_sha256": hashlib.sha256(role_registry.read_bytes()).hexdigest(),
        "benchmark_binding": {"manifest_sha256": manifest["manifest_sha256"],
                              "candidate_path": "solution.py"},
    }
    continuation["benchmark_binding_sha256"] = runner.canonical_sha(continuation["benchmark_binding"])
    continuation["continuation_sha256"] = runner.canonical_sha(continuation)
    requirement = {
        "authority": "DURABLE_VERIFIER_APPROVAL", "task_id": "task-0",
        "arm_id": "task-0--bananloop_full", "source_snapshot_id": sha,
        "protocol_id": "fixture-protocol", "protocol_version": 1,
        "protocol_digest": "1" * 64, "approval_digest": approval_digest,
        "evaluator_bundle_sha256": "2" * 64, "evaluator_fixture_sha256": "3" * 64,
    }

    # This is the successful parent-side handoff check. The worker starts only
    # after its bounded child grant expires, as can happen across process IPC.
    validate_approved_child_continuation(
        continuation, approval_digest=approval_digest, child_campaign_id="child-1",
        child_spec_hash="e" * 64, source_sha=sha,
        manifest_sha256=manifest["manifest_sha256"],
    )
    time.sleep(max(0, continuation["original_deadline_epoch"] - time.time() + 0.05))

    runtime_call_marker = tmp_path / "runtime-cli-called"
    harbor_marker = tmp_path / "harbor-called"
    for path, marker in ((tmp_path / "fake-python", runtime_call_marker),
                         (tmp_path / "fake-harbor", harbor_marker)):
        path.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        path.chmod(0o755)
    kwargs = config_for(tmp_path / "jobs", checkout, sha)["backend_kwargs"]
    kwargs.update({
        "runtime_root": str(runtime), "state_root": str(state),
        "python_binary": str(tmp_path / "fake-python"),
        "harbor_binary": str(tmp_path / "fake-harbor"),
        "series_protocol_requirement": requirement,
        "series_protocol_continuation": continuation,
    })

    def dispatch_real_worker(command, *, arm_root, deadline, **_kwargs):
        payload = json.loads((arm_root / "worker-input.json").read_text(encoding="utf-8"))
        restored = launch._restore_backend_path_types(payload["config"])
        full_arm_worker.run_full_arm(
            manifest=payload["manifest"], task=payload["task"], config=restored,
            arm_id=payload["arm_id"], arm_root=Path(payload["arm_root"]),
            deadline_epoch=payload["deadline_epoch"],
        )
        return {"status": "COMPLETED", "returncode": 0,
                "deadline_epoch": deadline.epoch, "creator_quiescence": "PROVEN"}

    monkeypatch.setattr(arm_watchdog, "run_arm_command", dispatch_real_worker)
    arm_root = tmp_path / "expired-worker-arm"
    record = launch.launch_full_arm(
        manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-0",
        candidate_source_sha=sha, arm_id="pair-0-bananloop_full", backend_config={
            "backend_kwargs": kwargs,
        }, arm_root=arm_root, deadline=ArmDeadline.start(60),
    )

    worker_receipt = json.loads((arm_root / "worker-result.json").read_text(encoding="utf-8"))
    assert worker_receipt["status"] == "PROTOCOL_REJECTED"
    assert record["result"]["status"] == "PROTOCOL_REJECTED"
    assert record["cleanup_status"] == "CLEANED"
    assert record["cleanup"]["not_needed"] is True
    assert record["harbor_inventory"]["inventory_complete"] is True
    assert not (arm_root / "harbor-jobs").exists()
    assert not runtime_call_marker.exists()
    assert not harbor_marker.exists()


def test_json_worker_config_restores_paths_for_real_backend_constructor(tmp_path):
    checkout, _mp, _pp, manifest, sha = evidence(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    serialized = {"backend_kwargs": {
        "initial_repo": str(checkout), "base_sha": sha, "runtime_root": str(runtime),
        "state_root": str(tmp_path / "state"), "jobs_root": str(tmp_path / "jobs"),
        "harbor_binary": str(tmp_path / "harbor"), "manifest_sha256": manifest["manifest_sha256"],
        "model": manifest["model"],
    }}
    restored = launch._restore_backend_path_types(json.loads(json.dumps(serialized)))
    kwargs = restored["backend_kwargs"]
    for name in ("initial_repo", "runtime_root", "state_root", "jobs_root", "harbor_binary"):
        assert isinstance(kwargs[name], Path)
    backend = runner.BananLoopFullBackend(**kwargs)
    assert backend.initial_repo == checkout.resolve()
    assert backend.runtime_root == runtime.resolve()
    assert backend.jobs_root == (tmp_path / "jobs").absolute()


def test_cleanup_status_is_independent_of_harbor_trial_inventory(tmp_path, monkeypatch):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"
    candidate = tmp_path / "candidate.py"
    candidate.write_text("partial\n")
    removed = []

    def fake_run(command, *, cwd, arm_root, deadline):
        assert "full_arm_worker" in command[2]
        assert cwd == checkout
        assert not (arm_root / "harbor-jobs").exists()
        assert json.loads((arm_root / "worker-input.json").read_text())["config"]["backend_kwargs"]["jobs_root"] == str(arm_root / "harbor-jobs")
        # Simulate prepare_autonomous_task_job, which creates its own root.
        (arm_root / "harbor-jobs").mkdir(mode=0o700)
        receipt = {"status": "DONE", "arm_id": "pair-4-bananloop_full", "task_id": "task-4",
            "manifest_sha256": manifest["manifest_sha256"], "deadline_epoch": deadline.epoch,
        "usage": {"known": True}, "final_artifact": {"status": "CAPTURED", "files": [
            {"path": "candidate.py", "sha256": "worker-sha", "size_bytes": 8}]}}
        artifacts = arm_root / "final-artifacts"
        artifacts.mkdir()
        (artifacts / "candidate.py").write_text("worker copy\n")
        (arm_root / "worker-result.json").write_text(json.dumps(receipt))
        jobs = arm_root / "harbor-jobs" / "job"
        jobs.mkdir()
        (jobs / "config.json").write_text(json.dumps({"trial_name": "trial-x", "environment": {"type": "docker"},
            "task": {"steps": [], "verifier": {"environment_mode": "shared"}}}))
        return {"status": "COMPLETED", "returncode": 0, "deadline_epoch": deadline.epoch,
                "creator_quiescence": "PROVEN"}

    def clean(cleanup_arm_id, **_kwargs):
        removed.append(cleanup_arm_id)
        return {"status": "CLEANED", "found": [], "stopped": [], "removed": []}

    monkeypatch.setattr(launch, "_unused", None, raising=False)
    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", fake_run)
    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_cleanup.cleanup_arm_resources", clean)
    record = launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4", candidate_source_sha=sha,
        arm_id="pair-4-bananloop_full", backend_config=config_for(root, checkout, sha), arm_root=root, candidate_path=candidate)
    assert record["gate"]["authorization"] == "NOT_ESTABLISHED"
    assert record["result"]["status"] == "DONE"
    assert record["cleanup_status"] == "CLEANED"
    assert record["cleanup"]["status"] == "CLEANED"
    assert record["result"]["final_artifact"]["status"] == "CAPTURED"
    assert record["result"]["final_artifact"]["files"][0]["sha256"] == "worker-sha"
    assert removed == ["pair-4-bananloop_full"]
    assert json.loads((root / "result.json").read_text()) == record


def test_unclear_trial_inventory_still_runs_arm_scoped_cleanup(tmp_path, monkeypatch):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"
    candidate = tmp_path / "candidate.py"
    candidate.write_text("survives timeout\n")
    def timed_out(_command, *, arm_root, deadline, **_kwargs):
        (arm_root / "harbor-jobs").mkdir(mode=0o700)
        (arm_root / "harbor-jobs" / "partial").mkdir()
        return {"status": "TIMED_OUT", "returncode": -15, "deadline_epoch": deadline.epoch,
                "creator_quiescence": "PROVEN"}
    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", timed_out)
    cleanup_calls = []
    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_cleanup.cleanup_arm_resources",
                        lambda arm_id, **_kwargs: cleanup_calls.append(arm_id) or {"status": "UNKNOWN", "arm_id": arm_id,
                                        "found": [], "stopped": [], "removed": [],
                                        "error": "daemon unavailable"})
    record = launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4", candidate_source_sha=sha,
        arm_id="pair-4-bananloop_full", backend_config=config_for(root, checkout, sha), arm_root=root, candidate_path=candidate)
    assert record["result"]["status"] == "INTERRUPTED_UNKNOWN"
    assert record["result"]["usage_unknown"] is True
    assert record["result"]["result_status"] == "RECOVERY_NOT_ATTEMPTED"
    assert record["champion_recovery"] == {
        "status": "NOT_ATTEMPTED", "reason": "CLEANUP_NOT_CONFIRMED",
    }
    assert record["result"]["final_artifact"]["status"] == "UNKNOWN"
    assert record["cleanup_status"] == "UNKNOWN"
    assert cleanup_calls == ["pair-4-bananloop_full"]


def test_creator_group_unknown_blocks_cleanup_and_marks_arm_unknown(tmp_path, monkeypatch):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"
    candidate = tmp_path / "candidate.py"
    candidate.write_text("partial\n")

    def unproven_worker(_command, *, cwd, arm_root, deadline):
        (arm_root / "harbor-jobs").mkdir()
        return {"status": "TIMED_OUT", "returncode": -9, "deadline_epoch": deadline.epoch,
                "creator_quiescence": "UNKNOWN"}

    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", unproven_worker)
    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_cleanup.cleanup_arm_resources",
                        lambda *_args, **_kwargs: pytest.fail("cleanup must not race a live creator"))
    record = launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4",
        candidate_source_sha=sha, arm_id="pair-4-bananloop_full",
        backend_config=config_for(root, checkout, sha), arm_root=root, candidate_path=candidate)

    assert record["worker"]["creator_quiescence"] == "UNKNOWN"
    assert record["cleanup_status"] == "UNKNOWN"
    assert record["cleanup"]["removed"] == []
    assert record["result"]["status"] == "INTERRUPTED_UNKNOWN"
    assert record["result"]["result_status"] == "RECOVERY_NOT_ATTEMPTED"
    assert record["champion_recovery"]["status"] == "NOT_ATTEMPTED"


def test_full_approval_launch_rejects_missing_exact_child_continuation_before_harbor(
        tmp_path, monkeypatch):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    pair = next(item for item in manifest["tasks"] if item["task"]["task_id"] == "task-4")
    task = pair["task"]
    candidate = checkout / "output" / "answer.py"
    candidate.parent.mkdir()
    candidate.write_text("verified baseline\n")
    subprocess.run(["git", "-C", str(checkout), "add", "output/answer.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.email=t@e.test", "-c",
                    "user.name=Test", "commit", "-m", "baseline output"], check=True,
                   capture_output=True)
    sha = _git(checkout, "rev-parse", "HEAD")
    manifest["candidate_source_sha"] = sha
    task.update({
        "task_sha256": "a" * 64, "instruction_sha256": "b" * 64,
        "public_dev_image_id": "sha256:" + "c" * 64,
        "adapter": {"adapter_id": "fixture-adapter", "candidate_path": "output/answer.py"},
    })
    manifest["manifest_sha256"] = runner.canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"})
    mp.write_text(json.dumps(manifest))
    pp.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "manifest_sha256": manifest["manifest_sha256"], "candidate_source_sha": sha,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }))
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    (runtime_root / "task-4.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": "task-4",
        "adapter_id": "fixture-adapter", "candidate_path": "output/answer.py",
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
    }))
    root = tmp_path / "arm"
    config = {"backend_kwargs": {
        "initial_repo": str(checkout), "base_sha": sha, "model": "fixture-model",
        "runtime_root": str(runtime_root), "state_root": str(tmp_path / "state"),
        "jobs_root": str(root / "harbor-jobs"), "harbor_binary": "/bin/false",
        "manifest_sha256": manifest["manifest_sha256"],
        "series_protocol_requirement": {
            "authority": "DURABLE_VERIFIER_APPROVAL", "arm_id": "task-4--bananloop_full",
            "task_id": "task-4", "protocol_id": "fixture-protocol", "protocol_version": 1,
            "protocol_digest": "a" * 64, "approval_digest": "b" * 64,
            "evaluator_bundle_sha256": "c" * 64, "evaluator_fixture_sha256": "d" * 64,
            "source_snapshot_id": sha,
        },
    }}
    record = launch.launch_full_arm(
        manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4",
        candidate_source_sha=sha, arm_id="pair-4-bananloop_full", backend_config=config,
        arm_root=root, deadline=ArmDeadline.start(8),
    )
    assert record["worker"]["status"] == "FAILED"
    assert not (root / "worker-result.json").exists()
    assert not (root / "harbor-jobs").exists()
    assert record["cleanup_status"] == "CLEANED"
    assert record["result"].get("result_status") != "CHAMPION_RECOVERED"


def _launch_synthetic_deadline(tmp_path, monkeypatch, *, mode, selected="champion",
                               cleanup_status="CLEANED", corrupt_state=False,
                               extra_output_file=False):
    from tests.test_champion_recovery import _database, _snapshot

    checkout, mp, pp, manifest, _ = evidence(tmp_path)
    candidate = checkout / "output" / "answer.py"
    candidate.parent.mkdir()
    candidate.write_text("approved baseline\n")
    if extra_output_file:
        extra = checkout / "output" / "nested" / "helper.py"
        extra.parent.mkdir()
        extra.write_text("def helper(): return 1\n")
    subprocess.run(["git", "-C", str(checkout), "add", "output/answer.py"], check=True)
    if extra_output_file:
        subprocess.run(["git", "-C", str(checkout), "add", "output/nested/helper.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.email=t@e.test", "-c",
                    "user.name=Test", "commit", "-m", "baseline"], check=True,
                   capture_output=True)
    baseline = _git(checkout, "rev-parse", "HEAD")
    candidate.write_text("earlier verified Champion\n")
    subprocess.run(["git", "-C", str(checkout), "add", "output/answer.py"], check=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.email=t@e.test", "-c",
                    "user.name=Test", "commit", "-m", "verified champion"], check=True,
                   capture_output=True)
    champion = _git(checkout, "rev-parse", "HEAD")
    subprocess.run(["git", "-C", str(checkout), "checkout", "--detach", baseline], check=True,
                   capture_output=True)
    manifest["candidate_source_sha"] = baseline
    task = next(item["task"] for item in manifest["tasks"] if item["task"]["task_id"] == "task-4")
    task.update({
        "task_sha256": "a" * 64, "instruction_sha256": "b" * 64,
        "public_dev_image_id": "sha256:" + "c" * 64,
        "adapter": {"adapter_id": "fixture-adapter", "candidate_path": "output/answer.py"},
    })
    manifest["manifest_sha256"] = runner.canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"})
    mp.write_text(json.dumps(manifest))
    pp.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "manifest_sha256": manifest["manifest_sha256"], "candidate_source_sha": baseline,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }))
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    (runtime_root / "task-4.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": "task-4",
        "adapter_id": "fixture-adapter", "candidate_path": "output/answer.py",
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
    }))
    arm_root = tmp_path / "arm"
    state_root = tmp_path / "state"
    arm_id = "pair-4-bananloop_full"
    campaign_id = "campaign-launch-deadline"
    config = {"backend_kwargs": {
        "initial_repo": str(checkout), "base_sha": baseline, "model": "fixture-model",
        "runtime_root": str(runtime_root), "state_root": str(state_root),
        "jobs_root": str(arm_root / "harbor-jobs"), "harbor_binary": "/bin/false",
        "manifest_sha256": manifest["manifest_sha256"],
        "series_protocol_continuation": {"child_campaign_id": campaign_id},
    }}
    # Match the production layout: parent and approved child DBs share
    # state/campaigns rather than living below state/<arm_id>/campaigns.
    parent_root = state_root / "campaigns" / "parent-campaign"
    parent_root.mkdir(parents=True)
    with sqlite3.connect(parent_root / "campaign.sqlite3") as connection:
        connection.execute(
            "CREATE TABLE graph_campaign_identity (id INTEGER PRIMARY KEY, campaign_id TEXT)"
        )
        connection.execute(
            "INSERT INTO graph_campaign_identity(id,campaign_id) VALUES(1,'parent-campaign')"
        )
    def sleep(seconds):
        assert calls == ["cleanup"]
        # The launcher cannot export until the original deadline is reached.
        assert not (arm_root / "recovered-project").exists()
        remaining[0] -= seconds

    calls = []
    remaining = [25.0]
    if mode == "drained":
        from types import SimpleNamespace

        deadline = SimpleNamespace(epoch=time.time() + 25, remaining=lambda: remaining[0])
        monkeypatch.setattr(launch, "time", SimpleNamespace(sleep=sleep))
    elif mode == "before":
        deadline = ArmDeadline(time.time() + 60, time.monotonic() + 60)
    else:
        deadline = ArmDeadline(time.time(), time.monotonic())

    def worker(_command, *, arm_root, deadline, **_kwargs):
        campaign_root = state_root / "campaigns" / campaign_id
        campaign_root.mkdir(parents=True)
        if corrupt_state:
            (campaign_root / "campaign.sqlite3").write_text("not a SQLite recovery DB")
        else:
            _snapshot(campaign_root, champion, checkout, campaign_id)
            _snapshot(campaign_root, baseline, checkout, campaign_id)
            if selected == "champion":
                _database(campaign_root, baseline, champion, revision=1, campaign_id=campaign_id)
            else:
                _database(campaign_root, baseline, revision=0, campaign_id=campaign_id)
        if mode == "drained":
            (arm_root / "worker-result.json").write_text(json.dumps({
                "status": "DEADLINE_DRAINING", "arm_id": arm_id, "task_id": "task-4",
                "child_campaign_id": campaign_id,
                "manifest_sha256": manifest["manifest_sha256"], "deadline_epoch": deadline.epoch,
                "usage_unknown": False,
                "harbor_bridge_receipt": {"bananloop_status": "DEADLINE_DRAINING"},
            }))
            return {"status": "COMPLETED", "returncode": 0,
                    "deadline_epoch": deadline.epoch, "creator_quiescence": "PROVEN"}
        if mode == "cooperative" or mode == "before":
            artifacts = arm_root / "final-artifacts"
            artifacts.mkdir()
            (artifacts / "answer.py").write_text("unverified worker artifact\n")
            bridge_status = "DEADLINE_REACHED" if mode == "cooperative" else "ALL_NODES_COMPLETE"
            (arm_root / "worker-result.json").write_text(json.dumps({
                "status": "COMPLETED", "arm_id": arm_id, "task_id": "task-4",
                "child_campaign_id": campaign_id,
                "manifest_sha256": manifest["manifest_sha256"],
                "deadline_epoch": deadline.epoch,
                "usage_unknown": False,
                "final_artifact": {"status": "CAPTURED", "files": [{
                    "path": "answer.py", "sha256": "0" * 64, "size_bytes": 25,
                }]},
                "harbor_bridge_receipt": {"bananloop_status": bridge_status},
            }))
            return {"status": "COMPLETED", "returncode": 0,
                    "deadline_epoch": deadline.epoch, "creator_quiescence": "PROVEN"}
        return {"status": "TIMED_OUT", "returncode": -9,
                "deadline_epoch": deadline.epoch, "creator_quiescence": "PROVEN"}

    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", worker)
    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_trial_projects.identify_trial_compose_projects",
                        lambda _root: {"status": "KNOWN", "projects": [], "configs_seen": 0,
                                       "inventory_complete": True, "error": None})
    def clean(*_args, **kwargs):
        if mode == "drained":
            assert remaining == [25.0]
            assert kwargs["stop_timeout"] == 15.0
            assert kwargs["arm_deadline_epoch"] == deadline.epoch
            remaining[0] -= 9.0  # Docker takes longer than the post-cutoff stop window.
            calls.append("cleanup")
        return {"status": cleanup_status, "arm_id": arm_id, "found": [], "stopped": [], "removed": [],
                **({"error": "synthetic cleanup failure"} if cleanup_status != "CLEANED" else {})}

    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_cleanup.cleanup_arm_resources", clean)
    record = launch.launch_full_arm(
        manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4",
        candidate_source_sha=baseline, arm_id=arm_id, backend_config=config,
        arm_root=arm_root, candidate_path=candidate, deadline=deadline,
    )
    return record, arm_root, checkout, baseline, champion


@pytest.mark.parametrize("cleanup_status", ["CLEANED", "UNKNOWN"])
def test_launcher_cleans_drained_arm_before_deadline_and_gates_recovery(
        tmp_path, monkeypatch, cleanup_status):
    record, arm_root, _, _, champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="drained", cleanup_status=cleanup_status,
    )

    result = record["result"]
    assert result["deadline_stop_source"] == "COOPERATIVE_DEADLINE_DRAIN"
    assert result["deadline_outcome"] == "DEADLINE_REACHED"
    if cleanup_status == "CLEANED":
        assert result["status"] == "DEADLINE_FINALIZED"
        assert result["champion_snapshot_id"] == champion
        assert (arm_root / "final-artifacts" / "answer.py").read_text() == "earlier verified Champion\n"
    else:
        assert result["result_status"] == "RECOVERY_NOT_ATTEMPTED"
        assert not (arm_root / "recovered-project").exists()


@pytest.mark.parametrize("mode", ["cooperative", "watchdog"])
def test_launcher_owns_deadline_selection_from_sqlite_for_both_stop_modes(
        tmp_path, monkeypatch, mode):
    record, arm_root, _checkout, baseline, champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode=mode,
    )

    assert record["result"]["status"] == "DEADLINE_FINALIZED"
    assert record["result"]["deadline_outcome"] == "DEADLINE_REACHED"
    assert record["result"]["deadline_finalization"] == "CHAMPION_RECOVERED"
    assert record["result"]["worker_result_status"] == (
        "COMPLETED" if mode == "cooperative" else "INTERRUPTED_UNKNOWN")
    assert record["result"]["usage_unknown"] is (mode == "watchdog")
    assert record["result"]["champion_snapshot_id"] == champion
    assert record["result"]["selected_snapshot_id"] == champion
    assert record["result"]["selection_source"] == "EXTERNAL_LAUNCHER_SQLITE_RECOVERY"
    assert record["result"]["final_artifact_source"] == "VERIFIED_CHAMPION"
    campaign_root = tmp_path / "state" / "campaigns"
    child_id = "campaign-launch-deadline"
    assert (campaign_root / "parent-campaign" / "campaign.sqlite3").is_file()
    assert (campaign_root / child_id / "campaign.sqlite3").is_file()
    assert record["result"]["champion_recovery"]["database"] == str(
        campaign_root / child_id / "campaign.sqlite3",
    )
    assert record["cleanup_status"] == "CLEANED"
    assert _git(Path(record["result"]["champion_recovery"]["materialized_path"]),
                "rev-parse", "HEAD") == champion
    assert (arm_root / "final-artifacts" / "answer.py").read_text() == "earlier verified Champion\n"
    if mode == "cooperative":
        assert (arm_root / "worker-final-artifacts" / "answer.py").read_text() == "unverified worker artifact\n"
    assert baseline != champion


def test_launcher_selects_approved_baseline_without_verified_promotions(tmp_path, monkeypatch):
    record, arm_root, _checkout, baseline, champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="cooperative", selected="baseline",
    )

    assert record["result"]["status"] == "DEADLINE_FINALIZED"
    assert record["result"]["result_status"] == "NO_IMPROVEMENT"
    assert record["result"]["baseline_snapshot_id"] == baseline
    assert record["result"]["selected_snapshot_id"] == baseline
    assert record["result"]["final_artifact_source"] == "BASELINE"
    assert (arm_root / "final-artifacts" / "answer.py").read_text() == "approved baseline\n"
    assert champion != baseline


def test_deadline_before_absolute_end_does_not_trigger_launcher_finalization(tmp_path, monkeypatch):
    record, _arm_root, _checkout, _baseline, _champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="before",
    )

    assert record["worker"]["status"] == "COMPLETED"
    assert "deadline_finalization" not in record
    assert record["result"]["status"] == "COMPLETED"
    assert "selected_snapshot_id" not in record["result"]


def test_deadline_finalization_keeps_cleanup_failure_separate_and_does_not_select(tmp_path, monkeypatch):
    record, _arm_root, _checkout, _baseline, _champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="watchdog", cleanup_status="UNKNOWN",
    )

    assert record["result"]["deadline_outcome"] == "DEADLINE_REACHED"
    assert record["result"]["status"] == "INTERRUPTED_UNKNOWN"
    assert record["result"]["worker_result_status"] == "INTERRUPTED_UNKNOWN"
    assert record["result"]["usage_unknown"] is True
    assert record["cleanup_status"] == "UNKNOWN"
    assert record["cleanup"]["error"] == "synthetic cleanup failure"
    assert record["deadline_finalization"]["reason"] == "CLEANUP_NOT_CONFIRMED"
    assert "selected_snapshot_id" not in record["result"]


def test_corrupt_campaign_state_fails_closed_at_deadline(tmp_path, monkeypatch):
    record, arm_root, _checkout, _baseline, _champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="cooperative", corrupt_state=True,
    )

    assert record["result"]["status"] == "DEADLINE_RECOVERY_FAILED"
    assert record["result"]["deadline_finalization"] == "RECOVERY_FAILED"
    assert record["result"]["final_artifact"]["status"] == "UNKNOWN"
    assert "selected_snapshot_id" not in record["result"]
    assert record["cleanup_status"] == "CLEANED"
    assert not (arm_root / "final-artifacts" / "answer.py").exists()
    assert (arm_root / "worker-final-artifacts" / "answer.py").read_text() == "unverified worker artifact\n"


@pytest.mark.parametrize("worker_status", ["PROTOCOL_REJECTED", "READY_FOR_OWNER_APPROVAL"])
def test_pre_harbor_backend_outcome_is_preserved_when_harbor_never_started(
        tmp_path, monkeypatch, worker_status):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"

    def worker_before_harbor(_command, *, arm_root, deadline, **_kwargs):
        receipt = {"status": worker_status, "arm_id": "pair-4-bananloop_full",
            "task_id": "task-4", "manifest_sha256": manifest["manifest_sha256"],
            "deadline_epoch": deadline.epoch, "usage": {"known": True},
            "final_artifact": {"status": "UNKNOWN", "files": []}}
        (arm_root / "worker-result.json").write_text(json.dumps(receipt))
        return {"status": "COMPLETED", "returncode": 0, "deadline_epoch": deadline.epoch,
                "creator_quiescence": "PROVEN"}

    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", worker_before_harbor)
    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_cleanup.cleanup_arm_resources",
                        lambda arm_id: pytest.fail("Harbor did not start"))
    record = launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
        expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4", candidate_source_sha=sha,
        arm_id="pair-4-bananloop_full", backend_config=config_for(root, checkout, sha), arm_root=root)

    assert record["result"]["status"] == worker_status
    assert record["result"]["usage"] == {"known": True}
    assert record["cleanup_status"] == "CLEANED"
    assert record["harbor_inventory"]["projects"] == []


def test_keyboard_interrupt_is_reraised_after_unknown_result_is_durable(tmp_path, monkeypatch):
    checkout, mp, pp, manifest, sha = evidence(tmp_path)
    root = tmp_path / "arm"
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr("benchmarks.autonomous_v01.arm_watchdog.run_arm_command", interrupted)
    monkeypatch.setattr("benchmarks.autonomous_v01.harbor_cleanup.cleanup_arm_resources",
                        lambda arm_id: {"status": "UNKNOWN", "arm_id": arm_id,
                                        "found": [], "stopped": [], "removed": []})
    with pytest.raises(KeyboardInterrupt):
        launch.launch_full_arm(manifest_path=mp, preflight_path=pp, candidate_checkout=checkout,
            expected_manifest_sha256=manifest["manifest_sha256"], task_id="task-4",
            candidate_source_sha=sha, arm_id="pair-4-bananloop_full",
            backend_config=config_for(root, checkout, sha), arm_root=root)
    record = json.loads((root / "result.json").read_text())
    assert record["result"]["status"] == "INTERRUPTED_UNKNOWN"
    assert record["cleanup_status"] == "UNKNOWN"
