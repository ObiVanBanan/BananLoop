from __future__ import annotations

import json
import hashlib
import sqlite3

import pytest

from bananloop.cli import parser


def _durable_parent(tmp_path, *, attempt_id="attempt-current", request_id="stable",
                    campaign_id="parent-stable", saga_parent_id=None,
                    allocation_state="ACTIVE", gate_state="ACTIVE"):
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    database = state_dir / "campaign.sqlite3"
    spec_hash = "b" * 64
    proposal_fields = {"spec_hash": spec_hash, "rationale": "offline test proposal"}
    proposal_digest = hashlib.sha256(json.dumps(
        proposal_fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    proposal_id = "pivot-" + proposal_digest[:24]
    child_id = "child-durable"
    child_spec_hash = "c" * 64
    approval_digest = "d" * 64
    key = f"benchmark-auto-{proposal_id}"
    proposal = {"proposal_id": proposal_id, "digest": proposal_digest, **proposal_fields}
    child_spec = {"evaluation": {"approval_digest": approval_digest}}
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE v2_pivot_proposals(proposal_id TEXT,digest TEXT,spec_hash TEXT,proposal_json TEXT);
            CREATE TABLE v2_pivot_sagas(idempotency_key TEXT,parent_campaign_id TEXT,parent_spec_hash TEXT,proposal_json TEXT,
                child_id TEXT,child_spec_hash TEXT,child_spec_json TEXT,allocation_id TEXT,state TEXT);
            CREATE TABLE v2_pivot_saga_control(idempotency_key TEXT,state TEXT);
            CREATE TABLE events(event_type TEXT,payload_json TEXT,created_at TEXT);
        """)
        conn.execute("INSERT INTO v2_pivot_proposals VALUES(?,?,?,?)",
                     (proposal_id, proposal_digest, spec_hash, json.dumps(proposal)))
        conn.execute("INSERT INTO v2_pivot_sagas VALUES(?,?,?,?,?,?,?,?,?)", (
            key, saga_parent_id or campaign_id, spec_hash, json.dumps(proposal), child_id,
            child_spec_hash, json.dumps(child_spec), "allocation-1", "ACTIVE",
        ))
        conn.execute("INSERT INTO v2_pivot_saga_control VALUES(?, 'ACTIVE')", (key,))
        conn.execute("INSERT INTO events VALUES(?,?,?)", (
            "PIVOT_CHILD_ACTIVE", json.dumps({"campaign_id": saga_parent_id or campaign_id,
                "child_id": child_id, "child_spec_hash": child_spec_hash,
                "allocation_id": "allocation-1"}), "now",
        ))
        conn.execute("INSERT INTO events VALUES(?,?,?)", (
            "V2_RUN_VERIFIED_PIVOT_HANDOFF", json.dumps({
                "campaign_id": campaign_id, "attempt_id": attempt_id, "request_id": request_id,
                "proposal_id": proposal_id, "proposal_digest": proposal_digest,
                "child_campaign_id": child_id, "child_spec_hash": child_spec_hash,
            }), "now",
        ))
    from bananloop.budget_ledger import BudgetLedger

    ledger = BudgetLedger(state_dir / "campaign-registry.sqlite3")
    ledger.conn.execute(
        "INSERT INTO child_allocations(allocation_id,idempotency_key,parent_id,child_id,"
        "spec_hash,state,created_at) VALUES(?,?,?,?,?,?,?)",
        ("allocation-1", "request-child", saga_parent_id or campaign_id, child_id,
         child_spec_hash, allocation_state, "now"),
    )
    ledger.conn.execute(
        "INSERT INTO child_allocation_gates(allocation_id,state,activation_digest,updated_at) "
        "VALUES(?,?,?,?)", ("allocation-1", gate_state, "activation", "now"),
    )
    ledger.conn.commit()
    ledger.close()
    pivot = {"status": "BENCHMARK_AUTO_CHILD_CREATED", "proposal_id": proposal_id,
        "proposal_digest": proposal_digest, "protocol_approval_digest": approval_digest,
        "child_spec_hash": child_spec_hash, "child_campaign_id": child_id,
        "role_registry_path": "/state/roles.json", "changed_paths": ["src/target.py"],
        "run_attempt_id": attempt_id}
    parent = {"status": "BENCHMARK_AUTO_CHILD_CREATED", "campaign_id": campaign_id,
        "attempt_id": attempt_id, "request_id": request_id, "spec_hash": spec_hash,
        "state_dir": str(state_dir), "optimization_pivot": [pivot], "request_history": []}
    return parent, pivot


def test_v2_run_composes_durable_stages_and_uses_remaining_allowance(monkeypatch, capsys, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli

    calls = []
    def explore(args):
        calls.append(("explore", args.request_id))
        parent, pivot = _durable_parent(tmp_path)
        parent["request_history"] = [{"dispatched": True}, {"dispatched": True}]
        pivot["inherited_deadline_epoch"] = 456
        return parent

    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", explore)

    def optimize(args, *, evaluator_runner_factory=None):
        calls.append(("optimize", args.campaign_id))
        assert args.approve_up_to_calls == 2
        assert args.task_deadline_epoch == 456
        assert args.write_path == ["src/target.py"]
        return {"status": "ALL_NODES_COMPLETE", "final_report_path": "/state/report.json"}

    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize", optimize)
    args = parser().parse_args(["v2", "run", "--repo", ".", "--request-id", "stable",
        "--state-dir", str(tmp_path / "state"),
        "--goal", "Improve target", "--read-path", "src/target.py",
        "--optimization-write-path", "src/target.py", "--benchmark-auto-pivot",
        "--approve-up-to-calls", "4"])
    assert args.func(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == [("explore", "stable"), ("optimize", "child-durable")]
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

    parent, _pivot = _durable_parent(tmp_path)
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

    parent, _pivot = _durable_parent(
        tmp_path, allocation_state="CLOSED", gate_state="CLOSED",
    )
    calls = []
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: parent)
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable",
        "repo": ".", "state_dir": str(tmp_path / "state")})()

    result = run_v2_campaign(args)

    assert result["stages"]["optimization"] == "NOT_STARTED"
    assert calls == []


@pytest.mark.parametrize("tamper", ["allocation_parent", "approval_digest"])
def test_v2_run_rejects_tampered_durable_allocation_or_approval(
        monkeypatch, tmp_path, tamper):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    parent, pivot = _durable_parent(tmp_path)
    if tamper == "allocation_parent":
        with sqlite3.connect(tmp_path / "state" / "campaign-registry.sqlite3") as conn:
            conn.execute("UPDATE child_allocations SET parent_id='different-parent'")
    else:
        pivot["protocol_approval_digest"] = "e" * 64
    calls = []
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: parent)
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable",
        "repo": ".", "state_dir": str(tmp_path / "state")})()

    result = run_v2_campaign(args)

    assert result["stages"]["optimization"] == "NOT_STARTED"
    assert calls == []


def test_v2_run_rejects_child_from_prior_attempt_or_parent(monkeypatch, tmp_path):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    calls = []
    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
                        lambda *_a, **_kw: calls.append("optimize"))
    prior_parent, pivot = _durable_parent(
        tmp_path, attempt_id="attempt-prior", saga_parent_id="parent-prior",
    )
    prior_parent["attempt_id"] = "attempt-current"
    prior_parent["campaign_id"] = "parent-current"
    prior_parent["request_id"] = "current-request"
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
