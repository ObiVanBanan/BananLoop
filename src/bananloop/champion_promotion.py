"""Core-owned, conditional promotion of a verified Optimization candidate.

Node completion and integration PASS are evidence for promotion, not promotion
itself. The champion pointer changes only through this explicit CAS operation.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .evaluator_verification import EvaluatorProtocolAuthority, EvaluatorVerificationError
from .evaluator_verification import IntegrationCoreEvidenceV1


class ChampionPromotionError(RuntimeError):
    """A candidate is ineligible or lost the champion compare-and-swap."""


class ChampionPromotionService:
    """Campaign-scoped champion pointer guarded by a trusted integration PASS."""

    def __init__(self, connection: sqlite3.Connection, authority: EvaluatorProtocolAuthority):
        self.conn = connection
        self.authority = authority
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS champion_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                campaign_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK(revision >= 0)
            )"""
        )
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS champion_metric_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                campaign_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                metric_field TEXT NOT NULL,
                direction TEXT NOT NULL CHECK(direction IN ('MAXIMIZE','MINIMIZE')),
                value REAL NOT NULL,
                evidence_digest TEXT NOT NULL
            )"""
        )
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS champion_promotion_history (
                revision INTEGER PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                previous_snapshot_id TEXT NOT NULL,
                promoted_snapshot_id TEXT NOT NULL,
                integration_receipt_digest TEXT NOT NULL UNIQUE
            )"""
        )
        self.conn.execute(
            """CREATE TRIGGER IF NOT EXISTS champion_history_no_update
               BEFORE UPDATE ON champion_promotion_history BEGIN
               SELECT RAISE(ABORT,'champion promotion history is immutable'); END"""
        )
        self.conn.execute(
            """CREATE TRIGGER IF NOT EXISTS champion_history_no_delete
               BEFORE DELETE ON champion_promotion_history BEGIN
               SELECT RAISE(ABORT,'champion promotion history is immutable'); END"""
        )

    def initialize(self, *, campaign_id: str, source_snapshot_id: str) -> dict[str, Any]:
        """Pin the initial champion to the campaign's approved source snapshot."""
        if not campaign_id or not source_snapshot_id:
            raise ChampionPromotionError("initial champion requires campaign and source identities")
        nested = self.conn.in_transaction
        savepoint = "champion_initialize_nested"
        self.conn.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT campaign_id,snapshot_id,revision FROM champion_state WHERE id=1").fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO champion_state(id,campaign_id,snapshot_id,revision) VALUES(1,?,?,0)",
                    (campaign_id, source_snapshot_id),
                )
            elif row[0] != campaign_id:
                raise ChampionPromotionError("champion is already initialized to a different campaign")
            result = self.current()
            self.conn.execute(f"RELEASE SAVEPOINT {savepoint}" if nested else "COMMIT")
            return result
        except Exception:
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.conn.rollback()
            raise

    def current(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT campaign_id,snapshot_id,revision FROM champion_state WHERE id=1"
        ).fetchone()
        if row is None:
            raise ChampionPromotionError("champion has not been initialized")
        return {"campaign_id": row[0], "snapshot_id": row[1], "revision": int(row[2])}

    def _verified_receipt_evidence(
        self, *, campaign_id: str, candidate_snapshot_id: str,
        integration_receipt_digest: str, spec_hash: str, source_snapshot_id: str,
        approval_digest: str, protocol_digest: str,
    ):
        try:
            receipt = self.authority.require_integration_decision(
                integration_receipt_digest, decision="PASS", campaign_id=campaign_id,
                approval_digest=approval_digest, spec_hash=spec_hash,
                source_snapshot_id=source_snapshot_id, protocol_digest=protocol_digest,
                candidate_snapshot_id=candidate_snapshot_id,
            )
        except EvaluatorVerificationError as exc:
            raise ChampionPromotionError("operation requires an exact trusted integration PASS") from exc
        evidence_row = self.conn.execute(
            "SELECT evidence_json FROM evaluator_integration_evidence WHERE evidence_digest=?",
            (receipt.core_evidence_digest,),
        ).fetchone()
        if evidence_row is None:
            raise ChampionPromotionError("trusted integration metric evidence is missing")
        try:
            evidence = IntegrationCoreEvidenceV1.model_validate_json(evidence_row[0])
        except Exception as exc:
            raise ChampionPromotionError("trusted integration metric evidence is corrupt") from exc
        if (evidence.evidence_digest != receipt.core_evidence_digest
                or evidence.decision != "PASS" or evidence.campaign_id != campaign_id
                or evidence.source_snapshot_id != source_snapshot_id
                or evidence.candidate_snapshot_id != candidate_snapshot_id
                or evidence.protocol_digest != protocol_digest):
            raise ChampionPromotionError("trusted integration metric evidence is stale")
        return receipt, evidence

    def anchor_baseline(
        self, *, campaign_id: str, expected_snapshot_id: str, expected_revision: int,
        candidate_snapshot_id: str, integration_receipt_digest: str,
        spec_hash: str, source_snapshot_id: str, approval_digest: str,
        protocol_digest: str,
    ) -> dict[str, Any]:
        """Persist the source score before attempting the independently guarded promotion."""
        receipt, evidence = self._verified_receipt_evidence(
            campaign_id=campaign_id, candidate_snapshot_id=candidate_snapshot_id,
            integration_receipt_digest=integration_receipt_digest, spec_hash=spec_hash,
            source_snapshot_id=source_snapshot_id, approval_digest=approval_digest,
            protocol_digest=protocol_digest,
        )
        nested = self.conn.in_transaction
        savepoint = "champion_anchor_nested"
        self.conn.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")
        try:
            current = self.current()
            if (current["campaign_id"] != campaign_id
                    or current["snapshot_id"] != expected_snapshot_id
                    or current["revision"] != expected_revision):
                raise ChampionPromotionError("stale champion expectation; baseline must be reconsidered")
            row = self.conn.execute(
                "SELECT campaign_id,snapshot_id,metric_field,direction,value,evidence_digest "
                "FROM champion_metric_state WHERE id=1",
            ).fetchone()
            if row is None:
                if current["snapshot_id"] != evidence.source_snapshot_id:
                    raise ChampionPromotionError("champion baseline metric is unavailable for current snapshot")
                self.conn.execute(
                    """INSERT INTO champion_metric_state
                       (id,campaign_id,snapshot_id,metric_field,direction,value,evidence_digest)
                       VALUES(1,?,?,?,?,?,?)""",
                    (campaign_id, source_snapshot_id, evidence.metric_field, evidence.direction,
                     evidence.baseline_metric, receipt.core_evidence_digest),
                )
            elif (row[0] != campaign_id or row[1] != current["snapshot_id"]
                    or row[2] != evidence.metric_field or row[3] != evidence.direction):
                raise ChampionPromotionError("champion baseline metric is stale or incompatible")
            result = {**current, "metric_anchored": True}
            self.conn.execute(f"RELEASE SAVEPOINT {savepoint}" if nested else "COMMIT")
            return result
        except Exception:
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.conn.rollback()
            raise

    def promote(
        self, *, campaign_id: str, expected_snapshot_id: str, expected_revision: int,
        candidate_snapshot_id: str, integration_receipt_digest: str,
        spec_hash: str, source_snapshot_id: str, approval_digest: str,
        protocol_digest: str,
    ) -> dict[str, Any]:
        """Promote only the exact candidate covered by a durable trusted PASS receipt."""
        try:
            receipt = self.authority.require_integration_decision(
                integration_receipt_digest, decision="PASS", campaign_id=campaign_id,
                approval_digest=approval_digest, spec_hash=spec_hash,
                source_snapshot_id=source_snapshot_id, protocol_digest=protocol_digest,
                candidate_snapshot_id=candidate_snapshot_id,
            )
        except EvaluatorVerificationError as exc:
            raise ChampionPromotionError("promotion requires an exact trusted integration PASS") from exc
        nested = self.conn.in_transaction
        savepoint = "champion_promote_nested"
        self.conn.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")

        def commit_boundary(*, reopen: bool = False) -> None:
            if nested:
                self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                if reopen:
                    self.conn.execute(f"SAVEPOINT {savepoint}")
            else:
                self.conn.commit()
                if reopen:
                    self.conn.execute("BEGIN IMMEDIATE")
        try:
            evidence_row = self.conn.execute(
                "SELECT evidence_json FROM evaluator_integration_evidence WHERE evidence_digest=?",
                (receipt.core_evidence_digest,),
            ).fetchone()
            if evidence_row is None:
                raise ChampionPromotionError("trusted integration metric evidence is missing")
            try:
                evidence = IntegrationCoreEvidenceV1.model_validate_json(evidence_row[0])
            except Exception as exc:
                raise ChampionPromotionError("trusted integration metric evidence is corrupt") from exc
            if (evidence.evidence_digest != receipt.core_evidence_digest
                    or evidence.decision != "PASS" or evidence.campaign_id != campaign_id
                    or evidence.candidate_snapshot_id != candidate_snapshot_id
                    or evidence.protocol_digest != protocol_digest):
                raise ChampionPromotionError("trusted integration metric evidence is stale")
            replay = self.conn.execute(
                """SELECT campaign_id,promoted_snapshot_id,revision
                   FROM champion_promotion_history WHERE integration_receipt_digest=?""",
                (integration_receipt_digest,),
            ).fetchone()
            if replay is not None:
                if replay[0] != campaign_id or replay[1] != candidate_snapshot_id:
                    raise ChampionPromotionError("integration receipt was already used for a different promotion")
                result = {
                    "campaign_id": replay[0], "snapshot_id": replay[1],
                    "revision": int(replay[2]), "replayed": True,
                }
                commit_boundary()
                return result
            metric = self.conn.execute(
                "SELECT campaign_id,snapshot_id,metric_field,direction,value FROM champion_metric_state WHERE id=1"
            ).fetchone()
            if metric is None:
                # The first verified candidate supplies a Core-derived score for the pinned source.
                current = self.current()
                if (current["campaign_id"] != campaign_id
                        or current["snapshot_id"] != evidence.source_snapshot_id):
                    raise ChampionPromotionError("champion baseline metric is unavailable for current snapshot")
                if (current["snapshot_id"] != expected_snapshot_id
                        or current["revision"] != expected_revision):
                    raise ChampionPromotionError("stale champion expectation; candidate must be reconsidered")
                self.conn.execute(
                    """INSERT INTO champion_metric_state
                       (id,campaign_id,snapshot_id,metric_field,direction,value,evidence_digest)
                       VALUES(1,?,?,?,?,?,?)""",
                    (campaign_id, evidence.source_snapshot_id, evidence.metric_field,
                     evidence.direction, evidence.baseline_metric, receipt.core_evidence_digest),
                )
                # The old source Champion now has a durable Core-derived score
                # anchor. Commit it before attempting the pointer update so a
                # process death before the promotion commit still leaves a
                # fully comparable old Champion.
                commit_boundary(reopen=True)
                current = self.current()
                if (current["campaign_id"] != campaign_id
                        or current["snapshot_id"] != expected_snapshot_id
                        or current["revision"] != expected_revision):
                    raise ChampionPromotionError("stale champion expectation; candidate must be reconsidered")
                metric = self.conn.execute(
                    "SELECT campaign_id,snapshot_id,metric_field,direction,value FROM champion_metric_state WHERE id=1"
                ).fetchone()
            if (metric[0] != campaign_id or metric[1] != expected_snapshot_id
                    or metric[2] != evidence.metric_field or metric[3] != evidence.direction):
                raise ChampionPromotionError("champion metric binding is stale or incompatible")
            current_metric = float(metric[4])
            improved = (evidence.candidate_metric > current_metric
                        if evidence.direction == "MAXIMIZE"
                        else evidence.candidate_metric < current_metric)
            if not improved:
                raise ChampionPromotionError("candidate metric does not strictly improve current champion")
            cursor = self.conn.execute(
                """UPDATE champion_state SET snapshot_id=?, revision=revision+1
                   WHERE id=1 AND campaign_id=? AND snapshot_id=? AND revision=?""",
                (candidate_snapshot_id, campaign_id, expected_snapshot_id, expected_revision),
            )
            if cursor.rowcount != 1:
                raise ChampionPromotionError("stale champion expectation; candidate must be reconsidered")
            self.conn.execute(
                """UPDATE champion_metric_state SET snapshot_id=?,value=?,evidence_digest=? WHERE id=1""",
                (candidate_snapshot_id, evidence.candidate_metric, receipt.core_evidence_digest),
            )
            self.conn.execute(
                """INSERT INTO champion_promotion_history(
                    revision,campaign_id,previous_snapshot_id,promoted_snapshot_id,
                    integration_receipt_digest
                ) VALUES(?,?,?,?,?)""",
                (expected_revision + 1, campaign_id, expected_snapshot_id,
                 candidate_snapshot_id, integration_receipt_digest),
            )
            result = self.current()
            commit_boundary()
            return result
        except Exception:
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.conn.rollback()
            raise
