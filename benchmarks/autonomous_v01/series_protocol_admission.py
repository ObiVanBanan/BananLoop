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
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from benchmarks.autonomous_v01.runner import canonical_sha
from benchmarks.autonomous_v01.series_authorization import SeriesAdmissionError, _timestamp


HANDOFF_SCHEMA = "bananloop-autonomous-v01-series-protocol-handoff-v1"


def _campaign_state_root(db_path: Path) -> Path:
    """Resolve <state> from the canonical <state>/campaigns/<id>/campaign.sqlite3."""
    db_path = Path(db_path)
    if db_path.name != "campaign.sqlite3" or db_path.parent.parent.name != "campaigns":
        raise SeriesAdmissionError("campaign DB is outside the canonical registry layout")
    return db_path.parent.parent.parent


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


def validate_approved_child_continuation(continuation: dict[str, Any], *,
                                         approval_digest: str,
                                         child_campaign_id: str,
                                         child_spec_hash: str,
                                         source_sha: str,
                                         manifest_sha256: str,
                                         now_epoch: float | None = None,
                                         verify_files: bool = True) -> None:
    """Validate the immutable handoff to the exact approved Optimization child."""
    if not isinstance(continuation, dict):
        raise SeriesAdmissionError("Full exact-approved child continuation is missing")
    digest = continuation.get("continuation_sha256")
    if (not isinstance(digest, str)
            or digest != canonical_sha({k: v for k, v in continuation.items()
                                        if k != "continuation_sha256"})
            or continuation.get("approval_digest") != approval_digest
            or continuation.get("child_campaign_id") != child_campaign_id
            or continuation.get("child_spec_hash") != child_spec_hash
            or continuation.get("source_sha") != source_sha
            or continuation.get("manifest_sha256") != manifest_sha256
            or continuation.get("original_deadline_epoch", 0)
               <= (datetime.now(timezone.utc).timestamp() if now_epoch is None else now_epoch)):
        raise SeriesAdmissionError("Full exact-approved child continuation is stale, mismatched, or expired")
    state_root = Path(str(continuation.get("state_root", "")))
    repo = Path(str(continuation.get("repo_path", "")))
    role_path = Path(str(continuation.get("role_registry_path", "")))
    source_db = Path(str(continuation.get("source_campaign_db", "")))
    child_db = Path(str(continuation.get("child_campaign_db", "")))
    registry_db = Path(str(continuation.get("campaign_registry_db", "")))
    if (not state_root.is_absolute() or not repo.is_absolute() or not role_path.is_absolute()
            or not source_db.is_absolute() or not child_db.is_absolute() or not registry_db.is_absolute()
            or state_root.is_symlink() or repo.is_symlink() or role_path.is_symlink()
            or source_db.is_symlink() or child_db.is_symlink() or registry_db.is_symlink()):
        raise SeriesAdmissionError("Full exact-approved child continuation paths are unsafe")
    if verify_files:
        expected_source_db = state_root / "campaigns" / str(continuation.get("campaign_id")) / "campaign.sqlite3"
        expected_child_db = state_root / "campaigns" / child_campaign_id / "campaign.sqlite3"
        expected_registry_db = state_root / "campaign-registry.sqlite3"
        if (source_db.resolve() != expected_source_db.resolve()
                or child_db.resolve() != expected_child_db.resolve()
                or registry_db.resolve() != expected_registry_db.resolve()
                or not registry_db.is_file()):
            raise SeriesAdmissionError("Full exact-approved child continuation campaign paths changed")
        for path in (source_db, child_db, registry_db):
            for suffix in ("-wal", "-journal"):
                sidecar = Path(f"{path}{suffix}")
                if sidecar.exists() and (sidecar.is_symlink() or sidecar.stat().st_size):
                    raise SeriesAdmissionError("Full exact-approved child continuation has an active SQLite sidecar")
        for path, key in ((source_db, "source_campaign_db_sha256"),
                          (child_db, "child_campaign_db_sha256"),
                          (registry_db, "campaign_registry_sha256"),
                          (role_path, "role_registry_sha256")):
            if _hash_file(path) != continuation.get(key):
                raise SeriesAdmissionError(f"Full exact-approved child continuation pin changed: {key}")
        try:
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
                                  check=True, capture_output=True, text=True, timeout=10).stdout.strip()
            dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain",
                                    "--untracked-files=all"], check=True, capture_output=True,
                                   text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise SeriesAdmissionError("Full exact-approved child continuation source is unavailable") from exc
        if head != source_sha or dirty:
            raise SeriesAdmissionError("Full exact-approved child continuation source pin changed")
        binding = continuation.get("benchmark_binding")
        if (not isinstance(binding, dict)
                or canonical_sha(binding) != continuation.get("benchmark_binding_sha256")
                or binding.get("manifest_sha256") != manifest_sha256):
            raise SeriesAdmissionError("Full exact-approved child continuation benchmark binding changed")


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
    batch_size = plan.get("batch_size")
    if not isinstance(arm_ids, list) or len(arm_ids) != batch_size or len(set(arm_ids)) != batch_size:
        raise SeriesAdmissionError("protocol handoff arm count differs from the frozen batch plan")
    if (manifest.get("execution_profile_id") == "BL-043-12x2-600s-v1"
            and (batch_size != 2 or len({arm_id.split("--")[0] for arm_id in arm_ids}) != 1)):
        raise SeriesAdmissionError("short-profile protocol handoff must cover exactly one complete pair")
    try:
        return [(arm_id, *arm_lookup[arm_id]) for arm_id in arm_ids]
    except KeyError as exc:
        raise SeriesAdmissionError("protocol handoff references an unknown manifest arm") from exc


