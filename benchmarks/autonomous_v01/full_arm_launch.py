"""Gated, supervised production launcher for one manifest Full arm.

This module performs no model work at import time. Docker cleanup is limited to
projects derived from the worker's private Harbor jobs directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _read_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} must be readable JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _preserve_candidate(root: Path, candidate_path: str | Path | None) -> dict[str, Any]:
    if candidate_path is None:
        return {"status": "UNKNOWN", "files": []}
    source = Path(candidate_path)
    if source.is_symlink() or not source.is_file():
        return {"status": "MISSING_OUTPUT", "files": []}
    try:
        data = source.read_bytes()
        dest_dir = root / "final-artifacts"
        dest_dir.mkdir(mode=0o700, exist_ok=True)
        dest = dest_dir / source.name
        with dest.open("xb") as stream:
            stream.write(data)
        os.chmod(dest, 0o400)
    except OSError:
        return {"status": "UNKNOWN", "files": []}
    return {"status": "CAPTURED", "files": [{"path": source.name,
            "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}]}


def _deadline_outcome(worker: dict[str, Any], receipt: dict[str, Any], deadline: Any) -> str | None:
    """Identify a shared-deadline stop without inferring it from resource errors."""
    if worker.get("status") in {"TIMED_OUT", "TIMED_OUT_BEFORE_START"}:
        return "WATCHDOG_HARD_STOP"
    statuses = {receipt.get("status")}
    bridge = receipt.get("harbor_bridge_receipt")
    if isinstance(bridge, dict):
        statuses.add(bridge.get("bananloop_status"))
    if statuses & {"DEADLINE_REACHED", "DEADLINE_FINALIZED", "DEADLINE_NO_VERIFIED_CHAMPION",
                   "DEADLINE_EXCEEDED"} and deadline.remaining() <= 0:
        return "COOPERATIVE_DEADLINE"
    return None


def _preserve_worker_artifacts(arm_root: Path) -> None:
    """Keep worker output separate from the selected final-artifact archive."""
    artifact_dir = arm_root / "final-artifacts"
    preserved_dir = arm_root / "worker-final-artifacts"
    if artifact_dir.exists() or artifact_dir.is_symlink():
        if artifact_dir.is_symlink() or not artifact_dir.is_dir():
            raise ValueError("existing worker artifact archive is unsafe")
        if preserved_dir.exists() or preserved_dir.is_symlink():
            raise ValueError("worker artifact preservation destination already exists")
        os.replace(artifact_dir, preserved_dir)


def _capture_recovered_artifact(*, task: dict[str, Any], repo: Path,
                                arm_root: Path) -> dict[str, Any]:
    """Snapshot only the exact recovered Git tree in the selected artifact archive."""
    _preserve_worker_artifacts(arm_root)
    from .runner import CodexDirectBackend

    return CodexDirectBackend.snapshot_final_artifacts(
        task=task, repo=repo, arm_root=arm_root,
    )


def _worker_code(package_root: str) -> str:
    return ("import json,sys; sys.path.insert(0, " + repr(package_root) + "); "
            "from pathlib import Path; from benchmarks.autonomous_v01.full_arm_launch import _restore_backend_path_types; "
            "from benchmarks.autonomous_v01.full_arm_worker import run_full_arm; "
            "p=json.loads(Path(sys.argv[1]).read_text()); "
            "p['config']=_restore_backend_path_types(p['config']); "
            "run_full_arm(manifest=p['manifest'], task=p['task'], config=p['config'], "
            "arm_id=p['arm_id'], arm_root=Path(p['arm_root']), deadline_epoch=p['deadline_epoch'])")


def _restore_backend_path_types(config: dict[str, Any]) -> dict[str, Any]:
    """Restore pathlib arguments lost when backend config crosses JSON IPC."""
    from copy import deepcopy

    restored = deepcopy(config)
    kwargs = restored.get("backend_kwargs")
    if not isinstance(kwargs, dict):
        raise ValueError("backend_config.backend_kwargs must be an object")
    for key in ("initial_repo", "runtime_root", "state_root", "jobs_root", "harbor_binary"):
        if key in kwargs and kwargs[key] is not None:
            kwargs[key] = Path(kwargs[key])
    return restored


def launch_full_arm(*, manifest_path: Path, preflight_path: Path,
                    candidate_checkout: Path, expected_manifest_sha256: str,
                    task_id: str, candidate_source_sha: str, arm_id: str,
                    backend_config: dict[str, Any], arm_root: Path,
                    candidate_path: str | Path | None = None,
                    max_preflight_age_seconds: int = 3600,
                    deadline: Any = None) -> dict[str, Any]:
    """Run exactly one gated Full arm and durably record worker/cleanup state."""
    # Lazy imports keep importing this entry point offline and side-effect free.
    from .arm_watchdog import ARM_SECONDS, ArmDeadline, run_arm_command
    from .single_arm_gate import validate_single_arm_gate
    from .runner import canonical_sha

    gate = validate_single_arm_gate(manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, expected_manifest_sha256=expected_manifest_sha256,
        task_id=task_id, candidate_source_sha=candidate_source_sha, arm_id=arm_id,
        max_preflight_age_seconds=max_preflight_age_seconds)
    manifest = _read_object(Path(manifest_path), "manifest")
    matches = [e for e in manifest["tasks"] if e["task"]["task_id"] == task_id]
    if len(matches) != 1:
        raise ValueError("selected task is not unique")
    task = matches[0]["task"]
    if manifest.get("manifest_sha256") != canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"}):
        raise ValueError("manifest SHA changed after gate validation")
    if not isinstance(backend_config, dict) or not isinstance(backend_config.get("backend_kwargs"), dict):
        raise ValueError("backend_config.backend_kwargs must be an object")
    kwargs = backend_config["backend_kwargs"]
    checkout = Path(candidate_checkout).resolve(strict=True)
    try:
        configured_repo = Path(kwargs["initial_repo"]).expanduser().resolve(strict=True)
    except (KeyError, OSError, TypeError) as exc:
        raise ValueError("backend initial_repo must identify the gated candidate checkout") from exc
    if configured_repo != checkout:
        raise ValueError("backend initial_repo differs from candidate checkout")
    if kwargs.get("base_sha") != candidate_source_sha:
        raise ValueError("backend base_sha differs from candidate source SHA")
    if not isinstance(manifest.get("model"), str) or kwargs.get("model") != manifest["model"]:
        raise ValueError("backend model differs from the frozen manifest model")
    root = Path(arm_root).absolute()
    if root.exists() or root.is_symlink():
        raise ValueError("arm directory already exists; replay is fail closed")
    root.mkdir(parents=True, mode=0o700)
    jobs_root = root / "harbor-jobs"
    # Bind Harbor's writes to an isolated directory whose contents can be
    # associated with this one arm after the worker exits.
    config = json.loads(json.dumps(backend_config))
    config["backend_kwargs"]["jobs_root"] = str(jobs_root)
    config["backend_kwargs"]["manifest_sha256"] = expected_manifest_sha256
    deadline = deadline or ArmDeadline.start(ARM_SECONDS)
    identity = {"schema": "bananloop-autonomous-v01-full-launch-v1", "arm_id": arm_id,
                "task_id": task_id, "manifest_sha256": expected_manifest_sha256,
                "candidate_source_sha": candidate_source_sha, "deadline_epoch": deadline.epoch}
    _atomic_json(root / "started.json", identity)
    payload = {"manifest": manifest, "task": task, "config": config, "arm_id": arm_id,
               "arm_root": str(root), "deadline_epoch": deadline.epoch}
    payload_path = root / "worker-input.json"
    _atomic_json(payload_path, payload)
    package_root = str(Path(__file__).resolve().parents[2])
    command: Sequence[str] = [sys.executable, "-c", _worker_code(package_root), str(payload_path)]
    pending_base_exception: BaseException | None = None
    try:
        worker = run_arm_command(command, cwd=Path(candidate_checkout), arm_root=root, deadline=deadline)
    except BaseException as exc:
        # Persist UNKNOWN and perform bounded cleanup before propagating process
        # interrupts or other BaseException subclasses to the caller.
        if not isinstance(exc, Exception):
            pending_base_exception = exc
        worker = {"status": "INTERRUPTED", "returncode": None,
                  "error": type(exc).__name__, "deadline_epoch": deadline.epoch}

    result_path = root / "worker-result.json"
    try:
        receipt = (_read_object(result_path, "worker receipt")
                   if result_path.exists() and not result_path.is_symlink() else {})
        if receipt and (not isinstance(receipt.get("status"), str) or any(receipt.get(key) != value for key, value in {
            "arm_id": arm_id, "task_id": task_id, "manifest_sha256": expected_manifest_sha256,
            "deadline_epoch": deadline.epoch}.items())):
            raise ValueError("worker receipt identity differs from launch")
    except ValueError:
        receipt = {}
    deadline_outcome = _deadline_outcome(worker, receipt, deadline)
    bridge = receipt.get("harbor_bridge_receipt")
    drained = (worker.get("status") == "COMPLETED"
               and worker.get("creator_quiescence") == "PROVEN"
               and receipt.get("status") == "DEADLINE_DRAINING"
               and isinstance(bridge, dict)
               and bridge.get("bananloop_status") == "DEADLINE_DRAINING")
    deadline_recovery: dict[str, Any] | None = None
    partial: dict[str, Any] = {"status": "UNKNOWN", "files": []}
    if deadline_outcome is None and not drained:
        # The worker owns artifact capture. Re-copying its source into the same
        # exclusive destination can turn a valid CAPTURED receipt into UNKNOWN.
        worker_artifact = receipt.get("final_artifact") if receipt else None
        if isinstance(worker_artifact, dict) and worker_artifact.get("status") == "CAPTURED":
            partial = worker_artifact
        else:
            partial = _preserve_candidate(root, candidate_path)
    if worker.get("status") != "COMPLETED" or not receipt:
        result = {"status": "INTERRUPTED_UNKNOWN", "usage_unknown": True,
                  "failure_reason": worker.get("status", "worker receipt missing"),
                  "final_artifact": partial}
    else:
        result = dict(receipt)
        if not (isinstance(result.get("final_artifact"), dict)
                and result["final_artifact"].get("status") == "CAPTURED"):
            result["final_artifact"] = partial if candidate_path else result.get("final_artifact", {"status": "UNKNOWN", "files": []})
    # Cleanup only after worker process-group exit. UNKNOWN project derivation
    # authorizes no Docker calls; partial cleanup receipts remain visible.
    from .harbor_trial_projects import identify_trial_compose_projects
    from .harbor_cleanup import STOP_CLEANUP_SECONDS, TOTAL_CLEANUP_SECONDS, cleanup_arm_resources
    # A worker receipt with one of these backend terminal states proves it
    # returned before the Harbor run invocation. With its isolated jobs_root
    # absent, there are no Harbor side effects to clean and its outcome remains
    # authoritative.
    pre_harbor_statuses = {
        # Exploration can finish successfully while governance intentionally
        # leaves the result awaiting owner approval.  In that case the backend
        # returns before creating Harbor's isolated jobs root, so there is no
        # external trial inventory to inspect or clean.
        "READY_FOR_OWNER_APPROVAL",
        "FAILED_UNSAFE_WORKSPACE_ROOT", "FAILED_WORKSPACE_ALREADY_EXISTS",
        "TIMED_OUT_BEFORE_CLONE", "TIMED_OUT_DURING_CLONE",
        "FAILED_TO_CLONE_INITIAL_REPOSITORY", "TIMED_OUT_BEFORE_CHECKOUT",
        "TIMED_OUT_DURING_CHECKOUT", "FAILED_TO_PIN_INITIAL_REVISION",
        "FAILED_TASK_RUNTIME_DESCRIPTOR", "FAILED_TASK_RUNTIME_PIN",
        "FAILED_DEV_COMMAND_PIN", "FAILED_TASK_INSTRUCTION_PIN",
        "UNSAFE_RUNTIME_SYMLINK", "FAILED_TASK_SOURCE_PIN",
        "FAILED_EVALUATOR_FIXTURE_PIN", "FAILED_SAFE_OVERLAY_PIN",
        "FAILED_PROTOCOL_REVIEW_ATTESTATION_PIN", "FAILED_INSTRUCTION_PATH_COLLISION",
        "FAILED_INITIAL_CANDIDATE_MISSING", "FAILED_CANDIDATE_CHANGED_BY_INSTRUCTION_OVERLAY",
        "TIMED_OUT_DURING_INSTRUCTION_OVERLAY", "FAILED_TO_FREEZE_TASK_INSTRUCTION_OVERLAY",
        "FAILED_PUBLIC_DEV_TIER_MISSING", "EXPLORATION_REPORT_INVALID",
        "NO_OPTIMIZATION_CHILD", "PROTOCOL_REJECTED", "TIMED_OUT_DURING_PIVOT",
        "BENCHMARK_PIVOT_SCOPE_MISMATCH", "TIMED_OUT_DURING_HARBOR_PREPARATION",
        "CHILD_CONFIGURATION_FAILED",
    }
    no_harbor_started = (not jobs_root.exists() and not jobs_root.is_symlink() and (
        worker.get("status") in {"FAILED_TO_START", "TIMED_OUT_BEFORE_START"}
        or (bool(receipt) and receipt.get("status") in pre_harbor_statuses)))
    # Missing isolated job state is a clean no-op only with direct evidence
    # that this worker never reached the Harbor invocation.
    if no_harbor_started:
        inventory = {"status": "KNOWN", "projects": [], "configs_seen": 0,
                     "inventory_complete": True, "error": None}
    else:
        inventory = identify_trial_compose_projects(jobs_root)
    cleanup: dict[str, Any]
    creators_quiescent = worker.get("creator_quiescence") == "PROVEN"
    if not creators_quiescent:
        cleanup = {"status": "UNKNOWN", "arm_id": arm_id, "found": [],
                   "stopped": [], "removed": [],
                   "error": "Harbor/Compose creator process group is not proven quiescent; cleanup skipped"}
    elif no_harbor_started:
        cleanup = {"status": "CLEANED", "arm_id": arm_id, "found": [],
                   "stopped": [], "removed": [], "not_needed": True}
    else:
        # The Docker Compose project label is arm-scoped at task creation, so
        # cleanup works even when Harbor did not persist its final artifacts.
        # Convert the absolute arm deadline to the remaining 5-second stop
        # window so watchdog return latency cannot extend AC-02's limit.
        stop_limit = TOTAL_CLEANUP_SECONDS if drained else STOP_CLEANUP_SECONDS
        stop_budget = max(0.0, min(stop_limit, STOP_CLEANUP_SECONDS + deadline.remaining()))
        cleanup = cleanup_arm_resources(arm_id, creators_quiescent=True,
                                        stop_timeout=stop_budget,
                                        arm_deadline_epoch=deadline.epoch)
    cleanup_ok = cleanup.get("status") == "CLEANED"
    if drained:
        # No creator or research worker is left. Only the launcher waits,
        # so Harbor can release its containers before the original deadline.
        while (remaining := deadline.remaining()) > 0:
            time.sleep(min(remaining, 1.0))
        deadline_outcome = "COOPERATIVE_DEADLINE_DRAIN"
    if deadline_outcome is not None:
        result["deadline_outcome"] = "DEADLINE_REACHED"
        result["deadline_stop_source"] = deadline_outcome
        result["worker_result_status"] = result.get("status", "UNKNOWN")
        if not cleanup_ok:
            # A surviving or unaccounted container can still touch the campaign
            # workspace; keep the verified cleanup result separate and do not
            # claim a terminal selection.
            deadline_recovery = {
                "status": "NOT_ATTEMPTED", "reason": "CLEANUP_NOT_CONFIRMED",
            }
            result["final_artifact"] = {"status": "UNKNOWN", "files": []}
        else:
            from .champion_recovery import (
                ChampionRecoveryError, locate_campaign, materialize_snapshot, resolve_champion,
            )

            try:
                _preserve_worker_artifacts(root)
                configured_state_root = Path(kwargs["state_root"]).expanduser().absolute()
                if configured_state_root.is_symlink() or Path(arm_id).name != arm_id:
                    raise ChampionRecoveryError("arm campaign state root or ID is unsafe")
                continuation = (kwargs.get("approved_child_continuation")
                                or kwargs.get("series_protocol_continuation"))
                campaign_id = (continuation.get("child_campaign_id")
                               if isinstance(continuation, dict) else None)
                if (not isinstance(campaign_id, str)
                        or (result.get("child_campaign_id") is not None
                            and result.get("child_campaign_id") != campaign_id)):
                    raise ChampionRecoveryError(
                        "Full result does not bind the approved child campaign identity"
                    )
                child_root, campaign_id = locate_campaign(configured_state_root, campaign_id)
                diagnostics: dict[str, Any] = {}
                snapshot_id, outcome = resolve_champion(
                    child_root, campaign_id, diagnostics=diagnostics,
                )
                recovered_project = materialize_snapshot(
                    child_root, campaign_id, snapshot_id, root / "recovered-project",
                )
                recovered_artifact = _capture_recovered_artifact(
                    task=task, repo=recovered_project, arm_root=root,
                )
                if recovered_artifact.get("status") != "CAPTURED":
                    raise ValueError("durable deadline snapshot could not be archived")
                deadline_recovery = {
                    **diagnostics, "status": outcome, "campaign_id": campaign_id,
                    "materialized_path": str(recovered_project),
                    "final_artifact_status": recovered_artifact.get("status", "UNKNOWN"),
                    "snapshot_id": snapshot_id,
                }
                result["final_artifact"] = recovered_artifact
            except (ChampionRecoveryError, OSError, ValueError, subprocess.SubprocessError) as exc:
                deadline_recovery = {
                    "status": "RECOVERY_FAILED", "error_type": type(exc).__name__,
                    "error": str(exc) if isinstance(exc, ChampionRecoveryError) else None,
                }
                result["final_artifact"] = {"status": "UNKNOWN", "files": []}
        result["champion_recovery"] = deadline_recovery
        result["deadline_finalization"] = deadline_recovery["status"]
        if deadline_recovery["status"] in {"CHAMPION_RECOVERED", "NO_IMPROVEMENT"}:
            result["result_status"] = deadline_recovery["status"]
        elif deadline_recovery["status"] == "RECOVERY_FAILED":
            result["result_status"] = "RECOVERY_FAILED"
        else:
            result["result_status"] = "RECOVERY_NOT_ATTEMPTED"
        if (deadline_recovery["status"] in {"CHAMPION_RECOVERED", "NO_IMPROVEMENT"}
                and result.get("final_artifact", {}).get("status") == "CAPTURED"):
            selected_snapshot_id = deadline_recovery["snapshot_id"]
            result.update({
                "status": "DEADLINE_FINALIZED",
                "selected_snapshot_id": selected_snapshot_id,
                "selection_policy": "BEST_DURABLE_VERIFIED_CHAMPION_OR_BASELINE",
                "selection_source": "EXTERNAL_LAUNCHER_SQLITE_RECOVERY",
            })
            if deadline_recovery["status"] == "CHAMPION_RECOVERED":
                result["champion_snapshot_id"] = selected_snapshot_id
                result["final_artifact_source"] = "VERIFIED_CHAMPION"
            else:
                result["baseline_snapshot_id"] = selected_snapshot_id
                result["final_artifact_source"] = "BASELINE"
        elif deadline_recovery["status"] == "RECOVERY_FAILED":
            result["status"] = "DEADLINE_RECOVERY_FAILED"
    record = {**identity, "gate": gate, "worker": worker, "result": result,
              "harbor_inventory": inventory, "cleanup": cleanup,
              "cleanup_status": "CLEANED" if cleanup_ok else "UNKNOWN"}
    if deadline_outcome is not None:
        record["deadline_finalization"] = deadline_recovery
        record["champion_recovery"] = deadline_recovery
    _atomic_json(root / "result.json", record)
    if pending_base_exception is not None:
        raise pending_base_exception
    return record
