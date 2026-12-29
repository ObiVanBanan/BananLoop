from __future__ import annotations

import hashlib
import base64
import gc
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from benchmarks.autonomous_v01.arm_watchdog import ArmDeadline
from benchmarks.autonomous_v01.host_evaluator_proxy import HostEvaluatorProxy
from benchmarks.autonomous_v01.runner import CodexDirectBackend, UsageLedger


TASK_ID = "label-efficient-risk-estimator"
CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/label_risk/estimator.py"
IMAGE = "bananloop-are-labelrisk-public-dev:1.1.0"
IMAGE_ID = "sha256:14d2cd7c8f7b36314841805af2784620b406757f92ddc7603b8fcef2057c19e1"
TEST_BINDING = {
    "manifest_sha256": "1" * 64,
    "preflight_sha256": "2" * 64,
    "runtime_descriptor_sha256": "3" * 64,
    "candidate_source_sha": "4" * 40,
}
POSIX_QUEUE_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="the production bridge requires POSIX descriptor-safe queue semantics",
)


def _pinned_inputs(tmp_path: Path):
    repo = tmp_path / "candidate"
    (repo / Path(CANDIDATE_PATH).parent).mkdir(parents=True)
    candidate = repo / CANDIDATE_PATH
    candidate.write_bytes(b"def estimate_risk(*args): return 0.25\n")
    source = tmp_path / TASK_ID
    source.mkdir()
    (source / "instruction.md").write_text("Public task instruction\n", encoding="utf-8")
    runtime = {"source_task_root": str(source.resolve()), "dev_command": [
        "python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score",
        "--task-id", TASK_ID, "--candidate", CANDIDATE_PATH,
        "--source-task", str(source.resolve()), "--image", IMAGE,
        "--image-id", IMAGE_ID, "--timeout-seconds", "3600",
    ]}
    task = {"task_id": TASK_ID, "task_sha256": "a" * 64,
            "instruction_sha256": "b" * 64, "public_dev_image": IMAGE,
            "public_dev_image_id": IMAGE_ID,
            "adapter": {"adapter_id": "labelrisk-public-v1", "candidate_path": CANDIDATE_PATH}}
    arm = tmp_path / "arm"
    arm.mkdir()
    return repo, candidate, source, runtime, task, arm


def _run_wrapper(proxy: HostEvaluatorProxy, repo: Path, command: list[str]):
    return subprocess.run([str(proxy.wrapper_path), *command[1:]], cwd=repo,
                          capture_output=True, text=True, check=False,
                          timeout=5)


def test_host_worker_preserves_public_dev_timeout_category():
    from benchmarks.autonomous_v01.host_evaluator_worker import failure_code_for_exception
    from benchmarks.autoresearchexam.public_devkit import PublicDevkitTimeoutError

    error = PublicDevkitTimeoutError("timeout")
    assert failure_code_for_exception(error) == "PUBLIC_DEV_EVALUATOR_TIMEOUT"


@pytest.mark.parametrize(("task_id", "minimum"), [
    ("cpu-llm-decode-throughput", 125),
])
@POSIX_QUEUE_ONLY
def test_host_proxy_returns_budget_exhausted_before_short_cpu_panel_dispatch(
        tmp_path, task_id, minimum):
    repo, _candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    task["task_id"] = task_id
    runtime["dev_command"][runtime["dev_command"].index(TASK_ID)] = task_id
    runtime["dev_command"][runtime["dev_command"].index(str(source.resolve()))] = str(source.resolve())
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        deadline=ArmDeadline.start(minimum),
        score_callback=lambda *_args: pytest.fail("short panel must not dispatch"),
    )
    proxy.start()
    response = _run_wrapper(proxy, repo, runtime["dev_command"])
    summary = proxy.close()
    assert response.returncode == 0
    assert json.loads(response.stdout)["status"] == "BUDGET_EXHAUSTED"
    assert summary["status"] == "CLEAN"
    assert summary["budget_exhausted"] is True
    assert summary["failure_count"] == 0


@POSIX_QUEUE_ONLY
def test_host_proxy_returns_budget_exhausted_before_short_act_panel_dispatch(tmp_path):
    task_id = "act-tensor-sparse-panel-imputation-r2"
    repo, _candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    task["task_id"] = task_id
    runtime["dev_command"][runtime["dev_command"].index(TASK_ID)] = task_id
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        # About 262 seconds remains after cleanup reserve, matching the failed arm.
        deadline=ArmDeadline.start(322), binding=TEST_BINDING,
        arm_id=f"{task_id}--codex_direct",
    )
    proxy.start()
    response = _run_wrapper(proxy, repo, runtime["dev_command"])
    summary = proxy.close()
    assert response.returncode == 0
    assert json.loads(response.stdout) == {
        "status": "BUDGET_EXHAUSTED", "task_id": task_id,
        "reason": "PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
        "last_graded_candidate_sha256": None,
    }
    assert summary["status"] == "CLEAN"
    assert summary["budget_exhausted"] is True
    assert summary["failure_count"] == 0
    record = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert record["status"] == "BUDGET_EXHAUSTED"
    assert record["required_timeout_seconds"] == 305
    assert record["available_timeout_seconds"] < 305


@POSIX_QUEUE_ONLY
def test_host_proxy_returns_budget_exhausted_before_short_hicard_panel_dispatch(tmp_path):
    task_id = "hicard-latent-encoder"
    repo, _candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    task["task_id"] = task_id
    runtime["dev_command"][runtime["dev_command"].index(TASK_ID)] = task_id
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        deadline=ArmDeadline.start(45), binding=TEST_BINDING,
        arm_id=f"{task_id}--codex_direct",
        score_callback=lambda *_args: pytest.fail("short HiCard panel must not dispatch"),
    )
    proxy.start()
    response = _run_wrapper(proxy, repo, runtime["dev_command"])
    summary = proxy.close()
    assert response.returncode == 0
    assert json.loads(response.stdout) == {
        "status": "BUDGET_EXHAUSTED", "task_id": task_id,
        "reason": "PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
        "last_graded_candidate_sha256": None,
    }
    assert summary["status"] == "CLEAN"
    assert summary["budget_exhausted"] is True
    assert summary["failure_count"] == 0
    record = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert record["status"] == "BUDGET_EXHAUSTED"
    assert record["required_timeout_seconds"] == 50
    assert record["available_timeout_seconds"] < 50


