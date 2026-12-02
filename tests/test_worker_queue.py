from __future__ import annotations

import multiprocessing
import hashlib
import json
import sqlite3

import pytest

from bananloop.budget_ledger import BudgetExceeded, BudgetLedger, BudgetLedgerError
from bananloop.worker_queue import DurableWorkerQueue, WorkerBudgetError, WorkerQueueError



def _activate_parent_proof(ledger, *, parent, allocation, child, spec_hash):
    from pathlib import Path
    root = Path(ledger.path).parent
    ledger.conn.execute("""CREATE TABLE IF NOT EXISTS campaign_index (
        campaign_id TEXT PRIMARY KEY, request_key TEXT NOT NULL, goal_fingerprint TEXT NOT NULL,
        goal_summary TEXT NOT NULL, state_path TEXT NOT NULL, origin TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    now = "2026-01-01T00:00:00Z"
    ledger.conn.execute(
        "INSERT OR REPLACE INTO campaign_index VALUES(?,?,?,?,?,?,?,?)",
        (parent, "request:" + parent, "f" * 64, parent, f"campaigns/{parent}", "managed", now, now),
    )
    db = root / "campaigns" / parent / "campaign.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS events(event_type TEXT,payload_json TEXT,created_at TEXT);
        CREATE TABLE IF NOT EXISTS v2_pivot_sagas(
            idempotency_key TEXT PRIMARY KEY,request_hash TEXT,parent_campaign_id TEXT,
            allocation_id TEXT,child_id TEXT,child_spec_hash TEXT,state TEXT
        );
        CREATE TABLE IF NOT EXISTS v2_pivot_saga_control(
            idempotency_key TEXT PRIMARY KEY,state TEXT,control_digest TEXT,updated_at TEXT
        );
    """)
    key, request_hash = "pivot:" + allocation, "e" * 64
    digest = hashlib.sha256(json.dumps(
        {"key": key, "request_hash": request_hash, "allocation_id": allocation, "child_id": child},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    conn.execute("INSERT OR REPLACE INTO v2_pivot_sagas VALUES(?,?,?,?,?,?,?)",
                 (key, request_hash, parent, allocation, child, spec_hash, "ACTIVE"))
    conn.execute("INSERT OR REPLACE INTO v2_pivot_saga_control VALUES(?,?,?,?)",
                 (key, "ACTIVE", digest, now))
    conn.execute("""CREATE TABLE IF NOT EXISTS campaigns(
        id INTEGER PRIMARY KEY,spec_json TEXT NOT NULL,spec_hash TEXT NOT NULL,status TEXT NOT NULL
    )""")
    conn.commit()
    conn.close()
    child_dir = root / "campaigns" / child
    child_dir.mkdir(parents=True, exist_ok=True)
    child_db = child_dir / "campaign.sqlite3"
    child_conn = sqlite3.connect(child_db)
    child_conn.execute("""CREATE TABLE IF NOT EXISTS campaigns(
        id INTEGER PRIMARY KEY,spec_json TEXT NOT NULL,spec_hash TEXT NOT NULL,status TEXT NOT NULL
    )""")
    child_conn.execute(
        "INSERT OR REPLACE INTO campaigns VALUES(1,?,?, 'READY')",
        (json.dumps({"parent":{"parent_campaign_id":parent,"allocation_id":allocation}},
                    sort_keys=True, separators=(",", ":")), spec_hash),
    )
    child_conn.commit()
    child_conn.close()
    ledger.conn.execute(
        "INSERT OR REPLACE INTO campaign_index VALUES(?,?,?,?,?,?,?,?)",
        (child, "request:child:" + child, "a" * 64, child, f"campaigns/{child}", "managed", now, now),
    )
    ledger.conn.commit()
    return digest


def _set_child_status(ledger, child: str, status: str):
    from pathlib import Path
    db = Path(ledger.path).parent / "campaigns" / child / "campaign.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("UPDATE campaigns SET status=? WHERE id=1", (status,))
    conn.commit()
    conn.close()

def _queue(tmp_path, *, cap: int = 20):
    path = tmp_path / "campaign-registry.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {"agent_calls": cap})
    ledger.close()
    return path, DurableWorkerQueue(path)


def _enqueue(queue: DurableWorkerQueue, job_id: str, *, amount: int = 5):
    return queue.enqueue(job_id=job_id, enqueue_key=f"enqueue:{job_id}", campaign_id="root",
                         action_id=f"action:{job_id}", resource="agent_calls", upper_bound=amount,
                         request={"operation": "agent", "job": job_id})


def _claim_process(path, worker_id: str, start_event, result_queue) -> None:
    queue = DurableWorkerQueue(path)
    start_event.wait(10)
    try:
        result_queue.put(("claimed", queue.claim("job-race", worker_id, lease_seconds=30)["fence"]))
    except WorkerQueueError:
        result_queue.put(("rejected", None))
    finally:
        queue.close()


def test_claim_reservation_event_commit_or_rollback_as_one(tmp_path):
    path, queue = _queue(tmp_path, cap=5)
    _enqueue(queue, "job-1")
    with pytest.raises(RuntimeError, match="injected failure"):
        queue.claim("job-1", "worker-a", lease_seconds=30, now=100, fail_before_commit=True)

    assert queue.get_job("job-1")["state"] == "READY"
    assert len(queue.events("job-1")) == 1
    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["agent_calls"]["reserved"] == 0
    ledger.close()

    claim = queue.claim("job-1", "worker-a", lease_seconds=30, now=100)
    assert claim["fence"] == 1
    with pytest.raises(WorkerQueueError):
        queue.mark_dispatched("job-1", "worker-a", True, now=101)
    with pytest.raises(WorkerQueueError):
        queue.claim("job-1", "worker-b", lease_seconds=30, now=101)
    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["agent_calls"]["reserved"] == 5
    ledger.close()
    assert [event["event_type"] for event in queue.events("job-1")] == ["JOB_ENQUEUED", "JOB_LEASED"]
    assert [event["event_type"] for event in queue.events_after(0)] == ["JOB_ENQUEUED", "JOB_LEASED"]
    queue.close()


def test_action_lookup_supports_recovery_without_rebuilding_a_request(tmp_path):
    _path, queue = _queue(tmp_path)
    try:
        assert queue.get_job_for_action("root", "action:job-action") is None
        _enqueue(queue, "job-action")
        found = queue.get_job_for_action("root", "action:job-action")
        assert found["job_id"] == "job-action"
        assert found["request"] == {"operation": "agent", "job": "job-action"}
    finally:
        queue.close()


def test_campaign_pause_persists_and_gates_claim_until_resume(tmp_path):
    path, queue = _queue(tmp_path)
    _enqueue(queue, "job-paused")
    paused = queue.set_campaign_control("root", "PAUSED", reason="owner checkpoint")
    assert paused["state"] == "PAUSED" and paused["revision"] == 1
    assert queue.set_campaign_control("root", "PAUSED", reason="owner checkpoint")["revision"] == 1
    queue.close()

    recovered = DurableWorkerQueue(path)
    try:
        assert recovered.campaign_control("root")["state"] == "PAUSED"
        with pytest.raises(WorkerQueueError, match="paused"):
            recovered.claim("job-paused", "worker-paused", lease_seconds=30)
        assert recovered.get_job("job-paused")["state"] == "READY"
        resumed = recovered.set_campaign_control("root", "RUNNING")
        assert resumed["state"] == "RUNNING" and resumed["revision"] == 2
        assert recovered.claim("job-paused", "worker-resumed", lease_seconds=30)["fence"] == 1
        stopped = recovered.set_campaign_control("root", "STOPPED", reason="owner stop")
        assert stopped["state"] == "STOPPED"
        assert [event["to_state"] for event in recovered.campaign_control_events("root")] == [
            "PAUSED", "RUNNING", "STOPPED",
        ]
        with pytest.raises(WorkerQueueError, match="cannot be resumed"):
            recovered.set_campaign_control("root", "RUNNING")
    finally:
        recovered.close()


def test_complete_persists_canonical_result_for_projection_replay(tmp_path):
    import hashlib
    import json

    _, queue = _queue(tmp_path, cap=3)
    _enqueue(queue, "job-result", amount=1)
    claim = queue.claim("job-result", "worker-result", lease_seconds=30, now=100)
    queue.mark_dispatched("job-result", "worker-result", claim["fence"], now=101)
    result = {"node_id": "n1", "evidence_refs": [], "artifacts": [],
              "limitations": [], "next_experiment": "try again"}
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    queue.complete("job-result", "worker-result", claim["fence"], output_digest=digest,
                   actual_amount=1, receipt_digest="f" * 64, now=102, result_payload=result)
    assert queue.get_result("job-result")["result"] == result
    with pytest.raises(WorkerQueueError, match="does not match"):
        queue.complete("job-result", "worker-result", claim["fence"], output_digest="a" * 64,
                       actual_amount=1, receipt_digest="f" * 64, now=103, result_payload=result)
    queue.close()


def test_concurrent_claim_has_one_worker_and_one_budget_hold(tmp_path):
    path, queue = _queue(tmp_path, cap=5)
    _enqueue(queue, "job-race")
    queue.close()
    context = multiprocessing.get_context("spawn")
    start_event = context.Event()
    result_queue = context.Queue()
    workers = [context.Process(target=_claim_process, args=(path, f"worker-{index}", start_event, result_queue))
               for index in range(2)]
    for worker in workers:
        worker.start()
    start_event.set()
    for worker in workers:
        worker.join(20)
        assert worker.exitcode == 0
    outcomes = [result_queue.get(timeout=2) for _ in workers]
    assert sum(outcome[0] == "claimed" for outcome in outcomes) == 1
    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["agent_calls"]["reserved"] == 5
    ledger.close()


def test_child_worker_claim_charges_its_parent_allocation(tmp_path):
    path, queue = _queue(tmp_path, cap=10)
    ledger = BudgetLedger(path)
    ledger.reserve_child(allocation_id="alloc-child", idempotency_key="allocate:child",
                         parent_id="root", spec_hash="a" * 64,
                         caps={"agent_calls": 6})
    ledger.bind_child("alloc-child", "child", "a" * 64)
    digest = _activate_parent_proof(ledger, parent="root", allocation="alloc-child",
                                    child="child", spec_hash="a" * 64)
    ledger.activate_child("alloc-child", "child", "a" * 64, digest)
    ledger.close()
    queue.enqueue(job_id="job-child", enqueue_key="enqueue:child", campaign_id="child",
                  action_id="action:child", resource="agent_calls", upper_bound=4,
                  request={"operation": "agent"})
    claim = queue.claim("job-child", "worker-child", lease_seconds=30, now=100)
    queue.mark_dispatched("job-child", "worker-child", claim["fence"], now=101)
    queue.complete("job-child", "worker-child", claim["fence"], output_digest="f" * 64,
                   actual_amount=3, receipt_digest="e" * 64, now=102)
    ledger = BudgetLedger(path)
    _set_child_status(ledger, "child", "GOAL_MET")
    ledger.close_child("alloc-child", terminal_status="GOAL_MET")
    assert ledger.snapshot("root")["agent_calls"]["spent"] == 3
    assert ledger.snapshot("root")["agent_calls"]["reserved"] == 0
    ledger.close()
    queue.close()


def test_predispatch_expiry_releases_and_advances_fence(tmp_path):
    path, queue = _queue(tmp_path, cap=10)
    _enqueue(queue, "job-expire", amount=4)
    first = queue.claim("job-expire", "worker-a", lease_seconds=5, now=100)
    assert queue.expire(now=106) == {"released": 1, "unknown": 0}
    assert queue.get_job("job-expire")["state"] == "READY"
    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["agent_calls"]["reserved"] == 0
    ledger.close()

    second = queue.claim("job-expire", "worker-b", lease_seconds=30, now=110)
    assert second["fence"] == first["fence"] + 1
    with pytest.raises(WorkerQueueError):
        queue.mark_dispatched("job-expire", "worker-a", first["fence"], now=111)
    assert queue.cancel("job-expire", reason="operator cancelled") == "CANCELLED"
    queue.close()


def test_dispatched_expiry_is_unknown_until_receipt_reconciliation(tmp_path):
    path, queue = _queue(tmp_path, cap=5)
    _enqueue(queue, "job-unknown")
    claim = queue.claim("job-unknown", "worker-a", lease_seconds=5, now=100)
    queue.mark_dispatched("job-unknown", "worker-a", claim["fence"], now=101)
    ledger = BudgetLedger(path)
    with pytest.raises(BudgetLedgerError):
        ledger.release_action(claim["reservation_id"], fence=claim["fence"],
                              dispatch_proven_absent=True)
    with pytest.raises(BudgetLedgerError):
        ledger.advance_fence(claim["reservation_id"], expected_fence=claim["fence"],
                             new_fence=claim["fence"] + 1)
    ledger.close()
    assert queue.expire(now=106) == {"released": 0, "unknown": 1}
    assert queue.get_job("job-unknown")["state"] == "UNKNOWN"
    ledger = BudgetLedger(path)
    budget = ledger.snapshot("root")["agent_calls"]
    assert budget["reserved"] == 0
    assert budget["unknown"] == 5
    ledger.close()
    with pytest.raises(WorkerQueueError):
        queue.complete("job-unknown", "worker-a", claim["fence"], output_digest="a" * 64,
                       actual_amount=3, receipt_digest="b" * 64, now=107)

    result = queue.reconcile_unknown("job-unknown", actual_amount=3,
                                     receipt_digest="c" * 64, output_digest="a" * 64)
    replay = queue.reconcile_unknown("job-unknown", actual_amount=3,
                                     receipt_digest="c" * 64, output_digest="a" * 64)
    assert replay == result
    ledger = BudgetLedger(path)
    budget = ledger.snapshot("root")["agent_calls"]
    assert budget["spent"] == 3
    assert budget["unknown"] == 0
    ledger.close()
    queue.close()


def test_targeted_expiry_cannot_reap_a_newer_fence(tmp_path):
    _, queue = _queue(tmp_path)
    _enqueue(queue, "fence-reaper")
    first = queue.claim("fence-reaper", "worker-old", lease_seconds=1, now=10)
    assert queue.expire(now=12) == {"released": 1, "unknown": 0}
    second = queue.claim("fence-reaper", "worker-new", lease_seconds=10, now=20)
    queue.mark_dispatched("fence-reaper", "worker-new", second["fence"], now=20)

    assert first["fence"] < second["fence"]
    assert queue.expire(job_id="fence-reaper", fence=second["fence"],
                        campaign_id="other-campaign", now=100) == {
        "released": 0, "unknown": 0,
    }
    assert queue.expire(job_id="fence-reaper", fence=first["fence"], now=100) == {
        "released": 0, "unknown": 0,
    }
    current = queue.get_job("fence-reaper")
    assert current["fence"] == second["fence"]
    assert current["state"] == "DISPATCHED"
    assert queue.expire(job_id="fence-reaper", fence=second["fence"],
                        campaign_id="root", now=100) == {
        "released": 0, "unknown": 1,
    }
    queue.close()


def test_unknown_disposition_is_non_scoring_idempotent_and_fences_late_result(tmp_path, monkeypatch):
    path = tmp_path / "disposition.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("campaign-u", {"evaluator_calls": 4})
    ledger.close()
    queue = DurableWorkerQueue(path)
    candidate, champion = "a" * 40, "b" * 40
    queue.enqueue(job_id="eval-unknown", enqueue_key="enqueue:eval-unknown",
                  campaign_id="campaign-u", action_id="evaluator:dev:repeat-0",
                  resource="evaluator_calls", upper_bound=2,
                  request={"candidate_snapshot_id": candidate, "tier": "dev"})
    lease = queue.claim("eval-unknown", "evaluator-worker", lease_seconds=60, now=100)
    queue.mark_dispatched("eval-unknown", "evaluator-worker", lease["fence"], now=101)
    assert queue.cancel("eval-unknown", reason="PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH") == "UNKNOWN"
    cleanup = {"status": "VERIFIED_STOPPED", "container_absent": True,
               "evaluator_process_group_absent": True, "candidate_mount_readonly": True}
    kwargs = dict(campaign_id="campaign-u", candidate_node_id="candidate-node",
                  candidate_snapshot_id=candidate, job_id="eval-unknown",
                  cleanup_receipt=cleanup, champion_snapshot_id=champion,
                  champion_revision=2, followup_node_id="candidate-next",
                  graph_command_id="retire-unknown:command-1",
                  followup_payload={"source_snapshot_id": champion, "candidate_iteration": 2},
                  deadline_epoch=200, now=150)
    recorded = queue.record_unknown_candidate_disposition(**kwargs)
    replay = queue.record_unknown_candidate_disposition(**kwargs)
    assert replay["disposition_id"] == recorded["disposition_id"]
    assert recorded["trace"]["disposition"] == "UNKNOWN_TERMINAL_NON_SCORING"
    assert recorded["trace"]["job"]["state"] == "UNKNOWN"
    assert recorded["trace"]["reservations"][0]["state"] == "UNKNOWN"
    assert queue.get_job("eval-unknown")["state"] == "UNKNOWN"
    assert queue.conn.execute("SELECT COUNT(*) FROM worker_results").fetchone()[0] == 0
    ledger = BudgetLedger(path)
    budget = ledger.snapshot("campaign-u")["evaluator_calls"]
    assert budget["unknown"] == 2 and budget["spent"] == 0 and budget["reserved"] == 0
    ledger.close()
    with pytest.raises(WorkerQueueError):
        queue.complete("eval-unknown", "evaluator-worker", lease["fence"],
                       output_digest="c" * 64, receipt_digest="d" * 64,
                       actual_amount=1, now=160)
    assert queue.candidate_dispositions("campaign-u")[0]["unknown_job_id"] == "eval-unknown"
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        queue.conn.execute("UPDATE evaluator_candidate_dispositions SET trace_digest=?",
                           ("0" * 64,))
    from bananloop.v2_optimization_runtime import V2OptimizationRuntime
    monkeypatch.setattr("bananloop.v2_optimization_runtime._run_git", lambda *_args, **_kwargs: champion)

    class Graph:
        def __init__(self):
            self.responses = {}
            self.mutations = []

        def command_response(self, command_id):
            return self.responses.get(command_id)

        def graph_revision(self):
            return len(self.mutations)

        def set_admission_deadline(self, *_args):
            return None

        def mutate(self, command):
            self.mutations.append(command)
            self.responses[command.command_id] = {"graph_revision": len(self.mutations)}

    graph = Graph()
    runtime = object.__new__(V2OptimizationRuntime)
    runtime.graph, runtime.queue, runtime.campaign_id = graph, queue, "campaign-u"
    runtime.state_root = tmp_path
    monkeypatch.setattr("bananloop.v2_optimization_runtime.time.time", lambda: 200)
    runtime._repair_unknown_candidate_followups(deadline_epoch=200)
    assert graph.mutations == []
    monkeypatch.setattr("bananloop.v2_optimization_runtime.time.time", lambda: 151)
    runtime._repair_unknown_candidate_followups(deadline_epoch=200)
    # A restarted runtime replays the durable command response without making a second node.
    restarted = object.__new__(V2OptimizationRuntime)
    restarted.graph, restarted.queue, restarted.campaign_id = graph, queue, "campaign-u"
    restarted.state_root = tmp_path
    restarted._repair_unknown_candidate_followups(deadline_epoch=200)
    assert len(graph.mutations) == 1
    assert graph.mutations[0].changes[0].node_id == "candidate-next"
    assert graph.mutations[0].changes[0].payload["source_snapshot_id"] == champion
    assert graph.mutations[0].changes[0].payload["candidate_iteration"] == 2
    assert queue.conn.execute("SELECT COUNT(*) FROM worker_jobs").fetchone()[0] == 1
    assert queue.conn.execute("SELECT COUNT(*) FROM worker_results").fetchone()[0] == 0

    queue.conn.execute("DROP TRIGGER evaluator_candidate_dispositions_no_update")
    queue.conn.execute("UPDATE evaluator_candidate_dispositions SET trace_digest=?",
                       ("0" * 64,))
    with pytest.raises(WorkerQueueError, match="trace digest is corrupt"):
        queue.candidate_dispositions("campaign-u")
    queue.close()


def test_unknown_at_deadline_gets_terminal_trace_without_followup(tmp_path):
    path = tmp_path / "deadline-unknown.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("campaign-deadline-u", {"evaluator_calls": 2})
    ledger.close()
    queue = DurableWorkerQueue(path)
    candidate = "e" * 40
    queue.enqueue(job_id="eval-deadline-u", enqueue_key="enqueue:eval-deadline-u",
                  campaign_id="campaign-deadline-u", action_id="evaluator:dev:repeat-0",
                  resource="evaluator_calls", upper_bound=1,
                  request={"candidate_snapshot_id": candidate})
    lease = queue.claim("eval-deadline-u", "evaluator-worker", lease_seconds=60, now=100)
    queue.mark_dispatched("eval-deadline-u", "evaluator-worker", lease["fence"], now=101)
    queue.cancel("eval-deadline-u", reason="PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH")
    args = dict(campaign_id="campaign-deadline-u", candidate_node_id="candidate-deadline",
                candidate_snapshot_id=candidate, job_id="eval-deadline-u",
                cleanup_receipt={"status": "VERIFIED_STOPPED", "container_absent": True,
                                 "evaluator_process_group_absent": True,
                                 "candidate_mount_readonly": True},
                reason="DEADLINE_REACHED")
    first = queue.record_unknown_terminal_without_followup(**args)
    assert first["payload"]["followup_scheduled"] is False
    assert first["payload"]["scoring"] is False
    assert queue.record_unknown_terminal_without_followup(**args) == first
    assert queue.terminal_unknown_candidate_node_ids("campaign-deadline-u") == {"candidate-deadline"}
    assert queue.get_job("eval-deadline-u")["state"] == "UNKNOWN"
    queue.close()


def test_campaign_dispatch_deadline_fences_claim_and_mark_dispatched(tmp_path, monkeypatch):
    from bananloop.worker_queue import WorkerAdmissionDeadlineError

    path = tmp_path / "dispatch-deadline.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("campaign-dispatch", {"evaluator_calls": 4})
    ledger.close()
    queue = DurableWorkerQueue(path)
    clock = [150.0]
    monkeypatch.setattr("bananloop.worker_queue.time.time", lambda: clock[0])
    queue.set_campaign_admission_deadline("campaign-dispatch", 200.0)
    queue.enqueue(job_id="eval-before-deadline", enqueue_key="enqueue:eval-before-deadline",
                  campaign_id="campaign-dispatch", action_id="evaluator:dispatch-boundary",
                  resource="evaluator_calls", upper_bound=2,
                  request={"candidate_snapshot_id": "f" * 40})
    queue.enqueue(job_id="eval-after-deadline", enqueue_key="enqueue:eval-after-deadline",
                  campaign_id="campaign-dispatch", action_id="evaluator:after-deadline",
                  resource="evaluator_calls", upper_bound=1,
                  request={"candidate_snapshot_id": "f" * 40})
    lease = queue.claim("eval-before-deadline", "worker", lease_seconds=60, now=150)
    with pytest.raises(WorkerAdmissionDeadlineError, match="closed at its deadline"):
        queue.mark_dispatched("eval-before-deadline", "worker", lease["fence"], now=200)
    assert queue.get_job("eval-before-deadline")["state"] == "LEASED"
    assert "JOB_DISPATCHED" not in {event["event_type"] for event in queue.events("eval-before-deadline")}
    # Caller cancellation is provably pre-dispatch and releases the hold.
    assert queue.cancel("eval-before-deadline", reason="deadline admission refused") == "CANCELLED"
    ledger = BudgetLedger(path)
    budget = ledger.snapshot("campaign-dispatch")["evaluator_calls"]
    assert budget["reserved"] == budget["unknown"] == budget["spent"] == 0
    ledger.close()
    clock[0] = 201.0
    with pytest.raises(WorkerAdmissionDeadlineError):
        queue.claim("eval-after-deadline", "worker", lease_seconds=60, now=201)
    assert queue.get_job("eval-after-deadline")["state"] == "READY"
    queue.close()


def test_restarted_unknown_repair_after_deadline_never_admits_followup(tmp_path, monkeypatch):
    from bananloop.v2_optimization_runtime import V2OptimizationRuntime

    disposition = {
        "graph_command_id": "retire-unknown:restart",
        "champion_snapshot_id": "1" * 40,
        "candidate_node_id": "unknown-node",
        "followup_node_id": "candidate-after-deadline",
        "followup_payload": {"source_snapshot_id": "1" * 40},
    }

    class Queue:
        def candidate_dispositions(self, campaign_id):
            assert campaign_id == "campaign-restart-deadline"
            return [disposition]

        def set_campaign_admission_deadline(self, *_args):
            return None

    class Graph:
        def __init__(self):
            self.mutations = []

        def command_response(self, _command_id):
            return None

        def set_admission_deadline(self, *_args):
            return None

        def mutate(self, command):
            self.mutations.append(command)

    runtime = object.__new__(V2OptimizationRuntime)
    runtime.graph, runtime.queue = Graph(), Queue()
    runtime.campaign_id, runtime.state_root = "campaign-restart-deadline", tmp_path
    monkeypatch.setattr("bananloop.v2_optimization_runtime.time.time", lambda: 500.0)
    monkeypatch.setattr("bananloop.v2_optimization_runtime._run_git",
                        lambda *_args, **_kwargs: pytest.fail("post-deadline repair touched Champion Git"))
    runtime._repair_unknown_candidate_followups(deadline_epoch=500.0)
    assert runtime.graph.mutations == []


def test_stale_cancel_cannot_cancel_a_newer_campaign_fence(tmp_path):
    _, queue = _queue(tmp_path)
    _enqueue(queue, "stale-cancel")
    old = queue.claim("stale-cancel", "worker-old", lease_seconds=1, now=10)
    assert queue.expire(now=12) == {"released": 1, "unknown": 0}
    current = queue.claim("stale-cancel", "worker-current", lease_seconds=30, now=20)

    with pytest.raises(WorkerQueueError, match="campaign/job/fence"):
        queue.cancel("stale-cancel", reason="late worker failure",
                     expected_fence=old["fence"], campaign_id="root")
    with pytest.raises(WorkerQueueError, match="campaign/job/fence"):
        queue.cancel("stale-cancel", reason="wrong campaign",
                     expected_fence=current["fence"], campaign_id="another-campaign")
    assert queue.get_job("stale-cancel")["fence"] == current["fence"]
    assert queue.get_job("stale-cancel")["state"] == "LEASED"
    assert queue.cancel("stale-cancel", reason="test cleanup",
                        expected_fence=current["fence"], campaign_id="root") == "CANCELLED"
    queue.close()


def test_worker_transitions_check_expected_campaign_and_generation(tmp_path):
    _, queue = _queue(tmp_path)
    _enqueue(queue, "campaign-fenced")
    with pytest.raises(WorkerQueueError, match="not READY|missing"):
        queue.claim("campaign-fenced", "worker-a", lease_seconds=30,
                    campaign_id="other-campaign")
    lease = queue.claim("campaign-fenced", "worker-a", lease_seconds=30,
                       campaign_id="root", now=100)
    fence = lease["fence"]
    with pytest.raises(WorkerQueueError, match="current fence"):
        queue.mark_dispatched("campaign-fenced", "worker-a", fence,
                              campaign_id="other-campaign", now=101)
    queue.mark_dispatched("campaign-fenced", "worker-a", fence,
                          campaign_id="root", now=101)
    with pytest.raises(WorkerQueueError, match="expected campaign"):
        queue.complete(
            "campaign-fenced", "worker-a", fence, output_digest="a" * 64,
            receipt_digest="b" * 64, actual_amount=1, campaign_id="other-campaign", now=102,
        )
    assert queue.get_job("campaign-fenced")["state"] == "DISPATCHED"
    queue.complete(
        "campaign-fenced", "worker-a", fence, output_digest="a" * 64,
        receipt_digest="b" * 64, actual_amount=1, campaign_id="root", now=102,
    )
    queue.close()


def test_lease_renewal_and_dispatch_result_are_fenced(tmp_path):
    _, queue = _queue(tmp_path, cap=8)
    _enqueue(queue, "job-renew", amount=4)
    claim = queue.claim("job-renew", "worker-a", lease_seconds=5, now=100)
    renewed_until = queue.renew("job-renew", "worker-a", claim["fence"],
                                lease_seconds=20, now=103)
    assert renewed_until == 123
    assert queue.renew("job-renew", "worker-a", claim["fence"],
                       lease_seconds=5, now=104) == 123
    assert queue.expire(now=110) == {"released": 0, "unknown": 0}
    queue.mark_dispatched("job-renew", "worker-a", claim["fence"], now=111)
    with pytest.raises(WorkerQueueError):
        queue.renew("job-renew", "worker-b", claim["fence"], lease_seconds=10, now=112)
    with pytest.raises(RuntimeError, match="injected failure"):
        queue.complete("job-renew", "worker-a", claim["fence"],
                       output_digest="d" * 64, actual_amount=2,
                       receipt_digest="e" * 64, now=113, fail_before_commit=True)
    assert queue.get_job("job-renew")["state"] == "DISPATCHED"
    result = queue.complete("job-renew", "worker-a", claim["fence"],
                            output_digest="d" * 64, actual_amount=2,
                            receipt_digest="e" * 64, now=113)
    assert result["actual_amount"] == 2
    assert queue.get_job("job-renew")["state"] == "COMPLETED"
    queue.close()


def test_postdispatch_cancel_retains_unknown_charge(tmp_path):
    path, queue = _queue(tmp_path, cap=5)
    _enqueue(queue, "job-cancel")
    claim = queue.claim("job-cancel", "worker-a", lease_seconds=30, now=100)
    queue.mark_dispatched("job-cancel", "worker-a", claim["fence"], now=101)
    assert queue.cancel("job-cancel", reason="stop requested") == "UNKNOWN"
    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["agent_calls"]["unknown"] == 5
    ledger.close()
    queue.close()


def test_actual_provider_overrun_is_recorded_and_blocks_future_claims(tmp_path):
    path, queue = _queue(tmp_path, cap=5)
    _enqueue(queue, "job-overrun", amount=5)
    claim = queue.claim("job-overrun", "worker-a", lease_seconds=30, now=100)
    queue.mark_dispatched("job-overrun", "worker-a", claim["fence"], now=101)
    result = queue.complete("job-overrun", "worker-a", claim["fence"], output_digest="1" * 64,
                            actual_amount=7, receipt_digest="2" * 64, now=102)
    assert result["budget_breached"] is True

    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["agent_calls"]["spent"] == 7
    ledger.close()
    _enqueue(queue, "job-after-overrun", amount=1)
    with pytest.raises(WorkerBudgetError):
        queue.claim("job-after-overrun", "worker-b", lease_seconds=30, now=103)
    assert queue.get_job("job-after-overrun")["state"] == "READY"
    queue.close()


def test_complete_unlimited_campaign_records_usage_without_cap_type_error(tmp_path):
    path = tmp_path / "unlimited-complete.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {"agent_calls": None})
    ledger.close()
    queue = DurableWorkerQueue(path)
    queue.enqueue(
        job_id="job-unlimited", enqueue_key="enqueue:unlimited",
        campaign_id="root", action_id="action:unlimited",
        resource="agent_calls", upper_bound=1,
        request={"operation": "research", "job": "unlimited"},
    )
    lease = queue.claim("job-unlimited", "worker-unlimited", lease_seconds=30, now=100)
    queue.mark_dispatched("job-unlimited", "worker-unlimited", lease["fence"], now=101)

    result = queue.complete(
        "job-unlimited", "worker-unlimited", lease["fence"],
        output_digest="a" * 64, receipt_digest="b" * 64,
        actual_amount=1, actual_usage={"agent_calls": 1}, now=102,
    )

    assert result["budget_breached"] is False
    assert result["budget_breached_by_resource"] == {"agent_calls": False}
    assert queue.get_job("job-unlimited")["state"] == "COMPLETED"
    assert BudgetLedger(path).snapshot("root")["agent_calls"] == {
        "cap": None, "spent": 1, "reserved": 0, "unknown": 0, "revision": 2,
    }
    queue.close()


def test_secondary_usage_over_reservation_is_reported_even_below_campaign_cap(tmp_path):
    path = tmp_path / "campaign-registry.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {"agent_calls": 5, "model_tokens": 100})
    ledger.close()
    queue = DurableWorkerQueue(path)
    queue.enqueue(
        job_id="job-token-bound", enqueue_key="enqueue:job-token-bound",
        campaign_id="root", action_id="action:job-token-bound",
        resource="agent_calls", upper_bound=1,
        resource_bounds={"agent_calls": 1, "model_tokens": 8},
        request={"operation": "agent", "job": "job-token-bound"},
    )
    claim = queue.claim("job-token-bound", "worker-a", lease_seconds=30, now=100)
    queue.mark_dispatched("job-token-bound", "worker-a", claim["fence"], now=101)
    result = queue.complete(
        "job-token-bound", "worker-a", claim["fence"],
        output_digest="3" * 64, actual_amount=1,
        actual_usage={"agent_calls": 1, "model_tokens": 9},
        receipt_digest="4" * 64, now=102,
    )

    assert result["budget_breached"] is True
    assert result["budget_breached_by_resource"] == {
        "agent_calls": False, "model_tokens": True,
    }
    queue.close()


def test_nested_child_overrun_propagates_to_root_before_next_allocation(tmp_path):
    path, queue = _queue(tmp_path, cap=10)
    ledger = BudgetLedger(path)
    ledger.reserve_child(allocation_id="alloc-parent", idempotency_key="allocate:parent",
                         parent_id="root", spec_hash="a" * 64,
                         caps={"agent_calls": 8})
    ledger.bind_child("alloc-parent", "parent", "a" * 64)
    digest = _activate_parent_proof(ledger, parent="root", allocation="alloc-parent",
                                    child="parent", spec_hash="a" * 64)
    ledger.activate_child("alloc-parent", "parent", "a" * 64, digest)
    ledger.reserve_child(allocation_id="alloc-grand", idempotency_key="allocate:grand",
                         parent_id="parent", spec_hash="b" * 64,
                         caps={"agent_calls": 5})
    ledger.bind_child("alloc-grand", "grandchild", "b" * 64)
    digest = _activate_parent_proof(ledger, parent="parent", allocation="alloc-grand",
                                    child="grandchild", spec_hash="b" * 64)
    ledger.activate_child("alloc-grand", "grandchild", "b" * 64, digest)
    ledger.close()

    queue.enqueue(job_id="job-grand", enqueue_key="enqueue:grand", campaign_id="grandchild",
                  action_id="action:grand", resource="agent_calls", upper_bound=5,
                  request={"operation": "agent"})
    claim = queue.claim("job-grand", "worker-a", lease_seconds=30, now=100)
    queue.mark_dispatched("job-grand", "worker-a", claim["fence"], now=101)
    queue.complete("job-grand", "worker-a", claim["fence"], output_digest="3" * 64,
                   actual_amount=7, receipt_digest="4" * 64, now=102)

    ledger = BudgetLedger(path)
    _set_child_status(ledger, "grandchild", "STOPPED")
    ledger.close_child("alloc-grand", terminal_status="STOPPED")
    _set_child_status(ledger, "parent", "STOPPED")
    ledger.close_child("alloc-parent", terminal_status="STOPPED")
    assert ledger.snapshot("root")["agent_calls"]["spent"] == 7
    with pytest.raises(BudgetExceeded):
        ledger.reserve_child(allocation_id="alloc-after-overrun",
                             idempotency_key="allocate:after-overrun", parent_id="root",
                             spec_hash="5" * 64, caps={"agent_calls": 4})
    ledger.close()
    queue.close()


def _vector_queue(tmp_path, *, evaluator_calls=10, evaluation_units=100):
    path = tmp_path / "vector-registry.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {
        "evaluator_calls": evaluator_calls,
        "evaluation_units": evaluation_units,
    })
    ledger.close()
    return path, DurableWorkerQueue(path)


