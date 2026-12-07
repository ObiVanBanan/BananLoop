"""Original owner authorization for a Full Auto pivot and its direct resume."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .contracts import OptimizationCampaignSpecV2, PivotProposal
from .evaluator_verification import MetricDiscoveryProposalV1, VerifierReceiptV1
from .v2_pivot_saga import _activation_digest_for_saga


class PivotHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)
    campaign_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    proposal_id: str
    proposal_digest: str
    child_campaign_id: str
    child_spec_hash: str
    allocation_id: str = Field(min_length=1)
    deadline_epoch: float = Field(gt=0)
    approved_calls: int | None = Field(ge=0)
    parent_calls: int = Field(ge=0)

    @property
    def child_call_limit(self) -> int | None:
        return None if self.approved_calls is None else max(0, self.approved_calls - self.parent_calls)


def _json_object(value: str) -> dict:
    decoded = json.loads(value)
    if not isinstance(decoded, dict):
        raise ValueError("durable pivot payload must be a JSON object")
    return decoded


def verified_pivot_handoff(database: Path, ledger_db: Path, *, campaign_id: str,
                           spec_hash: str, proposal_id: str, proposal_digest: str,
                           child_id: str, child_spec_hash: str, allocation_id: str,
                           approval_digest: str, allow_explicit_pivot: bool = False) -> PivotHandoff | None:
    """Verify the original automatic pivot grant, if required by the child's saga."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")  # one parent snapshot across the event, saga and receipt
        campaign = conn.execute("SELECT spec_hash FROM campaigns WHERE id=1").fetchone()
        saga = conn.execute(
            "SELECT * FROM v2_pivot_sagas WHERE allocation_id=?", (allocation_id,),
        ).fetchone()
        if (campaign is None or campaign["spec_hash"] != spec_hash or saga is None
                or saga["parent_campaign_id"] != campaign_id or saga["parent_spec_hash"] != spec_hash
                or saga["state"] != "ACTIVE" or saga["child_id"] != child_id
                or saga["child_spec_hash"] != child_spec_hash):
            raise ValueError("pivot saga differs from the frozen parent or child")
        auto_key = f"benchmark-auto-{proposal_id}"
        if saga["idempotency_key"] != auto_key:
            if allow_explicit_pivot:
                # Operator-initiated v2 pivot execute retains its existing call approval path.
                return None
            raise ValueError("pivot saga was not created by automatic Exploration handoff")
        rows = conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF' "
            "AND json_extract(payload_json,'$.child_campaign_id')=?", (child_id,),
        ).fetchall()
        if len(rows) != 1:
            raise ValueError("missing or ambiguous original verified pivot handoff")
        try:
            grant = PivotHandoff.model_validate_json(rows[0][0])
        except ValueError as exc:
            raise ValueError("original verified pivot handoff lacks valid resume authority") from exc
        if conn.execute(
            "SELECT 1 FROM events WHERE event_type='V2_MODEL_TOKEN_BUDGET_BREACHED' LIMIT 1"
        ).fetchone():
            raise ValueError("parent model-token budget breach blocks continuation")
        proposal = conn.execute(
            "SELECT digest,spec_hash,proposal_json FROM v2_pivot_proposals WHERE proposal_id=?",
            (proposal_id,),
        ).fetchone()
        if (proposal is None or proposal["digest"] != proposal_digest
                or proposal["spec_hash"] != spec_hash):
            raise ValueError("pivot saga differs from the original handoff")
        pivot = PivotProposal.model_validate_json(proposal["proposal_json"])
        child = OptimizationCampaignSpecV2.model_validate_json(saga["child_spec_json"])
        evaluation = child.evaluation
        if (pivot.digest != proposal_digest or pivot.spec_hash != spec_hash or pivot.proposal_id != proposal_id
                or PivotProposal.model_validate_json(saga["proposal_json"]) != pivot
                or child.approved_hash() != child_spec_hash or child.parent is None
                or child.parent.allocation_id != allocation_id
                or child.parent.parent_campaign_id != campaign_id
                or child.parent.parent_spec_hash != spec_hash
                or child.parent.pivot_proposal_id != proposal_id
                or child.parent.pivot_proposal_digest != proposal_digest
                or evaluation.approval_digest != approval_digest
                or (grant.approved_calls is None) != child.time_only):
            raise ValueError("pivot saga differs from the original handoff")
        control = conn.execute(
            "SELECT state,control_digest FROM v2_pivot_saga_control WHERE idempotency_key=?",
            (auto_key,),
        ).fetchone()
        activation_digest = _activation_digest_for_saga(saga)
        if (control is None or control["state"] != "ACTIVE"
                or control["control_digest"] != activation_digest):
            raise ValueError("pivot saga differs from the original handoff")
        active_events = [_json_object(row[0]) for row in conn.execute(
            "SELECT payload_json FROM events WHERE event_type='PIVOT_CHILD_ACTIVE'",
        )]
        active = [event for event in active_events
                  if event.get("allocation_id") == saga["allocation_id"]]
        if (len(active) != 1 or active[0].get("campaign_id") != campaign_id
                or active[0].get("child_id") != child_id
                or active[0].get("child_spec_hash") != child_spec_hash):
            raise ValueError("pivot saga differs from the original handoff")
        if (grant.campaign_id != campaign_id or grant.child_spec_hash != child_spec_hash
                or grant.proposal_id != proposal_id or grant.proposal_digest != proposal_digest
                or grant.allocation_id != allocation_id):
            raise ValueError("original handoff differs from the active pivot")
        receipt = conn.execute(
            "SELECT receipt_digest,proposal_digest,campaign_id,spec_hash,protocol_digest,decision,receipt_json "
            "FROM evaluator_verifier_receipts WHERE approval_digest=?",
            (approval_digest,),
        ).fetchone()
        if receipt is None or receipt["decision"] != "APPROVE":
            raise ValueError("pivot saga differs from the original handoff")
        protocol_proposal = conn.execute(
            "SELECT campaign_id,spec_hash,protocol_digest,proposal_json "
            "FROM evaluator_protocol_proposals WHERE proposal_digest=?",
            (receipt["proposal_digest"],),
        ).fetchone()
        if protocol_proposal is None:
            raise ValueError("pivot saga differs from the original handoff")
        signed = VerifierReceiptV1.model_validate_json(receipt["receipt_json"])
        proposed = MetricDiscoveryProposalV1.model_validate_json(protocol_proposal["proposal_json"])
        protocol = proposed.protocol
        if (signed.receipt_digest != receipt["receipt_digest"] or signed.approval_digest != approval_digest
                or signed.proposal_digest != receipt["proposal_digest"]
                or signed.proposal_digest != proposed.proposal_digest or signed.decision != "APPROVE"
                or any(row["campaign_id"] != campaign_id or row["spec_hash"] != spec_hash
                       or row["protocol_digest"] != signed.protocol_digest
                       for row in (receipt, protocol_proposal))
                or signed.campaign_id != campaign_id or proposed.campaign_id != campaign_id
                or signed.spec_hash != spec_hash or proposed.spec_hash != spec_hash
                or protocol.protocol_id != evaluation.protocol_id
                or protocol.version != evaluation.version
                or signed.protocol_digest != protocol.content_digest()
                or signed.protocol_digest != evaluation.content_sha256):
            raise ValueError("original handoff differs from the approved protocol")
    with closing(sqlite3.connect(ledger_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        row = conn.execute(
            "SELECT a.parent_id,a.child_id,a.spec_hash,a.state,g.state,g.activation_digest "
            "FROM child_allocations a JOIN child_allocation_gates g USING(allocation_id) "
            "WHERE allocation_id=?", (grant.allocation_id,),
        ).fetchone()
        if row != (campaign_id, child_id, child_spec_hash, "ACTIVE", "ACTIVE", activation_digest):
            raise ValueError("original pivot allocation is no longer active or differs from its grant")
    return grant
