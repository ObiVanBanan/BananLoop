"""Read-only, fail-closed recovery of a campaign's confirmed Git snapshot."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any


class ChampionRecoveryError(ValueError):
    """The durable Champion cannot be proven safe to return."""


def _inherited_protocol_approves_baseline(conn: sqlite3.Connection, campaign_id: str,
                                          snapshot_id: str) -> bool:
    """Validate a pivot child's copied, parent-owned protocol approval handoff."""
    try:
        conn.row_factory = sqlite3.Row
        from bananloop.contracts import OptimizationCampaignSpecV2, parse_campaign_spec_document
        from bananloop.evaluator_verification import (
            MetricDiscoveryProposalV1, VerifierReceiptV1, _digest,
        )

        campaign = conn.execute(
            "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
        ).fetchone()
        if campaign is None:
            return False
        spec = parse_campaign_spec_document(campaign["spec_json"])
        if (not isinstance(spec, OptimizationCampaignSpecV2)
                or spec.parent is None
                or spec.parent.parent_campaign_id == campaign_id
                or spec.approved_hash() != campaign["spec_hash"]
                or spec.parent.protocol_handoff_digest is None):
            return False
        lineage = spec.parent
        handoff = conn.execute(
            "SELECT * FROM evaluator_protocol_handoffs WHERE handoff_digest=? "
            "AND child_campaign_id=?",
            (lineage.protocol_handoff_digest, campaign_id),
        ).fetchone()
        if handoff is None:
            return False
        payload = json.loads(handoff["payload_json"])
        if (_digest(payload) != lineage.protocol_handoff_digest
                or handoff["child_spec_hash"] != campaign["spec_hash"]
                or handoff["parent_campaign_id"] != lineage.parent_campaign_id
                or handoff["parent_spec_hash"] != lineage.parent_spec_hash
                or handoff["allocation_id"] != lineage.allocation_id
                or handoff["approval_digest"] != spec.evaluation.approval_digest
                or handoff["protocol_id"] != spec.evaluation.protocol_id
                or handoff["protocol_version"] != spec.evaluation.version
                or handoff["protocol_digest"] != spec.evaluation.content_sha256
                or payload.get("source_snapshot_id") != snapshot_id):
            return False
        row = conn.execute(
            "SELECT p.proposal_json,v.receipt_json FROM evaluator_protocol_proposals p "
            "JOIN evaluator_verifier_receipts v ON v.proposal_digest=p.proposal_digest "
            "WHERE p.proposal_digest=? AND p.campaign_id=? AND p.spec_hash=? "
            "AND p.source_snapshot_id=? AND p.protocol_id=? AND p.protocol_version=? "
            "AND p.protocol_digest=? AND v.receipt_digest=? AND v.campaign_id=? "
            "AND v.spec_hash=? AND v.approval_digest=? AND v.protocol_digest=? "
            "AND v.decision='APPROVE'",
            (payload.get("proposal_digest"), lineage.parent_campaign_id,
             lineage.parent_spec_hash, snapshot_id, spec.evaluation.protocol_id,
             spec.evaluation.version, spec.evaluation.content_sha256,
             handoff["receipt_digest"], lineage.parent_campaign_id,
             lineage.parent_spec_hash, spec.evaluation.approval_digest,
             spec.evaluation.content_sha256),
        ).fetchone()
        if row is None:
            return False
        proposal = MetricDiscoveryProposalV1.model_validate_json(row["proposal_json"])
        receipt = VerifierReceiptV1.model_validate_json(row["receipt_json"])
        return (
            proposal.proposal_digest == payload.get("proposal_digest")
            and proposal.campaign_id == lineage.parent_campaign_id
            and proposal.spec_hash == lineage.parent_spec_hash
            and proposal.source_snapshot_id == snapshot_id
            and proposal.protocol.protocol_id == spec.evaluation.protocol_id
            and proposal.protocol.version == spec.evaluation.version
            and proposal.protocol.content_digest() == spec.evaluation.content_sha256
            and receipt.receipt_digest == handoff["receipt_digest"]
            and receipt.proposal_digest == proposal.proposal_digest
            and receipt.campaign_id == lineage.parent_campaign_id
            and receipt.spec_hash == lineage.parent_spec_hash
            and receipt.approval_digest == spec.evaluation.approval_digest
            and receipt.decision == "APPROVE"
        )
    except Exception:
        return False