def _enqueue_vector(queue, job_id, *, calls=1, units=10, campaign_id="root", action_id=None):
    return queue.enqueue(
        job_id=job_id, enqueue_key=f"enqueue:{job_id}", campaign_id=campaign_id,
        action_id=action_id or f"action:{job_id}", resource="evaluator_calls",
        upper_bound=calls, resource_bounds={"evaluator_calls": calls, "evaluation_units": units},
        request={"operation": "evaluate", "job": job_id},
    )


def test_vector_claim_is_atomic_when_one_dimension_exceeds_its_cap(tmp_path):
    path, queue = _vector_queue(tmp_path, evaluator_calls=5, evaluation_units=2)
    _enqueue_vector(queue, "job-vector-limit", calls=1, units=3)
    with pytest.raises(WorkerBudgetError):
        queue.claim("job-vector-limit", "worker-vector", lease_seconds=30, now=100)
    assert queue.get_job("job-vector-limit")["state"] == "READY"
    assert queue.conn.execute(
        "SELECT COUNT(*) FROM worker_job_reservations WHERE job_id='job-vector-limit'"
    ).fetchone()[0] == 0
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["reserved"] == 0
    assert snapshot["evaluation_units"]["reserved"] == 0
    ledger.close()
    queue.close()


def test_vector_enqueue_replay_and_complete_bind_all_resource_amounts(tmp_path):
    path, queue = _vector_queue(tmp_path)
    _enqueue_vector(queue, "job-vector-complete", calls=1, units=20)
    replay = _enqueue_vector(queue, "job-vector-complete", calls=1, units=20)
    assert replay["resource_bounds"] == {"evaluator_calls": 1, "evaluation_units": 20}
    with pytest.raises(WorkerQueueError, match="different resource bounds"):
        _enqueue_vector(queue, "job-vector-complete", calls=1, units=21)
    claim = queue.claim("job-vector-complete", "worker-vector", lease_seconds=30, now=100)
    assert claim["reservations"] == {
        "evaluator_calls": claim["reservation_id"],
        "evaluation_units": "job:job-vector-complete:f1:evaluation_units",
    }
    queue.mark_dispatched("job-vector-complete", "worker-vector", claim["fence"], now=101)
    with pytest.raises(WorkerQueueError, match="every reserved resource"):
        queue.complete(
            "job-vector-complete", "worker-vector", claim["fence"], output_digest="a" * 64,
            actual_usage={"evaluator_calls": 1}, receipt_digest="b" * 64, now=101,
        )
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["reserved"] == 1
    assert snapshot["evaluation_units"]["reserved"] == 20
    reservations = ledger.conn.execute(
        "SELECT resource,dispatch_state FROM budget_reservations WHERE action_id='action:job-vector-complete:1' ORDER BY resource"
    ).fetchall()
    assert [(row["resource"], row["dispatch_state"]) for row in reservations] == [
        ("evaluation_units", "DISPATCHED"), ("evaluator_calls", "DISPATCHED"),
    ]
    ledger.close()
    with pytest.raises(RuntimeError, match="injected failure"):
        queue.complete(
            "job-vector-complete", "worker-vector", claim["fence"], output_digest="a" * 64,
            actual_usage={"evaluator_calls": 1, "evaluation_units": 7},
            receipt_digest="b" * 64, now=102, fail_before_commit=True,
        )
    assert queue.get_job("job-vector-complete")["state"] == "DISPATCHED"
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["reserved"] == 1
    assert snapshot["evaluation_units"]["reserved"] == 20
    assert snapshot["evaluator_calls"]["spent"] == 0
    assert snapshot["evaluation_units"]["spent"] == 0
    ledger.close()
    result = queue.complete(
        "job-vector-complete", "worker-vector", claim["fence"], output_digest="a" * 64,
        actual_usage={"evaluator_calls": 1, "evaluation_units": 7},
        receipt_digest="b" * 64, now=102,
    )
    assert result["actual_amount"] == 1
    assert result["actual_usage"] == {"evaluator_calls": 1, "evaluation_units": 7}
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["spent"] == 1
    assert snapshot["evaluation_units"]["spent"] == 7
    assert snapshot["evaluation_units"]["reserved"] == 0
    rows = ledger.conn.execute(
        "SELECT resource,receipt_digest FROM budget_reservations WHERE action_id='action:job-vector-complete:1' ORDER BY resource"
    ).fetchall()
    assert [(row["resource"], row["receipt_digest"]) for row in rows] == [
        ("evaluation_units", "b" * 64), ("evaluator_calls", "b" * 64),
    ]
    ledger.close()
    with pytest.raises(WorkerQueueError, match="different committed result"):
        queue.complete(
            "job-vector-complete", "worker-vector", claim["fence"], output_digest="a" * 64,
            actual_usage={"evaluator_calls": 1, "evaluation_units": 8},
            receipt_digest="b" * 64, now=103,
        )
    queue.close()


