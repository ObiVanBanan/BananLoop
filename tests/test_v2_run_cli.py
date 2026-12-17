from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from argparse import Namespace

import pytest

from bananloop.cli import parser


from test_v2_pivot_resume import SOURCE, _issue, _pivot


def _durable_parent(tmp_path, *, attempt_id="attempt-current", time_only=False):
    setup, pivot, _, _ = _pivot(tmp_path, time_only=time_only)
    _issue(setup, pivot, deadline=456, approved_calls=None if time_only else 4,
           parent_calls=2, attempt_id=attempt_id, request_id="stable")
    pivot.update(role_registry_path=str(setup["parent_db"].parent / "roles.json"),
                 changed_paths=[SOURCE])
    parent = {"status": pivot["status"], "campaign_id": setup["parent_id"],
              "attempt_id": attempt_id, "owner_request_id": "stable",
              "spec_hash": setup["parent_spec"].approved_hash(),
              "state_dir": str(setup["parent_db"].parent), "optimization_pivot": [pivot]}
    return parent, pivot


def _close_pivot(tmp_path, pivot):
    from bananloop.contracts import OptimizationCampaignSpecV2
    from bananloop.budget_ledger import BudgetLedger
    from bananloop.v2_optimization_cli import _mark_optimization_complete

    root = tmp_path / "state"
    database = root / "campaigns" / pivot["child_campaign_id"] / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        spec = OptimizationCampaignSpecV2.model_validate_json(
            conn.execute("SELECT spec_json FROM campaigns WHERE id=1").fetchone()[0],
        )
    _mark_optimization_complete(database, spec, {"status": "ALL_NODES_COMPLETE",
                                                  "campaign_id": pivot["child_campaign_id"]})
    ledger = BudgetLedger(root / "campaign-registry.sqlite3")
    try:
        ledger.close_child(pivot["allocation_id"], terminal_status="GOAL_MET")
    finally:
        ledger.close()


def test_v2_run_composes_durable_stages_and_uses_remaining_allowance(monkeypatch, capsys, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli

    calls = []
    def explore(args):
        calls.append(("explore", args.request_id))
        parent, pivot = _durable_parent(tmp_path)
        parent["request_history"] = [{"dispatched": True}, {"dispatched": True}]
        pivot["inherited_deadline_epoch"] = 9999  # an output field cannot extend the grant
        return parent

    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", explore)

    def optimize(args, *, evaluator_runner_factory=None):
        calls.append(("optimize", args.campaign_id))
        assert args.approve_up_to_calls == 2
        assert args.task_deadline_epoch == 456
        assert args.write_path == [SOURCE]
        return {"status": "ALL_NODES_COMPLETE", "final_report_path": "/state/report.json"}

    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize", optimize)
    args = parser().parse_args(["v2", "run", "--repo", ".", "--request-id", "stable",
        "--state-dir", str(tmp_path / "state"),
        "--goal", "Improve target", "--read-path", "src/target.py",
        "--optimization-write-path", "src/target.py", "--benchmark-auto-pivot",
        "--approve-up-to-calls", "4"])
    assert args.func(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == [("explore", "stable"), ("optimize", result["optimization_campaign_id"])]
    assert result["stages"]["report"] == "/state/report.json"


def test_v2_run_requires_explicit_pivot_authorization(monkeypatch):
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr("bananloop.v2_campaign_cli.run_v2_explore",
        lambda _args: (_ for _ in ()).throw(AssertionError("exploration must not start")))
    result = run_v2_campaign(type("Args", (), {"benchmark_auto_pivot": False})())
    assert result["status"] == "PENDING_OWNER_PIVOT_DECISION"
    assert result["automatic_replay"] is False


@pytest.mark.parametrize("max_steps", [0, 101])
def test_v2_run_rejects_invalid_step_bounds_before_any_durable_work(
        tmp_path, monkeypatch, max_steps):
    from bananloop import v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    calls = []
    monkeypatch.setattr("bananloop.v2_campaign_cli.run_v2_explore",
                        lambda _args: calls.append("explore"))
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    state_dir = tmp_path / "state"
    args = type("Args", (), {
        "benchmark_auto_pivot": True, "request_id": "stable", "max_optimization_steps": max_steps,
        "repo": str(tmp_path), "state_dir": str(state_dir),
    })()

    result = run_v2_campaign(args)

    assert result["status"] == "RUN_FAILED"
    assert calls == []
    assert not state_dir.exists()


@pytest.mark.parametrize("parent_status", [
    "READY_FOR_OWNER_APPROVAL", "PROTOCOL_REJECTED", "BUDGET_BREACHED",
    "STOP_REQUESTED", "DEADLINE_REACHED", "UNKNOWN_STATUS",
])
def test_v2_run_requires_successful_parent_and_confirmed_pivot(
        monkeypatch, parent_status):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: {
        "status": parent_status,
        "optimization_pivot": [{"status": "BENCHMARK_AUTO_CHILD_CREATED",
            "child_campaign_id": "stale-child", "role_registry_path": "/state/roles.json",
            "changed_paths": ["src/target.py"]}],
    })
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("child must not start")))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable"})()

    result = run_v2_campaign(args)

    assert result["status"] == parent_status
    assert result["stages"]["optimization"] == "NOT_STARTED"