@POSIX_QUEUE_ONLY
@pytest.mark.parametrize("task_id", ["shortest-valid-ci-l2-ece", "cpu-decoder-graph-executor"])
def test_host_proxy_allows_shortest_ci_and_cpu_decoder_with_600s_and_owns_cleanup(tmp_path, task_id):
    repo, _candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    task["task_id"] = task_id
    runtime["dev_command"][runtime["dev_command"].index(TASK_ID)] = task["task_id"]
    runtime["dev_command"][runtime["dev_command"].index(str(source.resolve()))] = str(source.resolve())
    calls = []
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        deadline=ArmDeadline.start(600),
        score_callback=lambda candidate, timeout: calls.append((candidate, timeout)) or {
            "status": "GRADED", "task_id": task["task_id"], "dev_score": 1.0,
            "dev_cells": 24 if task_id == "shortest-valid-ci-l2-ece" else 3,
        },
    )
    proxy.start()
    try:
        response = _run_wrapper(proxy, repo, runtime["dev_command"])
        assert response.returncode == 0, response.stderr + response.stdout
        assert json.loads(response.stdout) == {
            "status": "GRADED", "task_id": task["task_id"], "dev_score": 1.0,
            "dev_cells": 24 if task_id == "shortest-valid-ci-l2-ece" else 3,
        }
    finally:
        summary = proxy.close()
    assert summary["status"] == "CLEAN"
    assert summary["evaluation_count"] == 1
    assert len(calls) == 1
    receipt = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert receipt["status"] == "GRADED"
    assert 1 <= calls[0][1] <= 600
    assert not proxy.scratch.exists()


@POSIX_QUEUE_ONLY
def test_host_proxy_classifies_clean_cpu_evaluator_timeout_as_budget_exhausted(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    task["task_id"] = "cpu-llm-decode-throughput"
    runtime["dev_command"][runtime["dev_command"].index(TASK_ID)] = task["task_id"]
    error_record = {
        "schema": "bananloop-autonomous-v01-host-public-dev-worker-error-v1",
        "status": "ERROR", "error_class": "PublicDevkitTimeoutError",
        "failure_code": "PUBLIC_DEV_EVALUATOR_TIMEOUT", "cleanup_status": "CLEAN",
    }
    command = [sys.executable, "-c",
               "import json,sys; print(json.dumps(json.loads(sys.argv[1]))); sys.exit(2)",
               json.dumps(error_record)]
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        deadline=ArmDeadline.start(180), scorer_command=command,
        binding=TEST_BINDING, arm_id=f"{task['task_id']}--codex_direct",
    )
    proxy.start()
    response = _run_wrapper(proxy, repo, runtime["dev_command"])
    summary = proxy.close()
    assert response.returncode == 0
    assert json.loads(response.stdout)["status"] == "BUDGET_EXHAUSTED"
    assert summary["status"] == "CLEAN"
    assert summary["failure_count"] == 0
    assert summary["budget_exhausted"] is True
    record = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert record["status"] == "BUDGET_EXHAUSTED"
    assert record["worker_cleanup_status"] == "CLEAN"


def test_carps_backend_rejects_dec26_absolute_python_before_model(tmp_path):
    repo = tmp_path / "candidate"
    candidate_path = "benchmarks/autoresearchexam/solutions/carps/select_subset.py"
    candidate = repo / candidate_path
    candidate.parent.mkdir(parents=True)
    candidate.write_text("def select(points, k, seed, time_budget_s): return list(range(k))\n",
                         encoding="utf-8")
    source = tmp_path / "carps-task"
    source.mkdir()
    instruction = source / "instruction.md"
    instruction.write_text("Implement a public candidate.\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", candidate_path], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "carps candidate"], check=True)
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    task = {"task_id": "carps-star-discrepancy-subset-select", "task_sha256": "a" * 64,
            "instruction_sha256": hashlib.sha256(instruction.read_bytes()).hexdigest(),
            "adapter": {"adapter_id": "carps-public-v1", "candidate_path": candidate_path}}
    absolute_command = [
        sys.executable, "-m", "benchmarks.autoresearchexam.public_dev_cli", "score",
        "--task-id", task["task_id"], "--candidate", candidate_path,
        "--source-task", str(source), "--image", IMAGE, "--image-id", IMAGE_ID,
        "--timeout-seconds", "3600",
    ]
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    (runtime_root / f"{task['task_id']}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": task["task_id"],
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": IMAGE_ID, "source_task_root": str(source),
        "dev_command": absolute_command,
    }), encoding="utf-8")
    invoked = tmp_path / "codex-invoked"
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        f"Path({str(invoked)!r}).write_text('started', encoding='utf-8')\n",
        encoding="utf-8")
    fake_codex.chmod(0o755)
    arm = tmp_path / "arm"
    arm.mkdir()
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="medium",
        task_instruction=instruction,
        # The previous descriptor form would permit PATH interception, but the
        # runtime descriptor is the effective pin and carries the bad command.
        dev_command=["python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score"],
        initial_repo=repo, base_sha=base_sha, runtime_root=runtime_root,
    )

    result = backend.run(task["task_id"] + "--codex_direct", task, arm,
                         time.time() + 10, UsageLedger(tmp_path / "usage.sqlite3"))

    assert result["status"] == "FAILED_REQUIRED_HOST_EVALUATOR_PROXY_COMMAND"
    assert result["model_turns_observed"] == 0
    assert not invoked.exists()


@POSIX_QUEUE_ONLY
def test_host_proxy_scores_fixed_candidate_bytes_and_logs_pins_without_docker(tmp_path):
    repo, candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    seen = []

    def fake_score(candidate_bytes: bytes, timeout: int):
        seen.append((candidate_bytes, timeout))
        return {"status": "GRADED", "task_id": TASK_ID, "dev_score": 0.125, "dev_cells": 4}

    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10), score_callback=fake_score)
    wrapper_dir = proxy.start()
    try:
        assert proxy.wrapper_path.is_relative_to(proxy.scratch)
        assert proxy.spool.is_relative_to(proxy.scratch)
        assert proxy.spool != repo and proxy.spool.exists()
        assert "docker.sock" not in proxy.wrapper_path.read_text()
        result = _run_wrapper(proxy, repo, runtime["dev_command"])
        assert result.returncode == 0, result.stderr + result.stdout
        returned = json.loads(result.stdout)
        assert returned == {"status": "GRADED", "task_id": TASK_ID,
                            "dev_score": 0.125, "dev_cells": 4}
    finally:
        summary = proxy.close()

    assert summary["status"] == "CLEAN"
    assert summary["evaluation_count"] == 1
    assert len(seen) == 1
    assert seen[0][0] == candidate.read_bytes()
    assert 1 <= seen[0][1] <= 10
    receipt = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert receipt["candidate_sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    assert receipt["image"] == IMAGE and receipt["image_id"] == IMAGE_ID
    assert not proxy.scratch.exists()
    assert wrapper_dir != repo


@POSIX_QUEUE_ONLY
def test_host_proxy_rejects_changed_task_image_or_candidate_command(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    calls = []
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10),
                               score_callback=lambda *args: calls.append(args))
    proxy.start()
    changed = list(runtime["dev_command"])
    changed[changed.index("--image-id") + 1] = "sha256:" + "0" * 64
    try:
        result = _run_wrapper(proxy, repo, changed)
        assert result.returncode == 2
        assert json.loads(result.stdout)["error"] == "PINNED_PUBLIC_DEV_REQUEST_MISMATCH"
    finally:
        summary = proxy.close()
    assert summary["evaluation_count"] == 0
    assert calls == []