def locate_campaign(state_root: Path, campaign_id: str) -> tuple[Path, str]:
    """Resolve one approved child DB from the shared ``state/campaigns`` tree.

    Campaign state is stored as ``state_root/campaigns/<campaign_id>`` and may
    contain both parent and child databases. Recovery must therefore use the
    exact child identity bound by the approved continuation instead of assuming
    a per-arm subdirectory or scanning for a sole database.
    """
    state_root = Path(state_root).absolute()
    if (state_root.is_symlink() or not state_root.is_dir()
            or not isinstance(campaign_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", campaign_id)):
        raise ChampionRecoveryError("arm campaign state root or child identity is missing or unsafe")
    campaigns = state_root / "campaigns"
    if campaigns.is_symlink() or not campaigns.is_dir():
        raise ChampionRecoveryError("arm campaign registry is missing or unsafe")
    campaign_root = campaigns / campaign_id
    if (campaign_root.is_symlink() or not campaign_root.is_dir()
            or campaign_root.resolve().parent != campaigns.resolve()):
        raise ChampionRecoveryError("approved child campaign root is missing or unsafe")
    database = campaign_root / "campaign.sqlite3"
    if database.is_symlink() or not database.is_file():
        raise ChampionRecoveryError("approved child campaign database is missing or unsafe")
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1)) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "graph_campaign_identity" not in tables:
                raise ChampionRecoveryError("child campaign database lacks its identity table")
            row = conn.execute(
                "SELECT campaign_id FROM graph_campaign_identity WHERE id=1").fetchone()
            if row is None or row[0] != campaign_id:
                raise ChampionRecoveryError("campaign folder and SQLite identity differ")
    except ChampionRecoveryError:
        raise
    except sqlite3.Error as exc:
        raise ChampionRecoveryError("approved child campaign database is unreadable") from exc
    return campaign_root, campaign_id


