from __future__ import annotations

import json
import subprocess
from pathlib import Path

from benchmarks.autonomous_v01 import runner, single_full
from tests.test_autonomous_v01_single_full import _files


def _preflight_context(tmp_path, monkeypatch):
    (checkout, _sha, task, manifest, manifest_path, _preflight_path,
     runtime_root, _now) = _files(tmp_path)
    descriptor_path = runtime_root / "public-task.json"
    descriptor_path.write_text(json.dumps({
        "task_id": task["task_id"],
        "task_sha256": task["task_sha256"],
        "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
    }), encoding="utf-8")
    monkeypatch.setattr(runner, "validate_task_runtime_descriptors", lambda *_: [])
    monkeypatch.setattr(runner, "host_capacity_report", lambda: {
        "logical_cpus": 16, "available_memory_mb": 32768, "disk_free_bytes": 10**12,
    })
    monkeypatch.setattr("benchmarks.autonomous_v01.live_e2e.probe_codex", lambda: "codex-cli 0.179.0")
    monkeypatch.setattr(runner, "inspect_harbor", lambda *_: "0.25.0")
    monkeypatch.setattr(runner, "inspect_docker_image", lambda *_args, **_kwargs: task["public_dev_image_id"])
    return checkout, task, manifest, manifest_path, runtime_root


def test_preflight_records_cleanup_timeout_and_still_writes_blocked_receipt(tmp_path, monkeypatch):
    checkout, task, manifest, manifest_path, runtime_root = _preflight_context(tmp_path, monkeypatch)

    real_run = subprocess.run
    commands: list[list[str]] = []

    def run(command, *args, **kwargs):
        command = [str(item) for item in command]
        if command[:2] == ["docker", "run"]:
            commands.append(command)
            raise subprocess.TimeoutExpired(command, timeout=45)
        if command[:3] == ["docker", "rm", "-f"]:
            commands.append(command)
            raise subprocess.TimeoutExpired(command, timeout=10)
        if command[:2] == ["docker", "inspect"]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 1, "", "Error: No such object")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(single_full.subprocess, "run", run)
    output_path = tmp_path / "preflight-result.json"
    report = single_full.create_single_full_preflight(
        manifest_path=manifest_path,
        expected_manifest_sha256=manifest["manifest_sha256"],
        candidate_checkout=checkout,
        runtime_root=runtime_root,
        task_id=task["task_id"],
        candidate_source_sha=manifest["candidate_source_sha"],
        output_path=output_path,
    )

    saved = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["status"] == "PREP_BLOCKED"
    assert saved["sandbox_container_cleanup"]["status"] == "CLEAN"
    assert saved["sandbox_container_cleanup"]["errors"] == [
        "Docker removal request did not return before its deadline",
    ]
    assert "public DEV image sandbox smoke timed out" in saved["blockers"]
    assert "--pull=never" in commands[0]
    assert "--rm" not in commands[0]
    assert commands[1][1:3] == ["rm", "-f"]
    assert commands[2][1] == "inspect"


def test_preflight_avoids_auto_remove_race_and_waits_for_confirmed_absence(tmp_path, monkeypatch):
    checkout, task, manifest, manifest_path, runtime_root = _preflight_context(tmp_path, monkeypatch)
    real_run = subprocess.run
    commands: list[list[str]] = []
    inspections = 0

    def run(command, *args, **kwargs):
        nonlocal inspections
        command = [str(item) for item in command]
        if command[:2] == ["docker", "run"]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0,
                "bananloop-single-full-sandbox-smoke\n", "")
        if command[:3] == ["docker", "rm", "-f"]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 1, "", "removal is already in progress")
        if command[:2] == ["docker", "inspect"]:
            commands.append(command)
            inspections += 1
            if inspections == 1:
                return subprocess.CompletedProcess(command, 0, '{"Status":"removing"}', "")
            return subprocess.CompletedProcess(command, 1, "", "Error: No such container")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(single_full.subprocess, "run", run)
    output_path = tmp_path / "preflight-race-result.json"
    report = single_full.create_single_full_preflight(
        manifest_path=manifest_path,
        expected_manifest_sha256=manifest["manifest_sha256"],
        candidate_checkout=checkout,
        runtime_root=runtime_root,
        task_id=task["task_id"],
        candidate_source_sha=manifest["candidate_source_sha"],
        output_path=output_path,
    )

    assert report["status"] == "READY_SINGLE_FULL_DEV"
    assert report["sandbox_smoke"] == "PASS"
    assert report["sandbox_container_cleanup"]["status"] == "CLEAN"
    assert "--rm" not in commands[0]
    assert commands[1][1:3] == ["rm", "-f"]
    assert sum(command[:2] == ["docker", "inspect"] for command in commands) == 2


def test_preflight_waits_for_docker_destroy_after_rm_client_timeout(tmp_path, monkeypatch):
    checkout, task, manifest, manifest_path, runtime_root = _preflight_context(tmp_path, monkeypatch)
    real_run = subprocess.run
    commands: list[list[str]] = []
    inspections = 0

    def run(command, *args, **kwargs):
        nonlocal inspections
        command = [str(item) for item in command]
        if command[:2] == ["docker", "run"]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0,
                "bananloop-single-full-sandbox-smoke\n", "")
        if command[:3] == ["docker", "rm", "-f"]:
            commands.append(command)
            raise subprocess.TimeoutExpired(command, timeout=10)
        if command[:2] == ["docker", "inspect"]:
            commands.append(command)
            inspections += 1
            if inspections < 9:
                return subprocess.CompletedProcess(command, 0, '{"State":"removing"}', "")
            return subprocess.CompletedProcess(command, 1, "", "Error: No such container")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(single_full.subprocess, "run", run)
    monkeypatch.setattr(single_full.time, "sleep", lambda _seconds: None)
    output_path = tmp_path / "preflight-delayed-destroy-result.json"
    report = single_full.create_single_full_preflight(
        manifest_path=manifest_path,
        expected_manifest_sha256=manifest["manifest_sha256"],
        candidate_checkout=checkout,
        runtime_root=runtime_root,
        task_id=task["task_id"],
        candidate_source_sha=manifest["candidate_source_sha"],
        output_path=output_path,
    )

    assert report["status"] == "READY_SINGLE_FULL_DEV"
    assert report["sandbox_container_cleanup"]["status"] == "CLEAN"
    assert inspections == 9
    assert report["sandbox_container_cleanup"]["errors"] == [
        "Docker removal request did not return before its deadline",
    ]
    assert "sandbox smoke left a named Docker container behind" not in report["blockers"]