@POSIX_QUEUE_ONLY
def test_absolute_python_bypass_has_no_trusted_receipt_and_is_rejected(tmp_path):
    from benchmarks.autonomous_v01.pair_diagnostic_runner import (
        _require_graded_direct_evaluator_receipt,
    )

    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10),
                               score_callback=lambda *_args: pytest.fail("must not score"))
    wrapper_dir = proxy.start()
    try:
        # Match the bypass pattern in the live transcript without running a
        # benchmark command: absolute sys.executable ignores the PATH shim.
        bypass = subprocess.run(
            [sys.executable, "-c", "print('PUBLIC_DEV_IMAGE_PIN_MISMATCH')"],
            cwd=repo, env={**os.environ, "PATH": str(wrapper_dir) + os.pathsep + os.environ.get("PATH", "")},
            capture_output=True, text=True, timeout=5, check=False,
        )
        assert bypass.returncode == 0
        assert "PUBLIC_DEV_IMAGE_PIN_MISMATCH" in bypass.stdout
    finally:
        summary = proxy.close()

    assert summary["status"] == "CLEAN"
    assert summary["evaluation_count"] == 0
    assert (arm / "host-evaluator-feedback.jsonl").read_text() == ""
    guarded = _require_graded_direct_evaluator_receipt({
        "status": "COMPLETED", "public_dev_evaluation_status": "NOT_EVALUATED",
        "host_evaluator": summary,
    })
    assert guarded["status"] == "POST_DISPATCH_REJECTED"
    assert guarded["failure_reason"] == "DIRECT_PUBLIC_DEV_GRADED_RECEIPT_MISSING"


@POSIX_QUEUE_ONLY
def test_host_proxy_rejects_symlink_candidate_without_scoring(tmp_path):
    repo, candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("secret", encoding="utf-8")
    candidate.unlink()
    candidate.symlink_to(outside)
    calls = []
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10),
                               score_callback=lambda *args: calls.append(args))
    proxy.start()
    try:
        result = _run_wrapper(proxy, repo, runtime["dev_command"])
        assert result.returncode == 1
        assert json.loads(result.stdout)["status"] == "ERROR"
    finally:
        summary = proxy.close()
    assert summary["status"] == "CLEAN"
    assert summary["evaluation_count"] == 0
    assert summary["failure_count"] == 1
    assert calls == []


@POSIX_QUEUE_ONLY
def test_short_carps_budget_preserves_last_graded_candidate_and_cleans_proxy(tmp_path):
    import hashlib

    repo, candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    task["task_id"] = "carps-star-discrepancy-subset-select"
    runtime["dev_command"][runtime["dev_command"].index("--task-id") + 1] = task["task_id"]
    first = candidate.read_bytes()
    second = b"def estimate_risk(*args): return 0.75\n"
    class Deadline:
        epoch = 1_900_000_000
        seconds = 400
        def remaining(self): return self.seconds
    deadline = Deadline()
    calls = []
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=deadline,
                               score_callback=lambda data, timeout: calls.append((data, timeout)) or {
                                   "status": "GRADED", "task_id": task["task_id"],
                                   "dev_score": .25, "dev_cells": 4})
    proxy.start()
    scratch = proxy.scratch
    assert _run_wrapper(proxy, repo, runtime["dev_command"]).returncode == 0
    assert calls == [(first, 400)]
    candidate.write_bytes(second)
    deadline.seconds = 250
    exhausted = _run_wrapper(proxy, repo, runtime["dev_command"])
    assert exhausted.returncode == 0
    assert json.loads(exhausted.stdout)["status"] == "BUDGET_EXHAUSTED"
    summary = proxy.close()
    assert summary["status"] == "CLEAN"
    assert summary["failure_count"] == 0 and summary["evaluation_count"] == 1
    assert summary["budget_exhausted"] is True
    assert summary["last_candidate_sha256"] == hashlib.sha256(second).hexdigest()
    assert summary["last_graded_candidate_sha256"] == hashlib.sha256(first).hexdigest()
    assert Path(summary["last_graded_candidate_path"]).read_bytes() == first
    records = [json.loads(line) for line in Path(summary["receipt_path"]).read_text().splitlines()]
    assert [record["status"] for record in records] == ["GRADED", "BUDGET_EXHAUSTED"]
    assert records[1]["candidate_sha256"] == hashlib.sha256(second).hexdigest()
    assert records[1]["last_graded_candidate_sha256"] == hashlib.sha256(first).hexdigest()
    assert len(calls) == 1
    assert not scratch.exists()