def resolve_champion(child_root: Path, campaign_id: str, *,
                     diagnostics: dict[str, Any] | None = None) -> tuple[str, str]:
    """Read the current pointer in SQLite and prove it is a promotion or baseline."""
    detail = diagnostics if diagnostics is not None else {}
    database = child_root / "campaign.sqlite3"
    detail["database"] = str(database)
    if database.is_symlink() or not database.is_file():
        raise ChampionRecoveryError("campaign database is missing or unsafe")
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1)) as conn:
            conn.execute("BEGIN")
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ChampionRecoveryError("campaign database integrity check failed")
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"graph_campaign_identity", "champion_state", "champion_promotion_history",
                        "evaluator_protocol_proposals", "evaluator_verifier_receipts",
                        "evaluator_integration_receipts", "evaluator_integration_evidence"}
            if not required <= tables:
                raise ChampionRecoveryError("campaign database is missing recovery tables")
            identity = conn.execute(
                "SELECT campaign_id FROM graph_campaign_identity WHERE id=1").fetchone()
            if identity is None or identity[0] != campaign_id:
                raise ChampionRecoveryError("campaign database identity mismatch")
            state = conn.execute(
                "SELECT campaign_id,snapshot_id,revision FROM champion_state WHERE id=1").fetchone()
            recovered_from_handoff = False
            if state is None:
                # A pivot child can fail before its first Optimization transaction
                # seeds champion_state. In that case, recover only the exact baseline
                # proven by the parent-owned protocol handoff, and only when no
                # promotion or passing Integration evidence exists.
                history_count = conn.execute(
                    "SELECT COUNT(*) FROM champion_promotion_history WHERE campaign_id=?",
                    (campaign_id,),
                ).fetchone()[0]
                passing_receipts = conn.execute(
                    "SELECT COUNT(*) FROM evaluator_integration_receipts "
                    "WHERE campaign_id=? AND decision='PASS'", (campaign_id,),
                ).fetchone()[0]
                passing_evidence = conn.execute(
                    "SELECT COUNT(*) FROM evaluator_integration_evidence "
                    "WHERE json_extract(evidence_json,'$.campaign_id')=? "
                    "AND json_extract(evidence_json,'$.decision')='PASS'", (campaign_id,),
                ).fetchone()[0]
                campaign = conn.execute(
                    "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
                ).fetchone()
                if history_count or passing_receipts or passing_evidence:
                    raise ChampionRecoveryError(
                        "uninitialized Champion pointer conflicts with promotion evidence"
                    )
                if campaign is None:
                    raise ChampionRecoveryError("uninitialized Champion has no bound campaign spec")
                try:
                    from bananloop.contracts import parse_campaign_spec_document
                    spec = parse_campaign_spec_document(campaign[0])
                except (ValueError, TypeError) as exc:
                    raise ChampionRecoveryError("uninitialized Champion campaign spec is invalid") from exc
                baseline = getattr(spec, "base_commit", None)
                if (spec.approved_hash() != campaign[1]
                        or not isinstance(baseline, str)
                        or not _inherited_protocol_approves_baseline(conn, campaign_id, baseline)):
                    raise ChampionRecoveryError(
                        "uninitialized Champion lacks a valid inherited baseline handoff"
                    )
                state = (campaign_id, baseline, 0)
                recovered_from_handoff = True
            db_campaign, snapshot, revision = state
            if db_campaign != campaign_id or type(revision) is not int or revision < 0:
                raise ChampionRecoveryError("Champion pointer identity or revision is invalid")
            history = conn.execute(
                "SELECT revision,promoted_snapshot_id,integration_receipt_digest "
                "FROM champion_promotion_history WHERE campaign_id=? ORDER BY revision",
                (campaign_id,),
            ).fetchall()
            if revision == 0:
                if history:
                    raise ChampionRecoveryError("baseline pointer conflicts with promotion history")
                approved_sources = conn.execute(
                    "SELECT p.source_snapshot_id FROM evaluator_verifier_receipts v "
                    "JOIN evaluator_protocol_proposals p ON p.proposal_digest=v.proposal_digest "
                    "WHERE v.campaign_id=? AND p.campaign_id=? AND v.decision='APPROVE'",
                    (campaign_id, campaign_id),
                ).fetchall()
                if (not any(row[0] == snapshot for row in approved_sources)
                        and not _inherited_protocol_approves_baseline(conn, campaign_id, snapshot)):
                    raise ChampionRecoveryError("baseline pointer is not bound to approved campaign source")
                outcome = "NO_IMPROVEMENT"
            else:
                if len(history) != revision or any(
                    int(row[0]) != index for index, row in enumerate(history, start=1)
                ):
                    raise ChampionRecoveryError("Champion promotion history is incomplete")
                latest = history[-1]
                if latest[0] != revision or latest[1] != snapshot:
                    raise ChampionRecoveryError("Champion pointer differs from promotion history")
                receipt_row = conn.execute(
                    "SELECT candidate_snapshot_id,receipt_json,core_evidence_digest "
                    "FROM evaluator_integration_receipts "
                    "WHERE receipt_digest=? AND campaign_id=? AND decision='PASS'",
                    (latest[2], campaign_id),
                ).fetchone()
                if receipt_row is None or receipt_row[0] != snapshot:
                    raise ChampionRecoveryError("Champion promotion lacks its trusted PASS receipt")
                try:
                    from bananloop.evaluator_verification import (
                        IntegrationCoreEvidenceV1, IntegrationVerifierReceiptV1,
                    )

                    receipt = IntegrationVerifierReceiptV1.model_validate_json(receipt_row[1])
                    evidence_row = conn.execute(
                        "SELECT evidence_json FROM evaluator_integration_evidence "
                        "WHERE evidence_digest=?", (receipt_row[2],),
                    ).fetchone()
                    evidence = (IntegrationCoreEvidenceV1.model_validate_json(evidence_row[0])
                                if evidence_row else None)
                except (ImportError, ValueError, TypeError) as exc:
                    raise ChampionRecoveryError("Champion PASS evidence is corrupt") from exc
                if (receipt.receipt_digest != latest[2] or receipt.campaign_id != campaign_id
                        or receipt.candidate_snapshot_id != snapshot or receipt.decision != "PASS"
                        or receipt.core_evidence_digest != receipt_row[2] or evidence is None
                        or evidence.evidence_digest != receipt_row[2]
                        or evidence.campaign_id != campaign_id
                        or evidence.candidate_snapshot_id != snapshot or evidence.decision != "PASS"):
                    raise ChampionRecoveryError("Champion PASS evidence does not bind the current pointer")
                outcome = "CHAMPION_RECOVERED"
            if not isinstance(snapshot, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot):
                raise ChampionRecoveryError("Champion snapshot identity is invalid")
            detail.update(lookup=outcome, snapshot_id=snapshot, selected_revision=revision)
            if recovered_from_handoff:
                detail["recovered_from"] = "validated_parent_protocol_handoff"
            conn.commit()
            return snapshot, outcome
    except ChampionRecoveryError:
        raise
    except sqlite3.Error as exc:
        raise ChampionRecoveryError(f"campaign database read failed: {type(exc).__name__}") from exc


