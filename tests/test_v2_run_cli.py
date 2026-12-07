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
    protocol_digest = "f" * 64
    protocol_proposal_content = {"campaign_id": campaign_id, "spec_hash": spec_hash,
        "protocol": {"protocol_id": "protocol-test", "version": 1,
                     "content_sha256": protocol_digest}}
    protocol_proposal_digest = hashlib.sha256(json.dumps(
        protocol_proposal_content, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    receipt_content = {"proposal_digest": protocol_proposal_digest, "campaign_id": campaign_id,
        "spec_hash": spec_hash, "protocol_digest": protocol_digest, "decision": "APPROVE"}
    receipt_digest = hashlib.sha256(json.dumps(
        receipt_content, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    approval_digest = hashlib.sha256(json.dumps({
        "receipt_digest": receipt_digest, "protocol_digest": protocol_digest,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    key = f"benchmark-auto-{proposal_id}"
    request_hash = "8" * 64
    proposal = {"proposal_id": proposal_id, "digest": proposal_digest, **proposal_fields}
    child_spec = {"evaluation": {"approval_digest": approval_digest,
        "protocol_id": "protocol-test", "version": 1, "content_sha256": protocol_digest}}
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE v2_pivot_proposals(proposal_id TEXT,digest TEXT,spec_hash TEXT,proposal_json TEXT);
            CREATE TABLE v2_pivot_sagas(idempotency_key TEXT,request_hash TEXT,parent_campaign_id TEXT,parent_spec_hash TEXT,proposal_json TEXT,
                child_id TEXT,child_spec_hash TEXT,child_spec_json TEXT,allocation_id TEXT,state TEXT);
            CREATE TABLE v2_pivot_saga_control(idempotency_key TEXT,state TEXT,control_digest TEXT);
            CREATE TABLE events(event_type TEXT,payload_json TEXT,created_at TEXT);
            CREATE TABLE evaluator_verifier_receipts(receipt_digest TEXT,approval_digest TEXT,proposal_digest TEXT,
                campaign_id TEXT,spec_hash TEXT,protocol_digest TEXT,decision TEXT,receipt_json TEXT);
            CREATE TABLE evaluator_protocol_proposals(proposal_digest TEXT,campaign_id TEXT,
                spec_hash TEXT,protocol_digest TEXT,proposal_json TEXT);
        """)
        conn.execute("INSERT INTO v2_pivot_proposals VALUES(?,?,?,?)",
                     (proposal_id, proposal_digest, spec_hash, json.dumps(proposal)))
        conn.execute("INSERT INTO v2_pivot_sagas VALUES(?,?,?,?,?,?,?,?,?,?)", (
            key, request_hash, saga_parent_id or campaign_id, spec_hash, json.dumps(proposal), child_id,
            child_spec_hash, json.dumps(child_spec), "allocation-1", "ACTIVE",
        ))
        from bananloop.v2_pivot_saga import _activation_digest_for_saga
        saga = {"idempotency_key": key, "request_hash": request_hash,
            "allocation_id": "allocation-1", "child_id": child_id}
        activation_digest = _activation_digest_for_saga(saga)
        conn.execute("INSERT INTO v2_pivot_saga_control VALUES(?, 'ACTIVE', ?)",
                     (key, activation_digest))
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
        protocol_proposal = {"proposal_digest": protocol_proposal_digest, **protocol_proposal_content}
        conn.execute("INSERT INTO evaluator_protocol_proposals VALUES(?,?,?,?,?)", (
            protocol_proposal_digest, campaign_id, spec_hash, protocol_digest,
            json.dumps(protocol_proposal),
        ))
        conn.execute("INSERT INTO evaluator_verifier_receipts VALUES(?,?,?,?,?,?,?,?)", (
            receipt_digest, approval_digest, protocol_proposal_digest, campaign_id, spec_hash,
            protocol_digest, "APPROVE", json.dumps({
                **receipt_content, "receipt_digest": receipt_digest,
                "approval_digest": approval_digest,
            }),
        ))
    from bananloop.budget_ledger import BudgetLedger

    ledger = BudgetLedger(state_dir / "campaign-registry.sqlite3")
    ledger.create_root(child_id, {"agent_calls": 1})
    ledger.conn.execute(
        "INSERT INTO child_allocations(allocation_id,idempotency_key,parent_id,child_id,"
        "spec_hash,state,created_at) VALUES(?,?,?,?,?,?,?)",
        ("allocation-1", "request-child", saga_parent_id or campaign_id, child_id,
         child_spec_hash, allocation_state, "now"),
    )
    ledger.conn.execute(
        "INSERT INTO child_allocation_gates(allocation_id,state,activation_digest,updated_at) "
        "VALUES(?,?,?,?)", ("allocation-1", gate_state, activation_digest, "now"),
    )
    ledger.conn.execute(
        "INSERT INTO child_allocation_resources(allocation_id,resource,cap) VALUES(?,?,?)",
        ("allocation-1", "agent_calls", 1),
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


def test_close_between_pivot_read_and_worker_admission_blocks_provider_dispatch(tmp_path):
    from bananloop.v2_run_cli import _confirmed_current_pivot
    from bananloop.worker_queue import DurableWorkerQueue, WorkerQueueError

    parent, pivot = _durable_parent(tmp_path)
    args = type("Args", (), {"repo": ".", "state_dir": str(tmp_path / "state")})()
    queue = DurableWorkerQueue(tmp_path / "state" / "campaign-registry.sqlite3")
    # This fixture has no complete campaign registry lineage, so seed the
    # already verified ACTIVE allocation after queue startup reconciliation.
    with queue.ledger.conn:
        from bananloop.v2_pivot_saga import _activation_digest_for_saga

        with sqlite3.connect(tmp_path / "state" / "campaign.sqlite3") as conn:
            conn.row_factory = sqlite3.Row
            saga = conn.execute("SELECT * FROM v2_pivot_sagas").fetchone()
        activation_digest = _activation_digest_for_saga(saga)
        queue.ledger.conn.execute(
            "UPDATE child_allocations SET state='ACTIVE' WHERE allocation_id='allocation-1'",
        )
        queue.ledger.conn.execute(
            "UPDATE child_allocation_gates SET state='ACTIVE',activation_digest=? "
            "WHERE allocation_id='allocation-1'", (activation_digest,),
        )
    assert _confirmed_current_pivot(parent, pivot, args)
    queue.enqueue(
        job_id="close-race-job", enqueue_key="close-race-job",
        campaign_id=pivot["child_campaign_id"], action_id="optimizer:one",
        resource="agent_calls", upper_bound=1, request={},
    )
    with sqlite3.connect(tmp_path / "state" / "campaign-registry.sqlite3") as conn:
        conn.execute("UPDATE child_allocations SET state='CLOSED' WHERE allocation_id='allocation-1'")
        conn.execute("UPDATE child_allocation_gates SET state='CLOSED' WHERE allocation_id='allocation-1'")
    provider_calls = []
    try:
        with pytest.raises(WorkerQueueError, match="child campaign allocation is not active"):
            lease = queue.claim("close-race-job", "optimizer", lease_seconds=60,
                                campaign_id=pivot["child_campaign_id"])
            queue.mark_dispatched("close-race-job", "optimizer", lease["fence"],
                                  campaign_id=pivot["child_campaign_id"])
            provider_calls.append("dispatched")
    finally:
        queue.close()
    assert provider_calls == []


@pytest.mark.parametrize("tamper", [
    "allocation_parent", "approval_digest", "activation_digest", "durable_approval",
    "malformed_proposal_json",
])
def test_v2_run_rejects_tampered_durable_allocation_or_approval(
        monkeypatch, tmp_path, tamper):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    parent, pivot = _durable_parent(tmp_path)
    with sqlite3.connect(tmp_path / "state" / "campaign.sqlite3") as conn:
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
        with sqlite3.connect(tmp_path / "state" / "campaign.sqlite3") as conn:
            conn.execute("DELETE FROM evaluator_verifier_receipts")
    elif tamper == "malformed_proposal_json":
        with sqlite3.connect(tmp_path / "state" / "campaign.sqlite3") as conn:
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
    with sqlite3.connect(tmp_path / "state" / "campaign.sqlite3") as conn:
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