def test_v2_run_time_only_preserves_unbounded_call_allowance(monkeypatch, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    parent, _pivot = _durable_parent(tmp_path, time_only=True)
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: parent)
    seen = []

    def optimize(args, *, evaluator_runner_factory=None):
        seen.append(args.approve_up_to_calls)
        return {"status": "ALL_NODES_COMPLETE"}

    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize", optimize)
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable",
        "repo": ".", "timeout_seconds": 60, "benchmark_time_only": True,
        "approve_up_to_calls": 0, "state_dir": str(tmp_path / "state")})()
    assert run_v2_campaign(args)["status"] == "ALL_NODES_COMPLETE"
    assert seen == [0]


def test_v2_run_does_not_retag_same_parent_active_child_replay(monkeypatch, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    parent, pivot = _durable_parent(tmp_path, attempt_id="attempt-prior")
    parent["status"] = "BENCHMARK_AUTO_CHILD_REPLAY_REQUIRES_DIRECT_RESUME"
    pivot["status"] = "BENCHMARK_AUTO_CHILD_REPLAY_REQUIRES_DIRECT_RESUME"
    pivot.pop("run_attempt_id")
    calls = []
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: parent)
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable",
        "repo": ".", "state_dir": str(tmp_path / "state")})()

    result = run_v2_campaign(args)

    assert result["status"] == "BENCHMARK_AUTO_CHILD_REPLAY_REQUIRES_DIRECT_RESUME"
    assert result["stages"]["optimization"] == "NOT_STARTED"
    assert calls == []


def test_v2_run_rejects_closed_durable_child_allocation(monkeypatch, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    parent, pivot = _durable_parent(tmp_path)
    _close_pivot(tmp_path, pivot)
    calls = []
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: parent)
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable",
        "repo": ".", "state_dir": str(tmp_path / "state")})()

    result = run_v2_campaign(args)

    assert result["stages"]["optimization"] == "NOT_STARTED"
    assert calls == []


def test_close_between_pivot_read_and_worker_admission_blocks_provider_dispatch(tmp_path):
    from bananloop.v2_run_cli import _current_handoff
    from bananloop.worker_queue import DurableWorkerQueue, WorkerQueueError

    parent, pivot = _durable_parent(tmp_path)
    import hashlib
    claim_dir = tmp_path / "state" / "single-full-consumption"
    claim_dir.mkdir()
    claim_token = "d" * 64
    claim_path = claim_dir / f"{hashlib.sha256(pivot['child_campaign_id'].encode()).hexdigest()}.json"
    claim_path.write_text(json.dumps({
        "child_campaign_id": pivot["child_campaign_id"],
        "authorization_sha256": claim_token,
    }), encoding="utf-8")
    from bananloop.v2_optimization_cli import _consume_single_full_child_claim
    _consume_single_full_child_claim(
        state_root=tmp_path / "state", campaign_id=pivot["child_campaign_id"],
        claim_path=str(claim_path), claim_token=claim_token,
    )
    args = Namespace(repo=tmp_path / "source", state_dir=tmp_path / "state")
    queue = DurableWorkerQueue(tmp_path / "state" / "campaign-registry.sqlite3")
    try:
        assert _current_handoff(parent, pivot, args)
        queue.enqueue(job_id="close-race-job", enqueue_key="close-race-job",
                      campaign_id=pivot["child_campaign_id"], action_id="optimizer:one",
                      resource="agent_calls", upper_bound=1, request={})
        _close_pivot(tmp_path, pivot)
        with pytest.raises(WorkerQueueError, match="child campaign allocation is not active"):
            queue.claim("close-race-job", "optimizer", lease_seconds=60)
        assert [e["event_type"] for e in queue.events("close-race-job")] == ["JOB_ENQUEUED"]
        assert claim_path.with_name(claim_path.name + ".started").is_file()
    finally:
        queue.close()