@POSIX_QUEUE_ONLY
def test_host_proxy_rejects_intermediate_directory_symlink_swap(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01 import host_evaluator_proxy

    repo, _candidate, _source, _runtime, _task, _arm = _pinned_inputs(tmp_path)
    parent = repo / "benchmarks/autoresearchexam"
    solutions = parent / "solutions"
    saved = parent / "solutions-saved"
    outside = tmp_path / "outside-solutions"
    (outside / "label_risk").mkdir(parents=True)
    (outside / "label_risk/estimator.py").write_text("outside secret", encoding="utf-8")
    os.rename(solutions, saved)
    solutions.symlink_to(outside, target_is_directory=True)
    real_open = os.open
    swapped = False

    def guarded_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "solutions" and kwargs.get("dir_fd") is not None:
            swapped = True
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(host_evaluator_proxy.os, "open", guarded_open)
    try:
        with pytest.raises(OSError):
            host_evaluator_proxy._read_fixed_candidate(repo, CANDIDATE_PATH)
    finally:
        monkeypatch.undo()
        solutions.unlink()
        os.rename(saved, solutions)
    assert swapped


@POSIX_QUEUE_ONLY
def test_host_proxy_replay_does_not_evaluate_twice_and_stays_unknown(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    calls = []
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10),
                               score_callback=lambda *_: calls.append(1) or {
                                   "status": "GRADED", "task_id": TASK_ID,
                                   "dev_score": 0.5, "dev_cells": 2,
                               })
    proxy.start()
    proxy._stop.set()
    proxy._worker.join(timeout=1)
    request_id = "b" * 32
    request = proxy.requests / f"{request_id}.json"
    data = {"schema": "bananloop-autonomous-v01-host-evaluator-request-v1",
            "request_id": request_id, "timeout_seconds": 5}
    request.write_text(json.dumps(data))
    proxy._handle_request(request.name)
    request.write_text(json.dumps(data))
    proxy._handle_request(request.name)
    summary = proxy.close()
    assert calls == [1]
    assert summary["status"] == "UNKNOWN"
    assert summary["evaluation_count"] == 1
    assert summary["scratch_retained"]
    proxy._scratch.cleanup()


@POSIX_QUEUE_ONLY
def test_host_proxy_rejects_forged_spool_fields_without_wrapper(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    calls = []
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10),
                               score_callback=lambda *_: calls.append(1) or {
                                   "status": "GRADED", "task_id": TASK_ID,
                                   "dev_score": 0.5, "dev_cells": 2,
                               })
    proxy.start()
    proxy._stop.set()
    proxy._worker.join(timeout=1)
    request_id = "c" * 32
    request = proxy.requests / f"{request_id}.json"
    request.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-host-evaluator-request-v1",
        "request_id": request_id, "timeout_seconds": 5,
        "image": "attacker-selected-image",
    }))
    proxy._handle_request(request.name)
    response = json.loads((proxy.responses / f"{request_id}.json").read_text())
    summary = proxy.close()
    assert response["status"] == "ERROR"
    assert calls == []
    assert summary["status"] == "CLEAN"
    assert summary["failure_count"] == 1


@POSIX_QUEUE_ONLY
def test_host_proxy_runs_trusted_scoring_in_separate_host_process(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    worker_code = (
        "import json,sys; request=json.loads(sys.stdin.read()); "
        "assert request['schema']=='bananloop-autonomous-v01-host-public-dev-worker-v1'; "
        "print(json.dumps({'status':'GRADED','task_id':'" + TASK_ID + "',"
        "'dev_score':0.5,'dev_cells':2}))"
    )
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10),
                               scorer_command=[sys.executable, "-c", worker_code],
                               binding=TEST_BINDING, arm_id=f"{TASK_ID}--codex_direct")
    proxy.start()
    try:
        result = _run_wrapper(proxy, repo, runtime["dev_command"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["dev_score"] == 0.5
    finally:
        summary = proxy.close()
    assert summary["status"] == "CLEAN"
    assert summary["evaluation_count"] == 1
    receipt = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert {key: receipt[key] for key in TEST_BINDING} == TEST_BINDING
    assert receipt["arm_id"] == f"{TASK_ID}--codex_direct"
    assert receipt["public_evaluator_tree_sha256"]
    assert receipt["host_evaluator_bridge_sha256"]
    assert receipt["host_evaluator_worker_sha256"]
    assert receipt["evaluator_config_sha256"]
    assert len(receipt["request_sha256"]) == 64
    assert len(receipt["response_sha256"]) == 64


def test_trusted_worker_uses_isolated_python_and_sanitized_daemon_environment(
        tmp_path, monkeypatch):
    from benchmarks.autonomous_v01.host_evaluator_proxy import _trusted_worker_environment

    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "/tmp/candidate-shadow")
    monkeypatch.setenv("PYTHONSTARTUP", "/tmp/candidate-startup.py")
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted.example:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "untrusted")
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10), score_callback=lambda *_: {})
    environment = _trusted_worker_environment()
    assert proxy.scorer_command[1] == "-I"
    assert Path(proxy.scorer_command[2]).name == "host_evaluator_worker.py"
    assert environment["PYTHONHASHSEED"] == "0"
    assert not any(key.startswith("PYTHON") and key != "PYTHONHASHSEED"
                   for key in environment)
    assert not any(key.startswith("DOCKER_") for key in environment)
    assert environment.get("PATH") == os.environ.get("PATH")


@POSIX_QUEUE_ONLY
def test_host_proxy_snapshots_candidate_bytes_before_worker_invocation(tmp_path):
    repo, candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    original = candidate.read_bytes()
    seen = []

    def score(snapshot, _timeout):
        candidate.write_bytes(b"changed after snapshot")
        seen.append(snapshot)
        return {"status": "GRADED", "task_id": TASK_ID, "dev_score": 0.5, "dev_cells": 2}

    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(10), score_callback=score)
    proxy.start()
    proxy._stop.set()
    proxy._worker.join(timeout=1)
    request_id = "a" * 32
    request = proxy.requests / f"{request_id}.json"
    request.write_text(json.dumps({"schema": "bananloop-autonomous-v01-host-evaluator-request-v1",
                                   "request_id": request_id, "timeout_seconds": 5}))
    proxy._handle_request(request.name)
    summary = proxy.close()
    assert summary["status"] == "CLEAN"
    assert seen == [original]
    receipt = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert receipt["candidate_sha256"] == hashlib.sha256(original).hexdigest()


