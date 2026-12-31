"""RPDI-13R: explicit, offline-testable v2 Exploration execution.

This module does not invoke Codex CLI. A future trusted, isolated provider
broker must supply model_reply; passing a host-capable CodexAdapter directly
would bypass the capability boundary and is not a supported integration.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .budget_ledger import BudgetLedger
from .contracts import ExplorationCampaignSpecV2, utc_now
from .deadlines import deadline_reached, remaining_seconds as deadline_remaining_seconds
from .exploration import EvidenceAdapterError, EvidenceOnlyAttemptAdapter, EvidenceOnlyOutputV2
from .experiment_intent import same_experiment_intent
from .evaluator_verification import EvaluatorProtocolDraftV1, EvaluatorProtocolIntentV1
from .graph_store import AddEdge, AddNode, GraphRepository, MutateGraph
from .human_decision import HumanDecisionRequestV1, StrategyChangeProposalV1
from .research_ledger import ResearchLedger
from .roles import PinnedRoleExecutorV1, RoleRegistryV1, TeamManifestAuthority
from .scheduler import HybridScheduler, SchedulerPlan
from .worker_queue import DurableWorkerQueue, WorkerBudgetError, WorkerQueueError


class V2RuntimeError(RuntimeError):
    """The requested work is not an authorized v2 Exploration attempt."""


def _canonical_experiment_text(value: Any) -> Any:
    """Preserve a structured experiment plan as bounded canonical JSON text."""
    if isinstance(value, (dict, list)):
        try:
            encoded = json.dumps(
                value, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            )
        except (TypeError, ValueError):
            raise ValueError("structured next_experiment must be JSON-compatible") from None
        if len(encoded) > 4000:
            raise ValueError("structured next_experiment exceeds 4000 characters")
        return encoded
    return value


def _registered_experiment_decision_trace(
    *, nodes: list[dict[str, Any]], conn: Any, state_root: Path,
    campaign_id: str,
) -> list[dict[str, Any]]:
    """Rebuild measured registered-experiment decisions from durable evidence."""
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_evidence'",
    ).fetchone()
    if table is None:
        return []
    rows = conn.execute(
        "SELECT evidence_id,node_id,claim_key,statement,stance,evidence_refs_json,"
        "source_job_id,source_fence FROM research_evidence "
        "WHERE campaign_id=? AND claim_key LIKE 'core_experiment.%' "
        "ORDER BY event_cursor,evidence_id",
        (campaign_id,),
    ).fetchall()
    node_by_id = {node["node_id"]: node for node in nodes}
    trace: list[dict[str, Any]] = []
    for row in rows:
        claim_key = row["claim_key"]
        experiment_id = claim_key.removeprefix("core_experiment.")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", experiment_id):
            raise V2RuntimeError("registered experiment evidence has an invalid claim key")
        stance = row["stance"]
        if stance not in {"SUPPORTS", "REFUTES", "UNCERTAIN"}:
            raise V2RuntimeError("registered experiment evidence has an invalid decision stance")
        job_id, fence = row["source_job_id"], row["source_fence"]
        if (not isinstance(job_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,199}", job_id)
                or isinstance(fence, bool) or not isinstance(fence, int) or fence <= 0):
            try:
                legacy_refs = json.loads(row["evidence_refs_json"])
            except (TypeError, ValueError):
                legacy_refs = []
            trace.append({
                "node_id": row["node_id"], "research_evidence_id": row["evidence_id"],
                "claim_key": claim_key,
                "evidence_refs": (legacy_refs if isinstance(legacy_refs, list)
                                  and all(isinstance(ref, str) for ref in legacy_refs) else []),
                "trace_status": "UNAVAILABLE_LEGACY_FIELDS",
                "decision": {"stance": stance, "statement": row["statement"]},
            })
            continue
        try:
            refs = json.loads(row["evidence_refs_json"])
        except (TypeError, ValueError) as exc:
            raise V2RuntimeError("registered experiment evidence references are malformed") from exc
        if (not isinstance(refs, list) or not refs
                or any(not isinstance(ref, str) or not ref for ref in refs)):
            raise V2RuntimeError("registered experiment evidence is missing its artifact reference")
        node = node_by_id.get(row["node_id"])
        completion = (node.get("payload", {}).get("completion_evidence")
                      if isinstance(node, dict) else None)
        if (node is None or node.get("status") != "COMPLETED"
                or not isinstance(completion, dict)
                or not set(refs) <= set(completion.get("evidence_refs", ()))):
            raise V2RuntimeError("registered experiment evidence is detached from its completed action")
        result_path = (state_root / "rpdi05" / "artifacts" / f"{job_id}-f{fence}"
                       / "research" / "executed-experiment.json")
        try:
            result_bytes = result_path.read_bytes()
        except OSError as exc:
            raise V2RuntimeError("registered experiment result artifact is missing") from exc
        result_digest = hashlib.sha256(result_bytes).hexdigest()
        result_ref = "artifact://sha256/" + result_digest
        if result_ref not in refs:
            raise V2RuntimeError("registered experiment evidence is missing its result reference")
        try:
            result_artifact = json.loads(result_bytes)
        except (UnicodeDecodeError, ValueError) as exc:
            raise V2RuntimeError("registered experiment result artifact is malformed") from exc
        if (not isinstance(result_artifact, dict)
                or result_artifact.get("schema") != "bananloop-executed-experiment-v1"
                or result_artifact.get("status") != "COMPLETED"
                or result_artifact.get("experiment_id") != experiment_id
                or result_artifact.get("stance") != stance
                or not isinstance(result_artifact.get("summary"), str)
                or not result_artifact["summary"].strip()
                or not isinstance(result_artifact.get("details", {}), dict)):
            raise V2RuntimeError("registered experiment result does not match its durable decision")
        details = result_artifact.get("details", {})
        trace.append({
            "node_id": row["node_id"], "research_evidence_id": row["evidence_id"],
            "claim_key": claim_key, "evidence_refs": refs,
            "trace_status": "AVAILABLE",
            "action": {"experiment_id": experiment_id, "status": result_artifact["status"]},
            "outcome": {
                "task_id": details.get("task_id"),
                "result": details.get("result"),
                "result_sha256": details.get("result_sha256"),
                "summary": result_artifact["summary"],
            },
            "decision": {"stance": stance, "statement": row["statement"]},
        })
    return trace


def _validate_child_verified_evaluation_refs(
    *, database: Path, child_id: str, record: dict[str, Any],
) -> None:
    """Resolve persisted child receipts without opening a writable graph store."""
    if not database.is_file():
        raise V2RuntimeError("parent verified evaluation child campaign database is missing")
    connection: Any = None
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        if int(connection.execute("PRAGMA user_version").fetchone()[0]) != 5:
            raise V2RuntimeError("parent verified evaluation child campaign database is incompatible")
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'",
            ).fetchall()
        }
        if "graph_campaign_identity" not in tables:
            raise V2RuntimeError("parent verified evaluation child campaign identity is unavailable")
        identity = connection.execute(
            "SELECT campaign_id FROM graph_campaign_identity WHERE id=1",
        ).fetchone()
        if identity is None or identity["campaign_id"] != child_id:
            raise V2RuntimeError("parent verified evaluation child campaign identity is mismatched")
        if not {
            "evaluator_integration_receipts", "evaluator_integration_evidence",
            "evaluator_run_receipts",
        } <= tables:
            raise V2RuntimeError("parent verified evaluation child receipts are unavailable")
        child_receipt = connection.execute(
            "SELECT receipt_json,decision,campaign_id,spec_hash,source_snapshot_id,"
            "approval_digest,protocol_digest,candidate_snapshot_id,core_evidence_digest "
            "FROM evaluator_integration_receipts WHERE receipt_digest=? AND campaign_id=?",
            (record["verifier_receipt_digest"], child_id),
        ).fetchone()
        if child_receipt is None:
            raise V2RuntimeError("parent verified evaluation child integration receipt is unresolved")
        try:
            from .evaluator_verification import (
                IntegrationCoreEvidenceV1, IntegrationVerifierReceiptV1,
            )

            receipt = IntegrationVerifierReceiptV1.model_validate_json(child_receipt["receipt_json"])
            evidence_row = connection.execute(
                "SELECT evidence_json,campaign_id,spec_hash,approval_digest,protocol_digest,"
                "candidate_snapshot_id,baseline_run_receipt_digest,candidate_run_receipt_digest,decision "
                "FROM evaluator_integration_evidence WHERE evidence_digest=?",
                (child_receipt["core_evidence_digest"],),
            ).fetchone()
            if evidence_row is None:
                raise V2RuntimeError("parent verified evaluation child integration evidence is unresolved")
            evidence = IntegrationCoreEvidenceV1.model_validate_json(evidence_row["evidence_json"])
            receipt_matches = (
                receipt.receipt_digest == record["verifier_receipt_digest"]
                and receipt.campaign_id == child_id == child_receipt["campaign_id"]
                and receipt.decision == record["decision"] == child_receipt["decision"]
                and receipt.spec_hash == record.get("optimization_spec_hash") == child_receipt["spec_hash"]
                and receipt.source_snapshot_id == record.get("source_snapshot_id") == child_receipt["source_snapshot_id"]
                and receipt.approval_digest == child_receipt["approval_digest"]
                and receipt.protocol_digest == record.get("protocol_digest") == child_receipt["protocol_digest"]
                and receipt.candidate_snapshot_id == record.get("candidate_snapshot_id")
                    == child_receipt["candidate_snapshot_id"]
                and receipt.core_evidence_digest == child_receipt["core_evidence_digest"]
            )
            evidence_matches = (
                evidence.evidence_digest == receipt.core_evidence_digest
                and evidence.campaign_id == child_id == evidence_row["campaign_id"]
                and evidence.spec_hash == receipt.spec_hash == evidence_row["spec_hash"]
                and evidence.approval_digest == receipt.approval_digest == evidence_row["approval_digest"]
                and evidence.protocol_digest == receipt.protocol_digest == evidence_row["protocol_digest"]
                and evidence.candidate_snapshot_id == receipt.candidate_snapshot_id
                    == evidence_row["candidate_snapshot_id"]
                and evidence.decision == receipt.decision == evidence_row["decision"]
                and evidence.source_snapshot_id == record.get("source_snapshot_id")
                and evidence.baseline_run_receipt_digest == record.get("baseline_receipt_digest")
                and evidence.candidate_run_receipt_digest == record.get("candidate_receipt_digest")
            )
            if not receipt_matches or not evidence_matches:
                raise V2RuntimeError("parent verified evaluation child run receipt is unresolved")
            for key, snapshot in (
                ("baseline_receipt_digest", evidence.source_snapshot_id),
                ("candidate_receipt_digest", evidence.candidate_snapshot_id),
            ):
                run = connection.execute(
                    "SELECT campaign_id,spec_hash,approval_digest,protocol_digest,candidate_snapshot_id "
                    "FROM evaluator_run_receipts WHERE receipt_digest=? AND campaign_id=?",
                    (record.get(key), child_id),
                ).fetchone()
                if (run is None or run["campaign_id"] != child_id
                        or run["spec_hash"] != receipt.spec_hash
                        or run["approval_digest"] != receipt.approval_digest
                        or run["protocol_digest"] != receipt.protocol_digest
                        or run["candidate_snapshot_id"] != snapshot):
                    raise V2RuntimeError("parent verified evaluation child run receipt is unresolved")
        except V2RuntimeError:
            raise
        except Exception as exc:
            raise V2RuntimeError("parent verified evaluation child integration receipt is unresolved") from exc
    except V2RuntimeError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        raise V2RuntimeError("parent verified evaluation child campaign database is missing or damaged") from exc
    finally:
        if connection is not None:
            connection.close()


def _parent_campaign_decision_trace(
    *, conn: Any, campaign_id: str, source_repo: str,
    queue: DurableWorkerQueue,
) -> dict[str, Any]:
    """Project parent decision records and distinguish them from evidence.

    This trace is deliberately additive to the registered-experiment trace:
    completion receipts and research findings are evidence, while proposals,
    approvals, verifier verdicts, and persisted verified evaluations carry a
    decision. Missing record families are reported as UNKNOWN/UNAVAILABLE
    without attributing a reason.
    """
    table_names = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'",
        ).fetchall()
    }
    events: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute(
        "SELECT seq,event_type,payload_json FROM events ORDER BY seq",
    ).fetchall() if "events" in table_names else ():
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError) as exc:
            raise V2RuntimeError("parent decision trace event is malformed") from exc
        if not isinstance(payload, dict):
            raise V2RuntimeError("parent decision trace event is malformed")
        # SQLite owns the durable cursor; an untrusted/stale payload cannot
        # replace the primary key used in the report reference.
        events.setdefault(row["event_type"], []).append({**payload, "seq": row["seq"]})

    records: list[dict[str, Any]] = []
    coverage: dict[str, dict[str, Any]] = {}

    def add_coverage(name: str, count: int) -> None:
        coverage[name] = {
            "trace_status": "AVAILABLE" if count else "UNAVAILABLE",
            "decision_status": "UNKNOWN" if not count else "RECORDED",
            "record_count": count,
        }

    # A completion event is durable evidence of an action and its output, not
    # itself an accept/reject decision.
    node_rows = conn.execute(
        "SELECT node_id,phase,status,payload_json FROM research_nodes ORDER BY node_id",
    ).fetchall() if "research_nodes" in table_names else ()
    nodes: dict[str, dict[str, Any]] = {}
    for node_row in node_rows:
        try:
            payload = json.loads(node_row["payload_json"])
        except (TypeError, ValueError) as exc:
            raise V2RuntimeError("parent decision trace node is malformed") from exc
        if not isinstance(payload, dict):
            raise V2RuntimeError("parent decision trace node is malformed")
        nodes[node_row["node_id"]] = {
            "phase": node_row["phase"], "status": node_row["status"], "payload": payload,
        }
    completion_events = events.get("EXPLORATION_COMPLETED", [])
    durable_completion_nodes: dict[str, dict[str, Any]] = {}
    legacy_completion_nodes: list[str] = []
    for node_id, node in nodes.items():
        if node["status"] != "COMPLETED" or node["phase"] not in {"EXPLORATION", "CONSOLIDATION"}:
            continue
        completion = node["payload"].get("completion_evidence")
        if not isinstance(completion, dict):
            legacy_completion_nodes.append(node_id)
            records.append({
                "record_type": "EXPLORATION_COMPLETION",
                "record_class": "EVIDENCE",
                "trace_status": "UNAVAILABLE_LEGACY_FIELDS",
                "decision_status": "UNKNOWN",
                "primary_refs": [{"type": "research_node", "node_id": node_id}],
            })
            continue
        modern_markers = {
            "worker_fence", "source_request_hash", "output_digest", "spec_hash",
        } & completion.keys()
        if not modern_markers:
            legacy_completion_nodes.append(node_id)
            records.append({
                "record_type": "EXPLORATION_COMPLETION",
                "record_class": "EVIDENCE",
                "trace_status": "UNAVAILABLE_LEGACY_FIELDS",
                "decision_status": "UNKNOWN",
                "primary_refs": [{"type": "research_node", "node_id": node_id}],
            })
            continue
        if not all(key in completion for key in (
            "job_id", "worker_fence", "source_request_hash", "output_digest", "spec_hash",
            "evidence_refs", "artifact_digests",
        )):
            raise V2RuntimeError("parent exploration completion provenance is incomplete")
        if (not isinstance(completion["job_id"], str) or not completion["job_id"]
                or isinstance(completion["worker_fence"], bool)
                or not isinstance(completion["worker_fence"], int)
                or completion["worker_fence"] < 1
                or any(not isinstance(completion[key], str)
                       or not re.fullmatch(r"[0-9a-f]{64}", completion[key])
                       for key in ("source_request_hash", "output_digest", "spec_hash"))
                or not isinstance(completion["evidence_refs"], list)
                or any(not isinstance(ref, str) or not ref for ref in completion["evidence_refs"])
                or not isinstance(completion["artifact_digests"], list)
                or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                       for digest in completion["artifact_digests"])):
            raise V2RuntimeError("parent exploration completion provenance is malformed")
        durable_completion_nodes[node_id] = completion

    event_by_node: dict[str, list[dict[str, Any]]] = {}
    for event in completion_events:
        node_id = event.get("node_id")
        completion = durable_completion_nodes.get(node_id) if isinstance(node_id, str) else None
        if completion is None:
            raise V2RuntimeError("parent exploration completion is detached from its durable node")
        if (completion.get("job_id") != event.get("job_id")
                or completion.get("worker_fence") != event.get("worker_fence")
                or completion.get("source_request_hash") != event.get("source_request_hash")
                or completion.get("output_digest") != event.get("output_digest")
                or completion.get("spec_hash") != event.get("spec_hash")
                or completion.get("evidence_refs") != event.get("evidence_refs")
                or completion.get("artifact_digests") != event.get("artifact_digests")):
            raise V2RuntimeError("parent exploration completion is detached from its durable node")
        event_by_node.setdefault(node_id, []).append(event)

    for node_id in durable_completion_nodes:
        if len(event_by_node.get(node_id, [])) != 1:
            raise V2RuntimeError("parent exploration completion event coverage is incomplete")
    if any(len(node_events) != 1 for node_events in event_by_node.values()):
        raise V2RuntimeError("parent exploration completion event coverage is duplicated")

    for event in completion_events:
        node_id = event["node_id"]
        records.append({
            "record_type": "EXPLORATION_COMPLETION",
            "record_class": "EVIDENCE",
            "trace_status": "AVAILABLE",
            "decision_status": "NOT_A_DECISION",
            "primary_refs": [
                {"type": "event", "seq": event["seq"]},
                {"type": "research_node", "node_id": node_id},
                {"type": "job", "job_id": event["job_id"]},
                {"type": "output", "sha256": event["output_digest"]},
            ],
            "evidence_refs": event.get("evidence_refs", []),
        })
    available_completion_count = len(durable_completion_nodes)
    legacy_completion_count = len(legacy_completion_nodes)
    completed_node_count = available_completion_count + legacy_completion_count
    if completed_node_count == 0:
        completion_trace_status = "UNAVAILABLE"
        completion_decision_status = "UNKNOWN"
    elif legacy_completion_count == 0:
        completion_trace_status = "AVAILABLE"
        completion_decision_status = "RECORDED"
    elif available_completion_count == 0:
        completion_trace_status = "UNAVAILABLE_LEGACY_FIELDS"
        completion_decision_status = "UNKNOWN"
    else:
        completion_trace_status = "PARTIAL_LEGACY_FIELDS"
        completion_decision_status = "UNKNOWN"
    coverage["exploration_completion"] = {
        "trace_status": completion_trace_status,
        "decision_status": completion_decision_status,
        "record_count": available_completion_count,
        "durable_completed_node_count": completed_node_count,
        "legacy_unavailable_count": legacy_completion_count,
    }

    # Researcher protocol proposals and independent protocol-verifier verdicts
    # are distinct decisions from the later owner pivot decision.
    protocol_proposals: dict[str, dict[str, Any]] = {}
    if "evaluator_protocol_proposals" in table_names:
        for row in conn.execute(
            "SELECT proposal_digest,campaign_id,source_snapshot_id,source_job_id,"
            "protocol_digest,proposal_json FROM evaluator_protocol_proposals ORDER BY proposal_digest",
        ).fetchall():
            if row["campaign_id"] != campaign_id:
                raise V2RuntimeError("parent protocol proposal belongs to another campaign")
            try:
                proposal = json.loads(row["proposal_json"])
            except (TypeError, ValueError) as exc:
                raise V2RuntimeError("parent protocol proposal is malformed") from exc
            if (not isinstance(proposal, dict)
                    or proposal.get("proposal_digest") != row["proposal_digest"]):
                raise V2RuntimeError("parent protocol proposal reference is mismatched")
            protocol_proposals[row["proposal_digest"]] = dict(row)
            records.append({
                "record_type": "PROTOCOL_PROPOSAL",
                "record_class": "DECISION",
                "trace_status": "AVAILABLE",
                "decision_status": "PROPOSED",
                "primary_refs": [
                    {"type": "protocol_proposal", "sha256": row["proposal_digest"]},
                    {"type": "protocol", "sha256": row["protocol_digest"]},
                    {"type": "job", "job_id": row["source_job_id"]},
                ],
            })
    add_coverage("protocol_proposal", len(protocol_proposals))

    protocol_verifications = 0
    if "evaluator_verifier_receipts" in table_names:
        for row in conn.execute(
            "SELECT receipt_digest,proposal_digest,campaign_id,decision,approval_digest,"
            "protocol_digest FROM evaluator_verifier_receipts ORDER BY receipt_digest",
        ).fetchall():
            proposal = protocol_proposals.get(row["proposal_digest"])
            if (row["campaign_id"] != campaign_id or proposal is None
                    or proposal["protocol_digest"] != row["protocol_digest"]
                    or row["decision"] not in {"APPROVE", "REJECT"}):
                raise V2RuntimeError("parent protocol verifier receipt is detached")
            protocol_verifications += 1
            records.append({
                "record_type": "PROTOCOL_VERIFICATION",
                "record_class": "DECISION",
                "trace_status": "AVAILABLE",
                "decision_status": row["decision"],
                "primary_refs": [
                    {"type": "protocol_verifier_receipt", "sha256": row["receipt_digest"]},
                    {"type": "protocol_proposal", "sha256": row["proposal_digest"]},
                    {"type": "approval", "sha256": row["approval_digest"]},
                ],
            })
    add_coverage("protocol_verification", protocol_verifications)

    pivot_proposals: dict[str, dict[str, Any]] = {}
    if "v2_pivot_proposals" in table_names:
        for row in conn.execute(
            "SELECT proposal_id,digest,spec_hash,status FROM v2_pivot_proposals ORDER BY proposal_id",
        ).fetchall():
            related = [item for item in events.get("V2_PIVOT_PROPOSAL_RECORDED", [])
                       if item.get("proposal_id") == row["proposal_id"]]
            if (len(related) != 1 or related[0].get("campaign_id") != campaign_id
                    or related[0].get("digest") != row["digest"]
                    or related[0].get("spec_hash") != row["spec_hash"]):
                raise V2RuntimeError("parent pivot proposal event reference is missing or mismatched")
            pivot_proposals[row["proposal_id"]] = dict(row)
            records.append({
                "record_type": "PIVOT_PROPOSAL",
                "record_class": "DECISION",
                "trace_status": "AVAILABLE",
                "decision_status": "PROPOSED",
                "proposal_status": row["status"],
                "primary_refs": [
                    {"type": "event", "seq": related[0]["seq"]},
                    {"type": "pivot_proposal", "proposal_id": row["proposal_id"],
                     "sha256": row["digest"]},
                ],
            })
    if len(events.get("V2_PIVOT_PROPOSAL_RECORDED", [])) != len(pivot_proposals):
        raise V2RuntimeError("parent pivot proposal event coverage is incomplete")
    add_coverage("pivot_proposal", len(pivot_proposals))

    pivot_review_requests = events.get("V2_PIVOT_REVIEW_REQUIRED", [])
    for event in pivot_review_requests:
        proposal = pivot_proposals.get(event.get("proposal_id"))
        if (event.get("campaign_id") != campaign_id or proposal is None
                or proposal["digest"] != event.get("proposal_digest")):
            raise V2RuntimeError("parent pivot review request reference is missing or mismatched")
        records.append({
            "record_type": "PIVOT_REVIEW_REQUEST",
            "record_class": "EVIDENCE",
            "trace_status": "AVAILABLE",
            "decision_status": "NOT_A_DECISION",
            "primary_refs": [
                {"type": "event", "seq": event["seq"]},
                {"type": "pivot_proposal", "proposal_id": event["proposal_id"],
                 "sha256": event["proposal_digest"]},
            ],
        })
    add_coverage("pivot_review_request", len(pivot_review_requests))

    owner_decisions = 0
    if "v2_pivot_decisions" in table_names:
        for row in conn.execute(
            "SELECT request_id,campaign_id,proposal_id,digest,decision,status "
            "FROM v2_pivot_decisions ORDER BY request_id",
        ).fetchall():
            proposal = pivot_proposals.get(row["proposal_id"])
            related = [item for item in events.get("V2_PIVOT_DECISION_RECORDED", [])
                       if item.get("request_id") == row["request_id"]]
            if (row["campaign_id"] != campaign_id or proposal is None
                    or proposal["digest"] != row["digest"] or len(related) != 1
                    or related[0].get("campaign_id") != campaign_id
                    or related[0].get("proposal_id") != row["proposal_id"]
                    or related[0].get("digest") != row["digest"]
                    or related[0].get("decision") != row["decision"]
                    or related[0].get("status") != row["status"]):
                raise V2RuntimeError("parent owner pivot decision reference is missing or mismatched")
            if row["decision"] not in {"approve", "reject"}:
                raise V2RuntimeError("parent owner pivot decision is invalid")
            owner_decisions += 1
            records.append({
                "record_type": "OWNER_PIVOT_DECISION",
                "record_class": "DECISION",
                "trace_status": "AVAILABLE",
                "decision_status": row["status"],
                "decision": row["decision"],
                "primary_refs": [
                    {"type": "event", "seq": related[0]["seq"]},
                    {"type": "pivot_decision", "request_id": row["request_id"]},
                    {"type": "pivot_proposal", "proposal_id": row["proposal_id"],
                     "sha256": row["digest"]},
                ],
            })
    if len(events.get("V2_PIVOT_DECISION_RECORDED", [])) != owner_decisions:
        raise V2RuntimeError("parent owner pivot decision event coverage is incomplete")
    add_coverage("owner_pivot_decision", owner_decisions)

    verified_evaluations = 0
    if "research_verified_evaluations" in table_names:
        from .contracts import RuntimePaths
        from .registry import CampaignRegistry

        repo = Path(source_repo)
        registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, Path(queue.path).parent))
        for row in conn.execute(
            "SELECT digest,node_id,child_id,receipt_digest,record_json "
            "FROM research_verified_evaluations ORDER BY digest",
        ).fetchall():
            try:
                body = json.loads(row["record_json"])
                encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise V2RuntimeError("parent verified evaluation record is malformed") from exc
            if (hashlib.sha256(encoded.encode()).hexdigest() != row["digest"]
                    or not isinstance(body, dict)
                    or body.get("research_campaign_id") != campaign_id
                    or body.get("research_node_id") != row["node_id"]
                    or body.get("optimization_campaign_id") != row["child_id"]
                    or body.get("verifier_receipt_digest") != row["receipt_digest"]
                    or body.get("decision") not in {"PASS", "FAIL"}):
                raise V2RuntimeError("parent verified evaluation record reference is mismatched")
            try:
                child_state, resolved_child_id = registry.resolve_readonly(row["child_id"])
                child_db_path = child_state / "campaign.sqlite3"
                if resolved_child_id != row["child_id"]:
                    raise V2RuntimeError("parent verified evaluation child campaign identity is mismatched")
                _validate_child_verified_evaluation_refs(
                    database=child_db_path, child_id=row["child_id"], record=body,
                )
            except V2RuntimeError:
                raise
            except Exception as exc:
                raise V2RuntimeError("parent verified evaluation child receipt is unresolved") from exc
            verified_evaluations += 1
            records.append({
                "record_type": "VERIFIED_EVALUATION",
                "record_class": "DECISION",
                "trace_status": "AVAILABLE",
                "decision_status": body["decision"],
                "primary_refs": [
                    {"type": "research_verified_evaluation", "sha256": row["digest"]},
                    {"type": "evaluator_receipt", "uri": "evaluator://receipt/" + row["receipt_digest"]},
                    {"type": "child_campaign", "campaign_id": row["child_id"]},
                    {"type": "candidate_run_receipt", "sha256": body["candidate_receipt_digest"]},
                    {"type": "baseline_run_receipt", "sha256": body["baseline_receipt_digest"]},
                ],
            })
    add_coverage("verified_evaluation", verified_evaluations)

    handoff_events = [
        (event_type, event) for event_type, items in events.items()
        if event_type.startswith("PIVOT_CHILD_")
        for event in items
    ]
    for event_type, event in handoff_events:
        proposal_id = event.get("proposal_id")
        if (event.get("campaign_id") != campaign_id
                or not isinstance(event.get("allocation_id"), str)
                or (proposal_id is not None
                    and (proposal_id not in pivot_proposals
                         or pivot_proposals[proposal_id]["digest"] != event.get("proposal_digest")))):
            raise V2RuntimeError("parent pivot child handoff reference is missing or mismatched")
        refs = [
            {"type": "event", "seq": event["seq"]},
            {"type": "campaign", "campaign_id": campaign_id},
            {"type": "pivot_allocation", "allocation_id": event["allocation_id"]},
        ]
        if proposal_id is not None:
            refs.append({"type": "pivot_proposal", "proposal_id": proposal_id,
                         "sha256": event["proposal_digest"]})
        if isinstance(event.get("child_id"), str):
            refs.append({"type": "child_campaign", "campaign_id": event["child_id"]})
        records.append({
            "record_type": "PIVOT_CHILD_HANDOFF_EVIDENCE",
            "record_class": "EVIDENCE",
            "trace_status": "AVAILABLE",
            "decision_status": "NOT_A_DECISION",
            "event_type": event_type,
            "primary_refs": refs,
        })
    add_coverage("pivot_child_handoff", len(handoff_events))

    # Findings can be durable evidence without being verified decisions.
    research_findings = 0
    if "research_evidence" in table_names:
        for row in conn.execute(
            "SELECT evidence_id,node_id,claim_key,source_job_id,stance,verification_status,"
            "evidence_refs_json FROM research_evidence WHERE campaign_id=? "
            "AND claim_key NOT LIKE 'core_experiment.%' ORDER BY event_cursor,evidence_id",
            (campaign_id,),
        ).fetchall():
            try:
                refs = json.loads(row["evidence_refs_json"])
            except (TypeError, ValueError) as exc:
                raise V2RuntimeError("parent research evidence references are malformed") from exc
            if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
                raise V2RuntimeError("parent research evidence references are malformed")
            records.append({
                "record_type": "RESEARCH_FINDING",
                "record_class": "EVIDENCE",
                "trace_status": "AVAILABLE",
                "decision_status": "UNKNOWN",
                "verification_status": row["verification_status"],
                "primary_refs": [
                    {"type": "research_evidence", "sha256": row["evidence_id"]},
                    {"type": "research_node", "node_id": row["node_id"]},
                    {"type": "job", "job_id": row["source_job_id"]},
                ],
                "evidence_refs": refs,
            })
            research_findings += 1
    add_coverage("research_finding", research_findings)

    records.sort(key=lambda item: (
        item["record_type"],
        json.dumps(item.get("primary_refs", []), sort_keys=True, separators=(",", ":")),
    ))
    return {
        "schema": "bananloop.parent-research-decision-trace.v1",
        "campaign_id": campaign_id,
        "records": records,
        "coverage": coverage,
    }


class ResearchHypothesisV1(BaseModel):
    """One bounded candidate and its directly testable next action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")
    hypothesis: str = Field(min_length=1, max_length=4000)
    rationale: str = Field(min_length=1, max_length=1000)
    next_experiment: str = Field(min_length=1, max_length=4000)
    falsification_condition: str = Field(min_length=1, max_length=1000)
    expected_evidence: str = Field(min_length=1, max_length=1000)
    experiment_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,79}$")
    evidence_refs: tuple[str, ...] = Field(default=(), max_length=16)
    target_claim_key: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.:-]{0,119}$")

    @field_validator("next_experiment", mode="before")
    @classmethod
    def canonical_structured_experiment(cls, value: Any) -> Any:
        return _canonical_experiment_text(value)