def test_vector_complete_can_preserve_unmetered_provider_usage_as_unknown(tmp_path):
    path = tmp_path / "unknown-provider-usage.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {"agent_calls": 2, "model_tokens": 1000})
    ledger.close()
    queue = DurableWorkerQueue(path)
    queue.enqueue(
        job_id="job-provider-usage", enqueue_key="enqueue:provider-usage",
        campaign_id="root", action_id="action:provider-usage",
        resource="agent_calls", upper_bound=1,
        resource_bounds={"agent_calls": 1, "model_tokens": 500},
        request={"operation": "optimizer", "job": "provider-usage"},
    )
    lease = queue.claim("job-provider-usage", "worker-provider", lease_seconds=30, now=100)
    queue.mark_dispatched("job-provider-usage", "worker-provider", lease["fence"], now=101)
    result = {"candidate": "committed", "provider_usage": "not reported"}
    digest = hashlib.sha256(json.dumps(
        result, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    queue.complete(
        "job-provider-usage", "worker-provider", lease["fence"],
        output_digest=digest, receipt_digest="c" * 64, actual_amount=1,
        actual_usage={"agent_calls": 1, "model_tokens": None}, result_payload=result,
        now=102,
    )
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["agent_calls"]["spent"] == 1
    assert snapshot["model_tokens"]["unknown"] == 500
    assert snapshot["model_tokens"]["reserved"] == 0
    ledger.close()
    reconciled = queue.reconcile_completed_usage(
        "job-provider-usage", actual_usage={"model_tokens": 41},
        provider_receipt_digest="d" * 64, output_digest=digest,
    )
    assert reconciled["actual_usage"] == {"agent_calls": 1, "model_tokens": 41}
    assert reconciled["usage_reconciliations"] == {"model_tokens": "d" * 64}
    assert queue.reconcile_completed_usage(
        "job-provider-usage", actual_usage={"model_tokens": 41},
        provider_receipt_digest="d" * 64, output_digest=digest,
    ) == reconciled
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["model_tokens"]["spent"] == 41
    assert snapshot["model_tokens"]["unknown"] == 0
    ledger.close()
    queue.close()


def test_completed_invalid_model_response_can_settle_known_provider_usage(
        tmp_path, offline_lease_supervision):
    from bananloop.chatgpt_responses import CompletedInvalidModelResponse
    from bananloop.v2_optimization_runtime import (
        V2OptimizationCandidateAdapter, V2OptimizationError,
        _settle_completed_invalid_optimizer_response,
    )

    path = tmp_path / "completed-invalid-provider-response.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {"agent_calls": 2, "model_tokens": 1000,
                                 "experiments": 2, "attempts": 2})
    ledger.close()
    queue = DurableWorkerQueue(path)
    queue.enqueue(
        job_id="job-known-invalid-response", enqueue_key="enqueue:known-invalid-response",
        campaign_id="root", action_id="optimization:known-invalid-response",
        resource="agent_calls", upper_bound=1,
        resource_bounds={"agent_calls": 1, "experiments": 1,
                         "attempts": 1, "model_tokens": 500},
        request={"operation": "optimizer", "job": "known-invalid-response",
                 "node_id": "optimizer-node", "source_snapshot_id": "a" * 40},
    )
    lease = queue.claim("job-known-invalid-response", "worker-known-invalid", lease_seconds=30)
    queue.mark_dispatched("job-known-invalid-response", "worker-known-invalid", lease["fence"])
    _settle_completed_invalid_optimizer_response(
        queue, job_id="job-known-invalid-response", worker_id="worker-known-invalid",
        lease=lease, node_id="optimizer-node",
        error=CompletedInvalidModelResponse(
            "model did not produce strict JSON", request_id="resp-terminal-invalid-json",
            usage={"input_tokens": 40, "output_tokens": 12, "total_tokens": 52},
            response_sha256="a" * 64,
        ),
    )
    assert queue.get_job("job-known-invalid-response")["state"] == "COMPLETED"
    result = queue.get_result("job-known-invalid-response")["result"]
    assert result["status"] == "COMPLETED_INVALID_MODEL_RESPONSE"
    assert result["provider_request_id"] == "resp-terminal-invalid-json"
    assert result["usage"]["total_tokens"] == 52
    assert [item["job_id"] for item in queue.completed_invalid_optimizer_jobs("root")] == [
        "job-known-invalid-response",
    ]
    queue.set_campaign_admission_deadline("root", 20)
    intent = queue.record_completed_invalid_optimizer_followup(
        campaign_id="root", job_id="job-known-invalid-response", node_id="optimizer-node",
        champion_snapshot_id="a" * 40, champion_revision=0,
        followup_node_id="optimizer-node-followup", graph_command_id="invalid-followup-command",
        followup_payload={"source_snapshot_id": "a" * 40}, deadline_epoch=20, now=10,
    )
    assert intent["followup_payload"] == {"source_snapshot_id": "a" * 40}
    assert queue.completed_invalid_optimizer_retired_node_ids("root") == {"optimizer-node"}
    assert queue.record_completed_invalid_optimizer_followup(
        campaign_id="root", job_id="job-known-invalid-response", node_id="optimizer-node",
        champion_snapshot_id="a" * 40, champion_revision=0,
        followup_node_id="optimizer-node-followup", graph_command_id="invalid-followup-command",
        followup_payload={"source_snapshot_id": "a" * 40}, deadline_epoch=20, now=11,
    ) == intent
    with pytest.raises(WorkerQueueError, match="revision-zero optimizer follow-up"):
        queue.record_completed_invalid_optimizer_followup(
            campaign_id="root", job_id="job-known-invalid-response", node_id="optimizer-node",
            champion_snapshot_id="b" * 40, champion_revision=0,
            followup_node_id="wrong-baseline-node", graph_command_id="wrong-baseline-command",
            followup_payload={"source_snapshot_id": "b" * 40}, deadline_epoch=20, now=11,
        )
    with pytest.raises(WorkerQueueError, match="deadline"):
        queue.record_completed_invalid_optimizer_followup(
            campaign_id="root", job_id="job-known-invalid-response", node_id="optimizer-node",
            champion_snapshot_id="a" * 40, champion_revision=0,
            followup_node_id="late-node", graph_command_id="late-command",
            followup_payload={"source_snapshot_id": "a" * 40}, deadline_epoch=20, now=20,
        )
    adapter = object.__new__(V2OptimizationCandidateAdapter)
    adapter.queue = queue
    with pytest.raises(V2OptimizationError, match="will not be replayed"):
        adapter.publish_completed("job-known-invalid-response")
    ledger = BudgetLedger(path)
    assert ledger.snapshot("root")["model_tokens"]["spent"] == 52
    assert ledger.snapshot("root")["model_tokens"]["unknown"] == 0
    ledger.close()
    queue.close()