def test_host_proxy_refuses_production_scoring_without_complete_hash_binding(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    with pytest.raises(ValueError, match="complete SHA-256 launch binding"):
        HostEvaluatorProxy(
            task=task, repo=repo, arm_root=arm, runtime=runtime,
            deadline=ArmDeadline.start(10),
            scorer_command=[sys.executable, "-c", "print('{}')"],
            arm_id=f"{TASK_ID}--codex_direct",
        )


def test_host_proxy_refuses_malformed_or_partial_hash_binding(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    binding = dict(TEST_BINDING)
    binding["runtime_descriptor_sha256"] = "not-a-sha"
    with pytest.raises(ValueError, match="complete SHA-256 launch binding"):
        HostEvaluatorProxy(
            task=task, repo=repo, arm_root=arm, runtime=runtime,
            deadline=ArmDeadline.start(10), scorer_command=[sys.executable, "-c", "print('{}')"],
            binding=binding, arm_id=f"{TASK_ID}--codex_direct",
        )


@pytest.mark.parametrize(("worker_cleanup", "error_class", "failure_code",
                          "expected_status", "expected_failure"), [
    ("CLEAN", "ValueError", "PUBLIC_DEV_CONTAINER_START_TIMEOUT",
     "UNKNOWN", "HOST_EVALUATOR_WORKER_FAILED"),
    ("UNKNOWN", "ValueError", "PUBLIC_DEV_CONTAINER_START_TIMEOUT",
     "UNKNOWN", "HOST_EVALUATOR_WORKER_FAILED_CLEANUP_UNKNOWN"),
    ("CLEAN", "PublicDevScoringError", "PUBLIC_DEV_CANDIDATE_TIMEOUT",
     "FAILED", "PUBLIC_DEV_CANDIDATE_TIMEOUT"),
    ("CLEAN", "ValueError", "PUBLIC_DEV_CANDIDATE_TIMEOUT",
     "UNKNOWN", "HOST_EVALUATOR_WORKER_FAILED"),
])
@POSIX_QUEUE_ONLY
def test_host_proxy_records_safe_worker_error_and_retains_unknown_scratch(
        tmp_path, worker_cleanup, error_class, failure_code, expected_status,
        expected_failure):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    error_record = {
        "schema": "bananloop-autonomous-v01-host-public-dev-worker-error-v1",
        "status": "ERROR", "error_class": error_class,
        "failure_code": failure_code,
        "cleanup_status": worker_cleanup,
    }
    command = [sys.executable, "-c",
               "import json,sys; print(json.dumps(json.loads(sys.argv[1]))); sys.exit(2)",
               json.dumps(error_record)]
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        deadline=ArmDeadline.start(10), scorer_command=command,
        binding=TEST_BINDING, arm_id=f"{TASK_ID}--codex_direct",
    )
    proxy.start()
    response = _run_wrapper(proxy, repo, runtime["dev_command"])
    assert response.returncode != 0
    if expected_status == "FAILED":
        assert proxy._verified_candidate_timeout_receipt_sha256() is not None
    if expected_status == "FAILED":
        assert json.loads(response.stdout)["error"] == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
    # Once the trusted worker has failed, later retries must fail closed
    # immediately instead of waiting until the arm deadline for an absent worker.
    started = time.monotonic()
    retry = _run_wrapper(proxy, repo, runtime["dev_command"])
    assert time.monotonic() - started < 2
    assert retry.returncode != 0
    expected_retry_error = ("PUBLIC_DEV_CANDIDATE_TIMEOUT" if expected_status == "FAILED"
                            else "PINNED_PUBLIC_DEV_PROXY_FAILED")
    assert json.loads(retry.stdout)["error"] == expected_retry_error
    summary = proxy.close()
    assert summary["status"] == expected_status
    assert summary["failure"] == expected_failure
    assert summary["worker_error_class"] == error_class
    assert summary["worker_failure_code"] == failure_code
    assert summary["worker_cleanup_status"] == worker_cleanup
    receipt = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[-1])
    assert receipt["status"] == "ERROR"
    assert receipt["proxy_failure"] == (
        "HOST_EVALUATOR_WORKER_FAILED_CLEANUP_UNKNOWN" if worker_cleanup == "UNKNOWN"
        else "HOST_EVALUATOR_WORKER_FAILED"
    )
    assert receipt["worker_error_class"] == error_class
    assert receipt["worker_failure_code"] == failure_code
    assert receipt["worker_cleanup_status"] == worker_cleanup
    scratch = proxy.scratch
    manager = proxy._scratch
    if expected_status == "UNKNOWN":
        assert summary["cleanup_status"] == "RETAINED"
        assert scratch.is_dir()
        del proxy
        gc.collect()
        assert scratch.is_dir(), "unknown scratch must survive proxy finalization"
    else:
        assert summary["failure_code"] == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
        assert summary["cleanup_status"] == "RETAINED"
    manager.cleanup()
    assert not scratch.exists()


@POSIX_QUEUE_ONLY
def test_host_proxy_candidate_timeout_receipt_candidate_hash_mismatch_stays_unknown(tmp_path):
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    error_record = {
        "schema": "bananloop-autonomous-v01-host-public-dev-worker-error-v1",
        "status": "ERROR", "error_class": "PublicDevScoringError",
        "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT", "cleanup_status": "CLEAN",
    }
    command = [sys.executable, "-c",
               "import json,sys; print(json.dumps(json.loads(sys.argv[1]))); sys.exit(2)",
               json.dumps(error_record)]
    proxy = HostEvaluatorProxy(
        task=task, repo=repo, arm_root=arm, runtime=runtime,
        deadline=ArmDeadline.start(10), scorer_command=command,
        binding=TEST_BINDING, arm_id=f"{TASK_ID}--codex_direct",
    )
    proxy.start()
    response = _run_wrapper(proxy, repo, runtime["dev_command"])
    assert response.returncode != 0
    assert json.loads(response.stdout)["error"] == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
    receipt_path = arm / "host-evaluator-feedback.jsonl"
    record = json.loads(receipt_path.read_text(encoding="utf-8"))
    record["candidate_sha256"] = "0" * 64
    receipt_path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n",
                            encoding="utf-8")

    summary = proxy.close()

    assert summary["status"] == "UNKNOWN"
    assert summary["failure"] == "HOST_EVALUATOR_WORKER_FAILED"
    assert summary["worker_failure_code"] == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
    assert summary["worker_cleanup_status"] == "CLEAN"
    proxy._scratch.cleanup()


def test_host_proxy_stops_separate_evaluator_process_at_deadline(tmp_path):
    import pytest

    if os.name == "nt":
        pytest.skip("process-group kill proof is POSIX-only")
    repo, _candidate, _source, runtime, task, arm = _pinned_inputs(tmp_path)
    proxy = HostEvaluatorProxy(task=task, repo=repo, arm_root=arm, runtime=runtime,
                               deadline=ArmDeadline.start(1.5),
                               scorer_command=[sys.executable, "-c", "import time; time.sleep(30)"],
                               binding=TEST_BINDING, arm_id=f"{TASK_ID}--codex_direct")
    proxy.start()
    started = time.monotonic()
    try:
        result = _run_wrapper(proxy, repo, runtime["dev_command"])
        assert result.returncode != 0
    finally:
        summary = proxy.close()
    assert time.monotonic() - started < 4
    assert summary["status"] == "UNKNOWN"
    assert summary["evaluation_count"] == 0
    assert summary["failure_count"] == 1
    assert summary["scratch_retained"]
    assert "BEFORE_VERIFIED_CONTAINER_CLEANUP" in summary["failure"]
    proxy._scratch.cleanup()