def materialize_snapshot(child_root: Path, campaign_id: str, snapshot_id: str,
                         destination: Path) -> Path:
    """Verify the stored commit (or bound baseline source) and materialize its tree."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot_id):
        raise ChampionRecoveryError("Champion snapshot identity is invalid")
    key = hashlib.sha256(snapshot_id.encode("ascii")).hexdigest()[:16]
    source = child_root / "s" / campaign_id / key
    try:
        if child_root.is_symlink():
            raise ChampionRecoveryError("campaign root is unsafe")
        if not source.is_dir() or source.is_symlink():
            # A campaign's original source is not otherwise copied into its
            # private candidate snapshot store. Permit that baseline only when
            # the read-only resolver proves it is still the approved Champion.
            selected, _ = resolve_champion(child_root, campaign_id)
            if selected != snapshot_id:
                raise ChampionRecoveryError("missing snapshot is not the approved Champion baseline")
            from bananloop.contracts import parse_campaign_spec_document
            database = child_root / "campaign.sqlite3"
            try:
                with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True,
                                             timeout=1)) as conn:
                    row = conn.execute(
                        "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
                    ).fetchone()
            except sqlite3.Error as exc:
                raise ChampionRecoveryError("Champion Git snapshot is missing or unsafe") from exc
            if row is None:
                raise ChampionRecoveryError("baseline campaign spec is missing")
            spec = parse_campaign_spec_document(row[0])
            if spec.approved_hash() != row[1] or spec.base_commit != snapshot_id:
                raise ChampionRecoveryError("source repository is not bound to the approved baseline")
            arm_root = child_root.parents[3].resolve()
            candidate_source = Path(spec.source_repo)
            if (not candidate_source.is_absolute() or candidate_source.is_symlink()
                    or not candidate_source.is_dir()):
                raise ChampionRecoveryError("baseline source repository is missing or unsafe")
            source = candidate_source.resolve()
            if not source.is_relative_to(arm_root):
                raise ChampionRecoveryError("baseline source repository escapes the arm artifact root")
            source_head = subprocess.check_output(
                ["git", "-C", str(source), "rev-parse", "--verify", "HEAD^{commit}"],
                stderr=subprocess.PIPE, text=True, timeout=15,
            ).strip()
            if source_head != snapshot_id:
                raise ChampionRecoveryError("baseline source Git HEAD differs from SQLite pointer")
            if subprocess.check_output(
                ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"],
                stderr=subprocess.PIPE, timeout=15,
            ).strip():
                raise ChampionRecoveryError("baseline source has modified tracked files")
        elif source.resolve() != child_root.resolve() / "s" / campaign_id / key:
            raise ChampionRecoveryError("Champion Git snapshot is unsafe")
        commit = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "--verify", "HEAD^{commit}"],
            stderr=subprocess.PIPE, text=True, timeout=15,
        ).strip()
        if commit != snapshot_id:
            raise ChampionRecoveryError("Champion Git HEAD differs from SQLite pointer")
        if subprocess.check_output(
            ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"],
            stderr=subprocess.PIPE, timeout=15,
        ).strip():
            raise ChampionRecoveryError("Champion Git snapshot has modified tracked files")
        destination = destination.absolute()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() or destination.is_symlink():
            raise ChampionRecoveryError("recovery destination already exists")
        with tempfile.TemporaryDirectory(prefix=".champion-recovery-", dir=destination.parent) as tmp:
            checkout = Path(tmp) / "checkout"
            subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", "--quiet",
                            str(source), str(checkout)], check=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=60)
            subprocess.run(["git", "-C", str(checkout), "checkout", "--detach", "--quiet",
                            snapshot_id], check=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=30)
            exported = subprocess.check_output(
                ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD^{commit}"],
                stderr=subprocess.PIPE, text=True, timeout=15,
            ).strip()
            if exported != snapshot_id:
                raise ChampionRecoveryError("materialized Git HEAD differs from SQLite pointer")
            os.rename(checkout, destination)
        return destination
    except ChampionRecoveryError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise ChampionRecoveryError(f"Champion Git snapshot verification failed: {type(exc).__name__}") from exc
