"""One-use admission and launch for exactly one public Full DEV arm.

This module shares durable verifier and child validation with series admission,
but it does not call the series dispatcher or inherit its arm list.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import runner
from .arm_watchdog import ArmDeadline
from .single_arm_gate import (
    SINGLE_FULL_DEADLINE_SECONDS, SUPPORTED_SINGLE_FULL_DEADLINES,
    validate_single_arm_gate,
)


class SingleFullAdmissionError(ValueError):
    """Single Full DEV manifest or authority did not satisfy its exact pins."""


# Docker can finish a short-lived container and take tens of seconds to finish
# removing its metadata. Keep the cleanup request bounded, then give an
# already-running removal a separate bounded window to become observable.
PREFLIGHT_CLEANUP_VERIFY_SECONDS = 35.0
PREFLIGHT_CLEANUP_POLL_SECONDS = 0.25


def _nofollow_flag() -> int:
    # Windows does not expose O_NOFOLLOW; O_EXCL still makes CREATE_NEW
    # atomic there, while the path checks below reject existing symlinks.
    return getattr(os, "O_NOFOLLOW", 0)


def _fsync_directory(path: Path) -> None:
    # Python cannot open Windows directories for FlushFileBuffers. File data
    # itself is fsynced, and Windows CREATE_NEW preserves the exclusive claim.
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _set_readonly(path: Path) -> None:
    # On Windows chmod(read-only) prevents normal temp-root cleanup and is not
    # an immutability boundary; all evidence is instead checked by its digest.
    if os.name != "nt":
        path.chmod(0o400)


def sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise SingleFullAdmissionError("pinned evidence file is missing or unsafe")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, value: dict[str, Any], *, create_new: bool = False) -> None:
    """Durably write JSON evidence without replacing a prior run."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    if create_new:
        if path.is_symlink() or path.parent.is_symlink():
            raise SingleFullAdmissionError("new evidence path is unsafe")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _nofollow_flag(), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        return
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _consume_once(path: Path, value: dict[str, Any]) -> None:
    """Durably claim a protocol child before dispatch; claims are never removed."""
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink():
        raise SingleFullAdmissionError("single Full consumption ledger path is unsafe")
    created_parent = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if created_parent:
        _fsync_directory(path.parent.parent)
    raw = (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise SingleFullAdmissionError("single Full consumption ledger path is unsafe")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _nofollow_flag(), 0o400)
    except FileExistsError as exc:
        raise SingleFullAdmissionError("approved child was already consumed; replay denied") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_directory(path.parent)
    except Exception:
        # A created claim intentionally remains a fence if writing or fsync
        # fails: never turn a possibly dispatched child into a retry.
        raise


def build_single_full_manifest(*, task: dict[str, Any], source_sha: str,
                               model: str, reasoning: str,
                               codex_version: str,
                               deadline_seconds: int = SINGLE_FULL_DEADLINE_SECONDS) -> dict[str, Any]:
    """Freeze one Full arm with an explicit 600- or 3600-second cap."""
    if type(deadline_seconds) is not int or deadline_seconds not in SUPPORTED_SINGLE_FULL_DEADLINES:
        raise SingleFullAdmissionError("single Full deadline must be exactly 600 or 3600 seconds")
    if not isinstance(task, dict) or not isinstance(task.get("task_id"), str):
        raise SingleFullAdmissionError("task identity is malformed")
    if (not isinstance(source_sha, str) or len(source_sha) != 40
            or any(c not in "0123456789abcdef" for c in source_sha)):
        raise SingleFullAdmissionError("source SHA must be a lowercase Git commit")
    if not all(isinstance(value, str) and value for value in (model, reasoning, codex_version)):
        raise SingleFullAdmissionError("model, reasoning and Codex version are required")
    for key in ("task_sha256", "instruction_sha256", "public_dev_image_id"):
        if not isinstance(task.get(key), str) or not task[key]:
            raise SingleFullAdmissionError(f"task {key} pin is missing")
    adapter = task.get("adapter")
    if not isinstance(adapter, dict) or not adapter.get("candidate_path"):
        raise SingleFullAdmissionError("public DEV candidate path is missing")
    pair = {
        "pair_id": f"single-{task['task_id']}",
        "task": dict(task),
        "arm_order": ["bananloop_full"],
        "arms": [{"system": "bananloop_full",
                  "deadline_seconds": deadline_seconds,
                  "usage_policy": "OBSERVE_ONLY"}],
    }
    manifest: dict[str, Any] = {
        "schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "kind": "SINGLE_FULL_DEV",
        "scope": "PUBLIC_DEV_ONLY",
        "candidate_source_sha": source_sha,
        "model": model,
        "reasoning": reasoning,
        "codex_version": codex_version,
        "tasks": [pair],
    }
    manifest["manifest_sha256"] = runner.canonical_sha(manifest)
    return manifest


def _exploration_goal_guidance(goal: str, task_id: str) -> str:
    """Add trusted task-specific evaluator constraints to the Explore prompt."""
    if task_id == "carps-star-discrepancy-subset-select":
        return goal + runner.carps_timeout_guidance()
    if task_id == "sketched-newton-cov-estimator":
        return goal + runner.sketched_newton_timeout_guidance()
    return goal


def _exploration_usage_unknown(report: dict[str, Any]) -> bool:
    """Whether the report proves token usage for every exploration request."""
    usage = report.get("usage")
    if (isinstance(usage, dict)
            and all(type(usage.get(key)) is int and usage[key] >= 0
                    for key in ("input_tokens", "output_tokens"))):
        return False
    history = report.get("request_history")
    if not isinstance(history, list) or not history:
        return report.get("live_model_called") is not False
    for item in history:
        if not isinstance(item, dict) or item.get("usage") == "UNKNOWN":
            return True
        event_usage = item.get("usage")
        if (not isinstance(event_usage, dict)
                or any(type(event_usage.get(key)) is not int or event_usage[key] < 0
                       for key in ("input_tokens", "output_tokens"))):
            return True
    return False


def _exploration_stage_seconds(deadline_budget: int, remaining_seconds: float) -> int:
    """Reserve part of a one-hour campaign for its separately approved Full."""
    if type(deadline_budget) is not int or deadline_budget not in SUPPORTED_SINGLE_FULL_DEADLINES:
        raise SingleFullAdmissionError("unsupported single Full deadline")
    reserve_for_full = 600 if deadline_budget == 3600 else 0
    cap = min(SINGLE_FULL_DEADLINE_SECONDS, deadline_budget - 10)
    seconds = int(min(cap, remaining_seconds - reserve_for_full))
    if seconds <= 0:
        raise SingleFullAdmissionError("insufficient campaign time remains for exploration and Full")
    return seconds