class ResearcherReplyV1(BaseModel):
    """Agent-authored research text only; artifacts are digested by trusted Core."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    next_experiment: str | None = Field(default=None, min_length=1, max_length=4000)
    hypotheses: tuple[ResearchHypothesisV1, ...] = Field(default=(), max_length=4)
    selected_hypothesis_id: str | None = Field(default=None, min_length=1, max_length=100)
    experiment_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,79}$")
    evidence_refs: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    research_findings: tuple[dict[str, Any], ...] = ()
    artifact_text: dict[str, str] = Field(default_factory=dict)
    artifact_base64: dict[str, str] = Field(default_factory=dict)
    protocol_draft: EvaluatorProtocolDraftV1 | None = None
    protocol_intent: EvaluatorProtocolIntentV1 | None = None
    strategy_change_request: StrategyChangeProposalV1 | None = None

    @field_validator("next_experiment", mode="before")
    @classmethod
    def canonical_structured_experiment(cls, value: Any) -> Any:
        return _canonical_experiment_text(value)


def _research_memory_claim_evidence(dev_summary: str) -> dict[str, set[str]]:
    """Extract trusted Core claim keys and evidence IDs from the role summary."""
    result: dict[str, set[str]] = {}
    for line in dev_summary.splitlines():
        match = re.match(
            r"^([a-z][a-z0-9_.:-]{0,119}) \[[A-Z_]+\] evidence_ids=([0-9a-f,]*):",
            line,
        )
        if match:
            result.setdefault(match.group(1), set()).update(
                filter(None, match.group(2).split(","))
            )
    return result


# The adapter is a synchronous, one-model-call protocol: one durable
# agent-call reservation corresponds to one model action, not an unmetered
# conversation of hidden tool calls.
ModelReply = Callable[..., dict[str, Any]]
MAX_VISIBLE_FILES = 16
MAX_FILE_CHARS = 64_000
MAX_ALL_VISIBLE_CHARS = 160_000
MAX_ARTIFACT_BYTES = 96_000


def make_researcher_invoke(
    model_reply: ModelReply, *,
    protocol_binder: Callable[[EvaluatorProtocolIntentV1, str], tuple[
        EvaluatorProtocolDraftV1, dict[str, bytes],
    ]] | None = None,
    experiment_executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    experiment_catalog: tuple[dict[str, str], ...] = (),
) -> Callable[..., dict[str, Any]]:
    """Adapt a one-shot *trusted isolated model transport* to a pinned role.

    The model receives only public DEV role context and explicitly allowlisted
    file text read through ToolGateway; it does not receive the raw queue
    request, host paths, grant, eval assets or executable tool access.
    The callable supplied here is not by itself proof of model isolation.
    """
    if not callable(model_reply):
        raise TypeError("a trusted one-shot model transport is required")
    if experiment_executor is not None:
        if (not callable(experiment_executor) or not experiment_catalog
                or any(not isinstance(item, dict)
                       or set(item) != {"id", "description"}
                       or not isinstance(item.get("id"), str)
                       or not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", item["id"])
                       or not isinstance(item.get("description"), str)
                       or not item["description"].strip()
                       for item in experiment_catalog)):
            raise ValueError("a bounded unique experiment catalog is required for execution")
        ids = [item["id"] for item in experiment_catalog]
        if len(ids) != len(set(ids)):
            raise ValueError("experiment IDs must be unique")
    elif experiment_catalog:
        raise ValueError("experiment catalog requires a trusted experiment executor")
    protocol_intent_bound = False

    def invoke(request: dict[str, Any], gateway: Any, *, adapter: str, provider: str,
               model: str, model_version: str, prompt_digest: str,
               max_model_tokens: int | None) -> dict[str, Any]:
        nonlocal protocol_intent_bound
        if adapter != "codex" or provider != "openai":
            raise V2RuntimeError("this bridge only accepts the pinned OpenAI Codex researcher")
        if max_model_tokens is not None and (
            isinstance(max_model_tokens, bool) or not isinstance(max_model_tokens, int)
            or max_model_tokens < 1
        ):
            raise V2RuntimeError("invalid pinned per-call model-token ceiling")
        role_binding = request.get("role_binding")
        if (not isinstance(role_binding, dict)
                or role_binding.get("role_id") != "researcher"
                or any(role_binding.get(k) != v for k, v in (
                    ("adapter", adapter), ("provider", provider), ("model", model),
                    ("model_version", model_version), ("prompt_digest", prompt_digest)))):
            raise V2RuntimeError("model request is not bound to the pinned researcher")
        cap = request.get("capability_manifest")
        if not isinstance(cap, dict):
            raise V2RuntimeError("missing trusted capability manifest")
        paths = cap.get("visible_paths")
        if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_VISIBLE_FILES
                or any(not isinstance(p, str) for p in paths)):
            raise V2RuntimeError("invalid bounded visibility allowlist")
        documents: dict[str, str] = {}
        total = 0
        for name in paths:
            # Trust only ToolGateway to authorize and read; no direct Path.open().
            content = gateway.read_file(name)
            if not isinstance(content, str) or len(content) > MAX_FILE_CHARS:
                raise V2RuntimeError("visible file exceeds safe prompt ceiling")
            total += len(content)
            if total > MAX_ALL_VISIBLE_CHARS:
                raise V2RuntimeError("combined public source exceeds safe prompt ceiling")
            documents[name] = content
        role_context = request.get("role_context")
        if not isinstance(role_context, dict):
            raise V2RuntimeError("missing validated public role context")
        public_input = {
            "protocol": "rpdi13r-researcher-one-shot-v1",
            "role_context": role_context,
            "visible_documents": documents,
            "instruction": (
                "Return 2-4 materially different, bounded, falsifiable hypotheses, "
                "each with id and hypothesis, plus selected_hypothesis_id identifying "
                "the one best supported for the next experiment. Include a falsifiable "
                "next_experiment for that selection and optional text artifacts. Always "
                "provide at least one research_finding. If no experiment was executed, "
                "state that as an UNCERTAIN OBSERVATION and do not report a result. "
                "When using prior findings, provide target_claim_key and cite its exact "
                "evidence_ids in evidence_refs; if prior findings are available, at least "
                "one candidate must cite a matching target claim and exact evidence ID. "
                "For a later iteration, copy an exact claim_key and one of its evidence_ids "
                "from available_research_memory onto the same hypothesis object. Do not use "
                "artifact:// references as evidence_ids. "
                "Use supplied memory to select a distinct "
                "follow-up experiment unless replication is specifically justified. "
                "Do not claim "
                "independent evaluator approval, validation or HOLDOUT scores. "
                "These observations are unverified PUBLIC_DEV evidence. If the evidence "
                "indicates that a fundamental strategy change is needed, you may instead "
                "return only strategy_change_request with current_strategy, proposed_strategy, "
                "rationale, expected_effect, and changed_scope. This creates a request for "
                "owner review only; it does not authorize a pivot or run another experiment."
                + "\nTrusted frozen source_snapshot_id: "
                + str(request.get("base_commit", ""))
                + ". Copy this exact value into any requested protocol_draft; do not "
                "guess or derive a different snapshot ID."
                + ("\nA trusted evaluator fixture is available. In this first response, "
                   "you MUST include protocol_intent with protocol_id, "
                   "version, metric_id, metric_field, direction, aggregation, "
                   "repeatability_runs (integer from 1 to 10), and timeout_seconds "
                   "(integer from 1 to 3600). This is mandatory, not "
                   "optional. Do not return a full "
                   "protocol_draft, hashes, manifests, evaluator code, or tier inputs; "
                   "Core binds those from the owner-supplied fixture after your response."
                   if protocol_binder is not None else "")
            ),
        }
        prior_memory = _research_memory_claim_evidence(
            str(role_context.get("dev_summary", "")),
        )
        public_input["available_research_memory"] = [
            {"claim_key": claim_key, "evidence_ids": sorted(evidence_ids)}
            for claim_key, evidence_ids in sorted(prior_memory.items())
        ]
        if protocol_binder is not None:
            public_input["requires_protocol_intent"] = True
        if experiment_executor is not None:
            prior_summary = str(role_context.get("dev_summary", ""))
            completed_ids = set(re.findall(
                r"^core_experiment\.([a-z][a-z0-9_-]{0,79}) \[",
                prior_summary, re.MULTILINE,
            ))
            available_experiments = [
                dict(item) for item in experiment_catalog if item["id"] not in completed_ids
            ]
            tree_experiment_id = request.get("tree_experiment_id")
            if tree_experiment_id is not None:
                available_experiments = [item for item in available_experiments
                                         if item["id"] == tree_experiment_id]
                if not available_experiments:
                    raise V2RuntimeError("the branch experiment is unavailable or already completed")
            if not available_experiments:
                raise V2RuntimeError("registered experiment catalog is exhausted")
            public_input["registered_experiments"] = available_experiments
            public_input["instruction"] += (
                "\nChoose exactly one registered analysis for this iteration. In the selected "
                "hypothesis, set experiment_id to one of the listed IDs and describe its "
                "falsifiable question in next_experiment. Core executes that registered "
                "analysis and stores the measured result in Research Memory. Do not claim "
                "a measurement before the result is returned. A completed experiment ID "
                "cannot be selected again. `experiment_id` is distinct from the hypothesis `id`; "
                "copy the registered ID exactly (for example, `experiment_id`: "
                "`primary_association`). Include a currently available registered "
                "experiment_id on every candidate object, including candidates that cite "
                "Research Memory. Put the ID on the candidate, not just at the top level. "
                "A top-level experiment_id is accepted only when Core keeps your selected "
                "hypothesis. Do not return top-level next_experiment when using a "
                "hypothesis portfolio; Core uses the selected candidate's next_experiment. "
                "For a later iteration, copy one exact claim_key and one exact evidence_id "
                "from the same available_research_memory entry onto at least one hypothesis "
                "as target_claim_key and evidence_refs. Do not cite artifact:// URIs here. "
                "The `core_experiment.*` claim_key namespace is reserved for trusted Core "
                "results; never use it in research_findings. "
                "Do not omit an ID or invent one."
            )
        # The broker controls provider/model selection; worker content cannot.
        invoke.last_usage = None
        call_kwargs = {
            "provider": provider, "model": model,
            "model_version": model_version, "prompt_digest": prompt_digest,
            "max_model_tokens": max_model_tokens,
        }
        deadline_epoch = request.get("campaign_deadline_epoch")
        if deadline_epoch is not None:
            if (isinstance(deadline_epoch, bool)
                    or not isinstance(deadline_epoch, (int, float))):
                raise V2RuntimeError("persisted campaign deadline is invalid")
            remaining_seconds = deadline_remaining_seconds(deadline_epoch)
            if remaining_seconds < 1:
                raise V2RuntimeError("campaign deadline expired before model dispatch")
            configured_timeout = getattr(model_reply, "timeout_seconds", 300)
            if (isinstance(configured_timeout, bool)
                    or not isinstance(configured_timeout, int)
                    or not 1 <= configured_timeout <= 3600):
                raise V2RuntimeError("configured model timeout is invalid")
            call_kwargs["timeout_seconds"] = min(configured_timeout, remaining_seconds)
        raw = model_reply(public_input, **call_kwargs)
        invoke.last_usage = getattr(model_reply, "last_usage", None)
        if isinstance(raw, dict) and "top-level evidence_refs" in raw:
            # One legacy prompt wording was occasionally copied as a literal
            # JSON key. It is not a schema field and carries no authority;
            # discard only this exact pseudo-alias, leaving all other unknown
            # keys subject to the strict response contract.
            raw = {key: value for key, value in raw.items()
                   if key != "top-level evidence_refs"}
        reply = ResearcherReplyV1.model_validate(raw)
        protocol_draft = reply.protocol_draft
        bound_protocol_artifacts: dict[str, bytes] = {}
        if (experiment_executor is not None
                and any(str(item.get("claim_key", "")).startswith("core_experiment.")
                        for item in reply.research_findings)):
            raise V2RuntimeError(
                "Core-reserved experiment claim keys cannot be authored by the Researcher"
            )
        if protocol_binder is not None and reply.strategy_change_request is None:
            if protocol_draft is not None:
                raise V2RuntimeError(
                    "fixture campaigns require a Researcher intent; full model-authored protocols are forbidden"
                )
            if reply.protocol_intent is None:
                if not protocol_intent_bound:
                    raise V2RuntimeError(
                        "fixture campaign's first ordinary Researcher response must propose protocol_intent"
                    )
            elif protocol_intent_bound:
                raise V2RuntimeError("fixture protocol intent may be proposed only once per runtime invocation")
            else:
                try:
                    protocol_draft, bound_protocol_artifacts = protocol_binder(
                        reply.protocol_intent, str(request.get("base_commit", "")),
                    )
                except Exception as exc:
                    raise V2RuntimeError(
                        "Core could not bind Researcher protocol intent to trusted evaluator assets"
                    ) from exc
                protocol_intent_bound = True
        elif reply.protocol_intent is not None:
            raise V2RuntimeError("protocol intent requires a trusted evaluator fixture")
        if reply.strategy_change_request is not None:
            if (reply.next_experiment is not None or reply.hypotheses
                    or reply.selected_hypothesis_id is not None or reply.evidence_refs
                    or reply.experiment_id is not None
                    or reply.limitations or reply.research_findings or reply.artifact_text
                    or reply.artifact_base64 or reply.protocol_draft or reply.protocol_intent):
                raise V2RuntimeError(
                    "strategy-change request must be the only researcher action"
                )
            job_node_id = request["node_id"]
            proposal = reply.strategy_change_request.model_dump(mode="json")
            request_id = hashlib.sha256(json.dumps(
                proposal, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            request = HumanDecisionRequestV1(**proposal, request_id=request_id)
            raw_request = (json.dumps(
                request.model_dump(mode="json"), sort_keys=True,
                separators=(",", ":"), ensure_ascii=False,
            ) + "\n").encode("utf-8")
            gateway.write_artifact("research/strategy-change-request.json", raw_request)
            digest = hashlib.sha256(raw_request).hexdigest()
            output = EvidenceOnlyOutputV2.model_validate({
                "node_id": job_node_id,
                "artifacts": [{"path": "research/strategy-change-request.json", "sha256": digest}],
                "limitations": ("No experiment was executed; owner review is required before strategy changes.",),
                "next_experiment": "Await owner decision on the proposed strategy change.",
                "human_decision_request": request.model_dump(mode="json"),
            })
            return output.model_dump(mode="json")
        artifact_text = dict(reply.artifact_text)
        research_findings = [dict(item) for item in reply.research_findings]
        allowed_evidence_refs = set(role_context.get("evidence_refs", ()))
        if reply.hypotheses:
            if not 2 <= len(reply.hypotheses) <= 4:
                raise V2RuntimeError("hypothesis portfolio must contain at least two candidates")
            ids = [item.id for item in reply.hypotheses]
            if (len(set(ids)) != len(ids)
                    or reply.selected_hypothesis_id not in ids):
                raise V2RuntimeError("hypothesis selection must identify one unique portfolio candidate")
            selected = next(item for item in reply.hypotheses if item.id == reply.selected_hypothesis_id)
            # The selected portfolio item is the canonical action. A redundant
            # top-level next_experiment can be inconsistent in model output; it
            # must never override or invalidate the selected candidate.
            claim_evidence = _research_memory_claim_evidence(
                str(role_context.get("dev_summary", "")),
            )
            evidence_scores: dict[str, int] = {}
            rejected_evidence_links: set[str] = set()
            for candidate in reply.hypotheses:
                refs = set(candidate.evidence_refs)
                claim_refs = claim_evidence.get(candidate.target_claim_key or "", set())
                if refs and (not refs <= allowed_evidence_refs
                             or candidate.target_claim_key is None
                             or not refs <= claim_refs):
                    # A bad citation on one portfolio item must never be
                    # trusted or poison a separate correctly grounded item.
                    # Core records and removes this link from the durable
                    # portfolio, then ranks the candidate as ungrounded.
                    rejected_evidence_links.add(candidate.id)
                    evidence_scores[candidate.id] = 0
                elif candidate.target_claim_key is not None:
                    evidence_scores[candidate.id] = len(refs)
                else:
                    evidence_scores[candidate.id] = 0
            executable_hypotheses = list(reply.hypotheses)
            if experiment_executor is not None:
                available_ids = {item["id"] for item in available_experiments}
                executable_hypotheses = [
                    item for item in reply.hypotheses
                    if item.experiment_id in available_ids
                    or (item.id == reply.selected_hypothesis_id
                        and reply.experiment_id in available_ids)
                ]
                if not executable_hypotheses:
                    raise V2RuntimeError(
                        "hypothesis portfolio has no candidate bound to an available registered experiment_id"
                    )
            ranked = [item for item in executable_hypotheses if evidence_scores[item.id] > 0]
            memory_citation_missing = bool(
                allowed_evidence_refs and not ranked and experiment_executor is not None
            )
            if allowed_evidence_refs and not ranked and not memory_citation_missing:
                raise V2RuntimeError(
                    "later hypothesis portfolio must cite available Research Memory on an executable candidate"
                )
            if ranked:
                # Candidate IDs and the model's preferred ID have no quality
                # weight. Core ranks only references already present in the
                # trusted context, then uses a content-only digest for ties.
                selected = max(ranked, key=lambda item: (
                    evidence_scores[item.id],
                    hashlib.sha256(json.dumps(
                        item.model_dump(mode="json", exclude={"id"}),
                        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    ).encode("utf-8")).hexdigest(),
                ))
                selection = {
                    "method": "CORE_PUBLIC_DEV_EVIDENCE_COVERAGE",
                    "selected_hypothesis_id": selected.id,
                    "scores": evidence_scores,
                    "reason": "Highest count of distinct prior public evidence references attached to its exact target claim; tied candidates use a stable content digest.",
                }
            else:
                preferred = next(
                    (item for item in executable_hypotheses
                     if item.id == reply.selected_hypothesis_id),
                    None,
                )
                selected = preferred or max(executable_hypotheses, key=lambda item: hashlib.sha256(
                    json.dumps(item.model_dump(mode="json", exclude={"id"}),
                               sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    ).encode("utf-8")).hexdigest())
                if memory_citation_missing:
                    method = "CORE_MEMORY_AWARE_EXECUTABLE_HYPOTHESIS"
                    reason = (
                        "Researcher citations were absent or unverified. Core limited selection "
                        "to registered experiments not already present in Research Memory, then "
                        "used the Researcher preference among those executable candidates. "
                        "The selected hypothesis remains UNANCHORED; no prior evidence is "
                        "attributed to it."
                    )
                else:
                    method = ("RESEARCHER_INITIAL_SELECTION" if preferred is not None
                              else "CORE_EXECUTABLE_HYPOTHESIS")
                    reason = (
                        "No prior evidence was available to rank candidates; researcher preference is advisory for the initial step."
                        if preferred is not None else
                        "No prior evidence was available; Core selected the only or content-digest-first candidate bound to an available registered experiment."
                    )
                selection = {
                    "method": method,
                    "selected_hypothesis_id": selected.id,
                    "scores": evidence_scores,
                    "reason": reason,
                }
            next_experiment = selected.next_experiment
            portfolio_candidates = []
            for item in reply.hypotheses:
                candidate_value = item.model_dump(mode="json")
                if item.id in rejected_evidence_links:
                    candidate_value["evidence_refs"] = []
                    candidate_value["target_claim_key"] = None
                    candidate_value["core_evidence_validation"] = "REJECTED_INVALID_CLAIM_LINK"
                elif evidence_scores[item.id] > 0:
                    candidate_value["core_evidence_validation"] = "TRUSTED_CLAIM_LINK"
                else:
                    candidate_value["core_evidence_validation"] = "UNANCHORED"
                portfolio_candidates.append(candidate_value)
            portfolio = json.dumps({
                "candidates": portfolio_candidates,
                "selected_hypothesis_id": selected.id,
                "researcher_preferred_hypothesis_id": reply.selected_hypothesis_id,
                "core_selection": selection,
            }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        else:
            if allowed_evidence_refs:
                raise V2RuntimeError(
                    "later research response must return a hypothesis portfolio that uses available Research Memory"
                )
            if not reply.next_experiment:
                raise V2RuntimeError("researcher must return a hypothesis portfolio or next experiment")
            next_experiment = reply.next_experiment
            portfolio = None
        if experiment_executor is not None:
            if reply.hypotheses:
                # Execute the Core-selected evidence-grounded candidate, not
                # the Researcher's advisory preferred ID when those differ.
                chosen_id = selected.experiment_id
                # Some valid reply shapes put the explicit registered choice
                # at the top level. Use it only when Core retained the researcher's
                # selected hypothesis; otherwise it may refer to a rejected candidate.
                if (chosen_id is None and reply.experiment_id is not None
                        and selected.id == reply.selected_hypothesis_id):
                    chosen_id = reply.experiment_id
            else:
                chosen_id = reply.experiment_id
            allowed_ids = {item["id"] for item in available_experiments}
            if chosen_id not in allowed_ids:
                raise V2RuntimeError("researcher must select exactly one registered experiment_id")
            role_context_value = public_input.get("role_context", {})
            dev_summary = str(role_context_value.get("dev_summary", ""))
            if re.search(rf"^{re.escape('core_experiment.' + chosen_id)} ", dev_summary, re.MULTILINE):
                raise V2RuntimeError("a completed registered experiment cannot be repeated")
            try:
                experiment_result = experiment_executor(chosen_id, role_context_value)
                if (not isinstance(experiment_result, dict)
                        or experiment_result.get("status") != "COMPLETED"
                        or not isinstance(experiment_result.get("summary"), str)
                        or not experiment_result["summary"].strip()
                        or len(experiment_result["summary"]) > 1800):
                    raise ValueError("invalid experiment result contract")
                raw_experiment = json.dumps(
                    {"schema": "bananloop-executed-experiment-v1",
                     "experiment_id": chosen_id, **experiment_result},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    allow_nan=False,
                ).encode("utf-8")
            except V2RuntimeError:
                raise
            except Exception as exc:
                raise V2RuntimeError(
                    "registered experiment execution failed before evidence publication"
                ) from exc
            if len(raw_experiment) > MAX_ARTIFACT_BYTES:
                raise V2RuntimeError("registered experiment result exceeds the public artifact budget")
            artifact_path = "research/executed-experiment.json"
            if artifact_path in artifact_text or artifact_path in reply.artifact_base64:
                raise V2RuntimeError("researcher artifact collides with the trusted experiment result")
            artifact_text[artifact_path] = raw_experiment.decode("utf-8")
            result_ref = "artifact://sha256/" + hashlib.sha256(raw_experiment).hexdigest()
            stance = experiment_result.get("stance", "UNCERTAIN")
            if stance not in {"SUPPORTS", "REFUTES", "UNCERTAIN"}:
                stance = "UNCERTAIN"
            confidence = experiment_result.get("confidence", 0.8)
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                confidence = 0.8
            confidence = min(1.0, max(0.0, float(confidence)))
            research_findings.append({
                "claim_key": "core_experiment." + chosen_id,
                "statement": experiment_result["summary"],
                "stance": stance, "kind": "OBSERVATION", "confidence": confidence,
                "evidence_refs": [result_ref],
            })
        if not research_findings:
            raise V2RuntimeError(
                "ordinary research response must include at least one evidence-linked finding"
            )
        limitations = list(reply.limitations)
        if reply.hypotheses and memory_citation_missing:
            limitations.append(
                "The Researcher did not provide a verifiable link to available Research Memory. "
                "Core selected only among registered experiments not already completed; the "
                "selected hypothesis remains unanchored to prior evidence."
            )
        if experiment_executor is not None:
            # The Researcher responds before Core runs the registered analysis,
            # so its pre-execution uncertainty can become false within this
            # same durable job. Keep the trusted measured finding and drop only
            # claims that categorically say no experiment was executed.
            def says_no_experiment_ran(value: str) -> bool:
                lowered = value.casefold()
                negative = any(marker in lowered for marker in (
                    "unexecuted", "not executed", "not been executed", "not run",
                    "has not run", "no experiment was run", "no experiment has run",
                    "no registered experiment has been executed",
                    "no registered experiment was executed",
                    "no statistical experiment was executed",
                    "no follow-up experiment has been executed",
                    "no association result can be reported yet",
                ))
                generic_claim = any(marker in lowered for marker in (
                    "no registered experiment", "no statistical experiment",
                    "no follow-up experiment", "no experiment was", "no experiment has",
                    "registered experiment remains unexecuted",
                    "no association result can be reported yet",
                ))
                selected_aliases = {
                    chosen_id.casefold(),
                    chosen_id.replace("_", " ").casefold(),
                    chosen_id.replace("_", "-").casefold(),
                }
                if chosen_id == "primary_association":
                    selected_aliases.add("primary association")
                elif chosen_id == "permutation_test":
                    selected_aliases.add("permutation test")
                elif chosen_id == "split_half_robustness":
                    selected_aliases.update({"split-half", "split half"})
                elif chosen_id == "outlier_sensitivity":
                    selected_aliases.add("outlier sensitivity")
                mentions_selected = any(alias in lowered for alias in selected_aliases)
                return "experiment" in lowered and negative and (generic_claim or mentions_selected)

            research_findings = [
                item for item in research_findings
                if not says_no_experiment_ran(str(item.get("statement", "")))
            ]
            limitations = [
                item for item in limitations
                if not says_no_experiment_ran(item)
            ]
        if len(artifact_text) + len(reply.artifact_base64) > MAX_VISIBLE_FILES:
            raise V2RuntimeError("too many researcher artifacts")
        artifacts: list[dict[str, str]] = []
        bytes_total = 0
        researcher_bytes_total = 0
        artifact_bytes: dict[str, bytes] = {}
        for name, text in artifact_text.items():
            if not isinstance(name, str) or not isinstance(text, str):
                raise V2RuntimeError("artifact text must use UTF-8 names and strings")
            artifact_bytes[name] = text.encode("utf-8")
        for name, encoded in reply.artifact_base64.items():
            if (not isinstance(name, str) or not isinstance(encoded, str)
                    or name in artifact_bytes):
                raise V2RuntimeError("base64 artifacts require unique UTF-8 names and strings")
            if len(encoded) > 4 * ((MAX_ARTIFACT_BYTES + 2) // 3):
                raise V2RuntimeError("base64 artifact exceeds artifact budget")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise V2RuntimeError("base64 artifact is malformed") from exc
            if base64.b64encode(raw).decode("ascii") != encoded:
                raise V2RuntimeError("base64 artifact is not in canonical encoding")
            artifact_bytes[name] = raw
        if set(artifact_bytes) & set(bound_protocol_artifacts):
            raise V2RuntimeError("Researcher artifact path collides with a trusted protocol asset")
        researcher_bytes_total = sum(len(raw) for raw in artifact_bytes.values())
        if researcher_bytes_total > MAX_ARTIFACT_BYTES:
            raise V2RuntimeError("Researcher artifacts exceed the 96 KB model artifact budget")
        researcher_artifact_names = set(artifact_bytes)
        artifact_bytes.update(bound_protocol_artifacts)
        for name, raw_bytes in sorted(artifact_bytes.items()):
            bytes_total += len(raw_bytes)
            if bytes_total > 25_000_000:
                raise V2RuntimeError("Researcher and trusted protocol assets exceed artifact budget")
            # ToolGateway is the only write authority.
            gateway.write_artifact(name, raw_bytes)
            artifacts.append({"path": name, "sha256": hashlib.sha256(raw_bytes).hexdigest()})
        if portfolio is not None:
            name = "research/hypothesis-portfolio.json"
            gateway.write_artifact(name, portfolio)
            artifacts.append({"path": name, "sha256": hashlib.sha256(portfolio).hexdigest()})
        # Only trusted Core may bind claims to produced artifact digests.
        # The LLM need not guess SHA-256 values and may not invent refs to
        # unavailable artifacts. Findings remain unverified.
        if portfolio is not None:
            researcher_artifact_names.add("research/hypothesis-portfolio.json")
        produced_refs = {
            f"artifact://sha256/{item['sha256']}"
            for item in artifacts if item["path"] in researcher_artifact_names
        }
        findings: list[dict[str, Any]] = []
        for raw_finding in research_findings:
            finding = dict(raw_finding)
            supplied = finding.get("evidence_refs")
            if supplied is None or supplied == [] or supplied == ():
                if not produced_refs:
                    raise V2RuntimeError("research finding requires a produced evidence artifact")
                finding["evidence_refs"] = sorted(produced_refs)
            elif (not isinstance(supplied, (list, tuple))
                  or not set(supplied) <= produced_refs):
                raise V2RuntimeError("research finding cites evidence not produced by this job")
            findings.append(finding)
        output = EvidenceOnlyOutputV2.model_validate({
            "node_id": request["node_id"],
            "evidence_refs": reply.evidence_refs,
            "artifacts": artifacts,
            "limitations": limitations,
            "next_experiment": next_experiment,
            "research_findings": findings,
            "protocol_draft": (protocol_draft.model_dump(mode="json")
                               if protocol_draft is not None else None),
            "protocol_intent": (reply.protocol_intent.model_dump(mode="json")
                                if protocol_binder is not None and reply.protocol_intent is not None
                                else None),
        })
        if not output.artifacts and not output.research_findings and not output.evidence_refs:
            raise V2RuntimeError("researcher returned no auditable evidence")
        return output.model_dump(mode="json")

    return invoke


class V2ResearchRuntime:
    """Connect v2 scheduling, pinned roles, queue, gateway, and public ledger."""

    def __init__(self, *, graph: GraphRepository, queue: DurableWorkerQueue,
                 campaign_id: str, state_root: str | Path, role_registry: RoleRegistryV1,
                 trusted_artifact_digests: tuple[str, ...] = (),
                 campaign_deadline_epoch: float | None = None):
        self.graph = graph
        self.queue = queue
        self.campaign_id = campaign_id
        self.state_root = Path(state_root)
        self.role_registry = role_registry
        self._convergence_reason: str | None = None
        self._tree_policy: tuple[int, int] | None = None
        self.adapter = EvidenceOnlyAttemptAdapter(
            graph=graph, queue=queue, campaign_id=campaign_id,
            state_root=state_root, role_registry=role_registry,
            trusted_artifact_digests=trusted_artifact_digests,
            campaign_deadline_epoch=campaign_deadline_epoch,
        )

    def plan(self):
        spec = self.graph.campaign_spec()
        if not isinstance(spec, ExplorationCampaignSpecV2):
            raise V2RuntimeError("v2 Research runtime requires a persisted Exploration v2 spec")
        if spec.feature_flags.profile != "FULL":
            raise V2RuntimeError("diagnostic or partial profile cannot run as v0.2 Full")
        if spec.role_registry_digest != self.role_registry.digest():
            raise V2RuntimeError("role registry differs from the frozen campaign spec")
        control = self.queue.campaign_control(self.campaign_id)
        if control["state"] == "PAUSED":
            return SchedulerPlan((), "PAUSED", self.graph.graph_revision())
        if control["state"] == "STOPPED":
            return SchedulerPlan((), "STOP_REQUESTED", self.graph.graph_revision())
        budget = BudgetLedger(self.queue.path)
        try:
            snapshot = budget.snapshot(self.campaign_id)
        finally:
            budget.close()
        from .research_strategy import ResearchStrategy

        graph_snapshot = self.graph.scheduling_snapshot()
        eligible = tuple(node["node_id"] for node in graph_snapshot["nodes"]
                         if node["phase"] == "EXPLORATION"
                         and node["status"] in {"PENDING", "READY"} and node["ready"])
        blocked = ResearchStrategy(self.idea_tree()).blocked(eligible)
        plan = HybridScheduler(self.graph).plan(budget=snapshot, excluded_node_ids=set(blocked))
        if not blocked:
            return plan
        reason = ("BRANCHES_CONVERGED" if not plan.candidates and plan.reason == "DEPENDENCIES_BLOCKED"
                  else plan.reason)
        return SchedulerPlan(plan.candidates, reason, plan.graph_revision, plan.blocked_nodes)

    def idea_tree(self):
        """Access bounded branches backed by this runtime's graph and ledger."""
        from .research_tree import ResearchTree

        return ResearchTree(graph=self.graph, queue=self.queue, campaign_id=self.campaign_id,
                            state_root=self.state_root)

    def pause(self, *, reason: str = "owner requested pause") -> dict[str, Any]:
        return self.queue.set_campaign_control(self.campaign_id, "PAUSED", reason=reason)

    def resume(self) -> dict[str, Any]:
        return self.queue.set_campaign_control(self.campaign_id, "RUNNING")

    def stop(self, *, reason: str = "owner requested stop") -> dict[str, Any]:
        return self.queue.set_campaign_control(self.campaign_id, "STOPPED", reason=reason)

    def run_one(self, *, node_id: str, visible_paths: list[str] | tuple[str, ...],
                invoke: Callable[..., dict[str, Any]], worker_id: str = "v2-research",
                lease_seconds: int = 300) -> dict[str, Any]:
        plan = self.plan()
        eligible = [item for item in plan.candidates
                    if item.node_id == node_id and item.lane == "EVIDENCE_WORKER"
                    and item.phase == "EXPLORATION"]
        if not eligible:
            if plan.reason in {"PAUSED", "STOP_REQUESTED"}:
                return {"status": plan.reason, "campaign_id": self.campaign_id}
            raise V2RuntimeError(
                f"node {node_id!r} is not a schedulable v2 Exploration job; scheduler: {plan.reason}"
            )
        if not callable(invoke):
            raise V2RuntimeError("a pinned, tested model-invoke boundary is required")
        deadline = self.adapter.campaign_deadline_epoch
        if deadline is not None and time.time() >= deadline:
            raise V2RuntimeError("campaign deadline expired before researcher dispatch")
        job = self.adapter.enqueue(node_id=node_id, visible_paths=visible_paths)
        manifest_authority = TeamManifestAuthority(self.queue.path)
        try:
            spec = self.graph.campaign_spec()
            manifest = manifest_authority.load(
                self.campaign_id, spec_hash=spec.approved_hash(),
                registry_digest=self.role_registry.digest(),
            )
        finally:
            manifest_authority.close()
        member = manifest.member(job["request"]["role_binding"]["role_instance_id"])
        if member.role.role_id != "researcher":
            raise V2RuntimeError("scheduled role is not the canonical researcher")
        executor = PinnedRoleExecutorV1.from_manifest(manifest, member.instance_id, invoke)
        state = self.queue.get_job(job["job_id"])["state"]
        if state == "READY":
            self.adapter.run_one(job_id=job["job_id"], worker_id=worker_id,
                                 executor=executor, lease_seconds=lease_seconds)
        elif state != "COMPLETED":
            raise V2RuntimeError(
                f"research job is {state}; uncertain work is never dispatched twice"
            )
        published = self.adapter.publish_completed(job["job_id"])
        evidence = ResearchLedger(self.graph.conn).ingest_completed_job(
            self.graph, self.queue, job["job_id"],
        )
        completion = next((node["payload"].get("completion_evidence")
                           for node in self.graph.scheduling_snapshot()["nodes"]
                           if node["node_id"] == node_id), None)
        human_request = (completion.get("human_decision_request")
                         if isinstance(completion, dict) else None)
        if isinstance(human_request, dict):
            self.queue.set_campaign_control(
                self.campaign_id, "PAUSED",
                reason=f"strategy decision required: {human_request['request_id']}",
            )
        return {
            "status": "EXPLORATION_COMPLETED",
            "mode": "EXPLORATION",
            "profile": "FULL",
            "campaign_id": self.campaign_id,
            "node_id": node_id,
            "job_id": job["job_id"],
            "published": published,
            "research_evidence_ids": list(evidence),
            "human_decision_request": human_request,
        }

    def run_campaign(
        self, *, visible_paths: list[str] | tuple[str, ...],
        invoke: Callable[..., dict[str, Any]], max_iterations: int | None = 10,
        worker_id: str = "v2-research", lease_seconds: int = 300,
        idea_breadth: int | None = None, idea_max_depth: int | None = None,
        idea_stagnation_patience: int | None = None, idea_min_improvement: float | None = None,
        idea_probe_limit: int | None = None,
    ) -> dict[str, Any]:
        """Advance a bounded sequence of Exploration nodes and persist each next step.

        The next node is derived from the previous durable completion record,
        linked to its predecessor, and recovered idempotently after restart.
        Existing budget reservations remain the authority for stopping work.
        """
        if (max_iterations is not None and (isinstance(max_iterations, bool)
                or not isinstance(max_iterations, int) or not 1 <= max_iterations <= 1000)):
            raise V2RuntimeError("max_iterations must be an integer from 1 to 1000")
        self.plan()  # Validate the persisted Full spec and pinned roles before any graph mutation.
        if idea_breadth is not None and idea_max_depth is None:
            idea_max_depth = 2
        self._tree_policy = self.idea_tree().policy(breadth=idea_breadth, max_depth=idea_max_depth)
        from .research_strategy import ResearchStrategy

        if idea_stagnation_patience is not None:
            if idea_min_improvement is None:
                idea_min_improvement = 0.0
            if idea_probe_limit is None:
                idea_probe_limit = 1
        ResearchStrategy(self.idea_tree()).policy(
            patience=idea_stagnation_patience, min_improvement=idea_min_improvement,
            probe_limit=idea_probe_limit,
        )
        completed: list[dict[str, Any]] = []
        pending = self._pending_human_decision()
        if pending is not None:
            return self._finish_campaign_run("PAUSED_NEEDS_INPUT", completed)
        self._recover_followups()
        if self._convergence_reason is not None:
            return self._finish_campaign_run(
                "CONVERGED_REPEATED_EXPERIMENT", completed,
                convergence_reason=self._convergence_reason,
            )
        while max_iterations is None or len(completed) < max_iterations:
            deadline = self.adapter.campaign_deadline_epoch
            if deadline is not None and deadline_reached(deadline):
                return self._finish_campaign_run("DEADLINE_EXCEEDED", completed)
            plan = self.plan()
            selected = next((item for item in plan.candidates
                             if item.phase == "EXPLORATION" and item.lane == "EVIDENCE_WORKER"), None)
            if selected is None:
                return self._finish_campaign_run(plan.reason, completed)
            try:
                result = self.run_one(
                    node_id=selected.node_id, visible_paths=visible_paths,
                    invoke=invoke, worker_id=worker_id, lease_seconds=lease_seconds,
                )
            except WorkerBudgetError as exc:
                current = self.plan()
                status = ("ROLE_ALLOCATION_EXHAUSTED" if "role instance" in str(exc)
                          else current.reason if current.reason == "BUDGET_EXHAUSTED"
                          else "BUDGET_RESERVATION_REJECTED")
                return self._finish_campaign_run(status, completed)
            except WorkerQueueError:
                current = self.plan()
                if current.reason not in {"PAUSED", "STOP_REQUESTED"}:
                    raise
                return self._finish_campaign_run(current.reason, completed)
            except EvidenceAdapterError as exc:
                if "allocation exhausted" not in str(exc):
                    raise
                current = self.plan()
                status = ("ROLE_ALLOCATION_EXHAUSTED" if "role instance" in str(exc)
                          else current.reason)
                return self._finish_campaign_run(status, completed)
            completed.append(result)
            job_id = result.get("job_id")
            if isinstance(job_id, str):
                durable = self.queue.get_result(job_id)
                model_output = durable.get("result") if isinstance(durable, dict) else None
                if (isinstance(model_output, dict)
                        and model_output.get("protocol_draft") is not None):
                    # A protocol proposal changes what Researcher may do next:
                    # stop this lane so the pinned independent verifier reviews
                    # the frozen protocol before any further live exploration.
                    return self._finish_campaign_run("PROTOCOL_REVIEW_PENDING", completed)
            if result.get("human_decision_request") is not None:
                return self._finish_campaign_run("PAUSED_NEEDS_INPUT", completed)
            self._recover_followups()
            if self._convergence_reason is not None:
                return self._finish_campaign_run(
                    "CONVERGED_REPEATED_EXPERIMENT", completed,
                    convergence_reason=self._convergence_reason,
                )
        return self._finish_campaign_run("ITERATION_LIMIT", completed)

    @staticmethod
    def _normalized_experiment(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = " ".join(value.casefold().split())
        return normalized or None

    def _finish_campaign_run(self, status: str, completed: list[dict[str, Any]],
                             *, convergence_reason: str | None = None) -> dict[str, Any]:
        snapshot = self.graph.scheduling_snapshot()
        evidence_nodes = []
        for node in snapshot["nodes"]:
            completion = node["payload"].get("completion_evidence")
            if node["status"] != "COMPLETED" or not isinstance(completion, dict):
                continue
            if completion.get("human_decision_request") is not None:
                continue
            evidence_nodes.append({
                "node_id": node["node_id"],
                "iteration": node["payload"].get("iteration", 0),
                "hypothesis": node["payload"].get("hypothesis"),
                "evidence_refs": completion.get("evidence_refs", []),
                "limitations": completion.get("limitations", []),
                "next_experiment": completion.get("next_experiment"),
            })
        human_decision_requests = [
            {
                "node_id": node["node_id"],
                "request": node["payload"]["completion_evidence"]["human_decision_request"],
            }
            for node in snapshot["nodes"]
            if node["status"] == "COMPLETED"
            and isinstance(node["payload"].get("completion_evidence"), dict)
            and node["payload"]["completion_evidence"].get("human_decision_request") is not None
        ]
        stops_table = self.graph.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_branch_stops'"
        ).fetchone()
        branch_stops = ([json.loads(row[0]) for row in self.graph.conn.execute(
            "SELECT stop_json FROM research_branch_stops ORDER BY parent_id")]
                        if stops_table else [])
        strategy_table = self.graph.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_strategy_events'"
        ).fetchone()
        strategy_events = ([json.loads(row[0]) for row in self.graph.conn.execute(
            "SELECT event_json FROM research_strategy_events ORDER BY event_id")]
                           if strategy_table else [])
        spec = self.graph.campaign_spec()
        report = {
            "schema_version": 1,
            "campaign_id": self.campaign_id,
            "goal": spec.goal,
            "status": status,
            "stop_reason": convergence_reason or status,
            "campaign_deadline_epoch": self.adapter.campaign_deadline_epoch,
            "campaign_time_limit_seconds": (
                spec.budget.deadline_seconds if self.adapter.campaign_deadline_epoch is not None else None
            ),
            "campaign_elapsed_seconds": (
                min(spec.budget.deadline_seconds,
                    max(0, int(time.time() - (self.adapter.campaign_deadline_epoch
                                               - spec.budget.deadline_seconds))))
                if self.adapter.campaign_deadline_epoch is not None else None
            ),
            "scientific_conclusion": (
                "No verified scientific conclusion is asserted; Exploration findings are unverified PUBLIC_DEV evidence."
            ),
            "completed_experiments": evidence_nodes,
            "decision_trace": _registered_experiment_decision_trace(
                nodes=snapshot["nodes"], conn=self.graph.conn,
                state_root=self.state_root, campaign_id=self.campaign_id,
            ),
            "parent_decision_trace": _parent_campaign_decision_trace(
                conn=self.graph.conn, campaign_id=self.campaign_id,
                source_repo=spec.source_repo, queue=self.queue,
            ),
            "research_branch_stops": branch_stops,
            "research_strategy_events": strategy_events,
            "human_decision_requests": human_decision_requests,
            "graph_revision": snapshot["graph_revision"],
            "as_of": utc_now(),
        }
        reports = self.state_root / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        target = reports / f"v2-exploration-{self.campaign_id}.json"
        raw = (json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=reports)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return {
            "status": status, "campaign_id": self.campaign_id,
            "iterations_this_call": len(completed), "completed": completed,
            "graph_revision": snapshot["graph_revision"],
            "report_path": str(target),
        }

    def _recover_followups(self) -> None:
        snapshot = self.graph.scheduling_snapshot()
        edges = {(edge["source_id"], edge["target_id"], edge["type"])
                 for edge in snapshot["edges"]}
        nodes = {node["node_id"]: node for node in snapshot["nodes"]}
        completed_tasks: list[tuple[str, str]] = []
        for node in snapshot["nodes"]:
            if (node["status"] == "COMPLETED"
                    and isinstance(node["payload"].get("completion_evidence"), dict)):
                task = self._normalized_experiment(node["payload"].get("hypothesis"))
                if task is not None:
                    completed_tasks.append((node["node_id"], task))
        for parent in snapshot["nodes"]:
            evidence = parent["payload"].get("completion_evidence")
            if (parent["status"] != "COMPLETED" or not isinstance(evidence, dict)
                    or evidence.get("human_decision_request") is not None
                    or not isinstance(evidence.get("job_id"), str)
                    or not isinstance(evidence.get("next_experiment"), str)):
                continue
            # Explicit portfolio branches are bounded leaves until an operator
            # forks them, and a forked parent must not also acquire the legacy
            # automatic sequential follow-up.
            branches = [node for node in snapshot["nodes"]
                        if node["payload"].get("parent_node_id") == parent["node_id"]
                        and "portfolio_candidate_id" in node["payload"]]
            if branches:
                if any((parent["node_id"], branch["node_id"], "REQUIRES") not in edges
                       for branch in branches):
                    raise V2RuntimeError("persisted idea branch is missing its prerequisite edge")
                continue
            if self._tree_policy is not None:
                breadth, max_depth = self._tree_policy
                if int(parent["payload"].get("tree_depth", 0)) < max_depth:
                    from .research_tree import InsufficientResearchBranches

                    tree = self.idea_tree()
                    try:
                        tree.fork_selected_portfolio(parent["node_id"], breadth=breadth, max_depth=max_depth)
                    except InsufficientResearchBranches:
                        tree.record_branch_stop(parent["node_id"], reason="INSUFFICIENT_DISTINCT_PORTFOLIO")
                else:
                    self.idea_tree().record_branch_stop(parent["node_id"], reason="MAX_DEPTH")
                continue
            if "portfolio_candidate_id" in parent["payload"]:
                continue
            job_id = evidence["job_id"]
            child_id = "explore-next-" + hashlib.sha256(job_id.encode()).hexdigest()[:32]
            durable = self.queue.get_result(job_id)
            result = durable.get("result") if isinstance(durable, dict) else None
            if (not isinstance(result, dict)
                    or result.get("next_experiment") != evidence["next_experiment"]):
                raise V2RuntimeError("completed exploration has no matching durable next-step result")
            selected_task = self._normalized_experiment(evidence["next_experiment"])
            direct_children = {
                node_id for node_id, node in nodes.items()
                if node["payload"].get("parent_node_id") == parent["node_id"]
            }
            prior_tasks = {
                task for node_id, task in completed_tasks
                if node_id not in direct_children
            }
            semantic_repeat = next((task for task in prior_tasks
                                    if same_experiment_intent(evidence["next_experiment"], task)), None)
            if ((selected_task is not None and selected_task in prior_tasks)
                    or semantic_repeat is not None):
                self._convergence_reason = (
                    "Selected next experiment repeats a previously completed task by exact normalization "
                    "or conservative controlled-variable intent matching."
                )
                continue
            if child_id in nodes:
                if (parent["node_id"], child_id, "REQUIRES") not in edges:
                    raise V2RuntimeError("persisted Exploration follow-up is missing its prerequisite edge")
                continue
            key = "exploration-followup:" + hashlib.sha256(job_id.encode()).hexdigest()
            parent_priority = int(parent["payload"].get("scheduler", {}).get("priority", 0))
            parent_iteration = int(parent["payload"].get("iteration", 0))
            self.graph.mutate(MutateGraph(
                command_id=key, idempotency_key=key,
                expected_graph_revision=self.graph.graph_revision(),
                changes=(
                    AddNode(
                        type="AddNode", node_id=child_id, phase="EXPLORATION",
                        payload={
                            "hypothesis": evidence["next_experiment"],
                            "parent_node_id": parent["node_id"],
                            "iteration": parent_iteration + 1,
                            "scheduler": {"priority": parent_priority},
                        },
                    ),
                    AddEdge(type="AddEdge", source_id=parent["node_id"],
                            target_id=child_id, edge_type="REQUIRES"),
                ),
            ))

    def _pending_human_decision(self) -> dict[str, Any] | None:
        snapshot = self.graph.scheduling_snapshot()
        for node in snapshot["nodes"]:
            completion = node["payload"].get("completion_evidence")
            if (node["status"] == "COMPLETED" and isinstance(completion, dict)
                    and isinstance(completion.get("human_decision_request"), dict)):
                request = completion["human_decision_request"]
                self.queue.set_campaign_control(
                    self.campaign_id, "PAUSED",
                    reason=f"strategy decision required: {request['request_id']}",
                )
                return request
        return None