def test_host_public_worker_preserves_exact_task_image_and_candidate_bytes(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01 import host_evaluator_worker
    from benchmarks.autoresearchexam import public_dev_cli

    _repo, candidate, source, _runtime, task, _arm = _pinned_inputs(tmp_path)
    expected_candidate = candidate.read_bytes()
    calls = []
    original_cwd = Path.cwd()

    def fake_public_score(**kwargs):
        calls.append(kwargs)
        path = Path.cwd() / kwargs["candidate_path"]
        assert path.read_bytes() == expected_candidate
        return {"status": "GRADED", "task_id": TASK_ID,
                "dev_score": 0.75, "dev_cells": 12}

    monkeypatch.setattr(public_dev_cli, "score", fake_public_score)
    request = {"schema": "bananloop-autonomous-v01-host-public-dev-worker-v1",
               "task": task, "source_task_root": str(source),
               "candidate_base64": base64.b64encode(expected_candidate).decode("ascii"),
               "timeout_seconds": 73}
    result = host_evaluator_worker.score_request(request)
    assert Path.cwd() == original_cwd
    assert result["dev_score"] == 0.75
    call, = calls
    assert call["task_id"] == TASK_ID
    assert call["source_task"] == source
    assert call["image"] == IMAGE and call["image_id"] == IMAGE_ID
    assert call["timeout_seconds"] == 73
    assert call["candidate_path"] == Path(CANDIDATE_PATH)


def test_host_public_worker_rejects_candidate_path_traversal_before_scoring(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01 import host_evaluator_worker
    from benchmarks.autoresearchexam import public_dev_cli

    _repo, candidate, source, _runtime, task, _arm = _pinned_inputs(tmp_path)
    task["adapter"]["candidate_path"] = "../outside.py"
    monkeypatch.setattr(public_dev_cli, "score", lambda **_kwargs: pytest.fail(
        "unsafe worker request must be rejected before evaluator invocation"))
    request = {"schema": "bananloop-autonomous-v01-host-public-dev-worker-v1",
               "task": task, "source_task_root": str(source),
               "candidate_base64": base64.b64encode(candidate.read_bytes()).decode("ascii"),
               "timeout_seconds": 73}
    with pytest.raises(ValueError, match="candidate entrypoint path is unsafe"):
        host_evaluator_worker.score_request(request)


def test_host_public_worker_reports_failure_class_and_cleanup_status(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01 import host_evaluator_worker
    from benchmarks.autoresearchexam import public_dev_cli

    _repo, candidate, source, _runtime, task, _arm = _pinned_inputs(tmp_path)
    def fail_with_structured_code(**_kwargs):
        error = RuntimeError("private detail is not forwarded")
        error.failure_code = "PUBLIC_DEV_CPUDECODER_CONTAINER_TIMEOUT"
        raise error

    monkeypatch.setattr(public_dev_cli, "score", fail_with_structured_code)
    request = {"schema": "bananloop-autonomous-v01-host-public-dev-worker-v1",
               "task": task, "source_task_root": str(source),
               "candidate_base64": base64.b64encode(candidate.read_bytes()).decode("ascii"),
               "timeout_seconds": 73}
    with pytest.raises(RuntimeError) as caught:
        host_evaluator_worker.score_request(request)
    assert getattr(caught.value, "_are_host_worker_cleanup_status") == "CLEAN"
    assert caught.value.failure_code == "PUBLIC_DEV_CPUDECODER_CONTAINER_TIMEOUT"


def test_host_public_worker_reports_unknown_when_private_scratch_cleanup_fails(
        tmp_path, monkeypatch):
    import shutil
    from benchmarks.autonomous_v01 import host_evaluator_worker
    from benchmarks.autoresearchexam import public_dev_cli

    _repo, candidate, source, _runtime, task, _arm = _pinned_inputs(tmp_path)
    original_temporary_directory = host_evaluator_worker.tempfile.TemporaryDirectory
    retained = []

    class CleanupFailure:
        def __init__(self, prefix):
            self.name = str(tmp_path / f"{prefix}retained")
            Path(self.name).mkdir()
            retained.append(Path(self.name))

        def cleanup(self):
            raise OSError("synthetic cleanup failure")

    monkeypatch.setattr(host_evaluator_worker.tempfile, "TemporaryDirectory", CleanupFailure)
    monkeypatch.setattr(public_dev_cli, "score", lambda **_kwargs: {
        "status": "GRADED", "task_id": TASK_ID, "dev_score": 0.5, "dev_cells": 2,
    })
    request = {"schema": "bananloop-autonomous-v01-host-public-dev-worker-v1",
               "task": task, "source_task_root": str(source),
               "candidate_base64": base64.b64encode(candidate.read_bytes()).decode("ascii"),
               "timeout_seconds": 73}
    with pytest.raises(RuntimeError) as caught:
        host_evaluator_worker.score_request(request)
    assert getattr(caught.value, "_are_host_worker_cleanup_status") == "UNKNOWN"
    assert len(retained) == 1 and retained[0].is_dir()
    # The copied candidate entrypoint is deliberately read-only; make the
    # synthetic retained tree deletable on Windows before removing the fixture.
    for path in (retained[0], *retained[0].rglob("*")):
        try:
            path.chmod(0o700 if path.is_dir() else 0o600)
        except OSError:
            pass
    shutil.rmtree(retained[0])
    monkeypatch.setattr(host_evaluator_worker.tempfile, "TemporaryDirectory", original_temporary_directory)


def test_isolated_worker_ignores_candidate_shadow_python_package(tmp_path):
    shadow = tmp_path / "shadow"
    package = shadow / "benchmarks/autoresearchexam"
    package.mkdir(parents=True)
    marker = tmp_path / "shadow-imported"
    (shadow / "benchmarks/__init__.py").write_text("", encoding="utf-8")
    (shadow / "benchmarks/autoresearchexam/__init__.py").write_text("", encoding="utf-8")
    (package / "public_dev_cli.py").write_text(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('imported')\n",
        encoding="utf-8")
    worker = Path(__file__).parents[1] / "benchmarks/autonomous_v01/host_evaluator_worker.py"
    request = {"schema": "bananloop-autonomous-v01-host-public-dev-worker-v1",
               "task": {"task_id": TASK_ID, "public_dev_image": IMAGE,
                        "public_dev_image_id": IMAGE_ID,
                        "adapter": {"candidate_path": "../outside.py"}},
               "source_task_root": str(tmp_path / TASK_ID),
               "candidate_base64": base64.b64encode(b"candidate").decode("ascii"),
               "timeout_seconds": 5}
    source = tmp_path / TASK_ID
    source.mkdir()
    env = {**os.environ, "PYTHONPATH": str(shadow)}
    result = subprocess.run([sys.executable, "-I", str(worker)], cwd=tmp_path,
                            env=env, input=json.dumps(request), text=True,
                            capture_output=True, check=False, timeout=10)
    assert result.returncode == 2
    error = json.loads(result.stdout)
    assert error == {
        "schema": "bananloop-autonomous-v01-host-public-dev-worker-error-v1",
        "status": "ERROR", "error_class": "ValueError", "cleanup_status": "CLEAN",
    }
    assert not marker.exists()


@POSIX_QUEUE_ONLY
def test_codex_direct_uses_narrow_host_evaluator_add_dir_and_no_docker_override(
        tmp_path, monkeypatch):
    repo, candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", CANDIDATE_PATH], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    source_instruction = source / "instruction.md"
    task["adapter"]["public_output_path"] = "/app/output/estimator.py"
    source_instruction.write_text("Write /app/output/estimator.py", encoding="utf-8")
    instruction_sha = hashlib.sha256(source_instruction.read_bytes()).hexdigest()
    task["instruction_sha256"] = instruction_sha
    runtime["dev_command"] = ["python", *runtime["dev_command"][1:]]
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    (runtime_root / f"{TASK_ID}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": TASK_ID,
        "task_sha256": task["task_sha256"], "instruction_sha256": instruction_sha,
        "public_dev_image_id": IMAGE_ID, **runtime,
    }), encoding="utf-8")
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,pathlib,subprocess,sys\n"
        "prompt=sys.stdin.read()\n"
        "assert 'Pinned DEV command: python -m benchmarks.autoresearchexam.public_dev_cli score' in prompt\n"
        "assert 'absolute interpreter path' in prompt and 'cannot produce evaluator receipts' in prompt\n"
        "assert 'consultation failure alone does not block this arm' in prompt\n"
        "assert 'Do not claim a DEV score unless the host evaluator produced a feedback receipt' in prompt\n"
        "args=sys.argv[1:]; repo=pathlib.Path(args[args.index('-C')+1])\n"
        "assert '--sandbox' not in args and '--approve-for-me' in args\n"
        "spool=pathlib.Path(args[args.index('--add-dir')+1]); assert spool.is_dir()\n"
        "assert args.count('--add-dir')==1 and spool.name=='requests'\n"
        "assert '/var/run/docker.sock' not in str(args)\n"
        "assert not any(k in os.environ for k in ('DOCKER_HOST','DOCKER_CONTEXT','DOCKER_CERT_PATH','DOCKER_TLS_VERIFY'))\n"
        "assert (repo/'TASK-INSTRUCTION.md').read_text() == 'Write /app/output/estimator.py'\n"
        "mapping=prompt.split('Write /app/output/estimator.py')[1].split('Pinned DEV command:')[0]\n"
        "assert 'Do not create or write /app/output' in mapping\n"
        "candidate=repo/mapping.split('In this repository edit `')[1].split('`')[0]\n"
        "candidate.write_text('host-scored-bytes')\n"
        "evaluated=subprocess.run([\"python\", " + repr("-m") + ", "
        + repr("benchmarks.autoresearchexam.public_dev_cli") + ", " + repr("score") + ", "
        + repr("--task-id") + ", " + repr(TASK_ID) + ", "
        + repr("--candidate") + ", " + repr(CANDIDATE_PATH) + ", "
        + repr("--source-task") + ", " + repr(str(source.resolve())) + ", "
        + repr("--image") + ", " + repr(IMAGE) + ", "
        + repr("--image-id") + ", " + repr(IMAGE_ID) + ", "
        + repr("--timeout-seconds") + ", " + repr("3600") + "], cwd=repo, capture_output=True, text=True)\n"
        "assert evaluated.returncode==0, evaluated.stdout+evaluated.stderr\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':2,'output_tokens':3}}))\n",
        encoding="utf-8")
    fake_codex.chmod(0o755)
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted.example:2375")
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="medium",
        task_instruction=source_instruction, dev_command=runtime["dev_command"],
        initial_repo=repo, base_sha=base_sha, runtime_root=runtime_root,
        host_evaluator_binding=TEST_BINDING,
        host_evaluator_scorer=lambda data, timeout: {
            "status": "GRADED", "task_id": TASK_ID, "dev_score": 0.25, "dev_cells": 3,
        })
    result = backend.run(f"{TASK_ID}--codex_direct", task, arm,
                         time.time() + 20, UsageLedger(tmp_path / "usage.sqlite3"))
    assert result["status"] == "COMPLETED"
    assert result["public_dev_evaluation_status"] == "EVALUATED"
    assert result["host_evaluator"]["status"] == "CLEAN"
    assert result["host_evaluator"]["evaluation_count"] == 1
    receipt = json.loads((arm / "host-evaluator-feedback.jsonl").read_text().splitlines()[0])
    assert receipt["candidate_sha256"] == hashlib.sha256(b"host-scored-bytes").hexdigest()
    assert {key: receipt[key] for key in TEST_BINDING} == TEST_BINDING
    assert receipt["arm_id"] == f"{TASK_ID}--codex_direct"


