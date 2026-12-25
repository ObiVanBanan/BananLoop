"""Offline-testable entry point for one BananLoop Full arm."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from . import runner


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _materialize_protocol_review_attestation(repo: Path, runtime_descriptor: dict[str, Any]) -> tuple[Path, int, int] | None:
    """Materialize the pinned review bytes after the outer clean-checkout gate."""
    attestation = runner._read_protocol_review_attestation(runtime_descriptor)
    if attestation is None:
        return None
    target = repo / ".benchmark-protocol-review-attestation.json"
    if target.is_symlink():
        raise ValueError("Full protocol review attestation path is unsafe")
    if target.exists():
        if not target.is_file() or target.read_bytes() != attestation:
            raise ValueError("Full protocol review attestation path collides with different content")
        return None
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError as exc:
        raise ValueError("Full protocol review attestation path changed during materialization") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(attestation)
            stream.flush()
            os.fsync(stream.fileno())
            identity = os.fstat(stream.fileno())
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    return target, identity.st_dev, identity.st_ino


def _materialize_local_content_review_evidence(
        repo: Path, runtime_descriptor: dict[str, Any]) -> tuple[Path, int, int] | None:
    """Materialize the separately typed local finding after its exact SHA check."""
    evidence = runner._read_local_content_review_evidence(runtime_descriptor)
    if evidence is None:
        return None
    target = repo / ".benchmark-local-content-review-evidence.json"
    if target.is_symlink():
        raise ValueError("Full local content review evidence path is unsafe")
    if target.exists():
        if not target.is_file() or target.read_bytes() != evidence:
            raise ValueError("Full local content review evidence path collides with different content")
        return None
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError as exc:
        raise ValueError("Full local content review evidence changed during materialization") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(evidence)
            stream.flush()
            os.fsync(stream.fileno())
            identity = os.fstat(stream.fileno())
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    return target, identity.st_dev, identity.st_ino


def _remove_materialized_protocol_review_attestation(
        materialized: tuple[Path, int, int] | None) -> None:
    if materialized is None:
        return
    path, device, inode = materialized
    current = path.lstat()
    if path.is_symlink() or current.st_dev != device or current.st_ino != inode:
        raise ValueError("Full protocol review attestation changed before cleanup")
    path.unlink()


def run_full_arm(*, manifest: dict[str, Any], task: dict[str, Any],
                 config: dict[str, Any], arm_id: str, arm_root: Path,
                 deadline_epoch: float) -> dict[str, Any]:
    """Run a single frozen Full arm and atomically persist its worker receipt.

    ``config`` contains ``backend_kwargs`` for BananLoopFullBackend and an
    optional ``usage_path`` (defaults to ``arm_root/observed-usage.sqlite3``).
    """
    if not isinstance(manifest, dict) or not isinstance(task, dict) or not isinstance(config, dict):
        raise ValueError("manifest, task, and config must be objects")
    digest = manifest.get("manifest_sha256")
    if digest != runner.canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"}):
        raise ValueError("manifest digest does not match its contents")
    if manifest.get("schema") != "bananloop-autonomous-v01-experiment-manifest-v1":
        raise ValueError("unsupported Full experiment manifest")
    entries = manifest.get("tasks")
    matches = [entry for entry in entries if isinstance(entry, dict)
               and entry.get("task", {}).get("task_id") == task.get("task_id")] if isinstance(entries, list) else []
    if len(matches) != 1 or matches[0].get("task") != task:
        raise ValueError("task identity/content does not match the frozen manifest")
    full_arms = [arm for arm in matches[0].get("arms", [])
                 if isinstance(arm, dict) and arm.get("system") == "bananloop_full"]
    single_full = manifest.get("kind") == "SINGLE_FULL_DEV"
    expected_deadline = (full_arms[0].get("deadline_seconds") if single_full
                         and len(full_arms) == 1 else runner.ARM_SECONDS)
    if single_full and expected_deadline not in {600, runner.ARM_SECONDS}:
        raise ValueError("single Full arm deadline must be exactly 600 or 3600 seconds")
    if len(full_arms) != 1 or full_arms[0].get("deadline_seconds") != expected_deadline:
        raise ValueError("manifest does not contain exactly one supported Full arm")
    if single_full and (len(entries) != 1 or len(matches[0].get("arms", [])) != 1):
        raise ValueError("single Full worker requires exactly one Full DEV arm")
    expected_arm_id = f"{matches[0].get('pair_id')}-bananloop_full"
    if not isinstance(arm_id, str) or arm_id != expected_arm_id:
        raise ValueError("arm_id does not match the selected manifest pair and Full system")
    if (isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float))
            or not math.isfinite(deadline_epoch)):
        raise ValueError("inherited deadline must be a finite epoch timestamp")
    if deadline_epoch > time.time() + expected_deadline + 1:
        raise ValueError("inherited deadline exceeds the manifest arm budget")
    # If launched under single_arm supervision, verify the serialized epoch,
    # watchdog process group, and inherited monotonic deadline before backend setup.
    runner.inherited_arm_deadline(float(deadline_epoch))
    backend_kwargs = config.get("backend_kwargs")
    if not isinstance(backend_kwargs, dict):
        raise ValueError("config.backend_kwargs must be an object")
    backend_kwargs = dict(backend_kwargs)
    if "manifest_sha256" in backend_kwargs and backend_kwargs["manifest_sha256"] != digest:
        raise ValueError("backend manifest identity differs from the frozen manifest")
    if single_full:
        scope = backend_kwargs.get("single_full_authorization")
        if (not isinstance(scope, dict)
                or scope.get("schema") != "bananloop-single-full-authorization-v1"
                or scope.get("scope") != "SINGLE_FULL_DEV"
                or scope.get("manifest_sha256") != digest
                or scope.get("task_id") != task.get("task_id")
                or scope.get("arm_id") != f"{task.get('task_id')}--bananloop_full"):
            raise ValueError("Full worker requires exact single Full DEV authorization scope")
        protocol_requirement = backend_kwargs.get("protocol_authority")
        continuation = backend_kwargs.get("approved_child_continuation")
    else:
        protocol_requirement = backend_kwargs.get("series_protocol_requirement")
        continuation = backend_kwargs.get("series_protocol_continuation")
    if (not isinstance(protocol_requirement, dict)
            or protocol_requirement.get("authority") != "DURABLE_VERIFIER_APPROVAL"
            or protocol_requirement.get("task_id") != task.get("task_id")
            or protocol_requirement.get("arm_id") != f"{task.get('task_id')}--bananloop_full"
            or protocol_requirement.get("source_snapshot_id") != backend_kwargs.get("base_sha")
            or not isinstance(protocol_requirement.get("protocol_id"), str)
            or type(protocol_requirement.get("protocol_version")) is not int
            or any(not isinstance(protocol_requirement.get(key), str)
                   or len(protocol_requirement[key]) != 64
                   or any(char not in "0123456789abcdef" for char in protocol_requirement[key])
                   for key in ("protocol_digest", "approval_digest", "evaluator_bundle_sha256",
                               "evaluator_fixture_sha256"))):
        raise ValueError("Full worker requires an exact per-arm durable protocol authority")
    if (not isinstance(continuation, dict)
            or continuation.get("continuation_sha256") != runner.canonical_sha(
                {key: value for key, value in continuation.items()
                 if key != "continuation_sha256"})
            or continuation.get("approval_digest") != protocol_requirement.get("approval_digest")
            or Path(str(continuation.get("repo_path", ""))).resolve()
               != Path(backend_kwargs.get("initial_repo", "")).expanduser().resolve()
            or Path(str(continuation.get("state_root", ""))).resolve()
               != Path(backend_kwargs.get("state_root", "")).expanduser().resolve()):
        raise ValueError("Full worker requires the immutable exact-approved child continuation")
    if single_full:
        claim = backend_kwargs.get("single_full_claim")
        if (not isinstance(claim, dict)
                or not isinstance(claim.get("path"), str)
                or claim.get("token") != scope.get("authorization_sha256")
                or not re.fullmatch(r"[0-9a-f]{64}", str(claim.get("token", "")))
                or continuation.get("child_campaign_id") is None):
            raise ValueError("single Full worker requires the child-keyed consumption claim")
        # Re-read the authoritative source and child DB snapshots at the
        # worker boundary. A digest-shaped object is not proof of an
        # independent verifier decision.
        from .series_protocol_admission import _verify_full_approval
        runtime_root_input = Path(backend_kwargs["runtime_root"]).expanduser()
        runtime_path_input = runtime_root_input / f"{task['task_id']}.json"
        if (runtime_root_input.is_symlink() or runtime_path_input.is_symlink()
                or not runtime_root_input.is_dir() or not runtime_path_input.is_file()):
            raise ValueError("single Full DEV runtime descriptor is missing or unsafe")
        runtime_descriptor = runner.read_json(runtime_path_input)
        binding = {
            "source_campaign_db": continuation.get("source_campaign_db"),
            "source_campaign_db_sha256": continuation.get("source_campaign_db_sha256"),
            "approved_child_db": continuation.get("child_campaign_db"),
            "approved_child_db_sha256": continuation.get("child_campaign_db_sha256"),
            "campaign_registry_db": continuation.get("campaign_registry_db"),
            "campaign_registry_sha256": continuation.get("campaign_registry_sha256"),
            "campaign_id": protocol_requirement.get("campaign_id"),
            "spec_hash": protocol_requirement.get("spec_hash"),
            "proposal_digest": protocol_requirement.get("proposal_digest"),
            "receipt_digest": protocol_requirement.get("receipt_digest"),
            "approval_digest": protocol_requirement.get("approval_digest"),
            "protocol_id": protocol_requirement.get("protocol_id"),
            "protocol_version": protocol_requirement.get("protocol_version"),
            "protocol_digest": protocol_requirement.get("protocol_digest"),
            "child_campaign_id": protocol_requirement.get("child_campaign_id"),
            "child_spec_hash": protocol_requirement.get("child_spec_hash"),
            "evaluator_bundle_sha256": protocol_requirement.get("evaluator_bundle_sha256"),
            "evaluator_fixture_sha256": protocol_requirement.get("evaluator_fixture_sha256"),
            "role_registry_path": continuation.get("role_registry_path"),
        }
        try:
            proof = _verify_full_approval(
                binding, arm_id=f"{task['task_id']}--bananloop_full", task=task,
                source_sha=backend_kwargs["base_sha"], manifest_sha256=digest,
                runtime_descriptor=runtime_descriptor,
            )
        except Exception as exc:
            raise ValueError("single Full DEV verifier authority revalidation failed") from exc
        required_proof_fields = (
            "campaign_id", "spec_hash", "proposal_digest", "receipt_digest", "approval_digest",
            "child_campaign_id", "child_spec_hash", "protocol_id", "protocol_version",
            "protocol_digest", "evaluator_bundle_sha256", "evaluator_fixture_sha256",
        )
        if (any(proof.get(key) != protocol_requirement.get(key) for key in required_proof_fields)
                or proof.get("continuation") != continuation):
            raise ValueError("single Full DEV authority differs from durable verifier proof")
    backend_kwargs["manifest_sha256"] = digest
    if single_full:
        backend_kwargs["series_protocol_requirement"] = protocol_requirement
        backend_kwargs["series_protocol_continuation"] = continuation
        backend_kwargs["continuation_instruction_mode"] = "TRACKED_COMMIT"
        backend_kwargs.pop("protocol_authority", None)
        backend_kwargs.pop("approved_child_continuation", None)
        backend_kwargs.pop("single_full_authorization", None)
    root = Path(arm_root).absolute()
    root.mkdir(parents=True, exist_ok=True)
    result_path = root / "worker-result.json"
    if result_path.is_symlink():
        raise ValueError("worker result path must not be a symlink")
    usage_path = Path(config.get("usage_path", root / "observed-usage.sqlite3"))
    backend = runner.BananLoopFullBackend(**backend_kwargs)
    ledger = runner.UsageLedger(usage_path)
    materialized_attestation = None
    runtime_root = Path(backend_kwargs["runtime_root"]).expanduser()
    runtime_descriptor_path = runtime_root / f"{task['task_id']}.json"
    if runtime_descriptor_path.is_symlink() or not runtime_descriptor_path.is_file():
        raise ValueError("Full worker runtime descriptor is missing or unsafe")
    runtime_descriptor = runner.read_json(runtime_descriptor_path)
    materialized_attestation = _materialize_protocol_review_attestation(
        Path(backend_kwargs["initial_repo"]).expanduser(), runtime_descriptor,
    )
    try:
        materialized_local_review = _materialize_local_content_review_evidence(
            Path(backend_kwargs["initial_repo"]).expanduser(), runtime_descriptor,
        )
        try:
            result = backend.run(arm_id, task, root, float(deadline_epoch), ledger)
        finally:
            _remove_materialized_protocol_review_attestation(materialized_local_review)
    finally:
        _remove_materialized_protocol_review_attestation(materialized_attestation)
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        raise ValueError("Full backend returned an invalid result")
    # single_arm consumes worker-result.json as a result object and requires
    # top-level status/final_artifact fields. Keep those fields at top level.
    record = {
        **result,
        "schema": "bananloop-autonomous-v01-full-worker-result-v1",
        "arm_id": arm_id,
        "task_id": task["task_id"],
        "manifest_sha256": digest,
        "deadline_epoch": float(deadline_epoch),
        "usage": ledger.summary(),
    }
    _atomic_json(result_path, record)
    return record
