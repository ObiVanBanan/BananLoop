"""One-use, fail-closed launcher for a separately admitted diagnostic pair.

This is deliberately narrower than the 24-arm series runner.  The launcher
does not manufacture approvals: ``dispatch_arm`` must call the normal Direct
backend or the approved Full continuation.  In production the Full callback
owns its normal Explore/approval/continuation sequence.  The state machine
provides the pair-wide one-use fence, serial dispatch, terminal receipts,
freeze-before-score barrier and stop-on-UNKNOWN rule; the same path is used by
offline fake-provider integration tests.
"""
from __future__ import annotations

import hashlib
import base64
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import pair_diagnostic_admission as admission_contract
from .paired_scoring import score_frozen_pair
from .runner import HARBOR_BINARY, UsageLedger, canonical_sha

UNKNOWN = {"UNKNOWN", "INTERRUPTED_UNKNOWN", "DISPATCH_UNKNOWN", "STOPPED_UNKNOWN",
           "INDETERMINATE"}
NONTERMINAL = {"RUNNING", "PENDING", "READY", "STARTED", "QUEUED", "LEASED",
               "DISPATCHED", "IN_PROGRESS"}
PRE_DISPATCH_REJECTED = "PRE_DISPATCH_REJECTED"
POST_DISPATCH_REJECTED = "POST_DISPATCH_REJECTED"
SECRET = re.compile(rb"(?:sk-[A-Za-z0-9]{32,}|gh[pousr]_[A-Za-z0-9]{30,}|"
                     rb"(?i:OPENAI_API_KEY|AZURE_OPENAI_API_KEY|ANTHROPIC_API_KEY)\s*[:=]\s*\S+|"
                     rb"(?i:authorization\s*:\s*bearer\s+)\S+)")

class PairLaunchError(ValueError):
    """The admitted pair cannot safely be launched or scored."""


def _reviewed_aux_cache(audit: dict[str, Any]) -> bool:
    """Match only the locally inspected Debian 12 amd64 exports (see BL-043 review).

    validate_audit recomputes the digest. Recompute here too so no detached
    digest or changed padding can inherit the review.
    """
    from benchmarks.autoresearchexam.image_layer_audit import build_aux_cache_review_material
    return build_aux_cache_review_material(audit) is not None


def _read_bound_image_layer_audit(runtime_descriptor_path: Path) -> dict[str, Any]:
    """Read the complete operator content audit from the fixture bound to runtime.

    This verifies scope and byte transport only; the audit is not publisher
    authentication and the durable Full verifier remains the decision-maker.
    """
    try:
        runtime, _runtime_raw = _read(Path(runtime_descriptor_path))
        fixture_path = Path(str(runtime.get("fixture_path", "")))
        fixture_raw = _read(fixture_path)[1]
        from bananloop.evaluator_fixture import EvaluatorFixtureV1
        fixture = EvaluatorFixtureV1.model_validate_json(fixture_raw)
        if fixture.content_digest() != runtime.get("fixture_sha256"):
            raise ValueError
        bundle = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            if archive.testzip() is not None:
                raise ValueError
            names = archive.namelist()
            if len(names) != len(set(names)) or "public-image-layer-content-audit.json.gz" not in names:
                raise ValueError
            compressed = archive.read("public-image-layer-content-audit.json.gz")
            if len(compressed) > 5_000_000:
                raise ValueError
            raw = gzip.decompress(compressed)
            if len(raw) > 32_000_000:
                raise ValueError
            audit = json.loads(raw)
            backend = json.loads(archive.read("are-public-carps-backend.json"))
            comparison_raw = archive.read("public-image-comparison.json")
            build_raw = archive.read("public-image-build-evidence.json")
            comparison = json.loads(comparison_raw)
            comparison_pinned_id = comparison.get("pinned_image", {}).get(
                "docker_image_id" if comparison.get("schema") == "bananloop-public-image-rebuild-comparison-v2" else "id")
            if (comparison.get("schema") not in {
                        "bananloop-public-image-rebuild-comparison-v1",
                        "bananloop-public-image-rebuild-comparison-v2"}
                    or comparison.get("build_evidence_sha256") != hashlib.sha256(build_raw).hexdigest()
                    or comparison_pinned_id != admission_contract.IMAGE_ID):
                raise ValueError
        from benchmarks.autoresearchexam.image_layer_audit import validate_audit
        validate_audit(audit, expected_image_id=admission_contract.IMAGE_ID,
                       expected_source_revision=comparison.get("source", {}).get("revision", ""))
        if comparison.get("schema") == "bananloop-public-image-rebuild-comparison-v2":
            from benchmarks.autoresearchexam.image_layer_audit import validate_comparison_evidence
            validate_comparison_evidence(comparison, build_raw, audit,
                                         expected_image_id=admission_contract.IMAGE_ID)
        summary = audit.get("summary", {})
        if (backend.get("public_dev_image_id") != admission_contract.IMAGE_ID
                or backend.get("public_image_layer_audit_sha256") != hashlib.sha256(raw).hexdigest()
                or backend.get("public_image_layer_audit_status") != audit.get("status")
                or backend.get("public_image_layer_audit_review_required_count")
                != audit.get("summary", {}).get("review_required_content_difference_count")
                or not isinstance(summary.get("unclassified_content_difference_count"), int)
                or not isinstance(summary.get("review_required_content_difference_count"), int)):
            raise ValueError
    except Exception as exc:
        raise PairLaunchError("CARPS local image layer audit is missing, incomplete, or bound to another pin") from exc
    from benchmarks.autoresearchexam.image_layer_audit import build_aux_cache_review_material
    review_material = build_aux_cache_review_material(audit)
    return {"status": "COMPLETE_WITH_REVIEWABLE_DIFFERENCES",
            "authority": audit["authority"], "audit_sha256": audit["audit_sha256"],
            "local_aux_cache_review": ("REVIEWED_GLIBC_236_AMD64_PADDING"
                                       if _reviewed_aux_cache(audit) else "NOT_APPLICABLE"),
            "aux_cache_review_material": review_material,
            "image_id": admission_contract.IMAGE_ID,
            "layer_count": summary.get("pinned_layer_count"),
            "hidden_entry_count": summary.get("hidden_entry_count"),
            "whiteout_count": summary.get("whiteout_count"),
            "unclassified_content_difference_count": summary.get("unclassified_content_difference_count"),
            "review_required_content_difference_count": summary.get("review_required_content_difference_count"),
            "reviewer_decision": "NOT_MADE_BY_PAIR_PREFLIGHT"}


def _read(path: Path) -> tuple[dict[str, Any], bytes]:
    path = Path(path)
    if (path.is_symlink() or not path.is_absolute() or not path.is_file()
            or any(parent.is_symlink() for parent in path.parents)):
        raise PairLaunchError("required pair input is missing or unsafe")
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise PairLaunchError("required pair input must be a JSON object")
    return value, raw