def test_worker_queue_migrates_immutable_invalid_followups_to_allow_revision_zero(tmp_path):
    path = tmp_path / "legacy-invalid-followups.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("root", {"agent_calls": 1})
    ledger.close()
    queue = DurableWorkerQueue(path)
    queue.enqueue(
        job_id="legacy-invalid-job", enqueue_key="legacy-invalid-enqueue",
        campaign_id="root", action_id="optimization:legacy-invalid",
        resource="agent_calls", upper_bound=1,
        request={"node_id": "task-root", "source_snapshot_id": "a" * 40},
    )
    queue.close()

    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER optimizer_invalid_followup_intents_no_update")
        db.execute("DROP TRIGGER optimizer_invalid_followup_intents_no_delete")
        db.execute("DROP TABLE optimizer_invalid_followup_intents")
        db.execute("""
            CREATE TABLE optimizer_invalid_followup_intents (
              job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
              campaign_id TEXT NOT NULL, node_id TEXT NOT NULL,
              champion_snapshot_id TEXT NOT NULL,
              champion_revision INTEGER NOT NULL CHECK(champion_revision>0),
              followup_node_id TEXT NOT NULL UNIQUE,
              graph_command_id TEXT NOT NULL UNIQUE,
              followup_payload_json TEXT NOT NULL,
              deadline_epoch REAL NOT NULL, created_at TEXT NOT NULL
            )
        """)
        db.execute(
            "INSERT INTO optimizer_invalid_followup_intents VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("legacy-invalid-job", "root", "task-root", "b" * 40, 1,
             "followup-old", "command-old", "{}", 200.0, "2026-01-01T00:00:00Z"),
        )
        db.execute("""
            CREATE TRIGGER optimizer_invalid_followup_intents_no_update
            BEFORE UPDATE ON optimizer_invalid_followup_intents
            BEGIN SELECT RAISE(ABORT,'optimizer follow-up intents are immutable'); END
        """)
        db.execute("""
            CREATE TRIGGER optimizer_invalid_followup_intents_no_delete
            BEFORE DELETE ON optimizer_invalid_followup_intents
            BEGIN SELECT RAISE(ABORT,'optimizer follow-up intents are immutable'); END
        """)

    migrated = DurableWorkerQueue(path)
    schema = migrated.conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='optimizer_invalid_followup_intents'",
    ).fetchone()[0]
    saved = migrated.conn.execute(
        "SELECT job_id,campaign_id,champion_snapshot_id,champion_revision "
        "FROM optimizer_invalid_followup_intents",
    ).fetchone()
    assert "CHECK(champion_revision>=0)" in schema
    assert tuple(saved) == ("legacy-invalid-job", "root", "b" * 40, 1)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        migrated.conn.execute(
            "UPDATE optimizer_invalid_followup_intents SET champion_revision=0 "
            "WHERE job_id='legacy-invalid-job'",
        )
    migrated.close()