@POSIX_QUEUE_ONLY
def test_codex_direct_process_completion_without_dev_request_is_not_evaluation(tmp_path):
    repo, _candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", CANDIDATE_PATH], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    base_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    instruction = source / "instruction.md"
    task["instruction_sha256"] = hashlib.sha256(instruction.read_bytes()).hexdigest()
    runtime["dev_command"] = ["python", *runtime["dev_command"][1:]]
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    (runtime_root / f"{TASK_ID}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": TASK_ID,
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": IMAGE_ID, **runtime,
    }), encoding="utf-8")
    fake_codex = tmp_path / "fake-codex-no-evaluation"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "args=sys.argv[1:]\n"
        "pathlib.Path(args[args.index('--output-last-message')+1]).write_text("
        "'No candidate changes made.\\n', encoding='utf-8')\n"
        "print(json.dumps({'type':'turn.completed','usage':{"
        "'input_tokens':5,'output_tokens':4}}))\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="medium",
        task_instruction=instruction, dev_command=runtime["dev_command"],
        initial_repo=repo, base_sha=base_sha, runtime_root=runtime_root,
        host_evaluator_binding=TEST_BINDING,
    )

    result = backend.run(f"{TASK_ID}--codex_direct", task, arm,
                         time.time() + 20, UsageLedger(tmp_path / "usage.sqlite3"))

    assert result["status"] == "COMPLETED"  # Codex exited normally.
    assert result["public_dev_evaluation_status"] == "NOT_EVALUATED"
    assert result["host_evaluator"]["status"] == "CLEAN"
    assert result["host_evaluator"]["evaluation_count"] == 0
    assert result["final_artifact"]["status"] == "CAPTURED"
    assert json.loads((arm / "host-evaluator-feedback.jsonl").read_text() or "[]") == []