def _carps_review_args(checkout: Path, task_id: str, image_id: str,
                       audit_digest: str, projection_digest: str) -> list[str]:
    """Check the same tracked packet before Direct and before the Full claim."""
    from bananloop.local_content_review import (
        CARPS_REVIEW_PATH, CARPS_REVIEW_SHA256, parse_local_content_review,
        validate_local_content_review_binding,
    )

    path = checkout / CARPS_REVIEW_PATH
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(checkout.resolve()):
            raise ValueError("unsafe review path")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != CARPS_REVIEW_SHA256:
            raise ValueError("current local byte audit required")
        review = parse_local_content_review(raw)
        validate_local_content_review_binding(
            review, expected_task_id=task_id, expected_image_id=image_id,
            expected_audit_sha256=audit_digest, expected_aux_cache_review_sha256=projection_digest,
        )
    except (OSError, ValueError) as exc:
        raise SingleFullAdmissionError("CARPS local review missing or mismatched") from exc
    return ["--local-content-review-evidence", CARPS_REVIEW_PATH]


def _preflight_exploration_python(python_binary: str, candidate_checkout: Path) -> dict[str, str]:
    """Prove the selected interpreter can import the pinned checkout before claiming dispatch.

    Calling ``Path.resolve()`` on a venv's ``bin/python`` symlink drops the
    venv context on POSIX.  Probe the exact argv spelling supplied by the
    operator, and require the imported CLI to come from this clean checkout.
    This is an offline child process; it must run before the durable one-use
    exploration claim is created.
    """
    if not isinstance(python_binary, str) or not python_binary.strip():
        raise SingleFullAdmissionError("Full exploration Python executable is missing")
    probe = (
        # CARPS public DEV scoring loads its pinned public panel with NumPy in
        # the trusted host worker. Probe that dependency before any model arm
        # can start; the benchmark environment must provide it at runtime.
        "import json, pathlib, sys, pydantic, numpy, bananloop.cli; "
        "expected=(pathlib.Path.cwd()/'src/bananloop/cli.py').resolve(strict=True); "
        "observed=pathlib.Path(bananloop.cli.__file__).resolve(strict=True); "
        "assert observed == expected, f'CLI source is outside pinned checkout: {observed}'; "
        "expected_prefix=(pathlib.Path.cwd()/'.venv').resolve(strict=True); "
        "observed_prefix=pathlib.Path(sys.prefix).resolve(strict=True); "
        "assert observed_prefix == expected_prefix, "
        "f'Python environment is outside pinned checkout: {observed_prefix}'; "
        "print(json.dumps({'pydantic':pydantic.__version__,'numpy':numpy.__version__,'cli':str(observed),"
        "'python_prefix':str(observed_prefix)}))"
    )
    try:
        # Do not let an inherited PYTHONPATH make a stale or unrelated venv
        # appear to import the pinned checkout successfully.
        env = os.environ.copy()
        for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT"):
            env.pop(key, None)
        result = subprocess.run(
            [python_binary, "-c", probe], cwd=Path(candidate_checkout),
            capture_output=True, text=True, timeout=20, check=False, env=env,
        )
        evidence = json.loads(result.stdout.strip()) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise SingleFullAdmissionError(
            "Full exploration Python preflight failed before claim creation"
        ) from exc
    expected_cli = (Path(candidate_checkout) / "src/bananloop/cli.py").resolve(strict=False)
    expected_prefix = (Path(candidate_checkout) / ".venv").resolve(strict=False)
    if (result.returncode != 0 or not isinstance(evidence, dict)
            or evidence.get("cli") != str(expected_cli)
            or evidence.get("python_prefix") != str(expected_prefix)
            or not isinstance(evidence.get("pydantic"), str) or not evidence["pydantic"]
            or not isinstance(evidence.get("numpy"), str) or not evidence["numpy"]):
        detail = (result.stderr or result.stdout or "interpreter returned no import evidence").strip()
        raise SingleFullAdmissionError(
            f"Full exploration Python preflight rejected interpreter before claim creation: {detail[:500]}"
        )
    return {"executable": python_binary, "pydantic": evidence["pydantic"],
            "numpy": evidence["numpy"], "cli": evidence["cli"],
            "python_prefix": evidence["python_prefix"]}