@pytest.mark.parametrize("tamper", [
    "allocation_parent", "approval_digest", "activation_digest", "durable_approval",
    "malformed_proposal_json",
])
def test_v2_run_rejects_tampered_durable_allocation_or_approval(
        monkeypatch, tmp_path, tamper):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    parent, pivot = _durable_parent(tmp_path)
    with sqlite3.connect(Path(parent["state_dir"]) / "campaign.sqlite3") as conn:
        original_handoffs = conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF'",
        ).fetchall()
    if tamper == "allocation_parent":
        with sqlite3.connect(tmp_path / "state" / "campaign-registry.sqlite3") as conn:
            conn.execute("UPDATE child_allocations SET parent_id='different-parent'")
    elif tamper == "activation_digest":
        with sqlite3.connect(tmp_path / "state" / "campaign-registry.sqlite3") as conn:
            conn.execute("UPDATE child_allocation_gates SET activation_digest=?", ("0" * 64,))
    elif tamper == "durable_approval":
        with sqlite3.connect(Path(parent["state_dir"]) / "campaign.sqlite3") as conn:
            conn.execute("ALTER TABLE evaluator_verifier_receipts RENAME TO missing_receipts")
    elif tamper == "malformed_proposal_json":
        with sqlite3.connect(Path(parent["state_dir"]) / "campaign.sqlite3") as conn:
            conn.execute("UPDATE v2_pivot_proposals SET proposal_json='[]'")
    else:
        pivot["protocol_approval_digest"] = "e" * 64
    unchanged_pivot = dict(pivot)
    calls = []
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: parent)
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable",
        "repo": ".", "state_dir": str(tmp_path / "state")})()

    result = run_v2_campaign(args)

    assert result["stages"]["optimization"] == "NOT_STARTED"
    assert calls == []
    assert pivot == unchanged_pivot
    with sqlite3.connect(Path(parent["state_dir"]) / "campaign.sqlite3") as conn:
        assert conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF'",
        ).fetchall() == original_handoffs


def test_v2_run_rejects_child_from_prior_attempt_or_parent(monkeypatch, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    calls = []
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    prior_parent, pivot = _durable_parent(
        tmp_path, attempt_id="attempt-prior",
    )
    prior_parent["attempt_id"] = "attempt-current"
    prior_parent["campaign_id"] = "parent-current"
    prior_parent["owner_request_id"] = "current-request"
    pivot["run_attempt_id"] = "attempt-prior"
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: prior_parent)
    args = type("Args", (), {"benchmark_auto_pivot": True,
        "request_id": "current-request", "repo": ".",
        "state_dir": str(tmp_path / "state")})()

    result = run_v2_campaign(args)

    assert result["status"] == "BENCHMARK_AUTO_CHILD_CREATED"
    assert result["stages"]["optimization"] == "NOT_STARTED"
    assert calls == []


def test_v2_run_does_not_start_child_after_failed_or_breached_parent(monkeypatch):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("child must not start")))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable"})()
    for status in ("RUN_FAILED", "BUDGET_BREACHED"):
        monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args, s=status: {
            "status": s, "automatic_replay": False, "optimization_pivot": [{
                "status": "BENCHMARK_AUTO_CHILD_CREATED", "child_campaign_id": "stale-child",
                "role_registry_path": "/state/roles.json", "changed_paths": ["src/target.py"],
            }],
        })
        result = run_v2_campaign(args)
        assert result["status"] == status
        assert result["stages"]["optimization"] == "NOT_STARTED"


def test_v2_run_rejects_stale_pivot_and_cli_marks_breach_failed(monkeypatch, capsys):
    from bananloop import v2_campaign_cli
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: {
        "status": "BENCHMARK_AUTO_CHILD_CREATED", "optimization_pivot": [{
            "status": "PENDING_OWNER_PIVOT_DECISION", "child_campaign_id": "stale",
            "role_registry_path": "/state/roles.json", "changed_paths": ["src/a.py"],
        }],
    })
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable"})()
    assert run_v2_campaign(args)["stages"]["optimization"] == "NOT_STARTED"
    monkeypatch.setattr("bananloop.v2_run_cli.run_v2_campaign", lambda *_a, **_kw: {"status": "BUDGET_BREACHED"})
    cli_args = parser().parse_args(["v2", "run", "--repo", ".", "--request-id", "stable",
        "--goal", "goal", "--read-path", "README.md", "--benchmark-auto-pivot"])
    assert cli_args.func(cli_args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BUDGET_BREACHED"
