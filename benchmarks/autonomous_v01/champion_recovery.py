"""Read-only, fail-closed recovery of a campaign's confirmed Git snapshot."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import json
from contextlib import closing
from pathlib import Path
from typing import Any


class ChampionRecoveryError(ValueError):
    """The durable Champion cannot be proven safe to return."""


def _canonical_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _approved_handoff_source(conn: sqlite3.Connection, campaign_id: str,
                             snapshot_id: str) -> bool:
    """Check a child baseline against its installed, parent-approved protocol handoff."""
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"campaigns", "evaluator_protocol_handoffs"} <= tables:
        return False
    rows = conn.execute(
        "SELECT h.*,c.spec_json,c.spec_hash AS campaign_spec_hash "
        "FROM evaluator_protocol_handoffs h JOIN campaigns c ON c.id=1 "
        "WHERE h.child_campaign_id=?", (campaign_id,),
    ).fetchall()
    if not rows:
        return False
    if len(rows) != 1:
        raise ChampionRecoveryError("child campaign has ambiguous approved protocol handoffs")
    handoff = rows[0]
    try:
        from bananloop.contracts import (
            OptimizationCampaignSpecV2, parse_campaign_spec_document,
        )
        from bananloop.evaluator_verification import (
            MetricDiscoveryProposalV1, VerifierReceiptV1,
        )

        child_spec = parse_campaign_spec_document(handoff["spec_json"])
        if not isinstance(child_spec, OptimizationCampaignSpecV2):
            raise ValueError("child spec is not an optimization spec")
        parent = child_spec.parent
        if (parent is None or child_spec.approved_hash() != handoff["campaign_spec_hash"]
                or handoff["child_spec_hash"] != child_spec.approved_hash()
                or parent.protocol_handoff_digest != handoff["handoff_digest"]
                or parent.parent_campaign_id != handoff["parent_campaign_id"]
                or parent.parent_spec_hash != handoff["parent_spec_hash"]
                or parent.allocation_id != handoff["allocation_id"]
                or child_spec.evaluation.approval_digest != handoff["approval_digest"]
                or child_spec.evaluation.protocol_id != handoff["protocol_id"]
                or child_spec.evaluation.version != handoff["protocol_version"]
                or child_spec.evaluation.content_sha256 != handoff["protocol_digest"]):
            raise ValueError("child spec does not bind the approved protocol handoff")
        payload = json.loads(handoff["payload_json"])
        if (not isinstance(payload, dict)
                or _canonical_digest(payload) != handoff["handoff_digest"]
                or payload.get("schema_version") != 2
                or payload.get("parent_campaign_id") != handoff["parent_campaign_id"]
                or payload.get("parent_spec_hash") != handoff["parent_spec_hash"]
                or payload.get("allocation_id") != handoff["allocation_id"]
                or payload.get("approval_digest") != handoff["approval_digest"]
                or payload.get("receipt_digest") != handoff["receipt_digest"]
                or payload.get("protocol_id") != handoff["protocol_id"]
                or payload.get("protocol_version") != handoff["protocol_version"]
                or payload.get("protocol_digest") != handoff["protocol_digest"]
                or payload.get("source_snapshot_id") != snapshot_id):
            raise ValueError("protocol handoff does not bind this baseline")
        proposal_row = conn.execute(
            "SELECT * FROM evaluator_protocol_proposals WHERE proposal_digest=?",
            (payload.get("proposal_digest"),),
        ).fetchone()
        receipt_row = conn.execute(
            "SELECT * FROM evaluator_verifier_receipts WHERE receipt_digest=?",
            (handoff["receipt_digest"],),
        ).fetchone()
        if proposal_row is None or receipt_row is None:
            raise ValueError("protocol handoff is missing its copied approval records")
        proposal = MetricDiscoveryProposalV1.model_validate_json(proposal_row["proposal_json"])
        receipt = VerifierReceiptV1.model_validate_json(receipt_row["receipt_json"])
        if (proposal.proposal_digest != payload.get("proposal_digest")
                or proposal.campaign_id != handoff["parent_campaign_id"]
                or proposal.spec_hash != handoff["parent_spec_hash"]
                or proposal.source_snapshot_id != snapshot_id
                or proposal.protocol.protocol_id != handoff["protocol_id"]
                or proposal.protocol.version != handoff["protocol_version"]
                or proposal.protocol.content_digest() != handoff["protocol_digest"]
                or receipt.receipt_digest != handoff["receipt_digest"]
                or receipt.proposal_digest != proposal.proposal_digest
                or receipt.campaign_id != handoff["parent_campaign_id"]
                or receipt.spec_hash != handoff["parent_spec_hash"]
                or receipt.source_snapshot_id != snapshot_id
                or receipt.protocol_digest != handoff["protocol_digest"]
                or receipt.decision != "APPROVE"
                or receipt.approval_digest != handoff["approval_digest"]):
            raise ValueError("copied approval records do not bind the handed-off baseline")
    except ChampionRecoveryError:
        raise
    except Exception as exc:
        raise ChampionRecoveryError("child protocol handoff is invalid or incomplete") from exc
    return True


def locate_campaign(child_state_root: Path) -> tuple[Path, str]:
    """Find the single child campaign DB owned by this external Full arm."""
    state_root = child_state_root.absolute()
    if state_root.is_symlink() or not state_root.is_dir():
        raise ChampionRecoveryError("arm campaign state root is missing or unsafe")
    campaigns = state_root / "campaigns"
    if campaigns.is_symlink() or not campaigns.is_dir():
        raise ChampionRecoveryError("arm campaign registry is missing or unsafe")
    matches: list[tuple[Path, str]] = []
    for campaign_root in sorted(campaigns.iterdir()):
        if campaign_root.is_symlink() or not campaign_root.is_dir():
            continue
        database = campaign_root / "campaign.sqlite3"
        if database.is_symlink() or not database.is_file():
            continue
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True,
                                         timeout=1)) as conn:
                tables = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"champion_state", "graph_campaign_identity"} <= tables:
                    continue
                row = conn.execute(
                    "SELECT campaign_id FROM graph_campaign_identity WHERE id=1").fetchone()
                if row is None or row[0] != campaign_root.name:
                    raise ChampionRecoveryError("campaign folder and SQLite identity differ")
                matches.append((campaign_root, str(row[0])))
        except ChampionRecoveryError:
            raise
        except sqlite3.Error as exc:
            raise ChampionRecoveryError("campaign registry contains an unreadable database") from exc
    if len(matches) != 1:
        raise ChampionRecoveryError(
            "arm state must contain exactly one Champion campaign database"
        )
    return matches[0]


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
            conn.row_factory = sqlite3.Row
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
            if state is None:
                raise ChampionRecoveryError("Champion pointer is uninitialized")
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
                if any(row[0] == snapshot for row in approved_sources):
                    detail["baseline_approval_source"] = "LOCAL_PROTOCOL_APPROVAL"
                elif _approved_handoff_source(conn, campaign_id, snapshot):
                    detail["baseline_approval_source"] = "PARENT_PROTOCOL_HANDOFF"
                else:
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
            conn.commit()
            return snapshot, outcome
    except ChampionRecoveryError:
        raise
    except sqlite3.Error as exc:
        raise ChampionRecoveryError(f"campaign database read failed: {type(exc).__name__}") from exc


def materialize_snapshot(child_root: Path, campaign_id: str, snapshot_id: str,
                         destination: Path) -> Path:
    """Verify the stored Git commit and atomically materialize only its tree."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot_id):
        raise ChampionRecoveryError("Champion snapshot identity is invalid")
    key = hashlib.sha256(snapshot_id.encode("ascii")).hexdigest()[:16]
    source = child_root / "s" / campaign_id / key
    try:
        if (source.is_symlink() or not source.is_dir() or child_root.is_symlink()
                or source.resolve() != child_root.resolve() / "s" / campaign_id / key):
            raise ChampionRecoveryError("Champion Git snapshot is missing or unsafe")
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
