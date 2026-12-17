#!/usr/bin/env python3
"""Run the frozen BL-006 replacement portfolio in native Codex/Bubblewrap."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from admission import execute_after_admission, sha256_file


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SOURCE = HERE / "runtime-source-59056c8"
SOURCE_ARCHIVE = HERE / "source-59056c8.tar"
TASK_SOURCE = SOURCE / "examples/calibration/mini_matcher"
PORTFOLIO = HERE / "frozen_portfolio.json"
AGENT_PROFILE = SOURCE / "benchmarks/selector_ab_v2/agent-profiles.toml"
WRAPPER = HERE / "codex-profiles/codex"
WRITE_PROFILE = HERE / "codex-profiles/workspace-write.toml"
READ_PROFILE = HERE / "codex-profiles/read-only.toml"
RUNTIME = HERE / "host-runtime"
RW_HOME = RUNTIME / "codex-home-rw"
RO_HOME = RUNTIME / "codex-home-ro"
VENV = Path("/home/sonik/orca/workspaces/BananLoop/bl046-offline-resume-followup/.venv")
PYTHON = VENV / "bin/python"
MANIFEST_PATH = HERE / "manifest.json"
RECEIPTS = HERE / "receipts"
LEDGER = RECEIPTS / "codex-invocations.jsonl"
EXPECTED_MANIFEST_SHA256 = os.environ.get("BL006_EXPECTED_MANIFEST_SHA256", "")
TASK_INPUTS = ("TASK.md", "README.md", "evaluator.py", "matcher.py")
LABELS = (503, 607, 709, 811, 919)


class RunError(RuntimeError):
    pass


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_manifest() -> tuple[dict[str, Any], str]:
    value = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    digest = value.get("manifest_sha256")
    if (len(EXPECTED_MANIFEST_SHA256) != 64
            or not isinstance(digest, str)
            or digest != EXPECTED_MANIFEST_SHA256
            or digest != __import__("admission").canonical_manifest_sha(value)):
        raise RunError("manifest differs from its external frozen digest")
    return value, digest


def current_environment() -> dict[str, Any]:
    host = json.loads((HERE / "native-runtime-preflight.json").read_text(encoding="utf-8"))
    env = host["environment"]
    package_json = subprocess.check_output([
        str(PYTHON), "-c",
        "import importlib.metadata,json; print(json.dumps(sorted([{'name':d.metadata.get('Name',''),'version':d.version} for d in importlib.metadata.distributions()],key=lambda x:x['name'].lower()),sort_keys=True,separators=(',',':')))"
    ], text=True).encode("utf-8")
    if not (RW_HOME / "auth.json").is_symlink() or not (RO_HOME / "auth.json").is_symlink():
        raise RunError("isolated Codex auth links changed")
    if not (RW_HOME / "packages").is_symlink() or not (RO_HOME / "packages").is_symlink():
        raise RunError("isolated Codex package links changed")
    current = {
        "runtime_kind": "native_linux",
        "image_id": None,
        "python_version": subprocess.check_output([str(PYTHON), "--version"], text=True, stderr=subprocess.STDOUT).strip().split()[-1],
        "python_executable_sha256": sha256(PYTHON.resolve().read_bytes()),
        "codex_cli_version": subprocess.check_output(["/home/sonik/.local/bin/codex", "--version"], text=True).strip(),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "hostname": platform.node(),
        "os_release_sha256": sha256(Path("/etc/os-release").read_bytes()),
        "host_fingerprint_sha256": env["host_fingerprint_sha256"],
        "bwrap_sha256": sha256(Path("/usr/bin/bwrap").read_bytes()),
        "codex_executable_sha256": sha256(Path("/home/sonik/.local/bin/codex").read_bytes()),
        "wrapper_sha256": sha256(WRAPPER.read_bytes()),
        "agent_profile_sha256": sha256(AGENT_PROFILE.read_bytes()),
        "workspace_write_profile_sha256": sha256(WRITE_PROFILE.read_bytes()),
        "readonly_agent_profile_sha256": sha256(READ_PROFILE.read_bytes()),
        "uv_lock_sha256": sha256((SOURCE / "uv.lock").read_bytes()),
        "codex_home_rw_config_sha256": sha256((RW_HOME / "config.toml").read_bytes()),
        "codex_home_ro_config_sha256": sha256((RO_HOME / "config.toml").read_bytes()),
        "auth_link_target": str((RW_HOME / "auth.json").resolve(strict=True)),
        "packages_link_target": str((RW_HOME / "packages").resolve(strict=True)),
        "python_packages_sha256": sha256(package_json),
        "admission_sha256": sha256((HERE / "admission.py").read_bytes()),
        "manifest_gates_sha256": sha256((HERE / "manifest_gates.py").read_bytes()),
        "runner_sha256": sha256(Path(__file__).read_bytes()),
    }
    for key in (
        "runtime_kind", "image_id", "python_version", "codex_cli_version",
        "host_fingerprint_sha256", "bwrap_sha256", "codex_executable_sha256",
        "wrapper_sha256", "agent_profile_sha256", "workspace_write_profile_sha256",
        "readonly_agent_profile_sha256", "uv_lock_sha256",
        "kernel", "architecture", "hostname", "os_release_sha256",
        "python_executable_sha256", "codex_home_rw_config_sha256",
        "codex_home_ro_config_sha256", "auth_link_target", "packages_link_target",
        "python_packages_sha256", "admission_sha256", "manifest_gates_sha256", "runner_sha256",
    ):
        if current[key] != env.get(key):
            raise RunError(f"runtime drift detected: {key}")
    return current


def invocation_rows() -> list[dict[str, Any]]:
    if not LEDGER.exists():
        return []
    return [json.loads(line) for line in LEDGER.read_text(encoding="utf-8").splitlines() if line]


def validate_run_allowance(run_id: str) -> None:
    rows = invocation_rows()
    if len(rows) > 30 or sum(row.get("run_id") == run_id for row in rows) > 15:
        raise RunError("Codex logical invocation allowance exceeded")


def evaluator_receipt_count(state: Path) -> int:
    db = state / "campaign.sqlite3"
    if not db.is_file():
        return 0
    uri = f"file:{db.as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='evaluation_receipts'"
        ).fetchone()
        if exists is None:
            raise RunError("campaign DB has no evaluation receipt ledger")
        return int(conn.execute("SELECT count(*) FROM evaluation_receipts").fetchone()[0])


def run_process(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int,
                stdout_path: Path, stderr_path: Path) -> int:
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=stdout, stderr=stderr, start_new_session=True,
        )
        try:
            return proc.wait(timeout=max(1, timeout))
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            return 124


def base_environment(run_id: str, trial_dir: Path) -> dict[str, str]:
    blocked = {
        "OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODEX_API_KEY",
        "CODEX_PROFILE", "CODEX_HOME", "BL006_CODEX_HOME_RW", "BL006_CODEX_HOME_RO",
        "BL006_RUN_ID", "BL006_INVOCATION_LEDGER", "BL006_EXPECTED_MANIFEST_SHA256", "PYTHONPATH",
    }
    env = {key: value for key, value in os.environ.items() if key not in blocked}
    env.update({
        "HOME": str(RUNTIME / "trusted-home"),
        "PATH": f"{WRAPPER.parent}:/home/sonik/.local/bin:{VENV / 'bin'}:/usr/bin:/bin",
        "PYTHONPATH": str(SOURCE / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "BL006_CODEX_HOME_RW": str(RW_HOME),
        "BL006_CODEX_HOME_RO": str(RO_HOME),
        "BL006_RUN_ID": run_id,
        "BL006_INVOCATION_LEDGER": str(LEDGER),
        "BL006_TRIAL_ID": trial_dir.name,
    })
    return env


def fresh_trial_workspace(trial_dir: Path) -> tuple[Path, Path]:
    trial_dir.mkdir(parents=True, exist_ok=False)
    workspace = trial_dir / "repo"
    workspace.mkdir()
    for name in TASK_INPUTS:
        shutil.copyfile(TASK_SOURCE / name, workspace / name)
    if sorted(path.name for path in workspace.iterdir()) != sorted(TASK_INPUTS):
        raise RunError("fresh task workspace inventory differs from the frozen four-file fixture")
    if (workspace / ".codex").exists():
        raise RunError("fresh task workspace unexpectedly contains project Codex configuration")
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "add", *TASK_INPUTS], check=True)
    subprocess.run([
        "git", "-C", str(workspace), "-c", "user.name=BananLoop Selector A-B",
        "-c", "user.email=selector-ab@localhost", "commit", "-qm", "freeze public task input",
    ], check=True)
    state = trial_dir / "state"
    state.mkdir()
    return workspace, state


def build_admission_args(*, manifest_sha: str, manifest: dict[str, Any], run_id: str,
                         label: int, arm: str, workspace: Path, state: Path,
                         environment: dict[str, Any]) -> dict[str, Any]:
    """Build the exact production admission inputs for a clean native trial."""
    return {
        "manifest_path": MANIFEST_PATH,
        "expected_manifest_sha256": manifest_sha,
        "source_root": SOURCE,
        "task_root": workspace,
        "portfolio_path": PORTFOLIO,
        "profile_path": AGENT_PROFILE,
        "actual_image_id": None,
        "actual_python_version": environment["python_version"],
        "actual_codex_version": environment["codex_cli_version"],
        "requested_model_alias": manifest["model"]["alias"],
        "run_id": run_id,
        "replicate_label": label,
        "arm": arm,
        "run_state_root": state,
        "actual_runtime_kind": "native_linux",
        "actual_host_fingerprint_sha256": manifest["environment"]["host_fingerprint_sha256"],
        "actual_bwrap_sha256": environment["bwrap_sha256"],
        "actual_codex_executable_sha256": environment["codex_executable_sha256"],
        "actual_wrapper_sha256": environment["wrapper_sha256"],
        "readonly_profile_path": READ_PROFILE,
        "workspace_write_profile_path": WRITE_PROFILE,
        "source_archive_path": SOURCE_ARCHIVE,
    }


def dispatch_trial(proof: dict[str, Any], *, manifest: dict[str, Any], run_id: str,
                   label: int, arm: str, trial_dir: Path, workspace: Path, state: Path,
                   run_deadline: float) -> dict[str, Any]:
    admission_path = trial_dir / "admission.json"
    with admission_path.open("x", encoding="utf-8") as handle:
        json.dump({"admission": proof, "manifest_sha256": manifest["manifest_sha256"],
                   "pre_dispatch_utc": utc_now()}, handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())

    init_log = trial_dir / "init.log"
    run_log = trial_dir / "run.log"
    report_log = trial_dir / "report.log"
    deadline = max(1, min(1200, int(run_deadline - time.monotonic())))
    env = base_environment(run_id, trial_dir)
    python_cmd = [str(PYTHON), "-m", "bananloop.cli"]
    started_utc = utc_now()
    started = time.monotonic()
    init_args = python_cmd + [
        "init", "--repo", str(workspace), "--state-dir", str(state),
        "--goal", "Read TASK.md and improve analog matching on DEV",
        "--eval-cmd", "python evaluator.py", "--metric", "quality", "--direction", "maximize",
        "--target", "0.99", "--min-improvement", "0.02", "--check", "cases_valid",
        "--editable", "matcher.py", "--protect", "evaluator.py", "--eval-asset", "evaluator.py",
        "--agent-hide", "evaluator.py", "--agent", "codex", "--model", "gpt-6-luna",
        "--agent-profiles", str(AGENT_PROFILE), "--codex-arg=--ignore-user-config",
        "--codex-arg=--disable", "--codex-arg=multi_agent", "--selector-mode", arm,
        "--frozen-portfolio", str(PORTFOLIO), "--replicate-label", str(label),
        "--max-experiments", "1", "--max-attempts", "2", "--max-agent-calls", "2",
        "--max-evaluator-calls", "2", "--evaluator-timeout-seconds", "10",
        "--deadline-seconds", str(deadline), "--plateau", "1",
    ]
    init_code = run_process(init_args, cwd=workspace, env=env, timeout=deadline,
                            stdout_path=init_log, stderr_path=trial_dir / "init.stderr.log")
    run_code: int | None = None
    report_code: int | None = None
    if init_code == 0:
        remaining = max(1, int(run_deadline - time.monotonic()))
        run_code = run_process(
            python_cmd + ["run", "--repo", str(workspace), "--state-dir", str(state),
                          "--agent-timeout-seconds", "60"],
            cwd=workspace, env=env, timeout=remaining, stdout_path=run_log,
            stderr_path=trial_dir / "run.stderr.log",
        )
        remaining = max(1, int(run_deadline - time.monotonic()))
        report_code = run_process(
            python_cmd + ["report", "--repo", str(workspace), "--state-dir", str(state),
                          "--output", str(trial_dir / "campaign-report.md")],
            cwd=workspace, env=env, timeout=min(remaining, 60), stdout_path=report_log,
            stderr_path=trial_dir / "report.stderr.log",
        )
    receipts = evaluator_receipt_count(state)
    if (workspace / ".codex").exists() or (workspace / ".codex").is_symlink():
        raise RunError("campaign created project Codex configuration; later launches are blocked")
    validate_run_allowance(run_id)
    result = {
        "schema": "bl006-native-trial-receipt-v1",
        "run_id": run_id,
        "label": label,
        "arm": arm,
        "status": "completed" if init_code == 0 and run_code == 0 and report_code == 0 else "failed_or_incomplete",
        "started_utc": started_utc,
        "ended_utc": utc_now(),
        "duration_seconds": round(time.monotonic() - started, 3),
        "init_exit_code": init_code,
        "run_exit_code": run_code,
        "report_exit_code": report_code,
        "evaluator_receipts": receipts,
        "codex_invocations_total": len(invocation_rows()),
        "codex_invocations_this_run": sum(row.get("run_id") == run_id for row in invocation_rows()),
        "workspace_initial_files": list(TASK_INPUTS),
        "workspace_final_git_head": subprocess.check_output(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"], text=True,
        ).strip(),
        "workspace_codex_config_present": False,
        "campaign_report_sha256": sha256((trial_dir / "campaign-report.md").read_bytes())
        if (trial_dir / "campaign-report.md").is_file() else None,
        "logs": {
            path.name: sha256(path.read_bytes()) for path in trial_dir.glob("*.log") if path.is_file()
        },
    }
    receipt = trial_dir / "receipt.json"
    with receipt.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    print(json.dumps({"trial": trial_dir.name, "status": result["status"],
                      "codex_calls": result["codex_invocations_this_run"],
                      "evaluator_receipts": receipts}, sort_keys=True), flush=True)
    if result["status"] != "completed":
        raise RunError(f"campaign failed or incomplete: {trial_dir.name}")
    return result


def run_one(manifest: dict[str, Any], manifest_sha: str, run_id: str) -> list[dict[str, Any]]:
    if sha256((HERE / "native-runtime-preflight.json").read_bytes()) != manifest["environment"]["native_runtime_attestation_sha256"]:
        raise RunError("native runtime attestation changed after manifest freeze")
    validate_run_allowance(run_id)
    current_environment()
    run_dir = RECEIPTS / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    deadline_seconds = 3600
    deadline = time.monotonic() + deadline_seconds
    run_receipt = {
        "schema": "bl006-native-run-receipt-v1",
        "run_id": run_id,
        "manifest_sha256": manifest_sha,
        "status": "running",
        "started_utc": utc_now(),
        "max_wall_clock_seconds": deadline_seconds,
        "trials": [],
    }
    run_path = run_dir / "run-receipt.json"
    run_path.write_text(json.dumps(run_receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    all_trials: list[dict[str, Any]] = []
    order = manifest["design"]["arm_order_by_label"]
    for label in LABELS:
        for arm in order[str(label)]:
            if time.monotonic() >= deadline - 120:
                raise RunError(f"run wall-clock reserve exhausted before label {label}")
            if sum(item["evaluator_receipts"] for item in all_trials) >= 20:
                raise RunError("run evaluator allowance exhausted")
            trial_dir = run_dir / f"label-{label}-{arm}"
            workspace, state = fresh_trial_workspace(trial_dir)
            args = build_admission_args(
                manifest_sha=manifest_sha, manifest=manifest, run_id=run_id,
                label=label, arm=arm, workspace=workspace, state=state,
                environment=current_environment(),
            )
            current, digest = load_manifest()
            if digest != manifest_sha or current != manifest:
                raise RunError("manifest changed between trials")
            environment_before = current_environment()
            ledger_before = len(invocation_rows())
            evaluator_before = evaluator_receipt_count(state)
            try:
                proof, result = execute_after_admission(
                    dispatcher=lambda admitted: dispatch_trial(
                        admitted, manifest=manifest, run_id=run_id, label=label, arm=arm,
                        trial_dir=trial_dir, workspace=workspace, state=state, run_deadline=deadline,
                    ),
                    admission_args=args,
                )
            except Exception as exc:
                ledger_after = len(invocation_rows())
                evaluator_after = evaluator_receipt_count(state)
                codex_delta = ledger_after - ledger_before
                evaluator_delta = evaluator_after - evaluator_before
                failure = {
                    "schema": "bl006-native-trial-failure-receipt-v1",
                    "run_id": run_id,
                    "label": label,
                    "arm": arm,
                    "manifest_sha256": manifest_sha,
                    "status": "PRE_DISPATCH_ADMISSION_FAILED"
                    if codex_delta == 0 and evaluator_delta == 0 else "EXECUTION_FAILED",
                    "failure_type": type(exc).__name__,
                    "failure_reason": str(exc),
                    "codex_invocations_this_trial": codex_delta,
                    "evaluator_receipts_this_trial": evaluator_delta,
                    "genuine_trial_executed": codex_delta > 0 or evaluator_delta > 0,
                    "failed_utc": utc_now(),
                }
                failure_path = trial_dir / "failure-receipt.json"
                with failure_path.open("x", encoding="utf-8") as handle:
                    json.dump(failure, handle, sort_keys=True, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                run_receipt.update({
                    "status": failure["status"],
                    "ended_utc": failure["failed_utc"],
                    "failed_trial": trial_dir.name,
                    "failure_type": failure["failure_type"],
                    "failure_reason": failure["failure_reason"],
                    "codex_invocations": ledger_after,
                    "evaluator_receipts": sum(item["evaluator_receipts"] for item in all_trials) + evaluator_delta,
                    "trials": [*all_trials, failure],
                })
                run_path.write_text(json.dumps(run_receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                raise
            if proof.get("admission") != "ALLOWED":
                raise RunError("pre-call admission did not allow the authorized slot")
            if current_environment() != environment_before:
                raise RunError("runtime drifted during a trial")
            all_trials.append(result)
            if sum(item["evaluator_receipts"] for item in all_trials) > 20:
                raise RunError("run evaluator allowance exceeded")
    summary = {
        **run_receipt,
        "status": "completed",
        "ended_utc": utc_now(),
        "duration_seconds": round(deadline_seconds - max(0, deadline - time.monotonic()), 3),
        "trials": all_trials,
        "campaigns": len(all_trials),
        "codex_invocations": sum(row.get("run_id") == run_id for row in invocation_rows()),
        "evaluator_receipts": sum(item["evaluator_receipts"] for item in all_trials),
        "winner_claim": None,
    }
    run_path.write_text(json.dumps(summary, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"run_id": run_id, "status": summary["status"],
                      "campaigns": summary["campaigns"], "codex_calls": summary["codex_invocations"],
                      "evaluator_receipts": summary["evaluator_receipts"],
                      "manifest_sha256": manifest_sha}, sort_keys=True), flush=True)
    return all_trials


def main() -> int:
    if not SOURCE.is_dir() or not (SOURCE / ".source_sha").is_file():
        raise RunError("frozen source tree is unavailable")
    if not PYTHON.is_file() or not MANIFEST_PATH.is_file():
        raise RunError("pinned Python or manifest is unavailable")
    manifest, manifest_sha = load_manifest()
    if sha256((HERE / "native-runtime-preflight.json").read_bytes()) != manifest["environment"]["native_runtime_attestation_sha256"]:
        raise RunError("native runtime attestation differs from the frozen manifest")
    current_environment()
    if not VENV.is_dir() or not RW_HOME.is_dir() or not RO_HOME.is_dir():
        raise RunError("pinned Python or isolated Codex homes are unavailable")
    if not RECEIPTS.exists():
        RECEIPTS.mkdir(mode=0o700)
    if not LEDGER.exists():
        if any(RECEIPTS.iterdir()):
            raise RunError("receipt root is nonempty but the invocation ledger is missing")
        fd = os.open(LEDGER, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    if LEDGER.is_symlink():
        raise RunError("invocation ledger is a symlink")
    if not (RUNTIME / "trusted-home").exists():
        (RUNTIME / "trusted-home").mkdir(mode=0o700)
    completed_runs = []
    for run_id in ("run-01", "run-02"):
        run_one(manifest, manifest_sha, run_id)
        completed_runs.append(run_id)
    rows = invocation_rows()
    summary = {
        "schema": "bl006-native-two-run-receipt-v1",
        "status": "completed" if completed_runs == ["run-01", "run-02"] else "incomplete",
        "manifest_sha256": manifest_sha,
        "completed_runs": completed_runs,
        "codex_invocations": len(rows),
        "evaluator_receipts": sum(
            json.loads(path.read_text(encoding="utf-8"))["evaluator_receipts"]
            for path in RECEIPTS.glob("run-*/run-receipt.json")
        ),
        "separate_api_cost_usd": 0,
        "provider_token_usage": "not exposed by CodexAdapter; subscription quota only",
        "winner_claim": None,
    }
    (RECEIPTS / "two-run-summary.json").write_text(
        json.dumps(summary, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"bl006-native-runner: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise
