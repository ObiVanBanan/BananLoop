"""One-use, isolated continuation for a frozen arm left NOT_LAUNCHED.

This is deliberately not a series resume.  It snapshots and validates the
stopped batch, admits one exact untouched arm into a new output root, and never
updates the original series state, freeze, archive, or scoring barrier.
Authorization recorded here is an audit of user direction, not a cryptographic
identity signature.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import runner
from .arm_watchdog import ARM_SECONDS, ArmDeadline, run_arm_command
from .production_series import verify_archive_index
from .runner import UsageLedger

SCHEMA = "bananloop-autonomous-v01-isolated-arm-continuation-v1"
AUTH_SCHEMA = "bananloop-autonomous-v01-isolated-arm-authorization-v1"
AUTHORIZED_ARM_ID = "carps-star-discrepancy-subset-select--codex_direct"
TASK_ID = "carps-star-discrepancy-subset-select"


class ContinuationError(ValueError):
    """The isolated-arm continuation failed a binding or safety check."""


def _read(path: Path, label: str) -> dict[str, Any]:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ContinuationError(f"{label} is missing or unsafe")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContinuationError(f"{label} is unreadable JSON") from exc
    if not isinstance(value, dict):
        raise ContinuationError(f"{label} must be a JSON object")
    return value


def _sha(path: Path) -> str:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ContinuationError("pinned evidence file is missing or unsafe")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_new(path: Path, value: dict[str, Any], *, mode: int = 0o600) -> None:
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink():
        raise ContinuationError("new evidence path is unsafe")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise ContinuationError("one-use continuation evidence already exists") from exc


def _consume_global_once(*, parent_root: Path, manifest_sha256: str,
                         arm_id: str, claim: dict[str, Any]) -> tuple[Path, str]:
    """Consume the campaign/arm key outside caller-chosen run roots."""
    if arm_id != AUTHORIZED_ARM_ID:
        raise ContinuationError("global continuation ledger only admits the exact frozen target")
    # One stable registry beside the entire runs directory prevents a caller
    # from bypassing the one-use key by copying/renaming the parent campaign.
    ledger_root = Path(parent_root).resolve(strict=True).parent / (
        ".bananloop-autonomous-v01-continuation-ledger")
    _require_nonsymlink_ancestors(ledger_root)
    ledger_root.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(f"{manifest_sha256}\n{arm_id}".encode()).hexdigest()
    ledger_path = ledger_root / f"{key}.json"
    receipt = {"schema": "bananloop-autonomous-v01-isolated-arm-global-claim-v1",
               "key_sha256": key, "manifest_sha256": manifest_sha256,
               "target_arm_id": arm_id, **claim}
    _atomic_new(ledger_path, receipt)
    return ledger_path, _sha(ledger_path)


def _require_nonsymlink_ancestors(path: Path) -> None:
    for ancestor in (Path(path).absolute(), *Path(path).absolute().parents):
        if ancestor.is_symlink():
            raise ContinuationError("continuation path contains a symlink ancestor")


def bind_fresh_preflight(*, report_path: Path, manifest_path: Path,
                         output_path: Path, now: datetime | None = None) -> dict[str, Any]:
    """Bind fresh offline preflight output to the unchanged frozen manifest."""
    report = _read(Path(report_path), "offline preflight")
    manifest = _read(Path(manifest_path), "manifest")
    manifest_body = {key: value for key, value in manifest.items()
                     if key != "manifest_sha256"}
    digest = runner.canonical_sha(manifest_body)
    if (manifest.get("manifest_sha256") != digest
            or report.get("schema") != "bananloop-autonomous-v01-preflight-v1"
            or report.get("status") != "READY_NON_RPDI_DIAGNOSTIC"
            or report.get("blockers") != []
            or report.get("catalogue_sha256") != manifest.get("catalogue_sha256")
            or report.get("live_models_started") is not False
            or report.get("harbor_started") is not False
            or report.get("ai_judge_started") is not False):
        raise ContinuationError("fresh preflight is blocked or not bound to the frozen catalogue")
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    bound = {**report, "manifest_sha256": digest,
             "candidate_source_sha": manifest["candidate_source_sha"],
             "generated_at": stamp.isoformat().replace("+00:00", "Z"),
             "preflight_input_sha256": _sha(report_path),
             "scope": "ONE_ISOLATED_UNLAUNCHED_ARM_NO_SERIES_SCORING"}
    _atomic_new(Path(output_path), bound)
    return bound


def verify_stopped_batch(*, parent_root: Path, manifest_path: Path,
                         target_arm_id: str = AUTHORIZED_ARM_ID) -> dict[str, Any]:
    """Verify target is truly untouched while preserving the original UNKNOWN."""
    parent_root = Path(parent_root).resolve(strict=True)
    manifest = _read(Path(manifest_path), "manifest")
    digest = runner.canonical_sha({key: value for key, value in manifest.items()
                                   if key != "manifest_sha256"})
    if manifest.get("manifest_sha256") != digest:
        raise ContinuationError("frozen manifest digest is invalid")
    plan = manifest.get("dispatch_plan")
    if not isinstance(plan, dict) or plan.get("batch_count") != 8:
        raise ContinuationError("frozen 8x3 series plan is missing")
    first_batch = plan.get("batches", [])[0]
    expected_batch = ["budgeted-imputation-mcar50--bananloop_full",
                      "budgeted-imputation-mcar50--codex_direct",
                      AUTHORIZED_ARM_ID]
    if (target_arm_id != AUTHORIZED_ARM_ID
            or first_batch.get("batch_index") != 1
            or first_batch.get("arm_ids") != expected_batch
            or plan.get("ordered_arm_ids", [])[:3] != expected_batch):
        raise ContinuationError("only the exact frozen batch-1 third arm is eligible")

    archive = parent_root / "archive"
    results = parent_root / "results"
    if not verify_archive_index(archive):
        raise ContinuationError("parent archive index is invalid")
    archived_manifest = _read(archive / "experiment-manifest.json", "archived manifest")
    saved_manifest = _read(results / "experiment-manifest.json", "results manifest")
    if archived_manifest != manifest or saved_manifest != manifest:
        raise ContinuationError("parent manifest differs from the frozen source manifest")
    archived_state_path, results_state_path = archive / "series-state.json", results / "series-state.json"
    archived_state = _read(archived_state_path, "archived series state")
    results_state = _read(results_state_path, "results series state")
    if archived_state != results_state:
        raise ContinuationError("parent frozen archive and live results state differ")
    receipt = _read(archive / "dispatch-receipt.json", "batch dispatch receipt")
    if (receipt.get("schema") != "bananloop-autonomous-v01-batch-dispatch-v1"
            or receipt.get("batch_index") != 1
            or receipt.get("status") != "STOPPED_UNKNOWN"
            or receipt.get("planned_arms") != expected_batch
            or receipt.get("dispatched_arms") != 2
            or receipt.get("scoring_started") is not False
            or target_arm_id in receipt.get("dispatched_arm_ids", [])):
        raise ContinuationError("parent batch receipt does not prove a two-arm STOPPED_UNKNOWN batch")
    if receipt.get("batch_freeze", {}).get(target_arm_id) != {
            "result_sha256": None, "status": "NOT_LAUNCHED"}:
        raise ContinuationError("parent dispatch freeze does not mark the target NOT_LAUNCHED")
    target_state = results_state.get("arms", {}).get(target_arm_id)
    if (target_state != {"reason": "INTERRUPTED_UNKNOWN", "status": "NOT_LAUNCHED"}
            or (results / target_arm_id).exists() or (results / target_arm_id).is_symlink()
            or (archive / target_arm_id).exists() or (archive / target_arm_id).is_symlink()):
        raise ContinuationError("target arm has a prior launch/result path or non-NOT_LAUNCHED state")
    if receipt.get("protocol_handoff_sha256") is None:
        raise ContinuationError("parent consumed handoff provenance is missing")
    consumed_handoff = (parent_root / "series-state" / "series-protocol-handoffs"
                        / f"{receipt['protocol_handoff_sha256']}.json")
    handoff_use = _read(consumed_handoff, "consumed parent handoff")
    if (handoff_use.get("handoff_sha256") != receipt["protocol_handoff_sha256"]
            or handoff_use.get("batch_index") != 1):
        raise ContinuationError("parent one-use handoff consumption receipt is inconsistent")

    unknown_arm = "budgeted-imputation-mcar50--codex_direct"
    unknown_state = results_state.get("arms", {}).get(unknown_arm)
    unknown_result_path = results / unknown_arm / "result.json"
    archived_unknown_result_path = archive / unknown_arm / "result.json"
    if (not isinstance(unknown_state, dict)
            or unknown_state.get("status") != "INTERRUPTED_UNKNOWN"
            or unknown_state.get("usage_unknown") is not True
            or unknown_state.get("result_sha256") != _sha(unknown_result_path)
            or _sha(archived_unknown_result_path) != _sha(unknown_result_path)
            or receipt.get("batch_freeze", {}).get(unknown_arm, {}).get("result_sha256")
            != _sha(unknown_result_path)
            or not verify_archive_index(archive)):
        raise ContinuationError("original UNKNOWN evidence cannot be verified unchanged")
    unknown_result = _read(unknown_result_path, "original UNKNOWN result")
    if unknown_result.get("result", {}).get("status") != "INTERRUPTED_UNKNOWN":
        raise ContinuationError("original UNKNOWN result status differs from frozen state")

    batch_reservation_path = (parent_root / "series-state"
        / f"batch-{digest}-01.json")
    reservation = _read(batch_reservation_path, "consumed batch reservation")
    if reservation.get("status") != "RESERVED" or not reservation.get("launch_id"):
        raise ContinuationError("original batch reservation is missing or inconsistent")
    files = [archive / "SHA256SUMS.json", archive / "series-state.json",
             archive / "dispatch-receipt.json", results / "series-state.json",
             unknown_result_path, batch_reservation_path, consumed_handoff]
    return {
        "manifest_sha256": digest,
        "parent_root": str(parent_root),
        "target_arm_id": target_arm_id,
        "target_status": "NOT_LAUNCHED",
        "parent_batch_status": "STOPPED_UNKNOWN",
        "parent_scoring_started": False,
        "preserved_unknown_arm_id": unknown_arm,
        "preserved_unknown_status": "INTERRUPTED_UNKNOWN",
        "preserved_unknown_usage_unknown": True,
        "parent_archive_index_sha256": _sha(archive / "SHA256SUMS.json"),
        "parent_archive_dispatch_receipt_sha256": _sha(archive / "dispatch-receipt.json"),
        "parent_archive_state_sha256": _sha(archive / "series-state.json"),
        "parent_results_state_sha256": _sha(results / "series-state.json"),
        "preserved_unknown_result_sha256": _sha(unknown_result_path),
        "consumed_parent_handoff_sha256": _sha(consumed_handoff),
        "consumed_parent_batch_reservation_sha256": _sha(batch_reservation_path),
        "parent_evidence_files": {str(path.relative_to(parent_root)): _sha(path)
                                  for path in files},
    }


def _validate_authorization(auth: dict[str, Any], *, parent_evidence: dict[str, Any],
                            preflight_path: Path, harness_commit: str,
                            parent_root: Path, now: datetime) -> None:
    expected = {
        "schema": AUTH_SCHEMA,
        "authorization_provenance": "user authorization via current task instruction; audit only",
        "authorization_task_id": "task_3f854eb94861",
        "dispatch_id": "ctx_6e7b076306ac",
        "manifest_sha256": parent_evidence["manifest_sha256"],
        "parent_root": str(Path(parent_root).resolve(strict=True)),
        "parent_archive_index_sha256": parent_evidence["parent_archive_index_sha256"],
        "parent_dispatch_receipt_sha256": parent_evidence["parent_archive_dispatch_receipt_sha256"],
        "parent_results_state_sha256": parent_evidence["parent_results_state_sha256"],
        "preserved_unknown_result_sha256": parent_evidence["preserved_unknown_result_sha256"],
        "target_arm_id": AUTHORIZED_ARM_ID,
        "arm_count": 1,
        "deadline_seconds": ARM_SECONDS,
        "model": "gpt-6-luna",
        "reasoning": "medium",
        "usage_policy": "OBSERVE_ONLY",
        "estimated_spend": "UNKNOWN",
        "provider_enforced_spend_cap": "NONE_CONFIRMED",
        "series_scoring": "NOT_AUTHORIZED_BEFORE_GLOBAL_FREEZE",
        "repeat_unknown": False,
        "parent_history_mutation": False,
        "harness_commit": harness_commit,
        "preflight_sha256": _sha(preflight_path),
    }
    if (set(auth) != set(expected) | {"authorization_statement", "authorized_at", "expires_at"}
            or any(auth.get(key) != value for key, value in expected.items())):
        raise ContinuationError("one-arm authorization does not match exact current scope and pins")
    try:
        authorized_at = datetime.fromisoformat(auth["authorized_at"].replace("Z", "+00:00"))
        expires_at = datetime.fromisoformat(auth["expires_at"].replace("Z", "+00:00"))
    except (ValueError, TypeError, KeyError) as exc:
        raise ContinuationError("one-arm authorization timestamp is invalid") from exc
    current = now.astimezone(timezone.utc)
    if (authorized_at.tzinfo is None or expires_at.tzinfo is None
            or authorized_at > current or expires_at <= current
            or expires_at > authorized_at + timedelta(hours=1)):
        raise ContinuationError("one-arm authorization is expired or has an invalid validity window")
    statement = auth.get("authorization_statement")
    if not isinstance(statement, str) or not statement.strip():
        raise ContinuationError("one-arm authorization statement is missing")


def _bound_preflight(path: Path, manifest: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    preflight = _read(path, "bound preflight")
    try:
        generated = datetime.fromisoformat(preflight["generated_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError, TypeError) as exc:
        raise ContinuationError("bound preflight timestamp is invalid") from exc
    age = (now - generated.astimezone(timezone.utc)).total_seconds()
    if (preflight.get("manifest_sha256") != manifest.get("manifest_sha256")
            or preflight.get("candidate_source_sha") != manifest.get("candidate_source_sha")
            or preflight.get("status") != "READY_NON_RPDI_DIAGNOSTIC"
            or preflight.get("blockers") != []
            or preflight.get("scope") != "ONE_ISOLATED_UNLAUNCHED_ARM_NO_SERIES_SCORING"
            or age < 0 or age > 3600):
        raise ContinuationError("preflight is stale or not bound to this frozen manifest/source")
    return preflight


def _clean_checkout(path: Path, source_sha: str) -> Path:
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise ContinuationError("candidate checkout is missing or unsafe")
    head = subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(path), "status", "--porcelain",
                            "--untracked-files=all"], check=True, capture_output=True,
                          text=True).stdout.strip()
    if head != source_sha or dirty:
        raise ContinuationError("candidate checkout differs from the frozen source or is dirty")
    return path.resolve(strict=True)


def _clean_harness(source_root: Path, expected_commit: str) -> None:
    source_root = Path(source_root).resolve(strict=True)
    head = subprocess.run(["git", "-C", str(source_root), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(source_root), "status", "--porcelain",
                            "--untracked-files=all"], check=True, capture_output=True,
                          text=True).stdout.strip()
    if head != expected_commit or dirty:
        raise ContinuationError("launcher harness differs from its clean immutable commit pin")


def _host_quiescence(parent_root: Path, *, docker_binary: str = "docker") -> dict[str, Any]:
    """Block if the stopped campaign or its public CARPS task has live residue."""
    parent_root = str(Path(parent_root).resolve(strict=True))
    ancestors = {os.getpid()}
    cursor = os.getpid()
    while cursor > 1:
        try:
            fields = Path(f"/proc/{cursor}/stat").read_text().split()
            cursor = int(fields[3])
        except (OSError, ValueError, IndexError):
            break
        ancestors.add(cursor)
    matches = []
    proc = Path("/proc")
    if not proc.is_dir():
        raise ContinuationError("host process quiescence cannot be inspected")
    for path in proc.iterdir():
        if not path.name.isdigit() or int(path.name) in ancestors:
            continue
        try:
            argv = (path / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", errors="replace")
            cwd = str((path / "cwd").resolve(strict=True))
        except OSError:
            continue
        if (parent_root in argv or AUTHORIZED_ARM_ID in argv
                or "bananloop-carps-dev-" in argv
                or cwd == parent_root or cwd.startswith(parent_root + os.sep)):
            matches.append({"pid": int(path.name), "argv": argv[:512], "cwd": cwd})
    if matches:
        raise ContinuationError("conflicting campaign process prevents isolated continuation")
    try:
        docker = subprocess.run(
            [docker_binary, "ps", "-a", "--no-trunc", "--filter",
             "name=^/bananloop-carps-dev-", "--format", "{{.ID}} {{.Names}} {{.Status}}"],
            check=False, capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ContinuationError("Docker task-container quiescence could not be checked") from exc
    if docker.returncode != 0:
        raise ContinuationError("Docker task-container quiescence check failed")
    containers = [line for line in docker.stdout.splitlines() if line.strip()]
    if containers:
        raise ContinuationError("stale or active public CARPS containers prevent continuation")
    return {"process_matches": matches, "docker_query": [docker_binary, "ps", "-a",
            "--filter", "name=^/bananloop-carps-dev-"], "docker_containers": containers,
            "status": "QUIESCENT", "checked_at": datetime.now(timezone.utc).isoformat()}


def _verify_carps_cleanup(*, docker_binary: str = "docker",
                          wait_seconds: float = 20.0) -> dict[str, Any]:
    """Wait for the evaluator's --rm cleanup; never remove a possibly foreign container."""
    query = [docker_binary, "ps", "-a", "--no-trunc", "--filter",
             "name=^/bananloop-carps-dev-", "--format",
             "{{.ID}}|{{.Names}}|{{.Image}}|{{.Status}}"]
    deadline = time.monotonic() + max(0.0, wait_seconds)
    last_rows: list[str] = []
    while True:
        try:
            verify = subprocess.run(query, capture_output=True, text=True,
                                    check=False, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"status": "UNKNOWN", "error": type(exc).__name__,
                    "remaining": last_rows}
        if verify.returncode != 0:
            return {"status": "UNKNOWN", "error": "DOCKER_LIST_FAILED",
                    "remaining": verify.stdout.splitlines()}
        last_rows = [line for line in verify.stdout.splitlines() if line.strip()]
        if not last_rows:
            return {"status": "CLEANED", "cleanup_owner": "PINNED_PUBLIC_EVALUATOR_AUTO_RM",
                    "remaining": [], "verified_at": datetime.now(timezone.utc).isoformat()}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "UNKNOWN", "error": "TASK_CONTAINER_CLEANUP_UNPROVEN",
                    "remaining": last_rows}
        time.sleep(min(0.25, remaining))


def _cleanup_workspace(output_root: Path) -> str:
    """Remove only the mutable checkout root created beside the arm record."""
    workspace_root = Path(output_root) / ".workspaces"
    if workspace_root.is_symlink():
        return "UNKNOWN"
    if workspace_root.exists():
        try:
            shutil.rmtree(workspace_root)
        except OSError:
            return "UNKNOWN"
    return "CLEANED" if not workspace_root.exists() and not workspace_root.is_symlink() else "UNKNOWN"


def _worker(payload_path: Path) -> int:
    payload = _read(payload_path, "isolated direct worker payload")
    manifest = _read(Path(payload["manifest_path"]), "manifest")
    task = payload["task"]
    task_id, arm_id = payload["task_id"], payload["arm_id"]
    if task_id != TASK_ID or arm_id != AUTHORIZED_ARM_ID:
        raise ContinuationError("worker scope differs from the one authorized arm")
    descriptor = _read(Path(payload["runtime_root"]) / f"{task_id}.json", "runtime descriptor")
    backend = runner.CodexDirectBackend(
        codex_binary=payload["codex_binary"], model=manifest["model"],
        reasoning=manifest["reasoning"],
        task_instruction=Path(descriptor["source_task_root"]) / "instruction.md",
        dev_command=descriptor["dev_command"], initial_repo=Path(payload["candidate_checkout"]),
        base_sha=manifest["candidate_source_sha"], runtime_root=Path(payload["runtime_root"]),
        host_evaluator_binding=payload["host_evaluator_binding"],
    )
    usage = UsageLedger(Path(payload["arm_root"]) / "usage.sqlite3")
    result = backend.run(arm_id, task, Path(payload["arm_root"]),
                         float(payload["deadline_epoch"]), usage)
    runner._atomic_json(Path(payload["arm_root"]) / "worker-result.json",
                        {"schema": SCHEMA, "arm_id": arm_id, "task_id": task_id,
                         "result": result, "usage_summary": usage.summary()}, replace=False)
    return 0


def launch_isolated_continuation(*, parent_root: Path, manifest_path: Path,
                                 preflight_path: Path, authorization_path: Path,
                                 candidate_checkout: Path, runtime_root: Path,
                                 output_root: Path, codex_binary: str = "codex",
                                 harness_commit: str) -> dict[str, Any]:
    """Consume a fresh one-use grant, then run only the frozen third Direct arm."""
    if os.name != "posix":
        raise ContinuationError("whole-arm supervision requires POSIX")
    now = datetime.now(timezone.utc)
    manifest_path = Path(manifest_path)
    manifest = _read(manifest_path, "manifest")
    parent_evidence = verify_stopped_batch(parent_root=parent_root,
                                           manifest_path=manifest_path)
    preflight = _bound_preflight(Path(preflight_path), manifest, now=now)
    auth_path = Path(authorization_path)
    auth = _read(auth_path, "one-arm authorization")
    auth_stat = auth_path.stat(follow_symlinks=False)
    if (not stat.S_ISREG(auth_stat.st_mode) or auth_stat.st_nlink != 1
            or auth_stat.st_uid != os.getuid() or stat.S_IMODE(auth_stat.st_mode) != 0o600):
        raise ContinuationError("one-arm authorization must be owner-owned mode-0600 single-link file")
    _validate_authorization(auth, parent_evidence=parent_evidence,
                            preflight_path=Path(preflight_path), harness_commit=harness_commit,
                            parent_root=Path(parent_root), now=now)
    _clean_checkout(candidate_checkout, manifest["candidate_source_sha"])
    _clean_harness(Path(__file__).resolve().parents[2], harness_commit)
    quiescence = _host_quiescence(parent_root)
    runtime_root = Path(runtime_root)
    if runtime_root.is_symlink() or not runtime_root.is_dir():
        raise ContinuationError("runtime root is missing or unsafe")
    runtime_root = runtime_root.resolve(strict=True)
    task_pair = next((entry for entry in manifest["tasks"]
                      if entry.get("task", {}).get("task_id") == TASK_ID), None)
    if not isinstance(task_pair, dict):
        raise ContinuationError("authorized task is not in the frozen manifest")
    task = task_pair["task"]
    arm = next((entry for entry in task_pair["arms"]
                if entry.get("system") == "codex_direct"), None)
    if not isinstance(arm, dict) or arm.get("deadline_seconds") != ARM_SECONDS:
        raise ContinuationError("authorized direct arm deadline differs from the frozen manifest")
    blockers = runner.validate_task_runtime_descriptors(runtime_root, [task])
    if blockers:
        raise ContinuationError("task runtime pins failed validation: " + "; ".join(blockers))
    descriptor_path = runtime_root / f"{TASK_ID}.json"
    _read(descriptor_path, "runtime descriptor")
    descriptor_digest = _sha(descriptor_path)
    from .production_series import _validate_launcher_infrastructure
    from .series_authorization import sha256_file

    _validate_launcher_infrastructure(task=task, preflight=preflight,
                                      codex_binary=codex_binary,
                                      harbor_binary=Path(preflight["harbor_binary"]))
    _clean_checkout(candidate_checkout, manifest["candidate_source_sha"])
    _clean_harness(Path(__file__).resolve().parents[2], harness_commit)
    root = Path(output_root).absolute()
    _require_nonsymlink_ancestors(root)
    if root.exists() or root.is_symlink() or root.resolve(strict=False).is_relative_to(Path(parent_root).resolve()):
        raise ContinuationError("separate continuation output root must be new and outside parent campaign")
    root.mkdir(parents=True, mode=0o700)
    (root / "arm").mkdir(mode=0o700)
    arm_root = root / "arm"
    parent_before = parent_evidence["parent_evidence_files"]
    admission = {
        "schema": SCHEMA, "scope": "ONE_ISOLATED_UNLAUNCHED_ARM_NO_SERIES_SCORING",
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "manifest_sha256": manifest["manifest_sha256"],
        "preflight_sha256": sha256_file(Path(preflight_path)),
        "authorization_sha256": sha256_file(auth_path),
        "authorization_task_id": auth["authorization_task_id"],
        "dispatch_id": auth["dispatch_id"],
        "target_arm_id": AUTHORIZED_ARM_ID, "task_id": TASK_ID,
        "system": "codex_direct", "deadline_seconds": ARM_SECONDS,
        "model": manifest["model"], "reasoning": manifest["reasoning"],
        "usage_policy": "OBSERVE_ONLY", "estimated_spend": "UNKNOWN",
        "provider_enforced_spend_cap": "NONE_CONFIRMED",
        "parent_evidence": parent_before,
        "host_quiescence": quiescence,
        "runtime_descriptor_sha256": descriptor_digest,
        "candidate_source_sha": manifest["candidate_source_sha"],
        "harness_commit": harness_commit,
        "series_scoring": "NOT_AUTHORIZED_BEFORE_GLOBAL_FREEZE",
        "paired_comparability": "NONE_CLAIMED_UNTIL_GLOBAL_FREEZE_AND_PAIRED_SCORES",
        "history_mutation": False,
    }
    # Stage exact immutable inputs before consuming the new grant.
    for source, name in ((manifest_path, "manifest.json"),
                         (Path(preflight_path), "preflight.json"),
                         (auth_path, "authorization.json")):
        data = source.read_bytes()
        with (root / name).open("xb") as stream:
            stream.write(data)
        os.chmod(root / name, 0o400)
    consumption = {"schema": "bananloop-autonomous-v01-isolated-arm-consumption-v1",
                   "authorization_sha256": admission["authorization_sha256"],
                   "target_arm_id": AUTHORIZED_ARM_ID,
                   "consumed_at": now.isoformat().replace("+00:00", "Z"),
                   "one_use": True}
    # Revalidate durable parent state immediately before the global atomic
    # claim. The ordinary batch runner cannot resume a batch containing UNKNOWN.
    if verify_stopped_batch(parent_root=parent_root,
                            manifest_path=manifest_path) != parent_evidence:
        raise ContinuationError("parent stopped-batch evidence changed before one-use claim")
    quiescence = _host_quiescence(parent_root)
    admission["host_quiescence"] = quiescence
    # Admission bytes include the last quiescence observation and are frozen
    # before the single global claim is consumed.
    _atomic_new(root / "admission.json", admission)
    consumption["admission_sha256"] = _sha(root / "admission.json")
    global_claim_path, global_claim_sha256 = _consume_global_once(
        parent_root=Path(parent_root), manifest_sha256=manifest["manifest_sha256"],
        arm_id=AUTHORIZED_ARM_ID,
        claim={"authorization_sha256": consumption["authorization_sha256"],
               "admission_sha256": consumption["admission_sha256"],
               "output_root": str(root), "status": "CONSUMED_BEFORE_DISPATCH",
               "one_use": True})
    consumption["global_claim_path"] = str(global_claim_path)
    consumption["global_claim_sha256"] = global_claim_sha256
    _atomic_new(root / "consumed.json", consumption)
    deadline = ArmDeadline.start(ARM_SECONDS)
    started = {"schema": SCHEMA, "status": "STARTED",
               "target_arm_id": AUTHORIZED_ARM_ID, "task_id": TASK_ID,
               "deadline_epoch": deadline.epoch,
               "parent_unknown_repeated": False}
    _atomic_new(arm_root / "started.json", started)
    payload = {"manifest_path": str((root / "manifest.json").resolve()),
               "task_id": TASK_ID, "arm_id": AUTHORIZED_ARM_ID, "task": task,
               "runtime_root": str(runtime_root),
               "candidate_checkout": str(Path(candidate_checkout).resolve()),
               "arm_root": str(arm_root), "codex_binary": codex_binary,
               "deadline_epoch": deadline.epoch,
               "host_evaluator_binding": {
                   "manifest_sha256": manifest["manifest_sha256"],
                   "preflight_sha256": sha256_file(Path(preflight_path)),
                   "candidate_source_sha": manifest["candidate_source_sha"],
                   "runtime_descriptor_sha256": descriptor_digest,
               }}
    payload_path = root / "worker.json"
    _atomic_new(payload_path, payload)
    package_root = str(Path(__file__).resolve().parents[2])
    code = ("import sys; sys.path.insert(0, " + repr(package_root) + "); "
            "from benchmarks.autonomous_v01.isolated_arm_continuation import worker_main; "
            "raise SystemExit(worker_main())")
    command = [sys.executable, "-c", code, "--worker", str(payload_path)]
    worker_status = run_arm_command(command, cwd=Path(candidate_checkout),
                                    arm_root=arm_root, deadline=deadline)
    worker_result_path = arm_root / "worker-result.json"
    if worker_status.get("status") == "COMPLETED" and worker_result_path.is_file():
        worker_result = _read(worker_result_path, "worker result")
        result = worker_result.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            result = {"status": "INTERRUPTED_UNKNOWN", "usage_unknown": True,
                      "failure_reason": "MALFORMED_WORKER_RESULT"}
    else:
        result = {"status": "INTERRUPTED_UNKNOWN", "usage_unknown": True,
                  "failure_reason": worker_status.get("status", "WORKER_MISSING_RESULT")}
    container_cleanup = ({"status": "NOT_ATTEMPTED_PROCESS_GROUP_UNKNOWN", "remaining": []}
                         if worker_status.get("creator_quiescence") != "PROVEN"
                         else _verify_carps_cleanup())
    if worker_status.get("creator_quiescence") != "PROVEN":
        result = {**result, "status": "INTERRUPTED_UNKNOWN", "usage_unknown": True,
                  "cleanup_status": "UNKNOWN"}
    else:
        result = {**result, "creator_quiescence": "PROVEN"}
    if container_cleanup.get("status") != "CLEANED":
        result.update(status="INTERRUPTED_UNKNOWN", usage_unknown=True,
                      cleanup_status="UNKNOWN")
    # CodexDirectBackend places its mutable checkout at output_root/.workspaces,
    # a sibling of arm/, so cleanup must target that exact run-owned directory.
    workspace_cleanup = _cleanup_workspace(root)
    result["workspace_cleanup"] = workspace_cleanup
    if workspace_cleanup != "CLEANED":
        result.update(status="INTERRUPTED_UNKNOWN", usage_unknown=True)
    try:
        parent_after = verify_stopped_batch(parent_root=parent_root,
                                            manifest_path=manifest_path)
        history_unchanged = parent_after == parent_evidence
    except ContinuationError:
        parent_after = None
        history_unchanged = False
    if not history_unchanged:
        result.update(status="INTERRUPTED_UNKNOWN", usage_unknown=True,
                      history_integrity="UNKNOWN")
    try:
        quiescence_after = _host_quiescence(parent_root)
    except ContinuationError:
        quiescence_after = None
    if quiescence_after is None:
        result.update(status="INTERRUPTED_UNKNOWN", usage_unknown=True,
                      cleanup_status="UNKNOWN")
    final = {"schema": SCHEMA, "target_arm_id": AUTHORIZED_ARM_ID,
             "task_id": TASK_ID, "system": "codex_direct",
             "status": result["status"], "worker_status": worker_status,
             "result": result,
             "usage_summary": (worker_result.get("usage_summary")
                               if worker_status.get("status") == "COMPLETED"
                               and isinstance(worker_result, dict) else None),
             "admission_sha256": _sha(root / "admission.json"),
             "global_claim_path": str(global_claim_path),
             "global_claim_sha256": global_claim_sha256,
             "parent_unknown_result_sha256": parent_evidence["preserved_unknown_result_sha256"],
             "parent_evidence_after": parent_after,
             "parent_history_unchanged": history_unchanged,
             "parent_history_mutated": not history_unchanged,
             "host_quiescence_after": quiescence_after,
             "container_cleanup": container_cleanup,
             "scoring_performed": False,
             "paired_score": None,
             "workspace_cleanup": workspace_cleanup}
    _atomic_new(root / "result.json", final)
    os.chmod(payload_path, 0o400)
    return final