def test_vector_cancel_expiry_and_unknown_reconciliation_cover_every_dimension(tmp_path):
    path, queue = _vector_queue(tmp_path, evaluator_calls=5, evaluation_units=50)
    _enqueue_vector(queue, "job-vector-expire", calls=2, units=20)
    first = queue.claim("job-vector-expire", "worker-one", lease_seconds=5, now=100)
    assert queue.expire(now=106) == {"released": 1, "unknown": 0}
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["reserved"] == 0
    assert snapshot["evaluation_units"]["reserved"] == 0
    ledger.close()

    second = queue.claim("job-vector-expire", "worker-two", lease_seconds=30, now=110)
    assert second["fence"] == first["fence"] + 1
    assert queue.cancel("job-vector-expire", reason="cancel before dispatch") == "CANCELLED"
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["reserved"] == 0
    assert snapshot["evaluation_units"]["reserved"] == 0
    ledger.close()
    _enqueue_vector(queue, "job-vector-unknown", calls=2, units=20)
    third = queue.claim("job-vector-unknown", "worker-three", lease_seconds=30, now=120)
    queue.mark_dispatched("job-vector-unknown", "worker-three", third["fence"], now=121)
    assert queue.cancel("job-vector-unknown", reason="test ambiguous dispatch") == "UNKNOWN"
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["unknown"] == 2
    assert snapshot["evaluation_units"]["unknown"] == 20
    ledger.close()

    result = queue.reconcile_unknown(
        "job-vector-unknown", actual_usage={"evaluator_calls": 1, "evaluation_units": 6},
        receipt_digest="c" * 64, output_digest="d" * 64,
    )
    assert result["actual_usage"] == {"evaluator_calls": 1, "evaluation_units": 6}
    assert queue.reconcile_unknown(
        "job-vector-unknown", actual_usage={"evaluator_calls": 1, "evaluation_units": 6},
        receipt_digest="c" * 64, output_digest="d" * 64,
    ) == result
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["spent"] == 1
    assert snapshot["evaluation_units"]["spent"] == 6
    assert snapshot["evaluator_calls"]["unknown"] == 0
    assert snapshot["evaluation_units"]["unknown"] == 0
    ledger.close()

    _enqueue_vector(queue, "job-vector-expired-unknown", calls=1, units=5)
    fourth = queue.claim("job-vector-expired-unknown", "worker-four", lease_seconds=5, now=200)
    queue.mark_dispatched("job-vector-expired-unknown", "worker-four", fourth["fence"], now=201)
    assert queue.expire(now=206) == {"released": 0, "unknown": 1}
    ledger = BudgetLedger(path)
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["unknown"] == 1
    assert snapshot["evaluation_units"]["unknown"] == 5
    ledger.close()
    queue.close()


