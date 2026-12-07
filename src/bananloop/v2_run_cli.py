"""Single-command orchestration of the existing Full v2 campaign stages."""
from __future__ import annotations

import json
import sqlite3
from argparse import Namespace
from pathlib import Path
from typing import Any


_STOP_STATUSES = {"RUN_FAILED", "STOP_REQUESTED", "BUDGET_EXHAUSTED", "BUDGET_BREACHED"}


def _current_handoff(parent: dict[str, Any], pivot: Any, args: Any):
    from .contracts import RuntimePaths
    from .v2_pivot_handoff import verified_pivot_handoff

    try:
        if pivot["run_attempt_id"] != parent["attempt_id"]:
            return None
        paths = RuntimePaths.for_repo(
            Path(args.repo).expanduser().resolve(),
            Path(args.state_dir).expanduser() if getattr(args, "state_dir", None) else None,
        )
        grant = verified_pivot_handoff(
            Path(parent["state_dir"]) / "campaign.sqlite3", paths.root / "campaign-registry.sqlite3",
            campaign_id=parent["campaign_id"], spec_hash=parent["spec_hash"],
            proposal_id=pivot["proposal_id"], proposal_digest=pivot["proposal_digest"],
            child_id=pivot["child_campaign_id"], child_spec_hash=pivot["child_spec_hash"],
            allocation_id=pivot["allocation_id"], approval_digest=pivot["protocol_approval_digest"],
        )
        if (grant is not None and grant.attempt_id == parent["attempt_id"]
                and grant.request_id == parent["owner_request_id"]):
            return grant
    except (AttributeError, KeyError, OSError, sqlite3.Error, TypeError, ValueError):
        pass
    return None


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
    if parent.get("owner_request_id") != request_id:
        return {**parent, "stages": {"exploration": parent_status, "optimization": "NOT_STARTED"}}

    pivots = parent.get("optimization_pivot", ())
    for pivot in pivots:
        if isinstance(pivot, dict) and pivot.get("status") == "BENCHMARK_AUTO_CHILD_CREATED":
            grant = _current_handoff(parent, pivot, args)
            if grant is not None:
                break
    else:
        return {**parent, "stages": {"exploration": parent_status, "optimization": "NOT_STARTED"}}

    child_id = grant.child_campaign_id
    remaining = grant.child_call_limit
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
        task_deadline_epoch=grant.deadline_epoch,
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