@POSIX_QUEUE_ONLY
def test_codex_direct_exposes_known_candidate_timeout_as_failed_not_unknown(
        tmp_path, monkeypatch):
    from benchmarks.autonomous_v01 import host_evaluator_proxy

    repo, candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", CANDIDATE_PATH], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    base_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    instruction_sha = hashlib.sha256((source / "instruction.md").read_bytes()).hexdigest()
    task["instruction_sha256"] = instruction_sha
    runtime_root = tmp_path / "runtime-known-timeout"
    runtime_root.mkdir()
    (runtime_root / f"{TASK_ID}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": TASK_ID,
        "task_sha256": task["task_sha256"], "instruction_sha256": instruction_sha,
        "public_dev_image_id": IMAGE_ID, **runtime,
    }), encoding="utf-8")
    fake_codex = tmp_path / "fake-codex-known-timeout"
    fake_codex.write_text(
        "#!/usr/bin/env python3\nimport json,sys\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':2,'output_tokens':3}}))\n",
        encoding="utf-8")
    fake_codex.chmod(0o755)

    class FailedCandidateTimeoutProxy:
        def __init__(self, **_kwargs):
            self.requests = tmp_path / "requests"

        def start(self):
            self.requests.mkdir()
            return tmp_path / "fake-wrapper"

        def close(self):
            return {"status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                    "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT", "evaluation_count": 0,
                    "failure_count": 1, "worker_error_class": "PublicDevScoringError",
                    "worker_failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                    "worker_cleanup_status": "CLEAN", "cleanup_status": "RETAINED",
                    "last_candidate_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
                    "failure_receipt_sha256": "a" * 64}

    monkeypatch.setattr(host_evaluator_proxy, "HostEvaluatorProxy", FailedCandidateTimeoutProxy)
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="medium",
        task_instruction=source / "instruction.md", dev_command=runtime["dev_command"],
        initial_repo=repo, base_sha=base_sha, runtime_root=runtime_root,
        host_evaluator_binding=TEST_BINDING)

    result = backend.run(f"{TASK_ID}--codex_direct", task, arm,
                         time.time() + 20, UsageLedger(tmp_path / "usage-known-timeout.sqlite3"))

    assert result["status"] == "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT"
    assert result["public_dev_evaluation_status"] == "FAILED"
    assert result["host_evaluator"]["worker_cleanup_status"] == "CLEAN"


@POSIX_QUEUE_ONLY
def test_codex_direct_prompt_explicitly_states_carps_candidate_deadline(tmp_path, monkeypatch):
    repo, _candidate, source, runtime, task, arm = _pinned_inputs(tmp_path)
    task_id = "carps-star-discrepancy-subset-select"
    candidate_path = "benchmarks/autoresearchexam/solutions/carps/select_subset.py"
    destination = repo / candidate_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("def select(points, k, seed, time_budget_s): return list(range(k))\n",
                           encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "carps candidate"], check=True)
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    instruction = source / "instruction.md"
    instruction.write_text("Write /app/output/select_subset.py. Select points within time_budget_s.\n", encoding="utf-8")
    instruction_sha = hashlib.sha256(instruction.read_bytes()).hexdigest()
    task.update(task_id=task_id, instruction_sha256=instruction_sha,
                adapter={"adapter_id": "carps-public-v1", "candidate_path": candidate_path,
                         "public_output_path": "/app/output/select_subset.py"})
    runtime["dev_command"] = ["python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score",
                              "--task-id", task_id, "--candidate", candidate_path,
                              "--source-task", str(source.resolve()), "--image", IMAGE,
                              "--image-id", IMAGE_ID, "--timeout-seconds", "3600"]
    runtime_root = tmp_path / "runtime-carps"
    runtime_root.mkdir()
    (runtime_root / f"{task_id}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": task_id,
        "task_sha256": task["task_sha256"], "instruction_sha256": instruction_sha,
        "public_dev_image_id": IMAGE_ID, **runtime,
    }), encoding="utf-8")
    fake_codex = tmp_path / "fake-codex-capture-carps-prompt"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,pathlib,sys\n"
        "pathlib.Path(os.environ['PROMPT_CAPTURE']).write_text(sys.stdin.read(),encoding='utf-8')\n"
        "args=sys.argv[1:]; pathlib.Path(args[args.index('--output-last-message')+1]).write_text('Done\\n')\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':2,'output_tokens':3}}))\n",
        encoding="utf-8")
    fake_codex.chmod(0o755)
    prompt_capture = tmp_path / "codex-prompt.txt"
    monkeypatch.setenv("PROMPT_CAPTURE", str(prompt_capture))
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="medium",
        task_instruction=instruction, dev_command=runtime["dev_command"],
        initial_repo=repo, base_sha=base_sha, runtime_root=runtime_root,
        host_evaluator_binding=TEST_BINDING)

    result = backend.run(f"{task_id}--codex_direct", task, arm,
                         time.time() + 20, UsageLedger(tmp_path / "usage-carps.sqlite3"))

    assert result["status"] == "COMPLETED"
    prompt = prompt_capture.read_text(encoding="utf-8")
    assert "Workspace output mapping: /app/output/select_subset.py is the evaluator-side path" in prompt
    assert f"In this repository edit `{candidate_path}`" in prompt
    assert f"--candidate {candidate_path}" in prompt
    assert "time_budget_s=10.0" in prompt
    assert "must return a valid k-index subset within that budget on every cloud" in prompt
    assert "do not rely on that kill allowance as extra optimization time" in prompt