def test_vector_child_allocation_settles_each_independent_resource(tmp_path):
    path, queue = _vector_queue(tmp_path, evaluator_calls=10, evaluation_units=100)
    ledger = BudgetLedger(path)
    ledger.reserve_child(
        allocation_id="alloc-vector-child", idempotency_key="allocate:vector-child",
        parent_id="root", spec_hash="a" * 64,
        caps={"evaluator_calls": 4, "evaluation_units": 40},
    )
    ledger.bind_child("alloc-vector-child", "child-vector", "a" * 64)
    digest = _activate_parent_proof(ledger, parent="root", allocation="alloc-vector-child",
                                    child="child-vector", spec_hash="a" * 64)
    ledger.activate_child("alloc-vector-child", "child-vector", "a" * 64, digest)
    ledger.close()
    _enqueue_vector(queue, "job-child-vector", calls=2, units=20,
                    campaign_id="child-vector", action_id="evaluate:child")
    claim = queue.claim("job-child-vector", "worker-child", lease_seconds=30, now=100)
    queue.mark_dispatched("job-child-vector", "worker-child", claim["fence"], now=101)
    queue.complete(
        "job-child-vector", "worker-child", claim["fence"], output_digest="e" * 64,
        actual_usage={"evaluator_calls": 1, "evaluation_units": 8},
        receipt_digest="f" * 64, now=102,
    )
    ledger = BudgetLedger(path)
    _set_child_status(ledger, "child-vector", "GOAL_MET")
    ledger.close_child("alloc-vector-child", terminal_status="GOAL_MET")
    snapshot = ledger.snapshot("root")
    assert snapshot["evaluator_calls"]["spent"] == 1
    assert snapshot["evaluation_units"]["spent"] == 8
    assert snapshot["evaluator_calls"]["reserved"] == 0
    assert snapshot["evaluation_units"]["reserved"] == 0
    ledger.close()
    queue.close()