def _verify_full_approval(binding: dict[str, Any], *, arm_id: str, task: dict[str, Any],
                          source_sha: str, manifest_sha256: str,
                          runtime_descriptor: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="are-full-admission-") as temporary:
        return _verify_full_approval_snapshot(
            binding, arm_id=arm_id, task=task, source_sha=source_sha,
            manifest_sha256=manifest_sha256, runtime_descriptor=runtime_descriptor,
            evidence_root=Path(temporary),
        )


def _verify_full_approval_snapshot(binding: dict[str, Any], *, arm_id: str,
                                   task: dict[str, Any], source_sha: str,
                                   manifest_sha256: str,
                                   runtime_descriptor: dict[str, Any],
                                   evidence_root: Path) -> dict[str, Any]:
    from bananloop.evaluator_verification import (
        MetricDiscoveryProposalV1, VerifierReceiptV1, _REQUIRED_VERIFIER_CHECKS,
    )
    from bananloop.contracts import parse_campaign_spec_document
    fixture_digests = _full_runtime_fixture_digests(runtime_descriptor, arm_id=arm_id)
    evaluator_fixture_digest = fixture_digests["effective_dev_fixture_sha256"]

    db_path = Path(binding.get("source_campaign_db", ""))
    child_db_path = Path(binding.get("approved_child_db", ""))
    state_root = _campaign_state_root(db_path)
    registry_path = state_root / "campaign-registry.sqlite3"
    # Bind approval to the exact durable allocation registry as well as the
    # parent and child databases; all three are consumed as one handoff.
    if (binding.get("campaign_registry_db") != str(registry_path)
            or not isinstance(binding.get("campaign_registry_sha256"), str)):
        raise SeriesAdmissionError(f"{arm_id}: durable campaign registry handoff pin is missing")
    database_inputs = (
            (db_path, binding.get("source_campaign_db_sha256"), "source approval"),
            (child_db_path, binding.get("approved_child_db_sha256"), "approved child handoff"))
    for path, digest, label in database_inputs:
        if (not path.is_absolute() or path.is_symlink() or not path.is_file()
                or any(parent.is_symlink() for parent in path.parents)):
            raise SeriesAdmissionError(f"{arm_id}: {label} database is missing or unsafe")
    for path in (db_path, child_db_path, registry_path):
        for suffix in ("-wal", "-journal"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists() and (sidecar.is_symlink() or sidecar.stat().st_size):
                raise SeriesAdmissionError(f"{arm_id}: active SQLite sidecar blocks pinned admission")
    try:
        # Pin source, child and registry once, then use only those snapshots
        # for the receipt, child, saga, allocation and active-owner checks.
        if (registry_path.is_symlink() or not registry_path.is_file()
                or any(parent.is_symlink() for parent in registry_path.parents)):
            raise SeriesAdmissionError(f"{arm_id}: campaign registry is missing or unsafe")
        snapshots = []
        digests = []
        for index, (path, expected_digest, label) in enumerate(database_inputs):
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if digest != expected_digest:
                raise SeriesAdmissionError(f"{arm_id}: {label} database hash changed")
            snapshot = evidence_root / f"evidence-{index}.sqlite3"
            snapshot.write_bytes(raw)
            if os.name != "nt":
                snapshot.chmod(0o400)
            snapshots.append(snapshot)
            digests.append(digest)
        registry_raw = registry_path.read_bytes()
        registry_db_sha256 = hashlib.sha256(registry_raw).hexdigest()
        if registry_db_sha256 != binding.get("campaign_registry_sha256"):
            raise SeriesAdmissionError(f"{arm_id}: durable campaign registry handoff hash changed")
        registry_snapshot = evidence_root / "evidence-registry.sqlite3"
        registry_snapshot.write_bytes(registry_raw)
        if os.name != "nt":
            registry_snapshot.chmod(0o400)
        source_db_sha256, child_db_sha256 = digests
        source_snapshot, child_snapshot = snapshots
        uri = source_snapshot.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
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
        with closing(sqlite3.connect(child_uri, uri=True, timeout=5)) as child_db:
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
        from bananloop.v2_pivot_handoff import verified_pivot_handoff
        child_for_handoff = parse_campaign_spec_document(child_row["spec_json"])
        if child_for_handoff.parent is None:
            raise SeriesAdmissionError(f"{arm_id}: approved child has no immutable pivot parent")
        grant = verified_pivot_handoff(
            source_snapshot, registry_snapshot, campaign_id=receipt.campaign_id,
            spec_hash=receipt.spec_hash,
            proposal_id=child_for_handoff.parent.pivot_proposal_id,
            proposal_digest=child_for_handoff.parent.pivot_proposal_digest,
            child_id=binding["child_campaign_id"],
            child_spec_hash=binding["child_spec_hash"],
            allocation_id=child_for_handoff.parent.allocation_id,
            approval_digest=receipt.approval_digest,
        )
        if grant is None or grant.deadline_epoch <= datetime.now(timezone.utc).timestamp():
            raise SeriesAdmissionError(f"{arm_id}: original Full Optimization child grant is expired or absent")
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
    # Pin a real, resumable child campaign and its repository/role context into
    # the ARE handoff.  The Full worker consumes this child directly; it must
    # never start a second Exploration that could mint a different proposal.
    expected_source_db = state_root / "campaigns" / receipt.campaign_id / "campaign.sqlite3"
    expected_child_db = state_root / "campaigns" / binding.get("child_campaign_id", "") / "campaign.sqlite3"
    if (db_path.resolve() != expected_source_db.resolve()
            or child_db_path.resolve() != expected_child_db.resolve()
            or not (state_root / "campaign-registry.sqlite3").is_file()):
        raise SeriesAdmissionError(f"{arm_id}: Full campaign is outside its durable registry root")
    role_registry_path = Path(binding.get("role_registry_path", ""))
    if (not role_registry_path.is_absolute() or role_registry_path.is_symlink()
            or not role_registry_path.is_file()):
        raise SeriesAdmissionError(f"{arm_id}: approved Full role registry is missing or unsafe")
    from bananloop.roles import RoleRegistryV1
    try:
        roles = RoleRegistryV1.load(role_registry_path, expected_digest=source_spec.role_registry_digest)
    except Exception as exc:
        raise SeriesAdmissionError(f"{arm_id}: approved Full role registry digest differs") from exc
    del roles
    continuation_repo = Path(source_spec.source_repo).expanduser()
    if continuation_repo.is_symlink() or not continuation_repo.is_dir():
        raise SeriesAdmissionError(f"{arm_id}: approved Full continuation repository is missing or unsafe")
    try:
        repo_head = subprocess.run(["git", "-C", str(continuation_repo), "rev-parse", "--verify", "HEAD"],
                                   check=True, capture_output=True, text=True).stdout.strip()
        repo_dirty = subprocess.run(["git", "-C", str(continuation_repo), "status", "--porcelain",
                                     "--untracked-files=all"], check=True, capture_output=True,
                                    text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SeriesAdmissionError(f"{arm_id}: approved Full continuation repository cannot be verified") from exc
    if repo_head != source_sha or repo_dirty:
        raise SeriesAdmissionError(f"{arm_id}: approved Full continuation repository is not clean at source pin")
    from bananloop.v2_campaign_cli import _read_benchmark_binding
    benchmark_binding = _read_benchmark_binding(source_spec.goal)
    if (benchmark_binding.get("task_id") != task.get("task_id")
            or benchmark_binding.get("manifest_sha256") != manifest_sha256
            or benchmark_binding.get("evaluator_fixture_sha256") != binding.get("evaluator_fixture_sha256")
            or benchmark_binding.get("evaluator_bundle_sha256") != binding.get("evaluator_bundle_sha256")
            or source_spec.base_commit != source_sha
            or source_spec.evaluator_fixture_digest != binding.get("evaluator_fixture_sha256")):
        raise SeriesAdmissionError(f"{arm_id}: approved child benchmark binding differs from the frozen manifest")
    continuation = {
        "campaign_id": receipt.campaign_id,
        "campaign_spec_hash": receipt.spec_hash,
        "child_campaign_id": binding["child_campaign_id"],
        "child_spec_hash": binding["child_spec_hash"],
        "proposal_id": child_spec.parent.pivot_proposal_id,
        "proposal_digest": child_spec.parent.pivot_proposal_digest,
        "allocation_id": child_spec.parent.allocation_id,
        "approval_digest": receipt.approval_digest,
        "original_deadline_epoch": grant.deadline_epoch,
        "source_sha": source_sha,
        "manifest_sha256": manifest_sha256,
        "state_root": str(state_root.resolve()),
        "repo_path": str(continuation_repo.resolve()),
        "source_campaign_db": str(db_path.resolve()),
        "source_campaign_db_sha256": source_db_sha256,
        "child_campaign_db": str(child_db_path.resolve()),
        "child_campaign_db_sha256": child_db_sha256,
        "campaign_registry_db": str(registry_path.resolve()),
        "campaign_registry_sha256": registry_db_sha256,
        "role_registry_path": str(role_registry_path.resolve()),
        "role_registry_sha256": _hash_file(role_registry_path),
        "benchmark_binding": benchmark_binding,
        "benchmark_binding_sha256": canonical_sha(benchmark_binding),
        "changed_paths": list(child_spec.autonomy.scope.allowed_paths),
        "child_candidate_iteration_cap": child_spec.max_candidate_iterations,
        "child_agent_call_ceiling": child_spec.budget.max_agent_calls,
        "child_evaluator_call_ceiling": child_spec.budget.max_evaluator_calls,
    }
    continuation["continuation_sha256"] = canonical_sha(continuation)
    validate_approved_child_continuation(
        continuation, approval_digest=receipt.approval_digest,
        child_campaign_id=binding["child_campaign_id"],
        child_spec_hash=binding["child_spec_hash"], source_sha=source_sha,
        manifest_sha256=manifest_sha256,
    )
    return {"authority": "DURABLE_VERIFIER_APPROVAL", "campaign_id": receipt.campaign_id,
            "spec_hash": receipt.spec_hash, "proposal_digest": proposal.proposal_digest,
            "receipt_digest": receipt.receipt_digest, "approval_digest": receipt.approval_digest,
            "child_campaign_id": binding.get("child_campaign_id"),
            "child_spec_hash": binding.get("child_spec_hash"),
            "protocol_id": protocol.protocol_id, "protocol_version": protocol.version,
            "protocol_digest": protocol.content_digest(),
            "evaluator_bundle_sha256": protocol.evaluator_bundle_sha256,
            "evaluator_fixture_sha256": evaluator_fixture_digest,
            "source_snapshot_id": source_sha, "continuation": continuation}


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
                source_sha=manifest["candidate_source_sha"],
                manifest_sha256=manifest["manifest_sha256"], runtime_descriptor=descriptor,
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


def require_supported_full_protocol_continuation(verified: dict[str, Any], *,
                                                verify_files: bool = True) -> None:
    """Require every Full arm to carry an exact, directly resumable child."""
    for item in verified.get("arm_bindings", []):
        if not isinstance(item, dict) or item.get("authority") != "DURABLE_VERIFIER_APPROVAL":
            continue
        continuation = item.get("continuation")
        if not isinstance(continuation, dict):
            raise SeriesAdmissionError("Full exact-approved child continuation is missing; batch denied before provider calls")
        try:
            validate_approved_child_continuation(
                continuation, approval_digest=item.get("approval_digest"),
                child_campaign_id=item.get("child_campaign_id"),
                child_spec_hash=item.get("child_spec_hash"),
                source_sha=item.get("source_snapshot_id"),
                manifest_sha256=verified.get("manifest_sha256"),
                verify_files=verify_files,
            )
        except SeriesAdmissionError as exc:
            raise SeriesAdmissionError(
                f"Full exact-approved child continuation is invalid; batch denied before provider calls: {exc}"
            ) from exc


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