def create_single_full_preflight(*, manifest_path: Path,
                                 expected_manifest_sha256: str,
                                 candidate_checkout: Path,
                                 runtime_root: Path,
                                 task_id: str,
                                 candidate_source_sha: str,
                                 output_path: Path,
                                 docker_binary: str = "docker") -> dict[str, Any]:
    """Run selected-task offline checks plus a constrained public image smoke.

    The diagnostic status from the general paired-series preflight is retained
    as nested evidence; only this selected-task function can issue the
    task-specific READY_SINGLE_FULL_DEV status.
    """
    manifest_path, output_path = Path(manifest_path), Path(output_path)
    checkout, runtime = Path(candidate_checkout), Path(runtime_root)
    if output_path.exists() or output_path.is_symlink():
        raise SingleFullAdmissionError("preflight output must be new")
    manifest = _read_object(manifest_path, "manifest")
    digest = runner.canonical_sha({key: value for key, value in manifest.items()
                                   if key != "manifest_sha256"})
    if (digest != expected_manifest_sha256 or manifest.get("manifest_sha256") != digest
            or manifest.get("candidate_source_sha") != candidate_source_sha
            or manifest.get("kind") != "SINGLE_FULL_DEV"):
        raise SingleFullAdmissionError("single Full manifest/source pins are invalid")
    entries = manifest.get("tasks")
    if not isinstance(entries, list) or len(entries) != 1:
        raise SingleFullAdmissionError("single Full preflight requires exactly one task")
    task = entries[0].get("task") if isinstance(entries[0], dict) else None
    if not isinstance(task, dict) or task.get("task_id") != task_id:
        raise SingleFullAdmissionError("selected task differs from the frozen single Full manifest")
    if checkout.is_symlink() or not checkout.is_dir() or runtime.is_symlink() or not runtime.is_dir():
        raise SingleFullAdmissionError("candidate checkout or runtime root is missing or unsafe")
    try:
        source_sha = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise SingleFullAdmissionError("candidate checkout source check failed") from exc
    if source_sha != candidate_source_sha or dirty:
        raise SingleFullAdmissionError("candidate checkout is not clean at the frozen source SHA")
    descriptor_path = runtime / f"{task_id}.json"
    if descriptor_path.is_symlink() or not descriptor_path.is_file():
        raise SingleFullAdmissionError("selected task runtime descriptor is missing or unsafe")
    descriptor = _read_object(descriptor_path, "runtime descriptor")
    if (descriptor.get("task_id") != task_id
            or descriptor.get("task_sha256") != task.get("task_sha256")
            or descriptor.get("instruction_sha256") != task.get("instruction_sha256")
            or descriptor.get("public_dev_image_id") != task.get("public_dev_image_id")):
        raise SingleFullAdmissionError("selected runtime descriptor differs from the manifest task pins")

    blockers = runner.validate_task_runtime_descriptors(runtime, [task])
    capacity = runner.host_capacity_report()
    resources = task.get("resources", {})
    if (capacity.get("logical_cpus", 0) < resources.get("cpus", 0)
            or capacity.get("available_memory_mb", 0) < resources.get("memory_mb", 0)
            or capacity.get("disk_free_bytes", 0) < resources.get("storage_mb", 0) * 1024 * 1024):
        blockers.append("host CPU, memory, or disk is below the public task resource pins")
    try:
        proc = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True,
                              timeout=10, check=True)
        current_pid, parent_pid = os.getpid(), os.getppid()
        active = []
        for line in proc.stdout.splitlines():
            fields = line.strip().split(maxsplit=1)
            if len(fields) != 2 or not fields[0].isdigit():
                continue
            if int(fields[0]) in {current_pid, parent_pid}:
                continue
            args = fields[1]
            if any(token in args for token in (
                    "benchmarks.autonomous_v01.production_series",
                    "benchmarks.autonomous_v01.full_arm_launch",
                    "benchmarks.autonomous_v01.live_e2e run", " harbor run")):
                active.append(args[:240])
        if active:
            blockers.append("another Full/Harbor benchmark operation is active")
    except (OSError, subprocess.SubprocessError):
        blockers.append("active benchmark operation inventory is unavailable")
    from .live_e2e import probe_codex
    codex_version = probe_codex()
    harbor_path = Path(runner.HARBOR_BINARY)
    harbor_version = runner.inspect_harbor(harbor_path)
    if not harbor_version:
        blockers.append("pinned Harbor executable is unavailable")
    image = task.get("public_dev_image")
    pinned_image_id = task.get("public_dev_image_id")
    observed_image_id = runner.inspect_docker_image(image, docker_binary=docker_binary)
    if observed_image_id != pinned_image_id:
        blockers.append("selected public DEV image ID differs from the frozen task pin")

    smoke_name = f"bananloop-single-full-preflight-{os.getpid()}-{int(time.time() * 1000)}"
    # Do not combine auto-remove with an outer subprocess timeout. Docker can
    # finish the container (exit 0) while its asynchronous AutoRemove path is
    # still removing it; the timed-out client then races a second `docker rm`
    # and leaves preflight unable to prove cleanup. Keep the named container
    # and remove it explicitly below, as the public scorer does.
    smoke_command = [docker_binary, "run", "--pull=never", "--name", smoke_name,
                     "--network", "none", "--read-only", "--memory=256m", "--cpus=1",
                     "--pids-limit=64", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m", "--entrypoint", "python",
                     image, "-c", "print('bananloop-single-full-sandbox-smoke')"]
    smoke_status = "BLOCKED"
    cleanup_status = "NOT_REQUIRED"
    cleanup_errors: list[str] = []
    cleanup_needed = False
    try:
        smoke = subprocess.run(smoke_command, capture_output=True, text=True,
                               timeout=45, check=False)
        cleanup_needed = True
        if (smoke.returncode == 0
                and "bananloop-single-full-sandbox-smoke" in smoke.stdout):
            smoke_status = "PASS"
        else:
            blockers.append("public DEV image failed the constrained Docker sandbox smoke")
    except subprocess.TimeoutExpired:
        blockers.append("public DEV image sandbox smoke timed out")
        cleanup_needed = True
    except OSError:
        blockers.append("Docker sandbox smoke could not start")
    if cleanup_needed:
        cleanup_status = "REQUESTED"
        try:
            try:
                cleanup = subprocess.run([docker_binary, "rm", "-f", smoke_name],
                                         capture_output=True, text=True, timeout=10, check=False)
                if cleanup.returncode != 0:
                    cleanup_errors.append("Docker removal returned a nonzero status")
            except (OSError, subprocess.TimeoutExpired):
                # The exact container may already be stopping after the smoke
                # deadline. Inspect it below and preserve UNKNOWN if its
                # absence cannot be confirmed.
                cleanup_errors.append("Docker removal request did not return before its deadline")
            absent = False
            saw_container = False
            verification_deadline = time.monotonic() + PREFLIGHT_CLEANUP_VERIFY_SECONDS
            while True:
                try:
                    remaining = subprocess.run([docker_binary, "inspect", smoke_name],
                                               capture_output=True, text=True,
                                               timeout=5, check=False)
                    absent = (remaining.returncode != 0 and
                              ("no such object" in remaining.stderr.lower()
                               or "no such container" in remaining.stderr.lower()))
                    if absent:
                        break
                    if remaining.returncode == 0:
                        saw_container = True
                    else:
                        cleanup_errors.append("Docker inspect could not prove the sandbox container absent")
                        break
                except (OSError, subprocess.TimeoutExpired):
                    cleanup_errors.append("Docker container inventory did not return before its deadline")
                remaining_window = verification_deadline - time.monotonic()
                if remaining_window <= 0:
                    break
                time.sleep(min(PREFLIGHT_CLEANUP_POLL_SECONDS, remaining_window))
            if saw_container and not absent:
                blockers.append("sandbox smoke left a named Docker container behind")
                cleanup_errors.append("named sandbox container remains after removal")
            cleanup_status = "CLEAN" if absent else "UNKNOWN"
        except (OSError, subprocess.SubprocessError):
            cleanup_status = "UNKNOWN"
            cleanup_errors.append("Docker cleanup failed before absence verification")
    if cleanup_status == "UNKNOWN":
        blockers.append("sandbox container cleanup could not be verified")
    generated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    report = {
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "PREP_BLOCKED" if blockers else "READY_SINGLE_FULL_DEV",
        "scope": "PUBLIC_DEV_ONLY_SINGLE_FULL",
        "manifest_sha256": digest,
        "candidate_source_sha": candidate_source_sha,
        "generated_at": generated_at,
        "task_id": task_id,
        "deadline_seconds": entries[0]["arms"][0]["deadline_seconds"],
        "runtime_descriptor_path": str(descriptor_path.resolve()),
        "runtime_descriptor_sha256": sha256_file(descriptor_path),
        "public_dev_image_id": observed_image_id,
        "sandbox_smoke": smoke_status,
        "sandbox_container_cleanup": {
            "status": cleanup_status,
            "container_name": smoke_name,
            "errors": cleanup_errors,
        },
        "codex_auth_status": "Logged in using ChatGPT",
        "codex_version": codex_version,
        "harbor_version": harbor_version,
        "capacity": capacity,
        "resource_pins": resources,
        "selected_task_runtime_blockers": runner.validate_task_runtime_descriptors(runtime, [task]),
        "blockers": list(dict.fromkeys(blockers)),
        "model_calls_started": False,
        "evaluator_calls_started": False,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.is_symlink() or output_path.parent.is_symlink():
        raise SingleFullAdmissionError("preflight output path is unsafe")
    fd = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _nofollow_flag(), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(report, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return report


def run_single_full_exploration(*, manifest_path: Path, preflight_path: Path,
                                expected_manifest_sha256: str,
                                candidate_checkout: Path,
                                runtime_root: Path,
                                task_id: str,
                                candidate_source_sha: str,
                                state_root: Path,
                                exploration_root: Path,
                                model: str,
                                python_binary: str,
                                deadline: ArmDeadline,
                                pair_review_binding: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the official v2 Researcher/verifier/auto-child stage once.

    The caller starts this stage only after task-specific preflight. Its
    durable claim is written before provider dispatch, and any missing result
    is UNKNOWN with no retry path.
    """
    from .arm_watchdog import run_arm_command
    from bananloop.evaluator_fixture import EvaluatorFixtureV1
    import base64

    manifest = _read_object(Path(manifest_path), "manifest")
    digest = runner.canonical_sha({key: value for key, value in manifest.items()
                                   if key != "manifest_sha256"})
    if (digest != expected_manifest_sha256 or manifest.get("manifest_sha256") != digest
            or manifest.get("kind") != "SINGLE_FULL_DEV"
            or manifest.get("candidate_source_sha") != candidate_source_sha):
        raise SingleFullAdmissionError("exploration manifest/source pins differ")
    entries = manifest.get("tasks")
    if not isinstance(entries, list) or len(entries) != 1:
        raise SingleFullAdmissionError("exploration supports exactly one task")
    task = entries[0]["task"]
    full_arms = entries[0].get("arms", [])
    deadline_budget = full_arms[0].get("deadline_seconds") if len(full_arms) == 1 else None
    if type(deadline_budget) is not int or deadline_budget not in SUPPORTED_SINGLE_FULL_DEADLINES:
        raise SingleFullAdmissionError("exploration manifest has no supported Full deadline")
    if task.get("task_id") != task_id or manifest.get("model") != model:
        raise SingleFullAdmissionError("exploration task/model differs from frozen manifest")
    checkout, runtime = Path(candidate_checkout), Path(runtime_root)
    if checkout.is_symlink() or runtime.is_symlink() or not checkout.is_dir() or not runtime.is_dir():
        raise SingleFullAdmissionError("exploration checkout/runtime is missing or unsafe")
    # Re-check the READY evidence at the provider boundary. The preflight was
    # created before this call, so its descriptor hash and clean source check
    # must be repeated immediately before dispatch rather than trusted from an
    # earlier step.
    pair = entries[0]
    launcher_arm_id = f"{pair.get('pair_id')}-bananloop_full"
    try:
        validate_single_arm_gate(
            manifest_path=Path(manifest_path), preflight_path=Path(preflight_path),
            candidate_checkout=checkout, expected_manifest_sha256=digest,
            task_id=task_id, candidate_source_sha=candidate_source_sha,
            arm_id=launcher_arm_id,
        )
    except ValueError as exc:
        raise SingleFullAdmissionError(
            "single Full exploration pre-dispatch gate rejected changed or stale pins"
        ) from exc
    if deadline.remaining() <= 0 or deadline.remaining() > deadline_budget:
        raise SingleFullAdmissionError("exploration deadline is expired or exceeds the manifest grant")
    descriptor_path = runtime / f"{task_id}.json"
    preflight = _read_object(Path(preflight_path), "preflight")
    try:
        pinned_descriptor_path = Path(preflight["runtime_descriptor_path"]).resolve(strict=True)
        supplied_descriptor_path = descriptor_path.resolve(strict=True)
    except (KeyError, OSError) as exc:
        raise SingleFullAdmissionError("exploration runtime descriptor pin is missing") from exc
    if (descriptor_path.is_symlink() or supplied_descriptor_path != pinned_descriptor_path
            or sha256_file(descriptor_path) != preflight.get("runtime_descriptor_sha256")):
        raise SingleFullAdmissionError(
            "exploration runtime root differs from the descriptor pinned by preflight"
        )
    descriptor = _read_object(descriptor_path, "runtime descriptor")
    if (descriptor.get("task_id") != task_id
            or descriptor.get("task_sha256") != task.get("task_sha256")
            or descriptor.get("instruction_sha256") != task.get("instruction_sha256")):
        raise SingleFullAdmissionError("exploration runtime task pins differ")
    source_task = Path(descriptor.get("source_task_root", ""))
    fixture_path = Path(descriptor.get("fixture_path", ""))
    if (source_task.is_symlink() or fixture_path.is_symlink()
            or not source_task.is_dir() or not fixture_path.is_file()):
        raise SingleFullAdmissionError("public task source or evaluator fixture is missing/unsafe")
    fixture = EvaluatorFixtureV1.load(fixture_path)
    if (fixture.content_digest() != descriptor.get("fixture_sha256")
            or any(tier.tier not in {"dev", "validation"} for tier in fixture.tiers)):
        raise SingleFullAdmissionError(
            "exploration evaluator fixture changed or is outside the public DEV/validation scope"
        )
    dev_tier = next((tier for tier in fixture.tiers if tier.tier == "dev"), None)
    if dev_tier is None:
        raise SingleFullAdmissionError("pinned evaluator fixture has no public DEV tier")
    dev_fixture = fixture.model_copy(update={"tiers": (dev_tier,)})
    dev_fixture_path = Path(exploration_root) / "benchmark-public-dev-fixture.json"
    if dev_fixture_path.exists() or dev_fixture_path.is_symlink():
        raise SingleFullAdmissionError("DEV fixture output already exists; replay is denied")
    dev_fixture_path.parent.mkdir(parents=True, exist_ok=True)
    with dev_fixture_path.open("xb") as stream:
        stream.write(dev_fixture.canonical_bytes())
        stream.flush()
        os.fsync(stream.fileno())
    _set_readonly(dev_fixture_path)
    bundle = base64.b64decode(dev_fixture.evaluator_bundle_base64, validate=True)
    instruction_path = f"benchmarks/autoresearchexam/public-task-material/selected/{task_id}/instruction.md"
    instruction = runner._read_pinned_tracked_instruction(
        checkout, candidate_source_sha, instruction_path, task["instruction_sha256"],
        timeout_seconds=min(10, max(0.1, deadline.remaining())),
    )
    del instruction
    candidate_path = task["adapter"]["candidate_path"]
    read_paths = sorted([candidate_path, instruction_path])
    # Keep one hour for the Full phase bounded by the same campaign epoch;
    # the protocol exploration itself remains a 600-second stage at most.
    remaining = _exploration_stage_seconds(deadline_budget, deadline.remaining())
    binding = {
        "schema": "bananloop-autonomous-v01-pivot-binding-v1",
        "manifest_sha256": digest,
        "task_id": task_id,
        "task_sha256": task["task_sha256"],
        "instruction_sha256": task["instruction_sha256"],
        "adapter_id": task["adapter"]["adapter_id"],
        "execution_backend_id": dev_fixture.execution_backend_id,
        "evaluator_fixture_sha256": dev_fixture.content_digest(),
        "evaluator_bundle_sha256": hashlib.sha256(bundle).hexdigest(),
        "candidate_path": candidate_path,
        "instruction_path": instruction_path,
        "public_output_path": task["adapter"]["public_output_path"],
        "public_dev_image_id": task["public_dev_image_id"],
        "metric_field": task["adapter"]["metric_field"],
        "metric_direction": task["adapter"]["direction"],
        "model": model,
        "permissions": {"read": read_paths, "write": [candidate_path], "network_access": False},
        "deadline_seconds": remaining,
    }
    if pair_review_binding is not None:
        expected_review_fields = {
            "schema", "pair_preflight_sha256", "audit_sha256",
            "review_material_sha256", "authority",
        }
        if (not isinstance(pair_review_binding, dict)
                or set(pair_review_binding) != expected_review_fields
                or pair_review_binding.get("schema") != "bananloop-carps-pair-review-binding-v1"
                or pair_review_binding.get("authority")
                    != "operator_generated_local_content_review_not_publisher_authenticated"
                or any(not isinstance(pair_review_binding.get(key), str)
                       or not re.fullmatch(r"[0-9a-f]{64}", pair_review_binding[key])
                       for key in ("pair_preflight_sha256", "audit_sha256", "review_material_sha256"))):
            raise SingleFullAdmissionError("pair image review binding is malformed or overclaims authority")
        binding["pair_image_review"] = pair_review_binding
        review_args = _carps_review_args(
            checkout, task_id, task["public_dev_image_id"], pair_review_binding["audit_sha256"],
            pair_review_binding["review_material_sha256"],
        )
    goal = (
        "BANANLOOP_BENCHMARK_BINDING_V1:"
        + json.dumps(binding, sort_keys=True, separators=(",", ":"))
        + "\nImprove only the pinned public DEV candidate by reading its public instruction. "
          "Use the approved public DEV evaluator and make a falsifiable, task-specific plan. "
          "Do not access other tasks or use non-DEV evaluation. The frozen metric is "
        + f"{task['adapter']['metric_id']} ({task['adapter']['metric_field']}, "
          f"{task['adapter']['direction']}, {task['adapter']['aggregation']})."
    )
    if pair_review_binding is not None:
        goal += (
            " Exact pair-preflight image review binding (operator-generated and not publisher-authenticated): "
            + json.dumps(pair_review_binding, sort_keys=True, separators=(",", ":"))
            + ". Independently inspect the corresponding complete `aux_cache_review_material` in "
              "Core's public_image_evidence, whose audit and evaluator bytes are digest-bound. "
              "Do not infer publisher identity from this local review. "
              "This is a local public DEV diagnostic, with the same digest-pinned "
              "image used for both systems. Publisher authentication is not established; "
              "assess the exact local image and evaluator evidence for that limited scope "
              "and report any remaining material uncertainty. Do not claim remote grader "
              "equivalence or treat the local review as a verifier approval."
        )
    goal = _exploration_goal_guidance(goal, task_id)
    state_root, exploration_root = Path(state_root), Path(exploration_root)
    claim = exploration_root / "exploration-dispatch-claim.json"
    if claim.exists() or claim.is_symlink():
        raise SingleFullAdmissionError("single Full exploration claim already consumed; retry denied")
    # Validate the exact interpreter spelling and pinned source import before
    # writing the consumed-before-dispatch claim. A broken venv is a preflight
    # rejection, not an ambiguous live attempt.
    python_preflight = _preflight_exploration_python(python_binary, checkout)
    python_preflight_path = exploration_root / "python-preflight.json"
    _write_json(python_preflight_path, {
        "schema": "bananloop-single-full-python-preflight-v1",
        "status": "READY_NO_DISPATCH",
        "python_binary": python_preflight["executable"],
        "pydantic_version": python_preflight["pydantic"],
        "pinned_cli_path": python_preflight["cli"],
        "candidate_source_sha": candidate_source_sha,
        "manifest_sha256": digest,
        "model_calls_started": False,
        "evaluator_calls_started": False,
    }, create_new=True)
    python_preflight_sha256 = sha256_file(python_preflight_path)
    if state_root.exists() or state_root.is_symlink():
        raise SingleFullAdmissionError("single Full protocol state root already exists; replay denied")
    exploration_root.mkdir(parents=True, exist_ok=True)
    claim_payload = {
        "schema": "bananloop-single-full-exploration-claim-v1",
        "manifest_sha256": digest, "task_id": task_id,
        "python_preflight_sha256": python_preflight_sha256,
        "deadline_epoch": deadline.epoch, "state": "CONSUMED_BEFORE_PROVIDER_DISPATCH_NO_REPLAY",
    }
    _consume_once(claim, claim_payload)
    request_id = f"single-full-{digest[:16]}-{int(time.time() * 1000)}"
    command = [
        python_binary, "-m", "bananloop.cli", "v2", "explore",
        "--repo", str(checkout.resolve(strict=True)), "--state-dir", str(state_root),
        "--request-id", request_id, "--goal", goal,
        "--read-path", candidate_path, "--read-path", instruction_path,
        "--optimization-write-path", candidate_path,
        "--benchmark-auto-pivot", "--benchmark-time-only",
        "--approve-time-only-unlimited-calls",
        "--evaluator-fixture", str(dev_fixture_path), "--model", model,
        "--deadline-seconds", str(remaining), "--task-deadline-epoch", str(deadline.epoch),
        "--timeout-seconds", "3600", "--approve-up-to-calls", "1",
    ]
    if pair_review_binding is not None:
        command.extend(review_args)
    _write_json(exploration_root / "exploration-command.json", {
        "command": command, "manifest_sha256": digest,
        "candidate_source_sha": candidate_source_sha, "task_id": task_id,
        "model": model, "deadline_epoch": deadline.epoch,
    }, create_new=True)
    process = run_arm_command(command, cwd=checkout, arm_root=exploration_root, deadline=deadline)
    try:
        report = runner.BananLoopFullBackend._read_json_object_from_output(
            exploration_root / "arm-worker.stdout",
        )
    except (OSError, ValueError, IndexError):
        unknown = {"status": "UNKNOWN", "worker": process,
                   "usage": "UNKNOWN", "automatic_replay": False,
                   "usage_unknown": True,
                   "reason": "exploration result missing after dispatch"}
        _write_json(exploration_root / "exploration-report.json", unknown, create_new=True)
        raise SingleFullAdmissionError("exploration outcome is UNKNOWN; no retry is permitted")
    record = {"schema": "bananloop-single-full-exploration-record-v1",
              "worker": process, "report": report,
              "request_history": report.get("request_history"),
              "usage": report.get("usage"),
              "usage_unknown": _exploration_usage_unknown(report),
              "automatic_replay": False}
    _write_json(exploration_root / "exploration-report.json", record, create_new=True)
    if process.get("status") != "COMPLETED" or report.get("status") != "BENCHMARK_AUTO_CHILD_CREATED":
        raise SingleFullAdmissionError("exploration did not complete with a new approved child")
    return report


def _read_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SingleFullAdmissionError(f"{label} is unreadable JSON") from exc
    if not isinstance(value, dict):
        raise SingleFullAdmissionError(f"{label} must be a JSON object")
    return value


def approval_binding_from_exploration(*, report: dict[str, Any],
                                      arm_id: str) -> dict[str, Any]:
    """Resolve one fresh non-replayed auto-child into verifier DB evidence.

    This accepts only the completed report from the official v2 Explore CLI;
    it never fabricates a receipt or retries a failed/unknown request.
    """
    if not isinstance(report, dict) or report.get("status") != "BENCHMARK_AUTO_CHILD_CREATED":
        raise SingleFullAdmissionError("official exploration did not create an approved Optimization child")
    if report.get("automatic_replay") is not False:
        raise SingleFullAdmissionError("automatic or unresolved exploration replay is forbidden")
    history = report.get("request_history")
    if (not isinstance(history, list) or not history
            or any(not isinstance(item, dict) for item in history)
            or any(item.get("usage") == "UNKNOWN" for item in history)):
        raise SingleFullAdmissionError("exploration request usage is missing or UNKNOWN")
    pivots = report.get("optimization_pivot")
    created = [item for item in pivots if isinstance(item, dict)
               and item.get("status") == "BENCHMARK_AUTO_CHILD_CREATED"] if isinstance(pivots, list) else []
    if (len(created) != 1 or created[0].get("child_replayed") is not False
            or not created[0].get("child_campaign_id")):
        raise SingleFullAdmissionError("exploration must create exactly one new, non-replayed child")
    pivot = created[0]
    state_dir = Path(str(report.get("state_dir", "")))
    source_db = state_dir / "campaign.sqlite3"
    campaign_id = report.get("campaign_id")
    if (not source_db.is_absolute() or state_dir.is_symlink() or source_db.is_symlink()
            or not source_db.is_file() or not isinstance(campaign_id, str)):
        raise SingleFullAdmissionError("exploration source campaign DB path is missing or unsafe")
    state_root = state_dir.parent.parent
    child_id = pivot["child_campaign_id"]
    child_db = state_root / "campaigns" / child_id / "campaign.sqlite3"
    registry_db = state_root / "campaign-registry.sqlite3"
    if child_db.is_symlink() or not child_db.is_file() or registry_db.is_symlink() or not registry_db.is_file():
        raise SingleFullAdmissionError("approved child database is missing or unsafe")
    approval_digest = pivot.get("protocol_approval_digest")
    if not isinstance(approval_digest, str) or len(approval_digest) != 64:
        raise SingleFullAdmissionError("exploration has no exact verifier approval digest")

    # The Explore process has exited. Flush only SQLite's committed WAL pages,
    # then pin immutable main-file bytes for the shared verifier.
    for database in (source_db, child_db, registry_db):
        try:
            with closing(sqlite3.connect(database, timeout=5)) as connection:
                result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if result and result[0] != 0:
                    raise SingleFullAdmissionError("campaign DB WAL checkpoint is still busy")
        except sqlite3.DatabaseError as exc:
            raise SingleFullAdmissionError("campaign DB could not be finalized safely") from exc
    try:
        uri = source_db.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT receipt_json FROM evaluator_verifier_receipts "
                "WHERE approval_digest=? AND decision='APPROVE'", (approval_digest,),
            ).fetchone()
            if row is None:
                raise SingleFullAdmissionError("durable independent-verifier APPROVE receipt is absent")
            receipt = json.loads(row["receipt_json"])
            campaign = connection.execute(
                "SELECT spec_hash FROM campaigns WHERE id=1",
            ).fetchone()
        child_uri = child_db.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(child_uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            child = connection.execute("SELECT spec_hash FROM campaigns WHERE id=1").fetchone()
    except SingleFullAdmissionError:
        raise
    except Exception as exc:
        raise SingleFullAdmissionError("durable verifier/child DB evidence cannot be read") from exc
    if not isinstance(receipt, dict) or campaign is None or child is None:
        raise SingleFullAdmissionError("verifier or child campaign identity is incomplete")
    if receipt.get("decision") != "APPROVE" or receipt.get("verifier_role_id") != "independent_verifier":
        raise SingleFullAdmissionError("receipt is not an independent verifier APPROVE")
    binding = {
        "source_campaign_db": str(source_db),
        "source_campaign_db_sha256": sha256_file(source_db),
        "approved_child_db": str(child_db),
        "approved_child_db_sha256": sha256_file(child_db),
        "campaign_registry_db": str(registry_db),
        "campaign_registry_sha256": sha256_file(registry_db),
        "campaign_id": campaign_id,
        "spec_hash": campaign["spec_hash"],
        "proposal_digest": receipt.get("proposal_digest"),
        "receipt_digest": receipt.get("receipt_digest"),
        "approval_digest": receipt.get("approval_digest"),
        "protocol_id": receipt.get("protocol_id"),
        "protocol_version": receipt.get("protocol_version"),
        "protocol_digest": receipt.get("protocol_digest"),
        "child_campaign_id": child_id,
        "child_spec_hash": child["spec_hash"],
        "evaluator_bundle_sha256": pivot.get("benchmark_binding", {}).get("evaluator_bundle_sha256"),
        "evaluator_fixture_sha256": pivot.get("benchmark_binding", {}).get("evaluator_fixture_sha256"),
        "role_registry_path": pivot.get("role_registry_path"),
    }
    if not isinstance(binding["role_registry_path"], str):
        raise SingleFullAdmissionError("approved child role registry path is missing")
    return binding


def authorize_single_full(*, manifest_path: Path, preflight_path: Path,
                          candidate_checkout: Path, runtime_root: Path,
                          expected_manifest_sha256: str, task_id: str,
                          candidate_source_sha: str, launcher_arm_id: str,
                          approval_binding: dict[str, Any],
                          deadline_epoch: float,
                          output_path: Path, max_preflight_age_seconds: int = 3600,
                          now: datetime | None = None) -> dict[str, Any]:
    """Verify live durable APPROVE and child proof, then freeze one-use input.

    ``approval_binding`` supplies only the locations and identifiers of the
    real persisted protocol records. Receipt, proposal, source, child, role,
    fixture and bundle are re-read by the shared strict admission verifier.
    """
    manifest_path, preflight_path = Path(manifest_path), Path(preflight_path)
    output_path = Path(output_path)
    if output_path.exists() or output_path.is_symlink():
        raise SingleFullAdmissionError("authorization output must be new")
    gate = validate_single_arm_gate(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout,
        expected_manifest_sha256=expected_manifest_sha256, task_id=task_id,
        candidate_source_sha=candidate_source_sha, arm_id=launcher_arm_id,
        max_preflight_age_seconds=max_preflight_age_seconds,
        now=(lambda: now) if now is not None else None,
    )
    manifest = _read_object(manifest_path, "manifest")
    full_arms = next((entry.get("arms", []) for entry in manifest.get("tasks", [])
                      if entry.get("task", {}).get("task_id") == task_id), [])
    deadline_budget = full_arms[0].get("deadline_seconds") if len(full_arms) == 1 else None
    if type(deadline_budget) is not int or deadline_budget not in SUPPORTED_SINGLE_FULL_DEADLINES:
        raise SingleFullAdmissionError("authorization manifest has no supported Full deadline")
    match = next(entry for entry in manifest["tasks"] if entry["task"]["task_id"] == task_id)
    task = match["task"]
    from .series_protocol_admission import _verify_full_approval

    task_arm_id = f"{task_id}--bananloop_full"
    proof = _verify_full_approval(
        approval_binding, arm_id=task_arm_id, task=task,
        source_sha=candidate_source_sha, manifest_sha256=expected_manifest_sha256,
        runtime_descriptor=_read_object(Path(runtime_root) / f"{task_id}.json", "runtime descriptor"),
    )
    if (proof.get("authority") != "DURABLE_VERIFIER_APPROVAL"
            or proof.get("source_snapshot_id") != candidate_source_sha
            or proof.get("evaluator_fixture_sha256") != approval_binding.get("evaluator_fixture_sha256")
            or proof.get("evaluator_bundle_sha256") != approval_binding.get("evaluator_bundle_sha256")):
        raise SingleFullAdmissionError("durable Full approval proof does not match the selected task")
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if (isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float))
            or not math.isfinite(float(deadline_epoch))
            or deadline_epoch <= now_utc.timestamp()
            or deadline_epoch > now_utc.timestamp() + deadline_budget + 1):
        raise SingleFullAdmissionError("single Full authorization exceeds the manifest's absolute deadline")
    authority = {key: proof[key] for key in (
        "authority", "campaign_id", "spec_hash", "proposal_digest", "receipt_digest",
        "approval_digest", "child_campaign_id", "child_spec_hash", "protocol_id",
        "protocol_version", "protocol_digest", "evaluator_bundle_sha256",
        "evaluator_fixture_sha256", "source_snapshot_id",
    )}
    authority.update({"task_id": task_id, "arm_id": task_arm_id})
    payload: dict[str, Any] = {
        "schema": "bananloop-single-full-authorization-v1",
        "scope": "SINGLE_FULL_DEV",
        "created_at": now_utc.isoformat().replace("+00:00", "Z"),
        "expires_at": proof["continuation"]["original_deadline_epoch"],
        "task_id": task_id,
        "launcher_arm_id": launcher_arm_id,
        "task_arm_id": task_arm_id,
        "manifest_sha256": expected_manifest_sha256,
        "manifest_file_sha256": sha256_file(manifest_path),
        "preflight_sha256": sha256_file(preflight_path),
        "candidate_source_sha": candidate_source_sha,
        "task_deadline_epoch": float(deadline_epoch),
        "deadline_seconds": deadline_budget,
        "gate": gate,
        "protocol_authority": authority,
        "approved_child_continuation": proof["continuation"],
    }
    payload["authorization_sha256"] = runner.canonical_sha(payload)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{output_path.name}.", dir=output_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, output_path)
        _set_readonly(output_path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return payload


def launch_authorized_single_full(*, authorization_path: Path,
                                  manifest_path: Path, preflight_path: Path,
                                  candidate_checkout: Path, runtime_root: Path,
                                  expected_manifest_sha256: str, task_id: str,
                                  candidate_source_sha: str, launcher_arm_id: str,
                                  model: str, harbor_binary: Path, python_binary: str,
                                  state_root: Path, arm_root: Path,
                                  deadline: ArmDeadline,
                                  candidate_path: Path,
                                  max_preflight_age_seconds: int = 3600) -> dict[str, Any]:
    """Atomically consume one authorization, then run one supervised Full arm.

    The exclusive claim is durable before dispatch; any lost result is UNKNOWN
    and cannot be replayed by calling this function again.
    """
    from .full_arm_launch import launch_full_arm

    authorization_path = Path(authorization_path)
    authorization = _read_object(authorization_path, "single Full authorization")
    manifest = _read_object(Path(manifest_path), "manifest")
    pair = next((entry for entry in manifest.get("tasks", [])
                 if entry.get("task", {}).get("task_id") == task_id), None)
    full_arms = pair.get("arms", []) if isinstance(pair, dict) else []
    deadline_budget = full_arms[0].get("deadline_seconds") if len(full_arms) == 1 else None
    if type(deadline_budget) is not int or deadline_budget not in SUPPORTED_SINGLE_FULL_DEADLINES:
        raise SingleFullAdmissionError("launch manifest has no supported Full deadline")
    digest = authorization.get("authorization_sha256")
    if (authorization.get("schema") != "bananloop-single-full-authorization-v1"
            or authorization.get("scope") != "SINGLE_FULL_DEV"
            or digest != runner.canonical_sha({key: value for key, value in authorization.items()
                                                if key != "authorization_sha256"})
            or authorization.get("manifest_sha256") != expected_manifest_sha256
            or authorization.get("task_id") != task_id
            or authorization.get("launcher_arm_id") != launcher_arm_id
            or authorization.get("task_arm_id") != f"{task_id}--bananloop_full"
            or authorization.get("candidate_source_sha") != candidate_source_sha
            or authorization.get("deadline_seconds") != deadline_budget
            or authorization.get("manifest_file_sha256") != sha256_file(Path(manifest_path))
            or authorization.get("preflight_sha256") != sha256_file(Path(preflight_path))):
        raise SingleFullAdmissionError("single Full authorization identity or pinned files changed")
    # Revalidate freshness, source and one-arm manifest immediately at launch.
    gate = validate_single_arm_gate(
        manifest_path=Path(manifest_path), preflight_path=Path(preflight_path),
        candidate_checkout=Path(candidate_checkout),
        expected_manifest_sha256=expected_manifest_sha256, task_id=task_id,
        candidate_source_sha=candidate_source_sha, arm_id=launcher_arm_id,
        max_preflight_age_seconds=max_preflight_age_seconds,
    )
    if gate != authorization.get("gate"):
        raise SingleFullAdmissionError("single Full launch gate differs from consumed authorization")
    continuation = authorization.get("approved_child_continuation")
    original_deadline = (continuation.get("original_deadline_epoch")
                         if isinstance(continuation, dict) else None)
    if (not isinstance(continuation, dict)
            or continuation.get("repo_path") != str(Path(candidate_checkout).resolve(strict=True))
            or continuation.get("state_root") != str(Path(state_root).resolve())
            or isinstance(deadline.epoch, bool) or not isinstance(deadline.epoch, (int, float))
            or isinstance(original_deadline, bool) or not isinstance(original_deadline, (int, float))
            or not math.isfinite(float(original_deadline))
            or deadline.epoch <= datetime.now(timezone.utc).timestamp()
            or deadline.epoch != authorization.get("task_deadline_epoch")
            or deadline.epoch > time.time() + deadline_budget + 1
            or deadline.epoch > original_deadline):
        raise SingleFullAdmissionError("single Full deadline/repository differs from approved child handoff")
    arm_root = Path(arm_root).absolute()
    child_id = continuation.get("child_campaign_id")
    if not isinstance(child_id, str) or not child_id:
        raise SingleFullAdmissionError("approved child identity is missing")
    state_root_path = Path(str(continuation["state_root"]))
    claim_dir = state_root_path / "single-full-consumption"
    claim_key = hashlib.sha256(child_id.encode("utf-8")).hexdigest()
    claim = claim_dir / f"{claim_key}.json"
    claim_payload = {
        "schema": "bananloop-single-full-dispatch-claim-v1",
        "authorization_sha256": digest,
        "manifest_sha256": expected_manifest_sha256,
        "task_id": task_id, "arm_id": launcher_arm_id,
        "child_campaign_id": child_id,
        "deadline_epoch": deadline.epoch,
        "state": "CONSUMED_BEFORE_DISPATCH_NO_REPLAY",
    }
    _consume_once(claim, claim_payload)
    manifest = _read_object(Path(manifest_path), "manifest")
    protocol = authorization["protocol_authority"]
    backend_config = {"backend_kwargs": {
        "initial_repo": str(Path(candidate_checkout).resolve(strict=True)),
        "base_sha": candidate_source_sha,
        "runtime_root": str(Path(runtime_root).resolve(strict=True)),
        "state_root": str(Path(state_root).resolve()),
        "model": model,
        "harbor_binary": str(Path(harbor_binary).resolve(strict=True)),
        "python_binary": python_binary,
        "protocol_authority": protocol,
        "approved_child_continuation": continuation,
        "single_full_claim": {"path": str(claim), "token": digest},
        "single_full_authorization": {
            "schema": "bananloop-single-full-authorization-v1",
            "scope": "SINGLE_FULL_DEV",
            "authorization_sha256": digest,
            "manifest_sha256": expected_manifest_sha256,
            "task_id": task_id,
            "arm_id": f"{task_id}--bananloop_full",
        },
    }}
    result = launch_full_arm(
        manifest_path=Path(manifest_path), preflight_path=Path(preflight_path),
        candidate_checkout=Path(candidate_checkout),
        expected_manifest_sha256=expected_manifest_sha256, task_id=task_id,
        candidate_source_sha=candidate_source_sha, arm_id=launcher_arm_id,
        backend_config=backend_config, arm_root=arm_root,
        candidate_path=Path(candidate_path), max_preflight_age_seconds=max_preflight_age_seconds,
        deadline=deadline,
    )
    receipt = {"schema": "bananloop-single-full-dispatch-receipt-v1",
              "authorization_sha256": digest, "result": result,
              "cleanup_status": result.get("cleanup_status", "UNKNOWN")}
    receipt["receipt_sha256"] = runner.canonical_sha(receipt)
    receipt_path = claim.with_name(f"{claim.stem}.receipt.json")
    fd, temporary = tempfile.mkstemp(prefix=f".{receipt_path.name}.", dir=receipt_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, receipt_path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return receipt