def test_child_worker_claim_rolls_back_while_allocation_gate_is_bound(tmp_path):
    path, queue = _queue(tmp_path, cap=10)
    queue.enqueue(job_id="job-bound", enqueue_key="enqueue:bound", campaign_id="child-bound",
                  action_id="action:bound", resource="agent_calls", upper_bound=4,
                  request={"operation": "agent"})
    ledger = BudgetLedger(path)
    ledger.reserve_child(allocation_id="alloc-bound", idempotency_key="allocate:bound",
                         parent_id="root", spec_hash="a" * 64,
                         caps={"agent_calls": 6})
    ledger.bind_child("alloc-bound", "child-bound", "a" * 64)
    ledger.close()
    with pytest.raises(WorkerQueueError, match="admission gate"):
        queue.enqueue(job_id="job-bound-late", enqueue_key="enqueue:bound-late",
                      campaign_id="child-bound", action_id="action:late",
                      resource="agent_calls", upper_bound=1,
                      request={"operation": "agent"})
    with pytest.raises(WorkerQueueError):
        queue.claim("job-bound", "worker-bound", lease_seconds=30, now=100)
    assert queue.get_job("job-bound")["state"] == "READY"
    ledger = BudgetLedger(path)
    try:
        assert ledger.conn.execute(
            "SELECT state FROM child_allocation_gates WHERE allocation_id='alloc-bound'",
        ).fetchone()[0] == "BOUND"
        assert ledger.conn.execute(
            "SELECT COUNT(*) FROM budget_reservations WHERE allocation_id='alloc-bound'",
        ).fetchone()[0] == 0
    finally:
        ledger.close()
        queue.close()


