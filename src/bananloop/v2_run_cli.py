"""Single-command orchestration of the existing Full v2 campaign stages."""
from __future__ import annotations

import json
import hashlib
import sqlite3
from argparse import Namespace
from pathlib import Path
from typing import Any


_STOP_STATUSES = {"RUN_FAILED", "STOP_REQUESTED", "BUDGET_EXHAUSTED", "BUDGET_BREACHED"}


def _confirmed_current_pivot(parent: dict[str, Any], pivot: Any, args: Any) -> bool:
    """Prove this attempt's active child through the parent's durable pivot saga."""
    if not isinstance(pivot, dict):
        return False
    campaign_id = parent.get("campaign_id")
    attempt_id = parent.get("attempt_id")
    request_id = parent.get("request_id")
    proposal_id = pivot.get("proposal_id")
    proposal_digest = pivot.get("proposal_digest")
    child_id = pivot.get("child_campaign_id")
    child_spec_hash = pivot.get("child_spec_hash")
    approval_digest = pivot.get("protocol_approval_digest")
    spec_hash = parent.get("spec_hash")
    state_dir = parent.get("state_dir")
    if (not all(isinstance(value, str) and value for value in (
            campaign_id, attempt_id, request_id, proposal_id, proposal_digest,
            child_id, child_spec_hash, approval_digest, spec_hash, state_dir))
            or pivot.get("run_attempt_id") != attempt_id):
        return False
    try:
        database = Path(state_dir) / "campaign.sqlite3"
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=5) as conn:
            conn.row_factory = sqlite3.Row
            proposal = conn.execute(
                "SELECT digest,spec_hash,proposal_json FROM v2_pivot_proposals WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
            saga = conn.execute(
                "SELECT * FROM v2_pivot_sagas WHERE idempotency_key=?",
                (f"benchmark-auto-{proposal_id}",),
            ).fetchone()
            if (proposal is None or saga is None or proposal["digest"] != proposal_digest
                    or proposal["spec_hash"] != spec_hash
                    or saga["parent_campaign_id"] != campaign_id
                    or saga["state"] != "ACTIVE" or saga["child_id"] != child_id
                    or saga["child_spec_hash"] != child_spec_hash):
                return False
            proposal_body = json.loads(proposal["proposal_json"])
            saga_proposal = json.loads(saga["proposal_json"])
            child_spec = json.loads(saga["child_spec_json"])
            body = {key: value for key, value in proposal_body.items()
                    if key not in {"proposal_id", "digest"}}
            calculated_digest = hashlib.sha256(json.dumps(
                body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            if (proposal_body.get("digest") != proposal_digest
                    or proposal_body.get("proposal_id") != f"pivot-{proposal_digest[:24]}"
                    or calculated_digest != proposal_digest
                    or proposal_body.get("spec_hash") != spec_hash
                    or saga["parent_spec_hash"] != spec_hash
                    or saga_proposal != proposal_body
                    or saga_proposal.get("proposal_id") != proposal_id
                    or saga_proposal.get("digest") != proposal_digest
                    or child_spec.get("evaluation", {}).get("approval_digest") != approval_digest):
                return False
            control = conn.execute(
                "SELECT state FROM v2_pivot_saga_control WHERE idempotency_key=?",
                (f"benchmark-auto-{proposal_id}",),
            ).fetchone()
            if control is None or control["state"] != "ACTIVE":
                return False
            active = [json.loads(row[0]) for row in conn.execute(
                "SELECT payload_json FROM events WHERE event_type='PIVOT_CHILD_ACTIVE'",
            ) if json.loads(row[0]).get("allocation_id") == saga["allocation_id"]]
            if (len(active) != 1 or active[0].get("campaign_id") != campaign_id
                    or active[0].get("child_id") != child_id
                    or active[0].get("child_spec_hash") != child_spec_hash):
                return False
            handoffs = [json.loads(row[0]) for row in conn.execute(
                "SELECT payload_json FROM events WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF'",
            )]
            matching = [event for event in handoffs if event.get("attempt_id") == attempt_id]
            expected = {
                "campaign_id": campaign_id, "attempt_id": attempt_id,
                "request_id": request_id, "proposal_id": proposal_id,
                "proposal_digest": proposal_digest, "child_campaign_id": child_id,
                "child_spec_hash": child_spec_hash,
            }
            if len(matching) != 1 or matching[0] != expected:
                return False
        from .contracts import RuntimePaths

        repo = Path(args.repo).expanduser().resolve()
        state_override = Path(args.state_dir).expanduser() if getattr(args, "state_dir", None) else None
        runtime_paths = RuntimePaths.for_repo(repo, state_override)
        ledger_db = runtime_paths.root / "campaign-registry.sqlite3"
        with sqlite3.connect(f"file:{ledger_db}?mode=ro", uri=True, timeout=5) as ledger_conn:
            allocation = ledger_conn.execute(
                "SELECT parent_id,child_id,spec_hash,state FROM child_allocations WHERE allocation_id=?",
                (saga["allocation_id"],),
            ).fetchone()
            gate = ledger_conn.execute(
                "SELECT state FROM child_allocation_gates WHERE allocation_id=?",
                (saga["allocation_id"],),
            ).fetchone()
        return (allocation is not None and gate is not None
                and allocation[0] == campaign_id and allocation[1] == child_id
                and allocation[2] == child_spec_hash and allocation[3] == "ACTIVE"
                and gate[0] == "ACTIVE")
    except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
        return False


def run_v2_campaign(args: Any, *, evaluator_runner_factory: Any | None = None) -> dict[str, Any]:
    """Advance Exploration and its explicitly authorized verified Optimization child."""
    if not getattr(args, "benchmark_auto_pivot", False):
        return {"status": "PENDING_OWNER_PIVOT_DECISION",
                "failure_detail": "v2 run requires explicit --benchmark-auto-pivot authorization for unattended child execution",
                "automatic_replay": False}
    request_id = getattr(args, "request_id", None)
    if not isinstance(request_id, str) or not request_id.strip():
        return {"status": "RUN_FAILED",
                "failure_detail": "v2 run requires a stable --request-id for durable resume",
                "automatic_replay": False}
    max_steps = getattr(args, "max_optimization_steps", 100)
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= 100:
        return {"status": "RUN_FAILED",
                "failure_detail": "--max-optimization-steps must be from 1 to 100",
                "automatic_replay": False}

    from .v2_campaign_cli import run_v2_explore
    parent = run_v2_explore(args)
    parent_status = parent.get("status")
    if parent_status in _STOP_STATUSES:
        return {**parent, "stages": {"exploration": parent_status, "optimization": "NOT_STARTED"}}
    if parent_status != "BENCHMARK_AUTO_CHILD_CREATED":
        return {**parent, "stages": {"exploration": parent_status, "optimization": "NOT_STARTED"}}
    if parent.get("request_id") != request_id:
        return {**parent, "stages": {"exploration": parent_status, "optimization": "NOT_STARTED"}}

    pivots = parent.get("optimization_pivot", ())
    pivot = next((item for item in pivots if isinstance(item, dict)
                  and item.get("status") == "BENCHMARK_AUTO_CHILD_CREATED"
                  and _confirmed_current_pivot(parent, item, args)), None)
    if pivot is None:
        return {**parent, "stages": {"exploration": parent_status, "optimization": "NOT_STARTED"}}

    child_id = pivot["child_campaign_id"]
    used = sum(bool(item.get("dispatched")) for item in parent.get("request_history", ())
               if isinstance(item, dict))
    allowance = getattr(args, "approve_up_to_calls", 0)
    remaining = None if getattr(args, "benchmark_time_only", False) else max(0, allowance - used)
    from .v2_optimization_cli import run_v2_optimize
    child_args = Namespace(
        repo=args.repo,
        state_dir=getattr(args, "state_dir", None),
        campaign_id=child_id,
        role_registry=pivot["role_registry_path"],
        visible_path=list(pivot.get("changed_paths", ())),
        write_path=list(pivot.get("changed_paths", ())),
        max_steps=max_steps,
        resume=True,
        task_deadline_epoch=pivot.get("inherited_deadline_epoch", getattr(args, "task_deadline_epoch", None)),
        benchmark_time_only=getattr(args, "benchmark_time_only", False),
        # Time Only ignores this finite allowance; zero communicates that no
        # numeric call cap was approved or introduced by the composer.
        approve_up_to_calls=(0 if remaining is None else remaining),
        timeout_seconds=args.timeout_seconds,
    )
    optimization = run_v2_optimize(child_args, evaluator_runner_factory=evaluator_runner_factory)
    if optimization.get("status") == "STEP_LIMIT":
        from .contracts import RuntimePaths
        from .registry import CampaignRegistry

        runtime_paths = RuntimePaths.for_repo(
            Path(args.repo).expanduser().resolve(),
            Path(args.state_dir).expanduser() if getattr(args, "state_dir", None) else None,
        )
        queue = CampaignRegistry(Path(args.repo).expanduser().resolve(), paths=runtime_paths).worker_queue()
        try:
            control = queue.campaign_control(child_id)
            if control["state"] == "RUNNING":
                control = queue.set_campaign_control(child_id, "PAUSED", reason="single-command Optimization step limit")
            if control["state"] == "PAUSED":
                optimization["status"] = "PAUSED"
                optimization["pause_reason"] = "single-command Optimization step limit"
        finally:
            queue.close()
    return {
        **parent,
        "status": optimization.get("status", "RUN_FAILED"),
        "optimization_campaign_id": child_id,
        "optimization": optimization,
        "stages": {"exploration": parent_status, "pivot": pivot.get("status"),
                   "optimization": optimization.get("status"),
                   "report": optimization.get("final_report_path")},
        "final_report_path": optimization.get("final_report_path"),
    }