def _write_once(path: Path, value: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _fresh_unstarted_resume_receipt(*, authorization_task_id: str,
                                    dispatch_id: str,
                                    grant_sha256: str,
                                    pair_claim_sha256: str) -> dict[str, Any]:
    """Record that the same fresh claim resumed before any execution fence."""
    return {
        "schema": "bananloop-autonomous-v01-pair-launcher-fresh-no-dispatch-resume-v1",
        "status": "RESUMED_SAME_FRESH_ADMISSION_BEFORE_EXECUTION_CLAIM",
        "authorization_task_id": authorization_task_id,
        "dispatch_id": dispatch_id,
        "grant_sha256": grant_sha256,
        "pair_claim_sha256": pair_claim_sha256,
        "pair_execution_claim_present": False,
        "model_dispatch_started": False,
        "evaluator_dispatch_started": False,
        "historical_unknown_replayed": False,
        "previous_attempt_error": "prior launcher invocation stopped before pair execution claim",
        "previous_attempt_failing_check": "pre-dispatch safety gate; see primary stderr for the exact check",
    }


def _safe_copy_tree(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir() or destination.exists() or destination.is_symlink():
        raise PairLaunchError("arm archive source or destination is unsafe")
    destination.mkdir(parents=True, mode=0o700)
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if path.is_symlink():
            raise PairLaunchError(f"arm archive contains a symlink: {relative}")
        if not path.is_file():
            continue
        if any(part == ".git" or part.lower().startswith((".env", "secret", "credential"))
               for part in relative.parts):
            raise PairLaunchError(f"sensitive arm artifact path refused: {relative}")
        content = path.read_bytes()
        if SECRET.search(content):
            raise PairLaunchError(f"credential-like content refused from arm archive: {relative}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with target.open("xb") as stream:
            stream.write(content)
        os.chmod(target, 0o400)


def _archive_index(root: Path, manifest_sha256: str) -> dict[str, Any]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise PairLaunchError("frozen pair archive contains a symlink")
        if not path.is_file() or path.name == "SHA256SUMS.json":
            continue
        raw = path.read_bytes()
        files.append({"path": path.relative_to(root).as_posix(),
                      "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)})
    index = {"schema": "bananloop-autonomous-v01-pair-archive-v1",
             "manifest_sha256": manifest_sha256, "files": files}
    _write_once(root / "SHA256SUMS.json", index)
    return index


def _tree_digest(root: Path) -> str:
    root = Path(root)
    if not root.exists():
        return "MISSING"
    if root.is_symlink() or not root.is_dir():
        raise PairLaunchError("protected historical root is not a regular directory")
    inventory = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            # Hash the link text itself without resolving or traversing it.
            # Historical runner roots can contain inert virtualenv links;
            # the protected-tree comparison still detects link replacement.
            inventory.append({"path": path.relative_to(root).as_posix(),
                              "symlink_target": os.readlink(path)})
            continue
        if path.is_file():
            raw = path.read_bytes()
            inventory.append({"path": path.relative_to(root).as_posix(),
                              "sha256": hashlib.sha256(raw).hexdigest(),
                              "size_bytes": len(raw)})
    return canonical_sha(inventory)


def _usage_totals(value: object) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    totals = {}
    for key in ("input_tokens", "output_tokens"):
        number = value.get(key)
        if type(number) is not int or number < 0:
            return None
        totals[key] = number
    return totals


def _full_arm_result_from_dispatch_receipt(receipt: object) -> dict[str, Any]:
    """Return the terminal arm result from the authorized Full receipt."""
    if not isinstance(receipt, dict):
        return {}
    report = receipt.get("result")
    if not isinstance(report, dict):
        return {}
    if not isinstance(report.get("status"), str) and isinstance(report.get("result"), dict):
        return report["result"]
    return report


def _pair_review_binding(preflight: dict[str, Any], preflight_raw: bytes) -> dict[str, Any]:
    """Bind Full's verifier goal to the exact review projection in pair preflight."""
    image_audit_review = preflight.get("image_layer_content_audit")
    material = (image_audit_review.get("aux_cache_review_material")
                if isinstance(image_audit_review, dict) else None)
    if not isinstance(material, dict):
        raise PairLaunchError("Full image review material is missing from pair preflight")
    from benchmarks.autoresearchexam.image_layer_audit import _canonical
    body = {key: value for key, value in material.items() if key != "review_material_sha256"}
    material_digest = hashlib.sha256(_canonical(body)).hexdigest()
    if (material.get("review_material_sha256") != material_digest
            or material.get("audit_sha256") != image_audit_review.get("audit_sha256")
            or material.get("authority") != "operator_generated_local_content_review_not_publisher_authenticated"):
        raise PairLaunchError("Full image review material digest or authority is invalid")
    return {
        "schema": "bananloop-carps-pair-review-binding-v1",
        "pair_preflight_sha256": hashlib.sha256(preflight_raw).hexdigest(),
        "audit_sha256": material["audit_sha256"],
        "review_material_sha256": material_digest,
        "authority": material["authority"],
    }


def _require_graded_direct_evaluator_receipt(result: dict[str, Any]) -> dict[str, Any]:
    """Require a completed, clean Direct arm before continuing to Full."""
    host_evaluator = result.get("host_evaluator")
    artifact = result.get("final_artifact")
    known_candidate_timeout = (result.get("status") == "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT"
            and result.get("public_dev_evaluation_status") == "FAILED"
            and isinstance(host_evaluator, dict)
            and host_evaluator.get("failure_code") == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
            and host_evaluator.get("worker_cleanup_status") == "CLEAN"
            and host_evaluator.get("cleanup_status") == "RETAINED"
            and isinstance(host_evaluator.get("failure_receipt_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", host_evaluator["failure_receipt_sha256"])
            and isinstance(host_evaluator.get("last_candidate_sha256"), str)
            and isinstance(artifact, dict) and artifact.get("status") == "CAPTURED"
            and artifact.get("entrypoint_sha256") == host_evaluator["last_candidate_sha256"])
    if result.get("status") == "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT":
        if known_candidate_timeout:
            return {**result, "status": POST_DISPATCH_REJECTED,
                    "failure_reason": "DIRECT_PUBLIC_DEV_CANDIDATE_TIMEOUT"}
        return {**result, "status": "INTERRUPTED_UNKNOWN",
                "failure_reason": "DIRECT_CANDIDATE_TIMEOUT_RECEIPT_UNVERIFIED"}
    status = result.get("status")
    if status in UNKNOWN:
        return result
    if status in NONTERMINAL:
        return {**result, "status": "INTERRUPTED_UNKNOWN",
                "failure_reason": "DIRECT_NONTERMINAL_RESULT"}
    evaluator_clean = (isinstance(host_evaluator, dict)
            and host_evaluator.get("status") == "CLEAN"
            and type(host_evaluator.get("evaluation_count")) is int
            and host_evaluator["evaluation_count"] > 0
            and type(host_evaluator.get("failure_count")) is int
            and host_evaluator["failure_count"] == 0
            and host_evaluator.get("cleanup_status") == "CLEAN")
    budget_bound = (isinstance(host_evaluator, dict)
            and host_evaluator.get("budget_exhausted") is True
            and isinstance(host_evaluator.get("budget_exhaustion_receipt_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", host_evaluator["budget_exhaustion_receipt_sha256"])
            and isinstance(host_evaluator.get("last_graded_candidate_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", host_evaluator["last_graded_candidate_sha256"])
            and isinstance(artifact, dict) and artifact.get("status") == "CAPTURED"
            and artifact.get("entrypoint_sha256") == host_evaluator["last_graded_candidate_sha256"])
    # Final scores are computed after both immutable candidates are frozen. A
    # completed arm can reach that scoring stage without intermediate feedback,
    # provided its artifact and evaluator cleanup are both known and intact.
    unevaluated_complete = (status == "COMPLETED"
            and result.get("public_dev_evaluation_status") == "NOT_EVALUATED"
            and isinstance(host_evaluator, dict)
            and host_evaluator.get("status") == "CLEAN"
            and host_evaluator.get("cleanup_status") == "CLEAN"
            and host_evaluator.get("evaluation_count") == 0
            and host_evaluator.get("failure_count") == 0
            and isinstance(artifact, dict) and artifact.get("status") == "CAPTURED"
            and isinstance(artifact.get("entrypoint_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", artifact["entrypoint_sha256"]))
    if unevaluated_complete:
        return result
    if (status != "COMPLETED" or result.get("public_dev_evaluation_status") != "EVALUATED"
            or (isinstance(host_evaluator, dict) and host_evaluator.get("budget_exhausted") is True
                and not budget_bound)
            or not evaluator_clean):
        return {**result, "status": POST_DISPATCH_REJECTED,
                "failure_reason": ("DIRECT_PUBLIC_DEV_GRADED_RECEIPT_MISSING"
                                   if status == "COMPLETED" else "DIRECT_NOT_SUCCESSFULLY_COMPLETED"),
                "direct_terminal_status": status}
    return result


def _exploration_usage(report: dict[str, Any]) -> dict[str, int] | None:
    direct = _usage_totals(report.get("usage"))
    if direct is not None:
        return direct
    history = report.get("request_history")
    if not isinstance(history, list) or not history:
        return None
    total = {"input_tokens": 0, "output_tokens": 0}
    for item in history:
        if not isinstance(item, dict):
            return None
        usage = _usage_totals(item.get("usage"))
        if usage is None:
            return None
        for key in total:
            total[key] += usage[key]
    return total


def _exploration_usage_event(report: object, *, dispatched: bool) -> dict[str, Any]:
    """Build one ledger observation for Explore, including rejected outcomes.

    The single Full wrapper stores the provider report under ``report``. A
    dispatched request with absent or partial usage stays explicitly unknown;
    it must never be converted into a zero-token event.
    """
    payload = report.get("report") if isinstance(report, dict) else None
    if not isinstance(payload, dict) and isinstance(report, dict):
        payload = report
    payload = payload if isinstance(payload, dict) else {}
    usage = _exploration_usage(payload)
    history = payload.get("request_history")
    calls = len(history) if isinstance(history, list) else (1 if dispatched else 0)
    return {"model_calls": calls, "usage": usage,
            "usage_unknown": usage is None and dispatched}


def _full_failure_is_unknown(exc: Exception, record: dict[str, Any] | None, *, dispatched: bool) -> bool:
    from . import single_full

    # Saved token totals prove spend, not the outcome of a later launch.
    if not isinstance(exc, single_full.SingleFullAdmissionError):
        return True
    if record is None:
        return dispatched
    nested = record.get("report")
    return (record.get("status") == "UNKNOWN"
            or (isinstance(nested, dict) and nested.get("status") == "UNKNOWN"))


def _verify_claim(admission: dict[str, Any], *, manifest: dict[str, Any],
                  manifest_file_sha256: str,
                  preflight_raw: bytes, runtime_raw: bytes, evaluator_raw: bytes,
                  claim_path: Path) -> dict[str, Any]:
    if admission.get("status") != "PAIR_ADMITTED_ONCE":
        raise PairLaunchError("a consumed pair admission is required")
    claim, _raw = _read(claim_path)
    roots = admission.get("roots")
    if not isinstance(roots, dict):
        raise PairLaunchError("pair admission does not bind isolated execution roots")
    if claim.get("schema") == "bananloop-autonomous-v01-carps-pair-claim-v2":
        grant_path = Path(str(admission.get("grant_path", "")))
        grant, grant_raw = _read(grant_path)
        bindings = {"manifest_sha256": manifest_file_sha256,
                    "preflight_sha256": hashlib.sha256(preflight_raw).hexdigest(),
                    "runtime_descriptor_sha256": hashlib.sha256(runtime_raw).hexdigest(),
                    "evaluator_descriptor_sha256": hashlib.sha256(evaluator_raw).hexdigest()}
        daily = claim.get("daily_budget")
        reservation = daily.get("reservation") if isinstance(daily, dict) else None
        if (claim.get("profile_id") != admission_contract.PROFILE_600
                or not isinstance(daily, dict) or daily.get("profile_id") != claim.get("profile_id")
                or not isinstance(daily.get("pair_id"), str)
                or not isinstance(daily.get("ledger_path"), str)
                or not isinstance(reservation, dict) or reservation.get("created") is not True):
            raise PairLaunchError("fresh short-profile claim lacks its one-use daily budget reservation")
        if (grant.get("schema") != admission_contract.FRESH_GRANT_SCHEMA
                or hashlib.sha256(grant_raw).hexdigest() != admission.get("grant_sha256")
                or grant.get("authorization_task_id") != admission.get("authorization_task_id")
                or grant.get("dispatch_id") != admission.get("dispatch_id")
                or claim.get("profile_id") != manifest.get("profile_id")
                or grant.get("profile_id") != manifest.get("profile_id")
                or admission.get("profile_id") != manifest.get("profile_id")
                or claim.get("daily_budget") != admission.get("daily_budget")
                or claim.get("authorization_task_id") != admission.get("authorization_task_id")
                or claim.get("dispatch_id") != admission.get("dispatch_id")
                or claim.get("grant_sha256") != admission.get("grant_sha256")
                or any(grant.get(key) != value or claim.get(key) != value
                       for key, value in bindings.items())
                or claim.get("parent_state_sha256") != grant.get("parent_state_sha256")
                or claim.get("roots") != roots
                or admission.get("claim_path") != str(claim_path)
                or admission.get("ledger_path") != str(claim_path.parent)):
            raise PairLaunchError("fresh pair grant or immutable claim inputs changed")
        return claim
    if (claim.get("schema") != "bananloop-autonomous-v01-carps-pair-claim-v1"
            or claim.get("authorization_task_id") != admission.get("authorization_task_id")
            or claim.get("dispatch_id") != admission.get("dispatch_id")
            or claim.get("grant_sha256") != admission.get("grant_sha256")
            or claim.get("manifest_sha256") != manifest_file_sha256
            or claim.get("preflight_sha256") != hashlib.sha256(preflight_raw).hexdigest()
            or claim.get("runtime_descriptor_sha256") != hashlib.sha256(runtime_raw).hexdigest()
            or claim.get("evaluator_descriptor_sha256") != hashlib.sha256(evaluator_raw).hexdigest()
            or claim.get("roots") != roots
            or admission.get("claim_path") != str(claim_path)):
        raise PairLaunchError("pair claim or immutable admission inputs changed")
    recovery_consumed = admission_contract.GLOBAL_LEDGER / "carps-reconciled-pair-claim-consumed.json"
    consumed, _ = _read(recovery_consumed)
    recovery_path = admission_contract.GLOBAL_LEDGER / "carps-reconciled-pair-claim.json"
    recovery_claim, recovery_raw = _read(recovery_path)
    if (consumed.get("state") != "CONSUMED_NO_REPLAY"
            or consumed.get("pair_claim_sha256") != hashlib.sha256(claim_path.read_bytes()).hexdigest()
            or consumed.get("claim_sha256") != hashlib.sha256(recovery_raw).hexdigest()
            or consumed.get("reconciliation_sha256") != claim.get("reconciliation_sha256")
            or recovery_claim.get("state") != "ONE_USE_RECOVERY_AVAILABLE"
            or recovery_claim.get("authorization_task_id") != claim.get("authorization_task_id")
            or recovery_claim.get("dispatch_id") != claim.get("dispatch_id")
            or recovery_claim.get("reconciliation_sha256") != claim.get("reconciliation_sha256")
            or recovery_claim.get("allowed_exploration_attempts") != 1):
        raise PairLaunchError("no-dispatch recovery claim is not bound to this pair admission")
    return claim


def _freeze(root: Path, manifest_path: Path, records: list[dict[str, Any]],
            run_root: Path, admission: dict[str, Any]) -> Path:
    if root.exists() or root.is_symlink():
        raise PairLaunchError("pair archive root must be new")
    root.mkdir(parents=True, mode=0o700)
    for record in records:
        arm_id = record["arm_id"]
        _safe_copy_tree(run_root / arm_id, root / arm_id)
    manifest_raw = manifest_path.read_bytes()
    (root / "experiment-manifest.json").write_bytes(manifest_raw)
    os.chmod(root / "experiment-manifest.json", 0o400)
    (root / "pair-admission.json").write_text(
        json.dumps(admission, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    os.chmod(root / "pair-admission.json", 0o400)
    receipt_path = run_root / "dispatch-receipt.json"
    if not receipt_path.is_file() or receipt_path.is_symlink():
        raise PairLaunchError("pair terminal dispatch receipt is missing before freeze")
    shutil.copyfile(receipt_path, root / "dispatch-receipt.json")
    os.chmod(root / "dispatch-receipt.json", 0o400)
    _archive_index(root, json.loads(manifest_raw)["manifest_sha256"])
    return root


def create_pair_manifest(*, full_manifest_path: Path, runtime_descriptor_path: Path,
                         evaluator_descriptor_path: Path, output_path: Path,
                         profile_id: str = admission_contract.PROFILE_3600) -> dict[str, Any]:
    """Create the exact CARPS pair manifest from a pinned Full task manifest."""
    full, full_raw = _read(Path(full_manifest_path))
    runtime, runtime_raw = _read(Path(runtime_descriptor_path))
    evaluator, evaluator_raw = _read(Path(evaluator_descriptor_path))
    seconds_per_arm = admission_contract.PROFILE_SECONDS.get(profile_id)
    if seconds_per_arm is None:
        raise PairLaunchError("unsupported CARPS pair time profile")
    matches = [item for item in full.get("tasks", [])
               if isinstance(item, dict) and item.get("task", {}).get("task_id") == admission_contract.TASK_ID]
    full_source_sha = full.get("candidate_source_sha")
    if (full.get("kind") != "SINGLE_FULL_DEV"
            or not re.fullmatch(r"[0-9a-f]{40}", str(full_source_sha))
            or full.get("manifest_sha256") != canonical_sha(
                {key: value for key, value in full.items() if key != "manifest_sha256"})
            or full.get("model") != "gpt-6-luna" or full.get("reasoning") != "medium"
            or len(matches) != 1 or matches[0].get("task", {}).get("task_sha256") != admission_contract.TASK_SHA256
            or matches[0].get("arms") != [{"system": "bananloop_full", "deadline_seconds": seconds_per_arm,
                                           "usage_policy": "OBSERVE_ONLY"}]
            or runtime.get("task_id") != admission_contract.TASK_ID
            or runtime.get("task_sha256") != admission_contract.TASK_SHA256
            or runtime.get("public_dev_image_id") != admission_contract.IMAGE_ID
            or evaluator.get("task_id") != admission_contract.TASK_ID
            or evaluator.get("tier") != "DEV"
            or evaluator.get("fixture_sha256") != runtime.get("fixture_sha256")):
        raise PairLaunchError("Full source task and evaluator/runtime descriptors are not exact CARPS pins")
    if (not re.fullmatch(r"[0-9a-f]{64}", str(runtime.get("fixture_sha256")))
            or not re.fullmatch(r"[0-9a-f]{64}", str(evaluator.get("evaluator_sha256")))):
        raise PairLaunchError("task fixture or evaluator content pin is malformed")
    body = {"schema": admission_contract.MANIFEST_SCHEMA,
        "task_id": admission_contract.TASK_ID, "candidate_source_sha": full_source_sha,
        "model": "gpt-6-luna", "reasoning": "medium", "profile_id": profile_id,
        "seconds_per_arm": seconds_per_arm,
        "capacity": 1, "stop_on_unknown": True,
        "arms": [{"arm_id": admission_contract.ARM_IDS[0], "system": "codex_direct"},
                 {"arm_id": admission_contract.ARM_IDS[1], "system": "bananloop_full"}],
        "arm_ids": admission_contract.ARM_IDS,
        "task": matches[0]["task"], "task_sha256": admission_contract.TASK_SHA256,
        "image": admission_contract.IMAGE, "image_id": admission_contract.IMAGE_ID,
        "fixture_sha256": runtime["fixture_sha256"],
        "runtime_descriptor_sha256": hashlib.sha256(runtime_raw).hexdigest(),
        "evaluator_descriptor_sha256": hashlib.sha256(evaluator_raw).hexdigest(),
        "full_single_manifest_file_sha256": hashlib.sha256(full_raw).hexdigest(),
        "full_single_manifest_sha256": full.get("manifest_sha256"),
        "evaluator_bundle_sha256": evaluator["evaluator_sha256"]}
    body["manifest_sha256"] = canonical_sha(body)
    output = Path(output_path)
    if output.exists() or output.is_symlink():
        raise PairLaunchError("pair manifest output must be new")
    output.parent.mkdir(parents=True, exist_ok=True)
    _write_once(output, body, mode=0o400)
    return body


def create_evaluator_descriptor(*, runtime_descriptor_path: Path,
                                output_path: Path) -> dict[str, Any]:
    """Pin the evaluator bundle bytes from the selected public task fixture."""
    import base64

    runtime, _ = _read(Path(runtime_descriptor_path))
    fixture_path = Path(str(runtime.get("fixture_path", "")))
    if (not fixture_path.is_absolute() or fixture_path.is_symlink() or not fixture_path.is_file()
            or any(parent.is_symlink() for parent in fixture_path.parents)):
        raise PairLaunchError("pinned public evaluator fixture is missing or unsafe")
    from bananloop.evaluator_fixture import EvaluatorFixtureV1
    raw = fixture_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != runtime.get("fixture_sha256"):
        raise PairLaunchError("pinned evaluator fixture file digest differs")
    fixture = EvaluatorFixtureV1.model_validate_json(raw)
    bundle = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
    result = {"schema": "bananloop-autonomous-v01-carps-evaluator-descriptor-v1",
        "task_id": admission_contract.TASK_ID, "tier": "DEV",
        "fixture_sha256": fixture.content_digest(),
        "fixture_file_sha256": hashlib.sha256(raw).hexdigest(),
        "evaluator_sha256": hashlib.sha256(bundle).hexdigest(),
        "evaluator_bytes": len(bundle), "execution_backend_id": fixture.execution_backend_id}
    if fixture.content_digest() != runtime.get("fixture_sha256"):
        raise PairLaunchError("evaluator fixture content digest differs from the runtime pin")
    output = Path(output_path)
    if output.exists() or output.is_symlink():
        raise PairLaunchError("evaluator descriptor output must be new")
    output.parent.mkdir(parents=True, exist_ok=True)
    _write_once(output, result, mode=0o400)
    return result


def create_pair_preflight(*, manifest_path: Path, full_preflight_path: Path,
                          candidate_checkout: Path, python_binary: str,
                          output_path: Path, runtime_descriptor_path: Path,
                          profile_id: str | None = None,
                          daily_limit_seconds: int = 5400,
                          now: datetime | None = None) -> dict[str, Any]:
    """Bind fresh Full and pinned-Python preflights to the exact pair manifest."""
    preparation_started = __import__("time").monotonic()
    manifest, manifest_raw = _read(Path(manifest_path))
    full_preflight, full_preflight_raw = _read(Path(full_preflight_path))
    manifest_profile = manifest.get("profile_id", admission_contract.PROFILE_3600)
    selected_profile = profile_id or manifest_profile
    seconds_per_arm = admission_contract.PROFILE_SECONDS.get(selected_profile)
    if (seconds_per_arm is None or manifest_profile != selected_profile
            or manifest.get("seconds_per_arm") != seconds_per_arm):
        raise PairLaunchError("pair preflight profile differs from the frozen manifest")
    current = now or datetime.now(timezone.utc)
    try:
        generated = datetime.fromisoformat(str(full_preflight["generated_at"]).replace("Z", "+00:00"))
        age = current.astimezone(timezone.utc) - generated.astimezone(timezone.utc)
    except (ValueError, KeyError, TypeError) as exc:
        raise PairLaunchError("Full preflight timestamp is invalid") from exc
    if (manifest.get("schema") != admission_contract.MANIFEST_SCHEMA
            or manifest.get("manifest_sha256") != canonical_sha(
                {key: value for key, value in manifest.items() if key != "manifest_sha256"})
            or full_preflight.get("status") != "READY_SINGLE_FULL_DEV"
            or full_preflight.get("blockers") != []
            or full_preflight.get("manifest_sha256") != manifest.get("full_single_manifest_sha256")
            or full_preflight.get("task_id") != admission_contract.TASK_ID
            or full_preflight.get("candidate_source_sha") != manifest.get("candidate_source_sha")
            or generated.tzinfo is None or age.total_seconds() < 0 or age.total_seconds() > 3600):
        raise PairLaunchError("Full task-specific preflight is blocked, stale, or mismatched")
    if (Path(candidate_checkout).is_symlink() or not Path(candidate_checkout).is_dir()
            or not re.fullmatch(r"[0-9a-f]{40}", str(manifest.get("candidate_source_sha", "")))):
        raise PairLaunchError("pair Python preflight requires the pinned candidate checkout")
    # This gate checks a complete local content inventory and exact bundle
    # binding, not publisher authentication. It stops while any content-level
    # difference still needs review. The contract does not supply a publisher
    # identity/trust policy or a registry manifest digest for cosign.
    image_content_audit = _read_bound_image_layer_audit(Path(runtime_descriptor_path))
    pending = image_content_audit["review_required_content_difference_count"]
    if pending == 1 and image_content_audit.get("local_aux_cache_review") == "REVIEWED_GLIBC_236_AMD64_PADDING":
        pending -= 1
    if pending:
        raise PairLaunchError(
            "CARPS image composition not proven: "
            f"{image_content_audit['review_required_content_difference_count']} layer content differences "
            "remain review-required; Docker image ID is not a registry manifest digest")
    if image_content_audit["unclassified_content_difference_count"]:
        raise PairLaunchError("CARPS image composition not proven: unclassified layer content differences remain")
    _require_clean_candidate_checkout(Path(candidate_checkout), manifest["candidate_source_sha"])
    from . import single_full
    try:
        if image_content_audit.get("aux_cache_review_material") is not None:
            single_full._carps_review_args(
                Path(candidate_checkout), manifest["task_id"], image_content_audit["image_id"],
                image_content_audit["audit_sha256"],
                image_content_audit["aux_cache_review_material"]["review_material_sha256"],
            )
        python_evidence = single_full._preflight_exploration_python(
            python_binary, Path(candidate_checkout))
    except single_full.SingleFullAdmissionError as exc:
        raise PairLaunchError(f"Full exploration Python preflight blocked pair: {exc}") from exc
    exploration_python = {
        "status": "READY_NO_DISPATCH",
        "python_binary": python_evidence["executable"],
        "python_prefix": python_evidence["python_prefix"],
        "pydantic_version": python_evidence["pydantic"],
        "pinned_cli_path": python_evidence["cli"],
    }
    value = {"schema": admission_contract.PREFLIGHT_SCHEMA, "status": "READY", "blockers": [],
        "arm_ids": admission_contract.ARM_IDS,
        "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "candidate_source_sha": manifest["candidate_source_sha"],
        "profile_id": selected_profile, "seconds_per_arm": seconds_per_arm,
        "runtime_descriptor_sha256": manifest["runtime_descriptor_sha256"],
        "evaluator_descriptor_sha256": manifest["evaluator_descriptor_sha256"],
        "full_preflight_sha256": hashlib.sha256(full_preflight_raw).hexdigest(),
        "image_layer_content_audit": image_content_audit,
        "exploration_python_preflight": exploration_python,
        "generated_at": current.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "live_models_started": False, "evaluator_started": False}
    if selected_profile == admission_contract.PROFILE_600:
        from .daily_budget import DailyBudgetError, DailyBudgetLedger, resolve_daily_ledger_path
        daily_path = resolve_daily_ledger_path()
        try:
            daily = DailyBudgetLedger(daily_path, limit_seconds=daily_limit_seconds)
            preparation_seconds = max(1, int(__import__("math").ceil(
                __import__("time").monotonic() - preparation_started)))
            preparation_charge = daily.charge(
                f"preflight:{hashlib.sha256(manifest_raw).hexdigest()}",
                preparation_seconds, category="preparation")
            snapshot = daily.snapshot()
            if int(snapshot["remaining_seconds"]) < admission_contract.PAIR_RESERVE_SECONDS:
                raise PairLaunchError("daily budget has no room for the pair, both frozen scores and cleanup")
            value["daily_budget_preflight"] = {"ledger_path": str(daily_path),
                "limit_seconds": daily_limit_seconds,
                "preparation_seconds": preparation_seconds,
                "preparation_charge": preparation_charge, "snapshot": snapshot,
                "pair_reservation_seconds": admission_contract.PAIR_RESERVE_SECONDS,
                "scoring_reserve_seconds": admission_contract.SCORING_RESERVE_SECONDS, "cleanup_reserve_seconds": 60}
        except DailyBudgetError as exc:
            raise PairLaunchError(f"short-profile daily budget blocked preflight: {exc}") from exc
        finally:
            if "daily" in locals():
                daily.close()
    output = Path(output_path)
    if output.exists() or output.is_symlink():
        raise PairLaunchError("pair preflight output must be new")
    output.parent.mkdir(parents=True, exist_ok=True)
    _write_once(output, value, mode=0o400)
    return value


def _require_clean_candidate_checkout(candidate_checkout: Path, source_sha: str) -> None:
    """Require the manifest's exact clean Git pin before pair preflight."""
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise PairLaunchError("candidate source pin is malformed")
    try:
        source_head = subprocess.run(["git", "-C", str(candidate_checkout), "rev-parse", "--verify", "HEAD"],
                                     capture_output=True, text=True, check=True, timeout=10).stdout.strip()
        source_dirty = subprocess.run(["git", "-C", str(candidate_checkout), "status", "--porcelain", "--untracked-files=all"],
                                      capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise PairLaunchError("candidate source checkout could not be verified") from exc
    if source_head != source_sha or source_dirty:
        raise PairLaunchError("candidate checkout is not clean at the manifest source pin")


def _run_admitted_pair_impl(*, admission: dict[str, Any], claim_path: Path,
                      manifest_path: Path, preflight_path: Path,
                      runtime_descriptor_path: Path, evaluator_descriptor_path: Path,
                      state_root: Path, work_root: Path, run_root: Path, archive_root: Path,
                      protected_roots: list[Path],
                      dispatch_arm: Callable[[dict[str, Any], str, Path, float, UsageLedger], dict[str, Any]],
                      scorer: Callable[[str, Mapping[str, bytes]], int | float],
                      clock: Callable[[], float], max_seconds_per_arm: int | None = None,
                      profile_id: str | None = None,
                      protected_receipts: Mapping[Path, str] | None = None) -> dict[str, Any]:
    """Consume a pair execution fence, dispatch serially, freeze both, then score.

    ``dispatch_arm`` is the production adapter around CodexDirectBackend and
    ``launch_authorized_single_full``.  The Full adapter must perform the
    supported Explore → durable approval → authorized continuation sequence.
    It is intentionally called only after a terminal Direct receipt exists.
    """
    from .runner import _atomic_json

    manifest, manifest_raw = _read(Path(manifest_path))
    frozen_profile = manifest.get("profile_id", admission_contract.PROFILE_3600)
    selected_profile = profile_id or frozen_profile
    expected_seconds = admission_contract.PROFILE_SECONDS.get(selected_profile)
    if (expected_seconds is None or frozen_profile != selected_profile
            or manifest.get("seconds_per_arm", 3600) != expected_seconds
            or (max_seconds_per_arm is not None and max_seconds_per_arm != expected_seconds)):
        raise PairLaunchError("runtime profile or per-arm deadline differs from the frozen pair manifest")
    max_seconds_per_arm = expected_seconds
    _preflight, preflight_raw = _read(Path(preflight_path))
    _runtime, runtime_raw = _read(Path(runtime_descriptor_path))
    _evaluator, evaluator_raw = _read(Path(evaluator_descriptor_path))
    _verify_claim(admission, manifest=manifest,
                  manifest_file_sha256=hashlib.sha256(manifest_raw).hexdigest(),
                  preflight_raw=preflight_raw,
                  runtime_raw=runtime_raw, evaluator_raw=evaluator_raw,
                  claim_path=Path(claim_path))
    approved_roots = admission.get("roots", {})
    if (str(Path(state_root)) != approved_roots.get("state")
            or str(Path(run_root)) != approved_roots.get("output")
            or str(Path(work_root)) != approved_roots.get("work")
            or str(Path(archive_root)) != approved_roots.get("archive")):
        raise PairLaunchError("launcher roots differ from one-use approved path bindings")
    expected_protected = [Path(approved_roots["parent"]),
                          *[Path(path) for path in approved_roots.get("old_supplemental", [])]]
    if [Path(path) for path in protected_roots] != expected_protected:
        raise PairLaunchError("historical protected roots differ from the approved parent binding")
    if admission.get("schema") == "bananloop-autonomous-v01-carps-pair-claim-v2":
        daily_path = Path(admission["daily_budget"]["ledger_path"])
        if (not daily_path.is_absolute() or daily_path.is_symlink()
                or any(daily_path.is_relative_to(path) or path.is_relative_to(daily_path)
                           for path in [Path(state_root), Path(work_root), Path(run_root),
                                        Path(archive_root), *expected_protected, Path(claim_path).parent])):
            raise PairLaunchError("daily budget ledger must remain outside pair and protected roots")
    if (manifest.get("schema") != admission_contract.MANIFEST_SCHEMA
            or manifest.get("manifest_sha256") != admission_contract.canonical_sha(
                {k: v for k, v in manifest.items() if k != "manifest_sha256"})
            or manifest.get("arms") != [{"arm_id": admission_contract.ARM_IDS[0], "system": "codex_direct"},
                                          {"arm_id": admission_contract.ARM_IDS[1], "system": "bananloop_full"}]):
        raise PairLaunchError("manifest is not the admitted ordered pair")
    expected_ids = [f"{manifest.get('task_id')}--codex_direct",
                    f"{manifest.get('task_id')}--bananloop_full"]
    if manifest.get("arm_ids") != expected_ids or not isinstance(manifest.get("task"), dict):
        raise PairLaunchError("pair manifest must bind task details and both frozen arm IDs")
    run_root, archive_root = Path(run_root), Path(archive_root)
    if protected_receipts is not None:
        for path, digest in protected_receipts.items():
            if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
                raise PairLaunchError("historical protected receipt differs before launch")
    ledger_root = (Path(admission["ledger_path"])
                   if admission.get("schema") == "bananloop-autonomous-v01-carps-pair-claim-v2"
                   else admission_contract.GLOBAL_LEDGER)
    ledger_claim = ledger_root / "carps-pair-execution.json"
    roots = [Path(state_root), Path(work_root), run_root, archive_root]
    if any(path.exists() or path.is_symlink() for path in roots):
        raise PairLaunchError("pair execution roots must be new and unused")
    admission_contract._separate(roots + [Path(claim_path).parent, *expected_protected])
    protected_tree_hashes = {path: _tree_digest(path) for path in expected_protected}
    from .no_dispatch_reconciliation import _active_containers, _active_processes
    if _active_processes() or _active_containers():
        raise PairLaunchError("active benchmark work appeared after admission")
    try:
        _write_once(ledger_claim, {"schema": "bananloop-autonomous-v01-carps-pair-execution-v1",
                                   "claim_path": str(Path(claim_path)),
                                   "claim_sha256": hashlib.sha256(Path(claim_path).read_bytes()).hexdigest(),
                                   "manifest_sha256": manifest["manifest_sha256"],
                                   "created_at": datetime.now(timezone.utc).isoformat(),
                                   "state": "CONSUMED_BEFORE_DISPATCH_NO_REPLAY"})
    except FileExistsError as exc:
        raise PairLaunchError("pair execution admission already consumed; replay forbidden") from exc
    run_root.mkdir(parents=True, mode=0o700)
    Path(work_root).mkdir(parents=True, mode=0o700)
    _atomic_json(run_root / "experiment-manifest.json", manifest, replace=False)
    _atomic_json(run_root / "pair-admission.json", admission, replace=False)
    records: list[dict[str, Any]] = []
    def halt_unknown(position: int, reason: str) -> dict[str, Any]:
        for arm in manifest["arms"][position + 1:]:
            system = arm["system"]
            arm_id = arm["arm_id"]
            arm_root = run_root / arm_id
            arm_root.mkdir(mode=0o700, exist_ok=True)
            _atomic_json(arm_root / "result.json", {"arm_id": arm_id,
                "task_id": manifest["task_id"], "system": system,
                "result": {"status": "NOT_DISPATCHED_AFTER_UNKNOWN", "failure_reason": reason}},
                replace=False)
        historical_intact = all(_tree_digest(path) == digest
                                for path, digest in protected_tree_hashes.items())
        _atomic_json(run_root / "dispatch-receipt.json", {
            "schema": "bananloop-autonomous-v01-carps-pair-dispatch-v1",
            "status": "STOPPED_UNKNOWN", "manifest_sha256": manifest["manifest_sha256"],
            "dispatched_arms": len(records), "reason": reason,
            "automatic_replay": False, "scoring_started": False,
            "historical_evidence_intact": historical_intact}, replace=False)
        return {"status": "STOPPED_UNKNOWN", "records": records, "archive": None, "scores": None}

    for position, arm in enumerate(manifest["arms"]):
        system, arm_id = arm["system"], arm["arm_id"]
        arm_root = run_root / arm_id
        arm_root.mkdir(mode=0o700)
        row = {"arm_id": arm_id, "task_id": manifest["task_id"], "system": system}
        _atomic_json(arm_root / "started.json", {**row, "status": "STARTED",
                      "manifest_sha256": manifest["manifest_sha256"],
                      "deadline_seconds": max_seconds_per_arm}, replace=False)
        usage = UsageLedger(arm_root / "observed-usage.sqlite3")
        try:
            if (Path(manifest_path).read_bytes() != manifest_raw
                    or Path(preflight_path).read_bytes() != preflight_raw
                    or Path(runtime_descriptor_path).read_bytes() != runtime_raw
                    or Path(evaluator_descriptor_path).read_bytes() != evaluator_raw):
                result = {"status": PRE_DISPATCH_REJECTED,
                          "failure_reason": "ADMITTED_INPUT_MUTATED_BEFORE_DISPATCH"}
            else:
                result = dispatch_arm(manifest["task"], system, arm_root,
                                      clock() + max_seconds_per_arm, usage)
            if not isinstance(result, dict) or not isinstance(result.get("status"), str):
                result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": "MALFORMED_RESULT"}
        except BaseException as exc:
            result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": type(exc).__name__}
        _atomic_json(arm_root / "usage-summary.json", usage.summary(), replace=False)
        _atomic_json(arm_root / "result.json", {**row, "result": result}, replace=False)
        records.append({**row, "result": result})
        if result["status"] in UNKNOWN or result["status"] in NONTERMINAL:
            return halt_unknown(position, result["status"] if result["status"] in UNKNOWN else "NONTERMINAL_RESULT")
        if result["status"] in {PRE_DISPATCH_REJECTED, POST_DISPATCH_REJECTED}:
            for later in manifest["arms"][position + 1:]:
                later_root = run_root / later["arm_id"]
                later_root.mkdir(mode=0o700, exist_ok=True)
                _atomic_json(later_root / "result.json", {"arm_id": later["arm_id"],
                    "task_id": manifest["task_id"], "system": later["system"],
                    "result": {"status": "NOT_DISPATCHED_AFTER_PAIR_ABORT",
                               "failure_reason": result.get("failure_reason")}}, replace=False)
            _atomic_json(run_root / "dispatch-receipt.json", {
                "status": "STOPPED_AFTER_REJECTION",
                "manifest_sha256": manifest["manifest_sha256"],
                "dispatched_arms": len(records), "scoring_started": False,
                "automatic_replay": False}, replace=False)
            return {"status": "STOPPED_AFTER_REJECTION", "records": records,
                    "archive": None, "scores": None}

    if len(records) != 2 or any(record["result"]["status"] in UNKNOWN for record in records):
        return halt_unknown(len(records) - 1, "PAIR_NOT_TERMINAL")
    if any(record["result"].get("usage_unknown")
           or not isinstance(record["result"].get("usage"), dict)
           or not record["result"].get("usage") for record in records):
        _atomic_json(run_root / "dispatch-receipt.json", {
            "status": "TERMINAL_UNSCORED_USAGE_UNKNOWN",
            "manifest_sha256": manifest["manifest_sha256"], "scoring_started": False}, replace=False)
        return {"status": "TERMINAL_UNSCORED_USAGE_UNKNOWN", "records": records,
                "archive": None, "scores": None}
    for path, digest in (protected_receipts or {}).items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
            raise PairLaunchError("historical protected receipt changed during pair execution")
    if any(_tree_digest(path) != digest for path, digest in protected_tree_hashes.items()):
        raise PairLaunchError("historical protected tree changed during pair execution")
    # Freeze all records and outputs; scorer is not reachable before this point.
    _atomic_json(run_root / "dispatch-receipt.json", {
        "schema": "bananloop-autonomous-v01-carps-pair-dispatch-v1",
        "status": "GLOBAL_FREEZE_COMPLETE", "manifest_sha256": manifest["manifest_sha256"],
        "terminal_arms": len(records), "scoring_started": False,
        "automatic_replay": False}, replace=False)
    archive = _freeze(archive_root, Path(manifest_path), records, run_root, admission)
    result = score_frozen_pair(archive, manifest["task_id"], scorer)
    score_path = archive / "paired-score.json"
    with score_path.open("xb") as stream:
        stream.write(json.dumps(result, sort_keys=True, allow_nan=False).encode() + b"\n")
    os.chmod(score_path, 0o400)
    index_path = archive / "SHA256SUMS.json"
    index_path.unlink()
    _archive_index(archive, manifest["manifest_sha256"])
    if protected_receipts is not None:
        for path, digest in protected_receipts.items():
            if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
                raise PairLaunchError("historical protected receipt changed during scoring")
    if any(_tree_digest(path) != digest for path, digest in protected_tree_hashes.items()):
        raise PairLaunchError("historical protected tree changed during scoring")
    score_statuses = [item.get("status") for item in result.get("arms", {}).values()]
    final_status = "ARCHIVED_AND_SCORED" if len(score_statuses) == 2 and all(
        status == "SCORED" for status in score_statuses) else "ARCHIVED_INCOMPLETE_SCORE"
    return {"status": final_status, "records": records,
            "archive": str(archive), "scores": result}


def run_admitted_pair(*, admission: dict[str, Any], claim_path: Path,
                      manifest_path: Path, preflight_path: Path,
                      runtime_descriptor_path: Path, evaluator_descriptor_path: Path,
                      state_root: Path, work_root: Path, run_root: Path, archive_root: Path,
                      protected_roots: list[Path],
                      dispatch_arm: Callable[[dict[str, Any], str, Path, float, UsageLedger], dict[str, Any]],
                      scorer: Callable[[str, Mapping[str, bytes]], int | float],
                      clock: Callable[[], float], max_seconds_per_arm: int | None = None,
                      profile_id: str | None = None,
                      protected_receipts: Mapping[Path, str] | None = None) -> dict[str, Any]:
    """Run the frozen profile and account short-profile stages durably."""
    manifest, _ = _read(Path(manifest_path))
    frozen_profile = manifest.get("profile_id", admission_contract.PROFILE_3600)
    selected_profile = profile_id or frozen_profile
    seconds_per_arm = admission_contract.PROFILE_SECONDS.get(selected_profile)
    if (seconds_per_arm is None or selected_profile != frozen_profile
            or manifest.get("seconds_per_arm", 3600) != seconds_per_arm
            or (max_seconds_per_arm is not None and max_seconds_per_arm != seconds_per_arm)):
        raise PairLaunchError("runtime profile or per-arm deadline differs from the frozen pair manifest")
    if selected_profile != admission_contract.PROFILE_600:
        return _run_admitted_pair_impl(admission=admission, claim_path=claim_path,
            manifest_path=manifest_path, preflight_path=preflight_path,
            runtime_descriptor_path=runtime_descriptor_path, evaluator_descriptor_path=evaluator_descriptor_path,
            state_root=state_root, work_root=work_root, run_root=run_root, archive_root=archive_root,
            protected_roots=protected_roots, dispatch_arm=dispatch_arm, scorer=scorer, clock=clock,
            max_seconds_per_arm=seconds_per_arm, profile_id=selected_profile,
            protected_receipts=protected_receipts)

    daily_info = admission.get("daily_budget")
    receipt = daily_info.get("reservation") if isinstance(daily_info, dict) else None
    if (admission.get("profile_id") != admission_contract.PROFILE_600
            or not isinstance(daily_info, dict) or daily_info.get("profile_id") != selected_profile
            or not isinstance(receipt, dict) or receipt.get("created") is not True):
        raise PairLaunchError("600-second profile requires its one-use daily budget reservation")
    daily_path = Path(str(daily_info.get("ledger_path", "")))
    if not daily_path.is_absolute() or daily_path.is_symlink():
        raise PairLaunchError("daily budget ledger path is missing or unsafe")
    from .daily_budget import DailyBudgetError, DailyBudgetLedger
    daily = DailyBudgetLedger(daily_path, limit_seconds=int(daily_info.get("limit_seconds", 5400)))
    pair_id = str(daily_info["pair_id"])
    try:
        daily.verify_pair_reservation(pair_id, profile_id=selected_profile, cleanup_reserve_seconds=60,
                                      scoring_reserve_seconds=admission_contract.SCORING_RESERVE_SECONDS)
    except DailyBudgetError as exc:
        daily.close()
        raise PairLaunchError(f"short-profile daily budget reservation could not be verified: {exc}") from exc
    started = __import__("time").monotonic()
    arm_elapsed = 0.0
    scoring_elapsed = 0.0

    def budgeted_dispatch(task, system, root, deadline_epoch, usage):
        nonlocal arm_elapsed
        began = __import__("time").monotonic()
        try:
            return dispatch_arm(task, system, root, deadline_epoch, usage)
        finally:
            arm_elapsed += __import__("time").monotonic() - began

    scoring_calls = 0

    def budgeted_scorer(task_id, files):
        nonlocal scoring_elapsed, scoring_calls
        if scoring_calls >= 2:
            raise PairLaunchError("frozen pair scoring reservation exhausted")
        scoring_calls += 1
        began = __import__("time").monotonic()
        try:
            return scorer(task_id, files)
        finally:
            # Both wall windows are already paid. Count only excess time
            # against the remaining overhead allowance.
            scoring_elapsed += min(admission_contract.SCORER_WALL_SECONDS,
                                   __import__("time").monotonic() - began)

    try:
        result = _run_admitted_pair_impl(admission=admission, claim_path=claim_path,
            manifest_path=manifest_path, preflight_path=preflight_path,
            runtime_descriptor_path=runtime_descriptor_path, evaluator_descriptor_path=evaluator_descriptor_path,
            state_root=state_root, work_root=work_root, run_root=run_root, archive_root=archive_root,
            protected_roots=protected_roots, dispatch_arm=budgeted_dispatch, scorer=budgeted_scorer,
            clock=clock, max_seconds_per_arm=seconds_per_arm, profile_id=selected_profile,
            protected_receipts=protected_receipts)
        return result
    finally:
        elapsed = __import__("time").monotonic() - started
        cleanup_seconds = max(0, int(__import__("math").ceil(elapsed - arm_elapsed - scoring_elapsed)))
        cleanup_overage = max(0, cleanup_seconds - 60)
        try:
            if cleanup_overage:
                daily.charge(f"{pair_id}:cleanup-overage", cleanup_overage, category="cleanup")
        except DailyBudgetError as exc:
            raise PairLaunchError(f"daily budget blocked cleanup accounting: {exc}") from exc
        finally:
            daily.close()


def build_real_carps_dispatcher(*, pair_manifest_path: Path, pair_preflight_path: Path,
                                full_manifest_path: Path, candidate_checkout: Path,
                                runtime_root: Path, full_state_root: Path, direct_work_root: Path,
                                codex_binary: str, harbor_binary: Path,
                                python_binary: str, model: str, reasoning: str):
    """Adapt the pair state machine to the supported Direct and Full launchers.

    The Full arm runs a fresh task-specific offline preflight, then the official
    Explore stage, durable verifier approval binding, one-use authorization,
    and authorized Full continuation, all under the same 3600-second arm
    deadline. No Full arm launch is possible through this adapter without the
    actual durable approval produced by Explore.
    """
    import time

    from .arm_watchdog import ArmDeadline
    from . import runner
    from . import single_full

    pair_manifest_path = Path(pair_manifest_path)
    pair_preflight_path = Path(pair_preflight_path)
    full_manifest_path = Path(full_manifest_path)
    checkout, runtime = Path(candidate_checkout), Path(runtime_root)
    pair_manifest, _ = _read(pair_manifest_path)
    full_manifest, full_manifest_bytes = _read(full_manifest_path)
    if hashlib.sha256(full_manifest_bytes).hexdigest() != pair_manifest.get(
            "full_single_manifest_file_sha256"):
        raise PairLaunchError("Full single-arm manifest differs from the frozen pair binding")
    full_digest = full_manifest.get("manifest_sha256")
    if full_digest != canonical_sha({k: v for k, v in full_manifest.items() if k != "manifest_sha256"}):
        raise PairLaunchError("Full single-arm manifest digest is invalid")
    full_matches = [entry for entry in full_manifest.get("tasks", [])
                    if entry.get("task", {}).get("task_id") == pair_manifest.get("task_id")]
    pair_seconds = admission_contract.PROFILE_SECONDS.get(pair_manifest.get("profile_id",
        admission_contract.PROFILE_3600))
    if (len(full_matches) != 1 or full_matches[0].get("task") != pair_manifest.get("task")
            or full_manifest.get("model") != model or full_manifest.get("reasoning") != reasoning
            or pair_seconds is None or pair_manifest.get("seconds_per_arm") != pair_seconds
            or full_matches[0].get("arms") != [{"system": "bananloop_full",
                "deadline_seconds": pair_seconds, "usage_policy": "OBSERVE_ONLY"}]
            or full_manifest.get("candidate_source_sha") != pair_manifest.get("candidate_source_sha")):
        raise PairLaunchError("Full task/model/source differs from the admitted pair")
    runtime_descriptor_path = runtime / f"{pair_manifest['task_id']}.json"
    if hashlib.sha256(runtime_descriptor_path.read_bytes()).hexdigest() != pair_manifest.get(
            "runtime_descriptor_sha256"):
        raise PairLaunchError("runtime descriptor differs from the admitted pair pin")

    def dispatch(task: dict[str, Any], system: str, arm_root: Path,
                 deadline_epoch: float, usage: UsageLedger) -> dict[str, Any]:
        if task != pair_manifest["task"]:
            raise PairLaunchError("dispatch task differs from the admitted task")
        try:
            head = __import__("subprocess").run(
                ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                check=True, capture_output=True, text=True, timeout=10).stdout.strip()
            dirty = __import__("subprocess").run(
                ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
                check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception as exc:
            raise PairLaunchError("candidate source pin cannot be revalidated") from exc
        if head != pair_manifest["candidate_source_sha"] or dirty:
            raise PairLaunchError("candidate checkout is not clean at the admitted source pin")
        descriptor = runner.read_json(runtime_descriptor_path)
        if system == "codex_direct":
            binding = {"manifest_sha256": pair_manifest["manifest_sha256"],
                       "preflight_sha256": hashlib.sha256(pair_preflight_path.read_bytes()).hexdigest(),
                       "candidate_source_sha": pair_manifest["candidate_source_sha"],
                       "runtime_descriptor_sha256": hashlib.sha256(runtime_descriptor_path.read_bytes()).hexdigest()}
            backend = runner.CodexDirectBackend(
                codex_binary=codex_binary, model=model, reasoning=reasoning,
                task_instruction=Path(descriptor["source_task_root"]) / "instruction.md",
                dev_command=descriptor["dev_command"], initial_repo=checkout,
                base_sha=pair_manifest["candidate_source_sha"], runtime_root=runtime,
                host_evaluator_binding=binding, workspace_root=Path(direct_work_root))
            result = backend.run(admission_contract.ARM_IDS[0], task, arm_root, deadline_epoch, usage)
            return _require_graded_direct_evaluator_receipt(result)
        if system != "bananloop_full":
            raise PairLaunchError("unsupported CARPS pair arm")
        if (hashlib.sha256(full_manifest_path.read_bytes()).hexdigest()
                != pair_manifest.get("full_single_manifest_file_sha256")):
            return {"status": PRE_DISPATCH_REJECTED,
                    "failure_reason": "FULL_MANIFEST_MUTATED_BEFORE_DISPATCH"}
        if deadline_epoch <= time.time():
            return {"status": PRE_DISPATCH_REJECTED, "failure_reason": "FULL_ARM_DEADLINE_EXPIRED"}
        remaining = max(0.0, deadline_epoch - time.time())
        deadline = ArmDeadline(deadline_epoch, time.monotonic() + remaining)
        launcher_arm_id = f"{full_matches[0]['pair_id']}-bananloop_full"
        full_preflight_path = arm_root / "full-preflight.json"
        exploration_usage_recorded = False
        try:
            preflight = single_full.create_single_full_preflight(
                manifest_path=full_manifest_path, expected_manifest_sha256=full_digest,
                candidate_checkout=checkout, runtime_root=runtime,
                task_id=pair_manifest["task_id"], candidate_source_sha=pair_manifest["candidate_source_sha"],
                output_path=full_preflight_path)
            if preflight.get("status") != "READY_SINGLE_FULL_DEV":
                return {"status": PRE_DISPATCH_REJECTED,
                        "failure_reason": "FRESH_FULL_PREFLIGHT_BLOCKED",
                        "preflight_sha256": hashlib.sha256(full_preflight_path.read_bytes()).hexdigest(),
                        "blockers": preflight.get("blockers", [])}
            explore_root = arm_root / "full-exploration"
            explore_state = Path(full_state_root)
            if explore_state.exists() or explore_state.is_symlink():
                return {"status": PRE_DISPATCH_REJECTED,
                        "failure_reason": "FULL_EXPLORE_STATE_ROOT_NOT_FRESH"}
            pair_preflight, pair_preflight_raw = _read(Path(pair_preflight_path))
            try:
                pair_review_binding = _pair_review_binding(pair_preflight, pair_preflight_raw)
            except PairLaunchError:
                return {"status": PRE_DISPATCH_REJECTED,
                        "failure_reason": "FULL_IMAGE_REVIEW_MATERIAL_BINDING_INVALID"}
            report = single_full.run_single_full_exploration(
                manifest_path=full_manifest_path, preflight_path=full_preflight_path,
                expected_manifest_sha256=full_digest, candidate_checkout=checkout,
                runtime_root=runtime, task_id=pair_manifest["task_id"],
                candidate_source_sha=pair_manifest["candidate_source_sha"],
                state_root=explore_state, exploration_root=explore_root,
                model=model, python_binary=python_binary, deadline=deadline,
                pair_review_binding=pair_review_binding)
            explore_usage = _exploration_usage(report)
            usage.record(admission_contract.ARM_IDS[1], "full-exploration",
                         _exploration_usage_event(report, dispatched=True))
            exploration_usage_recorded = True
            approval_binding = single_full.approval_binding_from_exploration(
                report=report, arm_id=f"{pair_manifest['task_id']}--bananloop_full")
            authorization_path = arm_root / "single-full-authorization.json"
            single_full.authorize_single_full(
                manifest_path=full_manifest_path, preflight_path=full_preflight_path,
                candidate_checkout=checkout, runtime_root=runtime,
                expected_manifest_sha256=full_digest, task_id=pair_manifest["task_id"],
                candidate_source_sha=pair_manifest["candidate_source_sha"],
                launcher_arm_id=launcher_arm_id, approval_binding=approval_binding,
                deadline_epoch=deadline_epoch, output_path=authorization_path)
            continuation = single_full._read_object(authorization_path,
                                                    "single Full authorization")["approved_child_continuation"]
            receipt = single_full.launch_authorized_single_full(
                authorization_path=authorization_path,
                manifest_path=full_manifest_path, preflight_path=full_preflight_path,
                candidate_checkout=Path(continuation["repo_path"]), runtime_root=runtime,
                expected_manifest_sha256=full_digest, task_id=pair_manifest["task_id"],
                candidate_source_sha=pair_manifest["candidate_source_sha"],
                launcher_arm_id=launcher_arm_id, model=model, harbor_binary=harbor_binary,
                python_binary=python_binary, state_root=Path(continuation["state_root"]),
                arm_root=arm_root / "full-launch", deadline=deadline,
                candidate_path=checkout / task["adapter"]["candidate_path"])
            # launch_authorized_single_full returns a receipt wrapping
            # launch_full_arm's report, which itself contains the arm result.
            result = _full_arm_result_from_dispatch_receipt(receipt)
            cleanup = receipt.get("cleanup_status", "UNKNOWN")
            result["cleanup_status"] = cleanup
            full_usage = _usage_totals(result.get("usage"))
            result["usage_by_stage"] = {"exploration": explore_usage,
                                         "full_optimization": full_usage}
            if explore_usage is None or full_usage is None:
                result["usage"] = "UNKNOWN"
                result["usage_unknown"] = True
                if full_usage is None:
                    usage.record(admission_contract.ARM_IDS[1], "full-optimization",
                                 {"model_calls": int(result.get("model_turns_observed", 0) or 0),
                                  "usage": None, "usage_unknown": True})
            else:
                result["usage"] = {key: explore_usage[key] + full_usage[key]
                                   for key in explore_usage}
                usage.record(admission_contract.ARM_IDS[1], "full-optimization",
                             {"model_calls": int(result.get("model_turns_observed", 0) or 0),
                              "usage": full_usage, "usage_unknown": False})
            artifact = result.get("final_artifact")
            captured = arm_root / "full-launch" / "final-artifacts"
            if isinstance(artifact, dict) and artifact.get("status") == "CAPTURED" and captured.is_dir():
                target = arm_root / "final-artifacts"
                if target.exists() or target.is_symlink():
                    raise PairLaunchError("Full final-artifact snapshot destination already exists")
                shutil.copytree(captured, target)
                for path in target.rglob("*"):
                    if path.is_file():
                        os.chmod(path, 0o400)
            if cleanup != "CLEANED":
                result.update(status="INTERRUPTED_UNKNOWN", usage_unknown=True,
                              failure_reason="FULL_CLEANUP_NOT_CONFIRMED")
            return result
        except Exception as exc:
            report_path = arm_root / "full-exploration" / "exploration-report.json"
            claim_path = arm_root / "full-exploration" / "exploration-dispatch-claim.json"
            post_dispatch = claim_path.is_file()
            try:
                report_value = (single_full._read_object(report_path, "exploration report")
                                if report_path.is_file() else None)
            except Exception:
                # A damaged report after a consumed claim is unknown usage,
                # never evidence that no provider tokens were spent.
                report_value = None
            if post_dispatch and not exploration_usage_recorded:
                # The single-arm runner writes a report before raising on a
                # terminal REJECT. Missing report after a consumed claim stays
                # explicitly unknown and is never represented as zero usage.
                usage.record(admission_contract.ARM_IDS[1], "full-exploration",
                             _exploration_usage_event(report_value, dispatched=True))
                exploration_usage_recorded = True
            detail = (_exploration_usage_event(report_value, dispatched=post_dispatch)
                      if report_value is not None else
                      {"usage": None, "usage_unknown": post_dispatch})
            if _full_failure_is_unknown(exc, report_value, dispatched=post_dispatch):
                return {"status": "INTERRUPTED_UNKNOWN", "usage": "UNKNOWN",
                        "usage_unknown": True, "failure_reason": f"FULL_RESULT_UNKNOWN:{type(exc).__name__}",
                        "usage_by_stage": {"exploration": detail["usage"],
                                           "full_optimization": None},
                        **({"exploration_report": str(report_path)} if report_value is not None else {})}
            return {"status": POST_DISPATCH_REJECTED if post_dispatch else PRE_DISPATCH_REJECTED,
                    "failure_reason": f"FULL_{'POST' if post_dispatch else 'PRE'}_DISPATCH_REJECTED:{type(exc).__name__}",
                    **({"usage": detail["usage"],
                        "usage_unknown": detail["usage_unknown"],
                        "usage_by_stage": {"exploration": detail["usage"],
                                           "full_optimization": None}}
                       if post_dispatch else {}),
                    **({"exploration_report": str(report_path)} if report_path.is_file() else {})}

    return dispatch


def _fake_dispatcher(*, unknown_on: str | None = None):
    def dispatch(task: dict[str, Any], system: str, arm_root: Path,
                 _deadline_epoch: float, usage: UsageLedger) -> dict[str, Any]:
        if system == unknown_on:
            return {"status": "INTERRUPTED_UNKNOWN", "usage": "UNKNOWN", "usage_unknown": True,
                    "failure_reason": "OFFLINE_FAKE_UNKNOWN"}
        content = f"offline-fake:{system}".encode()
        artifact_root = arm_root / "final-artifacts"
        artifact_root.mkdir(mode=0o700)
        (artifact_root / "select_subset.py").write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        usage.record(f"{task['task_id']}--{system}", "offline-fake",
                     {"model_calls": 0, "usage": {"input_tokens": 0, "output_tokens": 0}})
        return {"status": "COMPLETED", "usage": {"input_tokens": 0, "output_tokens": 0},
                "model_turns_observed": 0, "public_dev_evaluation_status": "OFFLINE_FAKE_NOT_EVALUATED",
                "cleanup_status": "CLEANED",
                "final_artifact": {"status": "CAPTURED", "entrypoint": "select_subset.py",
                    "entrypoint_sha256": digest, "files": [{"path": "select_subset.py",
                        "sha256": digest, "size_bytes": len(content)}]}}
    return dispatch


def _parser():
    import argparse

    parser = argparse.ArgumentParser(description="One-use CARPS public DEV diagnostic pair launcher")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="create immutable evaluator/pair pins and fresh no-dispatch preflight")
    for name in ("full-manifest", "candidate-checkout", "runtime-root", "runtime-descriptor",
                 "evaluator-descriptor-output", "pair-manifest-output", "full-preflight-output",
                 "pair-preflight-output"):
        prepare.add_argument(f"--{name}", dest=name.replace("-", "_"), type=Path, required=True)
    prepare.add_argument("--profile", choices=tuple(admission_contract.PROFILE_SECONDS),
                         default=admission_contract.PROFILE_3600)
    prepare.add_argument("--daily-budget-limit-seconds", type=int, choices=(5400, 7200, 14100, 18000), default=5400)
    prepare.add_argument("--python", dest="python_binary", required=True,
                         help="fresh venv Python inside the pinned candidate checkout")
    prepare.add_argument("--docker", default="docker")
    preflight = commands.add_parser("preflight", help="bind a fresh Full preflight to the exact pair manifest")
    preflight.add_argument("--manifest", type=Path, required=True)
    preflight.add_argument("--full-preflight", type=Path, required=True)
    preflight.add_argument("--runtime-descriptor", type=Path, required=True)
    preflight.add_argument("--profile", choices=tuple(admission_contract.PROFILE_SECONDS))
    preflight.add_argument("--daily-budget-limit-seconds", type=int, choices=(5400, 7200, 14100, 18000), default=5400)
    preflight.add_argument("--candidate-checkout", type=Path, required=True)
    preflight.add_argument("--python", dest="python_binary", required=True)
    preflight.add_argument("--output", type=Path, required=True)
    run = commands.add_parser("run", help="consume pair admission and run one ordered CARPS pair")
    for name in ("manifest", "preflight", "runtime-descriptor", "evaluator-descriptor",
                 "state-root", "work-root", "output-root", "archive-root"):
        run.add_argument(f"--{name}", dest=name.replace("-", "_"), type=Path, required=True)
    for name in ("grant", "reconciliation", "recovery-claim", "parent-state", "parent-root",
                 "candidate-checkout", "runtime-root"):
        run.add_argument(f"--{name}", dest=name.replace("-", "_"), type=Path)
    run.add_argument("--grant-sha256")
    run.add_argument("--authorization-task-id")
    run.add_argument("--dispatch-id")
    run.add_argument("--daily-budget-limit-seconds", type=int, choices=(5400, 7200, 14100, 18000), default=5400,
                     help="A non-default limit is accepted only when the exact fresh grant binds that override")
    run.add_argument("--resume-unstarted-admission", action="store_true",
                     help="continue the same consumed admission only when no pair execution claim exists")
    run.add_argument("--old-supplemental-root", action="append", type=Path, default=[])
    run.add_argument("--full-manifest", type=Path)
    run.add_argument("--full-preflight", type=Path)
    run.add_argument("--codex", default="codex")
    # Keep the live pair launcher on the same installed Harbor pin used by
    # single_full preflight. A bare relative `harbor` can pass the version
    # probe through PATH, then fail at launch when the path is resolved strictly.
    run.add_argument("--harbor", type=Path, default=HARBOR_BINARY)
    run.add_argument("--python", dest="python_binary")
    run.add_argument("--model", default="gpt-6-luna")
    run.add_argument("--reasoning", default="medium")
    run.add_argument("--profile", choices=tuple(admission_contract.PROFILE_SECONDS))
    run.add_argument("--offline-fake", action="store_true",
                     help="exercise the exact state machine with a deterministic non-dispatch provider")
    run.add_argument("--offline-test-ledger", type=Path,
                     help="isolated ledger override accepted only with --offline-fake")
    run.add_argument("--offline-unknown-on", choices=("codex_direct", "bananloop_full"))
    run.add_argument("--offline-admission", type=Path,
                     help="precreated signed-state test admission; required only with --offline-fake")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI used for production dispatch and for offline fake-provider integration tests."""
    import sys

    main_started = time.monotonic()
    args = _parser().parse_args(argv)
    if args.command == "prepare":
        from . import single_full

        full_manifest, _ = _read(args.full_manifest)
        entries = full_manifest.get("tasks", [])
        if len(entries) != 1 or not isinstance(entries[0].get("task"), dict):
            raise SystemExit("prepare requires exactly one task-specific Full manifest")
        task = entries[0]["task"]
        descriptor = create_evaluator_descriptor(runtime_descriptor_path=args.runtime_descriptor,
                                                 output_path=args.evaluator_descriptor_output)
        manifest = create_pair_manifest(full_manifest_path=args.full_manifest,
            runtime_descriptor_path=args.runtime_descriptor,
            evaluator_descriptor_path=args.evaluator_descriptor_output,
            output_path=args.pair_manifest_output, profile_id=args.profile)
        full_preflight = single_full.create_single_full_preflight(
            manifest_path=args.full_manifest, expected_manifest_sha256=full_manifest["manifest_sha256"],
            candidate_checkout=args.candidate_checkout, runtime_root=args.runtime_root,
            task_id=task["task_id"], candidate_source_sha=full_manifest["candidate_source_sha"],
            output_path=args.full_preflight_output, docker_binary=args.docker)
        pair_preflight = create_pair_preflight(manifest_path=args.pair_manifest_output,
            full_preflight_path=args.full_preflight_output,
            candidate_checkout=args.candidate_checkout, python_binary=args.python_binary,
            output_path=args.pair_preflight_output, runtime_descriptor_path=args.runtime_descriptor,
            profile_id=args.profile, daily_limit_seconds=args.daily_budget_limit_seconds)
        print(json.dumps({"status": pair_preflight["status"],
            "pair_manifest_sha256": manifest["manifest_sha256"],
            "evaluator_sha256": descriptor["evaluator_sha256"],
            "full_preflight_status": full_preflight["status"],
            "preflight_sha256": hashlib.sha256(args.pair_preflight_output.read_bytes()).hexdigest()},
            sort_keys=True))
        return 0
    if args.command == "preflight":
        value = create_pair_preflight(manifest_path=args.manifest,
                                      full_preflight_path=args.full_preflight,
                                      candidate_checkout=args.candidate_checkout,
                                      python_binary=args.python_binary,
                                      output_path=args.output,
                                      runtime_descriptor_path=args.runtime_descriptor,
                                      profile_id=args.profile,
                                      daily_limit_seconds=args.daily_budget_limit_seconds)
        print(json.dumps(value, sort_keys=True))
        return 0
    if args.offline_fake:
        if args.offline_test_ledger is None or args.offline_admission is None:
            raise SystemExit("offline fake mode requires --offline-test-ledger and --offline-admission")
        # Offline tests receive an already consumed, isolated admission and
        # never create/consume the production global grant or recovery token.
        admission_contract.GLOBAL_LEDGER = Path(args.offline_test_ledger)
        admitted, _ = _read(args.offline_admission)
        dispatch = _fake_dispatcher(unknown_on=args.offline_unknown_on)
        scorer = lambda _task, files: float(len(next(iter(files.values()))))
    else:
        if args.offline_test_ledger is not None or args.offline_admission is not None or args.offline_unknown_on:
            raise SystemExit("offline test flags are forbidden for live pair dispatch")
        if args.full_manifest is None or args.full_preflight is None or args.python_binary is None:
            raise SystemExit("live pair dispatch requires the pinned Full manifest/preflight and Python venv")
        if any(getattr(args, name) is None for name in (
                "grant", "parent_state", "parent_root", "candidate_checkout", "runtime_root")):
            raise SystemExit("live pair dispatch is missing grant, source or protected-root inputs")
        if not args.grant_sha256 or not args.authorization_task_id or not args.dispatch_id:
            raise SystemExit("live pair dispatch is missing task-specific grant identity")
        if args.authorization_task_id in admission_contract.OLD_TASKS:
            raise SystemExit("old authorization cannot admit this pair")
        if args.dispatch_id in admission_contract.OLD_DISPATCHES:
            raise SystemExit("old dispatch cannot admit this pair")
        pair_preflight, _ = _read(args.preflight)
        full_preflight, full_preflight_bytes = _read(args.full_preflight)
        if (pair_preflight.get("full_preflight_sha256") != hashlib.sha256(full_preflight_bytes).hexdigest()
                or full_preflight.get("status") != "READY_SINGLE_FULL_DEV"):
            raise SystemExit("initial Full preflight does not match the fresh pair preflight")
        dispatch = build_real_carps_dispatcher(
            pair_manifest_path=args.manifest, pair_preflight_path=args.preflight,
            full_manifest_path=args.full_manifest, candidate_checkout=args.candidate_checkout,
            runtime_root=args.runtime_root, full_state_root=args.state_root,
            direct_work_root=args.work_root, codex_binary=args.codex,
            harbor_binary=args.harbor, python_binary=args.python_binary,
            model=args.model, reasoning=args.reasoning)
        fresh_grant, _fresh_grant_bytes = _read(args.grant)
        admission_inputs = {"grant_path": args.grant,
            "expected_grant_sha256": args.grant_sha256,
            "authorization_task_id": args.authorization_task_id,
            "dispatch_id": args.dispatch_id, "manifest_path": args.manifest,
            "preflight_path": args.preflight,
            "runtime_descriptor_path": args.runtime_descriptor,
            "evaluator_descriptor_path": args.evaluator_descriptor,
            "parent_state_path": args.parent_state, "parent_root": args.parent_root,
            "old_supplemental_roots": args.old_supplemental_root,
            "state_root": args.state_root, "output_root": args.output_root,
            "work_root": args.work_root, "archive_root": args.archive_root,
            "candidate_checkout": args.candidate_checkout}
        if fresh_grant.get("schema") == admission_contract.FRESH_GRANT_SCHEMA:
            if args.reconciliation or args.recovery_claim:
                raise SystemExit("fresh campaign admission cannot bind legacy recovery claims")
            admitted = admission_contract.admit_fresh_pair(
                **admission_inputs, resume_unstarted=args.resume_unstarted_admission,
                daily_limit_seconds=args.daily_budget_limit_seconds,
                preparation_seconds=max(1, int(time.monotonic() - main_started + 0.999999)))
            if args.resume_unstarted_admission:
                receipt_path = args.grant.parent / "pair-launcher-fresh-no-dispatch-resume.json"
                _write_once(receipt_path, _fresh_unstarted_resume_receipt(
                    authorization_task_id=args.authorization_task_id,
                    dispatch_id=args.dispatch_id,
                    grant_sha256=args.grant_sha256,
                    pair_claim_sha256=hashlib.sha256(
                        Path(admitted["claim_path"]).read_bytes()).hexdigest()))
        elif args.resume_unstarted_admission:
            if args.reconciliation is None or args.recovery_claim is None:
                raise SystemExit("legacy recovery admission requires reconciliation and recovery claim")
            admission_inputs["reconciliation_path"] = args.reconciliation
            admission_inputs["recovery_claim_path"] = args.recovery_claim
            admitted = admission_contract.load_unstarted_consumed_pair(**admission_inputs)
            receipt = {"schema": "bananloop-autonomous-v01-pair-launcher-no-dispatch-recovery-v1",
                "status": "RESUMED_SAME_CONSUMED_ADMISSION_BEFORE_EXECUTION_CLAIM",
                "grant_sha256": args.grant_sha256,
                "pair_claim_sha256": hashlib.sha256(Path(admitted["claim_path"]).read_bytes()).hexdigest(),
                "previous_attempt_error": "PairLaunchError: pair claim or immutable admission inputs changed",
                "previous_attempt_failing_check": "claim manifest_sha256 used canonical digest while admission claim binds manifest file SHA-256",
                "pair_execution_claim_present": False, "model_dispatch_started": False,
                "evaluator_dispatch_started": False, "automatic_replay": False,
                "prior_unknown_claim_reused": False,
                "prior_unknown_report_sha256": "ee83b347823275b90b6b3946528ae00b691652b04b2950b71e92091b9c76bcbe",
                "recovery_action": "continue the same consumed pair claim; do not create or reset an admission"}
            recovery_receipt_path = args.grant.parent / "pair-launcher-no-dispatch-recovery.json"
            _write_once(recovery_receipt_path, receipt)
        else:
            if args.reconciliation is None or args.recovery_claim is None:
                raise SystemExit("legacy admission requires reconciliation and recovery claim")
            admission_inputs["reconciliation_path"] = args.reconciliation
            admission_inputs["recovery_claim_path"] = args.recovery_claim
            admitted = admission_contract.admit_pair(**admission_inputs)
        def scorer(task_id: str, files: Mapping[str, bytes]) -> float:
            descriptor = json.loads(args.runtime_descriptor.read_text(encoding="utf-8"))
            task = json.loads(args.manifest.read_text(encoding="utf-8"))["task"]
            candidate_relative = Path(task["adapter"]["candidate_path"])
            with tempfile.TemporaryDirectory(prefix="carps-pair-frozen-score-") as temporary:
                root = Path(temporary)
                for name, content in files.items():
                    relative = Path(name)
                    if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != name:
                        raise PairLaunchError("frozen CARPS candidate contains an unsafe file path")
                    target = root / candidate_relative.parent / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                candidate_python = args.candidate_checkout / ".venv/bin/python"
                if not candidate_python.is_file() or not candidate_python.is_relative_to(args.candidate_checkout):
                    raise PairLaunchError("pinned candidate virtualenv Python is missing or unsafe")
                script = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                          "from benchmarks.autoresearchexam.public_dev_cli import main; "
                          "raise SystemExit(main())")
                command = [str(candidate_python), "-c", script, str(args.candidate_checkout),
                    "score", "--task-id", task_id, "--candidate", candidate_relative.as_posix(),
                    "--source-task", descriptor["source_task_root"], "--image",
                    descriptor["public_dev_image"], "--image-id", descriptor["public_dev_image_id"],
                    "--timeout-seconds", "300"]
                proc = __import__("subprocess").run(command, cwd=root, capture_output=True,
                    text=True, timeout=admission_contract.SCORER_WALL_SECONDS, check=False)
            if proc.returncode != 0:
                raise PairLaunchError("pinned public DEV scorer failed after freeze")
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            if len(lines) != 1:
                raise PairLaunchError("pinned public DEV scorer returned malformed output")
            scored = json.loads(lines[0])
            if scored.get("status") != "GRADED" or scored.get("task_id") != task_id:
                raise PairLaunchError("pinned public DEV scorer did not grade the frozen artifact")
            return float(scored["dev_score"])
    outcome = run_admitted_pair(
        admission=admitted, claim_path=Path(admitted["claim_path"]),
        manifest_path=args.manifest, preflight_path=args.preflight,
        runtime_descriptor_path=args.runtime_descriptor,
        evaluator_descriptor_path=args.evaluator_descriptor,
        state_root=args.state_root, work_root=args.work_root,
        run_root=args.output_root, archive_root=args.archive_root,
        protected_roots=[Path(admitted["roots"]["parent"]),
                         *[Path(path) for path in admitted["roots"]["old_supplemental"]]],
        dispatch_arm=dispatch, scorer=scorer, clock=__import__("time").time,
        profile_id=args.profile)
    print(json.dumps(outcome, sort_keys=True, default=str))
    return 0 if outcome["status"] == "ARCHIVED_AND_SCORED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