@pytest.mark.parametrize("gate_state", ["BOUND", "CLOSED", "CANCELLED"])
def test_child_enqueue_replay_rejects_stale_ready_job_when_gate_is_closed(tmp_path, gate_state):
    path, queue = _queue(tmp_path, cap=10)
    ledger = BudgetLedger(path)
    ledger.reserve_child(allocation_id="alloc-replay-gate", idempotency_key="allocate:replay-gate",
                         parent_id="root", spec_hash="a" * 64,
                         caps={"agent_calls": 6})
    ledger.bind_child("alloc-replay-gate", "child-replay-gate", "a" * 64)
    digest = _activate_parent_proof(
        ledger, parent="root", allocation="alloc-replay-gate",
        child="child-replay-gate", spec_hash="a" * 64,
    )
    ledger.activate_child("alloc-replay-gate", "child-replay-gate", "a" * 64, digest)
    ledger.close()
    params = dict(job_id="job-replay-gate", enqueue_key="enqueue:replay-gate",
                  campaign_id="child-replay-gate", action_id="action:replay-gate",
                  resource="agent_calls", upper_bound=2, request={"operation":"agent"})
    queue.enqueue(**params)
    ledger = BudgetLedger(path)
    ledger.conn.execute(
        "UPDATE child_allocation_gates SET state=? WHERE allocation_id='alloc-replay-gate'",
        (gate_state,),
    )
    ledger.close()
    with pytest.raises(WorkerQueueError, match="admission gate"):
        queue.enqueue(**params)
    assert queue.get_job("job-replay-gate")["state"] == "READY"
    queue.close()