def worker_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=Path, required=True)
    args = parser.parse_args(argv)
    _worker(args.worker)
    return 0


def main(argv: list[str] | None = None) -> int:
    actual = list(sys.argv[1:] if argv is None else argv)
    if actual and actual[0] == "--worker":
        return worker_main(actual)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    bind = commands.add_parser("bind-preflight")
    bind.add_argument("--manifest", type=Path, required=True)
    bind.add_argument("--report", type=Path, required=True)
    bind.add_argument("--out", type=Path, required=True)
    launch = commands.add_parser("launch")
    launch.add_argument("--parent-root", type=Path, required=True)
    launch.add_argument("--manifest", type=Path, required=True)
    launch.add_argument("--preflight", type=Path, required=True)
    launch.add_argument("--authorization", type=Path, required=True)
    launch.add_argument("--candidate-checkout", type=Path, required=True)
    launch.add_argument("--runtime-root", type=Path, required=True)
    launch.add_argument("--output-root", type=Path, required=True)
    launch.add_argument("--codex-binary", default="codex")
    launch.add_argument("--harness-commit", required=True)
    args = parser.parse_args(actual)
    if args.command == "bind-preflight":
        report = bind_fresh_preflight(report_path=args.report,
                                      manifest_path=args.manifest,
                                      output_path=args.out)
        print(json.dumps(report, sort_keys=True, indent=2))
        return 0
    result = launch_isolated_continuation(
        parent_root=args.parent_root, manifest_path=args.manifest,
        preflight_path=args.preflight, authorization_path=args.authorization,
        candidate_checkout=args.candidate_checkout, runtime_root=args.runtime_root,
        output_root=args.output_root, codex_binary=args.codex_binary,
        harness_commit=args.harness_commit)
    print(json.dumps(result, sort_keys=True, indent=2))
    return 3 if result.get("status") == "INTERRUPTED_UNKNOWN" else 0


if __name__ == "__main__":
    raise SystemExit(main())
