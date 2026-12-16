"""Read-only, per-arm evaluator authority handoff for an ARE series batch.

This sidecar binds existing durable evaluator receipts to one immutable ARE
manifest.  It never writes to campaign databases or manufactures campaign
events.  Direct arms are bound to their pinned public task evaluator contract;
Full arms require a separately approved BananLoop evaluator proposal.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from benchmarks.autonomous_v01.runner import canonical_sha
from benchmarks.autonomous_v01.series_authorization import SeriesAdmissionError, _timestamp


HANDOFF_SCHEMA = "bananloop-autonomous-v01-series-protocol-handoff-v1"


def _read(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise SeriesAdmissionError(f"{label} is missing or unsafe")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SeriesAdmissionError(f"{label} is invalid JSON") from exc
    if not isinstance(data, dict):
        raise SeriesAdmissionError(f"{label} must be a JSON object")
    return data


def _hash_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise SeriesAdmissionError(f"required regular file missing or unsafe: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _full_runtime_fixture_digests(runtime_descriptor: dict[str, Any], *, arm_id: str) -> dict[str, str]:
    """Return raw source-file and canonical DEV-only fixture pins separately."""
    from bananloop.evaluator_fixture import EvaluatorFixtureV1

    fixture_path = Path(runtime_descriptor.get("fixture_path", ""))
    if (not fixture_path.is_absolute() or fixture_path.is_symlink() or not fixture_path.is_file()
            or any(parent.is_symlink() for parent in fixture_path.parents)):
        raise SeriesAdmissionError(f"{arm_id}: pinned evaluator fixture file is missing or changed")
    try:
        raw = fixture_path.read_bytes()
        if (len(raw) > 36 * 1024 * 1024
                or hashlib.sha256(raw).hexdigest() != runtime_descriptor.get("fixture_sha256")):
            raise ValueError("fixture file SHA differs from runtime descriptor")
        # Parse precisely the bytes whose raw file hash was checked above.
        source_fixture = EvaluatorFixtureV1.model_validate_json(raw)
        dev_tier = next((tier for tier in source_fixture.tiers if tier.tier == "dev"), None)
        if dev_tier is None:
            raise ValueError("pinned evaluator fixture has no DEV tier")
    except Exception as exc:
        raise SeriesAdmissionError(f"{arm_id}: pinned evaluator fixture is invalid") from exc
    return {
        "source_fixture_content_sha256": source_fixture.content_digest(),
        "effective_dev_fixture_sha256": source_fixture.model_copy(update={"tiers": (dev_tier,)}).content_digest(),
        "fixture_file_sha256": runtime_descriptor["fixture_sha256"],
    }


def _selected_arms(manifest: dict[str, Any], batch_index: int) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    plan = manifest.get("dispatch_plan")
    if (not isinstance(plan, dict) or type(batch_index) is not int
            or not 1 <= batch_index <= len(plan.get("batches", []))):
        raise SeriesAdmissionError("protocol handoff requires a valid manifest batch")
    arm_lookup = {
        f"{pair['task']['task_id']}--{arm['system']}": (pair["task"], arm)
        for pair in manifest.get("tasks", []) if isinstance(pair, dict)
        for arm in pair.get("arms", []) if isinstance(arm, dict)
    }
    arm_ids = plan["batches"][batch_index - 1].get("arm_ids")
    if not isinstance(arm_ids, list) or len(arm_ids) != 3 or len(set(arm_ids)) != 3:
        raise SeriesAdmissionError("protocol handoff must cover exactly three distinct batch arms")
    try:
        return [(arm_id, *arm_lookup[arm_id]) for arm_id in arm_ids]
    except KeyError as exc:
        raise SeriesAdmissionError("protocol handoff references an unknown manifest arm") from exc


def _verify_full_approval(binding: dict[str, Any], *, arm_id: str, task: dict[str, Any],
                          source_sha: str, runtime_descriptor: dict[str, Any]) -> dict[str, Any]:
    from bananloop.evaluator_verification import (
        MetricDiscoveryProposalV1, VerifierReceiptV1, _REQUIRED_VERIFIER_CHECKS,
    )
    from bananloop.contracts import parse_campaign_spec_document
    fixture_digests = _full_runtime_fixture_digests(runtime_descriptor, arm_id=arm_id)
    evaluator_fixture_digest = fixture_digests["effective_dev_fixture_sha256"]

    db_path = Path(binding.get("source_campaign_db", ""))
    child_db_path = Path(binding.get("approved_child_db", ""))
    database_inputs = (
            (db_path, binding.get("source_campaign_db_sha256"), "source approval"),
            (child_db_path, binding.get("approved_child_db_sha256"), "approved child handoff"))
    for path, digest, label in database_inputs:
        if (not path.is_absolute() or path.is_symlink() or not path.is_file()
                or any(parent.is_symlink() for parent in path.parents)):
            raise SeriesAdmissionError(f"{arm_id}: {label} database is missing or unsafe")
    try:
        # Read and hash one exact byte snapshot, then query a private immutable
        # copy. This makes SQLite WAL state and a path swap between hash/open
        # unable to change the database records after the pin was checked.
        with tempfile.TemporaryDirectory(prefix="are-protocol-db-") as temporary:
            snapshots = []
            for index, (path, expected_digest, label) in enumerate(database_inputs):
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != expected_digest:
                    raise SeriesAdmissionError(f"{arm_id}: {label} database hash changed")
                snapshot = Path(temporary) / f"evidence-{index}.sqlite3"
                snapshot.write_bytes(raw)
                snapshots.append(snapshot)
            source_snapshot, child_snapshot = snapshots
            uri = source_snapshot.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
            with sqlite3.connect(uri, uri=True, timeout=5) as db:
                db.row_factory = sqlite3.Row
                if int(db.execute("PRAGMA user_version").fetchone()[0]) != 5:
                    raise SeriesAdmissionError(f"{arm_id}: approval database schema is not v5")
                row = db.execute(
                    "SELECT receipt_json FROM evaluator_verifier_receipts "
                    "WHERE approval_digest=? AND decision='APPROVE'",
                    (binding.get("approval_digest"),),
                ).fetchone()
                if row is None:
                    raise SeriesAdmissionError(f"{arm_id}: durable APPROVE receipt is absent")
                receipt = VerifierReceiptV1.model_validate_json(row["receipt_json"])
                proposal_row = db.execute(
                    "SELECT proposal_json FROM evaluator_protocol_proposals WHERE proposal_digest=?",
                    (receipt.proposal_digest,),
                ).fetchone()
                if proposal_row is None:
                    raise SeriesAdmissionError(f"{arm_id}: durable proposal is absent")
                proposal = MetricDiscoveryProposalV1.model_validate_json(proposal_row["proposal_json"])
                campaign_row = db.execute(
                    # v2 campaign databases intentionally use a singleton row with
                    # integer id=1; campaign_id is carried by durable evaluator
                    # receipts, not by this table.
                    "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
                ).fetchone()
            child_uri = child_snapshot.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
            with sqlite3.connect(child_uri, uri=True, timeout=5) as child_db:
                child_db.row_factory = sqlite3.Row
                if int(child_db.execute("PRAGMA user_version").fetchone()[0]) != 5:
                    raise SeriesAdmissionError(f"{arm_id}: approved child database schema is not v5")
                child_row = child_db.execute(
                    "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
                ).fetchone()
                if child_row is None:
                    raise SeriesAdmissionError(f"{arm_id}: approved child campaign is absent")
                from bananloop.evaluator_verification import EvaluatorProtocolAuthority
                authority = object.__new__(EvaluatorProtocolAuthority)
                authority.conn = child_db
                authority.require_frozen_reference(
                    binding.get("protocol_id"), binding.get("protocol_version"),
                    binding.get("protocol_digest"), binding.get("approval_digest"),
                    campaign_id=binding.get("child_campaign_id"),
                    spec_hash=binding.get("child_spec_hash"),
                )
    except SeriesAdmissionError:
        raise
    except Exception as exc:
        raise SeriesAdmissionError(f"{arm_id}: durable approval records cannot be verified") from exc

    protocol = proposal.protocol
    if (receipt.decision != "APPROVE" or receipt.approval_digest != binding.get("approval_digest")
            or receipt.receipt_digest != binding.get("receipt_digest")
            or receipt.proposal_digest != binding.get("proposal_digest")
            or proposal.proposal_digest != binding.get("proposal_digest")
            or proposal.campaign_id != receipt.campaign_id
            or proposal.spec_hash != receipt.spec_hash
            or receipt.campaign_id != binding.get("campaign_id")
            or receipt.spec_hash != binding.get("spec_hash")
            or receipt.protocol_id != binding.get("protocol_id")
            or receipt.protocol_version != binding.get("protocol_version")
            or receipt.protocol_digest != binding.get("protocol_digest")
            or receipt.verifier_role_id != "independent_verifier"
            or set(receipt.checks) != set(_REQUIRED_VERIFIER_CHECKS)
            or proposal.proposer_role_id != "researcher"
            or protocol.protocol_id != receipt.protocol_id
            or protocol.version != receipt.protocol_version
            or protocol.content_digest() != receipt.protocol_digest
            or proposal.source_snapshot_id != source_sha
            or receipt.source_snapshot_id != source_sha
            or protocol.source_snapshot_id != source_sha
            or protocol.evaluator_bundle_sha256 != binding.get("evaluator_bundle_sha256")
            or binding.get("evaluator_fixture_sha256") != evaluator_fixture_digest
            or not isinstance(campaign_row, sqlite3.Row)
            or campaign_row["spec_hash"] != receipt.spec_hash):
        raise SeriesAdmissionError(f"{arm_id}: approval does not match the arm's exact source/evaluator binding")

    try:
        source_spec = parse_campaign_spec_document(campaign_row["spec_json"])
        child_spec = parse_campaign_spec_document(child_row["spec_json"])
        if (source_spec.approved_hash() != receipt.spec_hash
                or getattr(source_spec, "base_commit", None) != source_sha
                or getattr(source_spec, "evaluator_fixture_digest", None)
                != binding.get("evaluator_fixture_sha256")
                or child_spec.approved_hash() != binding.get("child_spec_hash")
                or child_row["spec_hash"] != binding.get("child_spec_hash")
                or getattr(child_spec, "base_commit", None) != source_sha
                or getattr(child_spec, "evaluator_fixture_digest", None)
                != binding.get("evaluator_fixture_sha256")
                or getattr(child_spec, "evaluation", None) is None
                or child_spec.evaluation.approval_digest != receipt.approval_digest
                or child_spec.evaluation.protocol_id != protocol.protocol_id
                or child_spec.evaluation.version != protocol.version
                or child_spec.evaluation.content_sha256 != protocol.content_digest()):
            raise SeriesAdmissionError(f"{arm_id}: real approved child handoff is not bound to the task fixture/source")
    except SeriesAdmissionError:
        raise
    except Exception as exc:
        raise SeriesAdmissionError(f"{arm_id}: approval campaign spec is invalid") from exc
    return {"authority": "DURABLE_VERIFIER_APPROVAL", "campaign_id": receipt.campaign_id,
            "spec_hash": receipt.spec_hash, "proposal_digest": proposal.proposal_digest,
            "receipt_digest": receipt.receipt_digest, "approval_digest": receipt.approval_digest,
            "child_campaign_id": binding.get("child_campaign_id"),
            "child_spec_hash": binding.get("child_spec_hash"),
            "protocol_id": protocol.protocol_id, "protocol_version": protocol.version,
            "protocol_digest": protocol.content_digest(),
            "evaluator_bundle_sha256": protocol.evaluator_bundle_sha256,
            "evaluator_fixture_sha256": evaluator_fixture_digest,
            "source_snapshot_id": source_sha}


def verify_series_protocol_handoff(*, manifest_path: Path, preflight_path: Path,
                                   runtime_root: Path, handoff_path: Path,
                                   batch_index: int, now: datetime | None = None) -> dict[str, Any]:
    """Verify complete per-arm coverage for one batch without writing campaign state."""
    manifest_path, preflight_path = Path(manifest_path), Path(preflight_path)
    runtime_root, handoff_path = Path(runtime_root), Path(handoff_path)
    manifest = _read(manifest_path, "manifest")
    preflight = _read(preflight_path, "preflight")
    handoff = _read(handoff_path, "series protocol handoff")
    if manifest.get("manifest_sha256") != canonical_sha(
            {key: value for key, value in manifest.items() if key != "manifest_sha256"}):
        raise SeriesAdmissionError("protocol handoff manifest digest is invalid")
    if (handoff.get("schema") != HANDOFF_SCHEMA
            or handoff.get("manifest_sha256") != manifest.get("manifest_sha256")
            or handoff.get("manifest_file_sha256") != _hash_file(manifest_path)
            or handoff.get("preflight_sha256") != _hash_file(preflight_path)
            or preflight.get("manifest_sha256") != manifest.get("manifest_sha256")
            or preflight.get("candidate_source_sha") != manifest.get("candidate_source_sha")
            or preflight.get("schema") != "bananloop-autonomous-v01-preflight-v1"
            or preflight.get("status") != "READY_NON_RPDI_DIAGNOSTIC"
            or preflight.get("blockers") != []
            or handoff.get("candidate_source_sha") != manifest.get("candidate_source_sha")
            or handoff.get("batch_index") != batch_index):
        raise SeriesAdmissionError("series protocol handoff is not bound to exact manifest/preflight/batch")
    digest = canonical_sha({key: value for key, value in handoff.items() if key != "handoff_sha256"})
    if handoff.get("handoff_sha256") != digest:
        raise SeriesAdmissionError("series protocol handoff digest is invalid")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if _timestamp(handoff.get("expires_at"), "handoff expires_at") <= current:
        raise SeriesAdmissionError("series protocol handoff has expired")
    if _timestamp(handoff.get("created_at"), "handoff created_at") > current:
        raise SeriesAdmissionError("series protocol handoff is from the future")
    selected = _selected_arms(manifest, batch_index)
    bindings = handoff.get("arm_bindings")
    expected_ids = [arm_id for arm_id, _, _ in selected]
    if (not isinstance(bindings, list)
            or len(bindings) != len(expected_ids)
            or [item.get("arm_id") for item in bindings if isinstance(item, dict)] != expected_ids):
        raise SeriesAdmissionError("series protocol handoff has missing, duplicate, or unordered arm coverage")

    verified: list[dict[str, Any]] = []
    approval_arms: dict[str, str] = {}
    for (arm_id, task, arm), binding in zip(selected, bindings, strict=True):
        if (binding.get("task_id") != task.get("task_id")
                or binding.get("system") != arm.get("system")):
            raise SeriesAdmissionError(f"{arm_id}: handoff arm identity differs from manifest")
        descriptor_path = runtime_root / f"{task['task_id']}.json"
        descriptor = _read(descriptor_path, f"{arm_id} runtime descriptor")
        descriptor_sha = _hash_file(descriptor_path)
        if binding.get("runtime_descriptor_sha256") != descriptor_sha:
            raise SeriesAdmissionError(f"{arm_id}: runtime descriptor was substituted")
        if arm.get("system") == "codex_direct":
            requirement = binding.get("requirement")
            expected_requirement = {
                "authority": "PINNED_PUBLIC_TASK_EVALUATOR",
                "protocol_id": task.get("adapter", {}).get("adapter_id"),
                "protocol_version": task.get("version"),
                "protocol_digest": canonical_sha({
                    "task_id": task.get("task_id"), "version": task.get("version"),
                    "task_sha256": task.get("task_sha256"),
                    "instruction_sha256": task.get("instruction_sha256"),
                    "adapter": task.get("adapter"),
                }),
                "task_sha256": task.get("task_sha256"),
                "instruction_sha256": task.get("instruction_sha256"),
                "runtime_contract_sha256": descriptor.get("mcp_contract_sha256"),
            }
            if (requirement != expected_requirement
                    or descriptor.get("task_id") != task.get("task_id")
                    or descriptor.get("task_sha256") != task.get("task_sha256")
                    or descriptor.get("instruction_sha256") != task.get("instruction_sha256")
                    or not isinstance(requirement.get("runtime_contract_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", requirement["runtime_contract_sha256"])):
                raise SeriesAdmissionError(f"{arm_id}: pinned public evaluator contract does not cover this arm")
            verified.append({"arm_id": arm_id, **requirement,
                             "runtime_descriptor_sha256": descriptor_sha})
        else:
            requirement = binding.get("requirement")
            if (not isinstance(requirement, dict)
                    or requirement.get("authority") != "DURABLE_VERIFIER_APPROVAL"
                    or requirement.get("task_id") != task.get("task_id")
                    or requirement.get("arm_id") != arm_id
                    or requirement.get("source_snapshot_id") != manifest.get("candidate_source_sha")):
                raise SeriesAdmissionError(f"{arm_id}: Full arm lacks a source/task-specific verifier requirement")
            proof = _verify_full_approval(
                binding.get("evidence", {}), arm_id=arm_id, task=task,
                source_sha=manifest["candidate_source_sha"], runtime_descriptor=descriptor,
            )
            if any(requirement.get(key) != proof.get(key) for key in (
                    "protocol_id", "protocol_version", "protocol_digest", "proposal_digest",
                    "approval_digest", "evaluator_bundle_sha256", "evaluator_fixture_sha256")):
                raise SeriesAdmissionError(f"{arm_id}: approval evidence does not satisfy its frozen requirement")
            used = approval_arms.setdefault(proof["approval_digest"], arm_id)
            if used != arm_id:
                raise SeriesAdmissionError("one APPROVE receipt cannot be reused across multiple arms")
            verified.append({"arm_id": arm_id, "task_id": task["task_id"],
                             "runtime_descriptor_sha256": descriptor_sha, **proof})
    return {"status": "SERIES_PROTOCOL_COVERAGE_VERIFIED", "handoff_sha256": digest,
            "manifest_sha256": manifest["manifest_sha256"], "preflight_sha256": _hash_file(preflight_path),
            "batch_index": batch_index, "arm_bindings": verified}


def require_supported_full_protocol_continuation(verified: dict[str, Any]) -> None:
    """Block before grants/dispatch while the Full launcher creates a fresh campaign.

    The immutable handoff binds exact proposal, receipt, and approval digests.
    The current Full launcher creates a fresh campaign and cannot continue that
    exact approved child, so accepting the batch would start provider work before
    knowing whether the fresh receipt is the pinned receipt.
    """
    if any(item.get("authority") == "DURABLE_VERIFIER_APPROVAL"
           for item in verified.get("arm_bindings", []) if isinstance(item, dict)):
        raise SeriesAdmissionError(
            "Full exact-approval continuation is unsupported by the current launcher; "
            "batch denied before provider calls"
        )


def create_series_protocol_handoff(*, manifest_path: Path, preflight_path: Path,
                                   runtime_root: Path, batch_index: int,
                                   arm_bindings: list[dict[str, Any]], output_path: Path,
                                   expires_at: str,
                                   now: datetime | None = None) -> dict[str, Any]:
    """Freeze an owner-reviewable handoff only after validating all arm proofs."""
    manifest_path, preflight_path, output_path = (
        Path(manifest_path), Path(preflight_path), Path(output_path),
    )
    if output_path.exists() or output_path.is_symlink():
        raise SeriesAdmissionError("protocol handoff output must be new; overwrite is forbidden")
    manifest = _read(manifest_path, "manifest")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expiry = _timestamp(expires_at, "handoff expires_at")
    if expiry <= current:
        raise SeriesAdmissionError("protocol handoff expiry must be in the future")
    if expiry - current > timedelta(hours=36):
        raise SeriesAdmissionError("protocol handoff expiry cannot exceed 36 hours")
    unsigned = {
        "schema": HANDOFF_SCHEMA,
        "manifest_sha256": manifest.get("manifest_sha256"),
        "manifest_file_sha256": _hash_file(manifest_path),
        "preflight_sha256": _hash_file(preflight_path),
        "candidate_source_sha": manifest.get("candidate_source_sha"),
        "batch_index": batch_index,
        "created_at": current.isoformat().replace("+00:00", "Z"),
        "expires_at": expiry.isoformat().replace("+00:00", "Z"),
        "arm_bindings": arm_bindings,
    }
    handoff = {**unsigned, "handoff_sha256": canonical_sha(unsigned)}
    if any(parent.is_symlink() for parent in (output_path.parent, *output_path.parent.parents)):
        raise SeriesAdmissionError("protocol handoff output directory contains a symlink")
    output_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(parent.is_symlink() for parent in (output_path.parent, *output_path.parent.parents)):
        raise SeriesAdmissionError("protocol handoff output directory contains a symlink")
    try:
        fd = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError as exc:
        raise SeriesAdmissionError("protocol handoff output already exists") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(handoff, stream, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        verified = verify_series_protocol_handoff(
            manifest_path=manifest_path, preflight_path=preflight_path,
            runtime_root=runtime_root, handoff_path=output_path,
            batch_index=batch_index, now=current,
        )
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise
    return {"handoff": handoff, "verification": verified}


def consume_series_protocol_handoff(*, verified: dict[str, Any], state_root: Path) -> Path:
    """Atomically consume a one-batch handoff; failures/crashes never permit replay."""
    if verified.get("status") != "SERIES_PROTOCOL_COVERAGE_VERIFIED":
        raise SeriesAdmissionError("cannot consume an unverified protocol handoff")
    if not re.fullmatch(r"[0-9a-f]{64}", str(verified.get("handoff_sha256"))):
        raise SeriesAdmissionError("verified protocol handoff digest is invalid")
    root = Path(state_root) / "series-protocol-handoffs"
    if root.is_symlink():
        raise SeriesAdmissionError("protocol handoff ledger is unsafe")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = root / f"{verified['handoff_sha256']}.json"
    payload = {"schema": "bananloop-autonomous-v01-series-protocol-handoff-consumed-v1",
               "handoff_sha256": verified["handoff_sha256"],
               "manifest_sha256": verified["manifest_sha256"],
               "batch_index": verified["batch_index"],
               "consumed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise SeriesAdmissionError("protocol handoff was already consumed; replay is forbidden") from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return target
