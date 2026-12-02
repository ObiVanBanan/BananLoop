from __future__ import annotations

import os
import subprocess
import sys
import json
import time
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier, Event, Thread
from types import SimpleNamespace

import pytest


_T2_AUTHORITY_PLATFORM = pytest.mark.skipif(
    sys.platform != "linux",
    reason="T2 durable authority fencing requires Linux directory fsync support",
)


def test_t2_module_cli_fails_closed_before_creating_evidence_without_opt_in(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "isolated-state"
    run_root = tmp_path / "evidence"
    env = os.environ.copy()
    env.pop("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", None)
    env.pop("OPENAI_API_KEY", None)
    env["PYTHONPATH"] = os.pathsep.join((str(repo / "src"), str(repo)))
    command = [
        sys.executable,
        str(repo / "benchmarks/autonomous_v01/live/t2_transport_interruption.py"),
        "--repo", str(repo),
        "--state-dir", str(state_dir),
        "--campaign-id", "c-" + "0" * 32,
        "--role-registry", str(repo / "benchmarks/autonomous_v01/roles.json"),
        "--visible-path", "src/model.py",
        "--write-path", "src/model.py",
        "--run-root", str(run_root),
        "--seconds", "300",
        "--deadline-epoch", "4102444800",
        "--approve-live-transport-fault",
    ]

    result = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True,
                            check=False, timeout=15)

    assert result.returncode == 2
    assert "explicit test-only live transport opt-in is missing" in result.stderr
    assert "NameError" not in result.stderr
    assert not run_root.exists()
    assert not state_dir.exists()


def _handoff_args(tmp_path, *, deadline=None):
    state_dir = tmp_path / "state"
    campaign_id = "c-" + "1" * 32
    campaign_root = state_dir / "campaigns" / campaign_id
    campaign_root.mkdir(parents=True)
    deadline = deadline if deadline is not None else time.time() + 300
    (campaign_root / "campaign-run-deadline.json").write_text(json.dumps({
        "schema": "bananloop-campaign-deadline-v1", "campaign_id": campaign_id,
        "time_limit_seconds": 300, "deadline_epoch": deadline,
    }))
    return SimpleNamespace(
        repo=str(tmp_path / "repo"), state_dir=str(state_dir), campaign_id=campaign_id,
        task_deadline_epoch=deadline, approve_live_transport_fault=True,
        approve_up_to_calls=50, max_steps=1000, benchmark_time_only=True,
        approve_time_only_unlimited_calls=True, timeout_seconds=30,
    )


def _deadline_handoff_fixture(tmp_path, *, expired=False):
    import sqlite3
    from bananloop.evaluator_verification import _digest

    child_id, parent_id = "c-child", "c-parent"
    child_hash, parent_hash = "a" * 64, "b" * 64
    payload = {"parent_campaign_id": parent_id, "parent_spec_hash": parent_hash,
               "allocation_id": "allocation-1"}
    digest = _digest(payload)
    epoch = time.time() - 2 if expired else time.time() + 300
    parent_root, child_root = tmp_path / "parent", tmp_path / "child"
    parent_root.mkdir()
    child_root.mkdir()
    (parent_root / "campaign-run-deadline.json").write_text(json.dumps({
        "schema": "bananloop-campaign-deadline-v1", "campaign_id": parent_id,
        "spec_hash": parent_hash, "time_limit_seconds": 300,
        "started_epoch": epoch - 300, "deadline_epoch": epoch,
    }))
    child_db = child_root / "campaign.sqlite3"
    with sqlite3.connect(child_db) as conn:
        conn.execute("""CREATE TABLE evaluator_protocol_handoffs(
            handoff_digest TEXT, child_campaign_id TEXT, child_spec_hash TEXT,
            parent_campaign_id TEXT, parent_spec_hash TEXT, allocation_id TEXT,
            approval_digest TEXT, receipt_digest TEXT, protocol_id TEXT,
            protocol_version INTEGER, protocol_digest TEXT, payload_json TEXT)""")
        conn.execute("INSERT INTO evaluator_protocol_handoffs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            digest, child_id, child_hash, parent_id, parent_hash, "allocation-1",
            "c" * 64, "d" * 64, "protocol", 1, "e" * 64,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
        ))
    return child_root, parent_root, child_id, parent_id, child_hash, parent_hash, digest, epoch


def test_t2_inherits_parent_deadline_when_child_record_is_absent(tmp_path):
    from benchmarks.autonomous_v01.live.t2_transport_interruption import _verify_campaign_deadline

    values = _deadline_handoff_fixture(tmp_path)
    child, parent, child_id, parent_id, child_hash, parent_hash, digest, epoch = values
    _verify_campaign_deadline(child, parent, child_id=child_id, parent_id=parent_id,
                              child_spec_hash=child_hash, parent_spec_hash=parent_hash,
                              handoff_digest=digest, seconds=300, deadline_epoch=epoch)


@pytest.mark.parametrize("damage", ["parent", "spec", "digest", "expired"])
def test_t2_rejects_invalid_parent_inherited_deadline(tmp_path, damage):
    import sqlite3

    from benchmarks.autonomous_v01.live.t2_transport_interruption import (
        TransportFaultHarnessError, _verify_campaign_deadline,
    )

    child, parent, child_id, parent_id, child_hash, parent_hash, digest, epoch = (
        _deadline_handoff_fixture(tmp_path, expired=damage == "expired"))
    if damage == "parent":
        parent_id = "c-other"
    elif damage == "spec":
        child_hash = "f" * 64
    elif damage == "digest":
        with sqlite3.connect(child / "campaign.sqlite3") as conn:
            conn.execute("UPDATE evaluator_protocol_handoffs SET payload_json='{}'")
    with pytest.raises(TransportFaultHarnessError):
        _verify_campaign_deadline(child, parent, child_id=child_id, parent_id=parent_id,
                                  child_spec_hash=child_hash, parent_spec_hash=parent_hash,
                                  handoff_digest=digest, seconds=300, deadline_epoch=epoch)


@_T2_AUTHORITY_PLATFORM
def test_t2_handoff_only_runs_transport_after_verified_handoff(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01.live.t2_transport_interruption import (
        run_t2_campaign_handoff,
    )

    monkeypatch.setenv("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", "I_APPROVE_ONE_REAL_REQUEST")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    args = _handoff_args(tmp_path)
    calls = []

    def optimizer(_args, *, test_only_t2_promotion_handoff, **_kwargs):
        assert test_only_t2_promotion_handoff is True
        return {"status": "T2_NOT_REACHED", "provider_call_attempts": 2}

    result = run_t2_campaign_handoff(
        args, run_root=tmp_path / "evidence", optimizer_runner=optimizer,
        transport_runner=lambda *_args, **_kwargs: calls.append("transport"),
    )
    assert result["status"] == "T2_NOT_REACHED"
    assert calls == []


@_T2_AUTHORITY_PLATFORM
def test_t2_handoff_runs_exactly_once_and_carries_inherited_limits(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01.live.t2_transport_interruption import (
        run_t2_campaign_handoff,
    )

    monkeypatch.setenv("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", "I_APPROVE_ONE_REAL_REQUEST")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    args = _handoff_args(tmp_path)
    checkpoint = {
        "campaign_id": args.campaign_id, "revision": 1,
        "snapshot_id": "a" * 40, "integration_receipt_digest": "b" * 64,
    }
    calls = []

    def optimizer(_args, **kwargs):
        assert kwargs["test_only_t2_promotion_handoff"] is True
        return {"status": "T2_PROMOTION_HANDOFF", "provider_call_attempts": 5,
                "t2_promotion_handoff": checkpoint}

    def transport(fault_args, *, run_root, seconds, _authority_claim):
        calls.append((fault_args, run_root, seconds, _authority_claim))
        return {"status": "PASS", "provider_request_counts": {"transport_attempts": 1},
                "report_path": str(run_root / "t2-report.json")}

    result = run_t2_campaign_handoff(
        args, run_root=tmp_path / "evidence", optimizer_runner=optimizer,
        transport_runner=transport,
    )
    assert result["status"] == "T2_TRANSPORT_INTERRUPTED"
    assert result["provider_call_attempts"] == 6
    assert len(calls) == 1
    fault_args, run_root, seconds, authority_claim = calls[0]
    assert run_root == tmp_path / "evidence"
    assert authority_claim.root == run_root
    assert seconds == 300 and fault_args.task_deadline_epoch == args.task_deadline_epoch
    assert fault_args.approve_up_to_calls == fault_args.max_steps == 1
    assert fault_args.approve_time_only_unlimited_calls is True
    assert fault_args.approve_live_transport_fault is True


@_T2_AUTHORITY_PLATFORM
def test_t2_handoff_failure_cancellation_deadline_and_resume_never_replay(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01.live.t2_transport_interruption import (
        run_t2_campaign_handoff,
    )

    monkeypatch.setenv("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", "I_APPROVE_ONE_REAL_REQUEST")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    checkpoint = {
        "campaign_id": "c-" + "1" * 32, "revision": 1,
        "snapshot_id": "a" * 40, "integration_receipt_digest": "b" * 64,
    }

    for mode in ("failure", "cancelled", "deadline"):
        work = tmp_path / mode
        work.mkdir()
        args = _handoff_args(work, deadline=time.time() - 1 if mode == "deadline" else None)
        calls = []

        def optimizer(_args, **_kwargs):
            if mode == "failure":
                raise RuntimeError("unknown optimizer outcome")
            return {"status": "T2_PROMOTION_HANDOFF", "provider_call_attempts": 3,
                    "t2_promotion_handoff": {**checkpoint, "campaign_id": args.campaign_id}}

        with pytest.raises(RuntimeError, match="unknown optimizer outcome") if mode == "failure" else nullcontext():
            result = run_t2_campaign_handoff(
                args, run_root=work / "evidence", optimizer_runner=optimizer,
                transport_runner=lambda *_args, **_kwargs: calls.append("transport"),
                cancelled=(lambda: True) if mode == "cancelled" else None,
            )
        if mode == "failure":
            assert (work / "evidence" / ".t2-authority.json").is_file()
            retry_calls = []
            retry_result = run_t2_campaign_handoff(
                args, run_root=work / "evidence",
                optimizer_runner=lambda *_args, **_kwargs: retry_calls.append("optimizer"),
                transport_runner=lambda *_args, **_kwargs: retry_calls.append("transport"),
            )
            assert retry_result["status"] == "T2_RESUME_BLOCKED"
            assert retry_calls == []
        if mode == "cancelled":
            assert result["status"] == "T2_HANDOFF_CANCELLED"
        elif mode == "deadline":
            assert result["status"] == "T2_HANDOFF_DEADLINE_EXPIRED"
        assert calls == []

    work = tmp_path / "resume"
    work.mkdir()
    args = _handoff_args(work)
    evidence = work / "evidence"
    evidence.mkdir()
    optimizer_calls = []
    transport_calls = []
    result = run_t2_campaign_handoff(
        args, run_root=evidence,
        optimizer_runner=lambda *_args, **_kwargs: optimizer_calls.append("called"),
        transport_runner=lambda *_args, **_kwargs: transport_calls.append("called"),
    )
    assert result["status"] == "T2_RESUME_BLOCKED"
    assert optimizer_calls == transport_calls == []


@_T2_AUTHORITY_PLATFORM
def test_t2_concurrent_callers_atomically_fence_before_optimizer(tmp_path, monkeypatch):
    from benchmarks.autonomous_v01.live.t2_transport_interruption import (
        run_t2_campaign_handoff,
    )

    monkeypatch.setenv("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", "I_APPROVE_ONE_REAL_REQUEST")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    args = _handoff_args(tmp_path)
    start = Barrier(3)
    optimizer_entered = Event()
    release_optimizer = Event()
    optimizer_calls = []
    transport_calls = []
    results = []

    def optimizer(_args, **_kwargs):
        optimizer_calls.append("entered")
        optimizer_entered.set()
        assert release_optimizer.wait(timeout=5)
        return {"status": "T2_NOT_REACHED", "provider_call_attempts": 0}

    def caller():
        start.wait(timeout=5)
        return run_t2_campaign_handoff(
            args, run_root=tmp_path / "evidence", optimizer_runner=optimizer,
            transport_runner=lambda *_args, **_kwargs: transport_calls.append("transport"),
        )

    threads = [Thread(target=lambda: results.append(caller())) for _ in range(2)]
    for thread in threads:
        thread.start()
    start.wait(timeout=5)
    assert optimizer_entered.wait(timeout=5)
    # While the winner is blocked inside Optimization, the second caller must
    # see the already durable authority and return without entering it.
    deadline = time.monotonic() + 5
    while len(results) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    release_optimizer.set()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert len(optimizer_calls) == 1
    assert len(results) == 2
    assert sorted(result["status"] for result in results) == ["T2_NOT_REACHED", "T2_RESUME_BLOCKED"]
    assert transport_calls == []
    assert (tmp_path / "evidence" / ".t2-authority.json").is_file()


def test_t2_durable_checkpoint_requires_receipt_verified_strict_promotion(tmp_path, monkeypatch):
    import sqlite3

    from bananloop.evaluator_verification import (
        IntegrationCoreEvidenceV1, IntegrationVerifierReceiptV1, _digest,
    )
    from bananloop.v2_optimization_cli import (
        V2OptimizationCLIError, _t2_promotion_checkpoint,
    )

    database = tmp_path / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE champion_state(id INTEGER PRIMARY KEY,campaign_id TEXT,
                snapshot_id TEXT,revision INTEGER);
            CREATE TABLE champion_promotion_history(revision INTEGER,campaign_id TEXT,
                previous_snapshot_id TEXT,promoted_snapshot_id TEXT,
                integration_receipt_digest TEXT);
            CREATE TABLE campaigns(id INTEGER PRIMARY KEY,spec_hash TEXT NOT NULL);
            CREATE TABLE evaluator_integration_receipts(receipt_digest TEXT,campaign_id TEXT,
                candidate_snapshot_id TEXT,decision TEXT,receipt_json TEXT,
                core_evidence_digest TEXT);
            CREATE TABLE evaluator_integration_evidence(evidence_digest TEXT,evidence_json TEXT);
        """)
        conn.execute("INSERT INTO campaigns VALUES(1,?)", ("d" * 64,))
    assert _t2_promotion_checkpoint(database, "campaign", 0) is None

    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO champion_state VALUES(1,?,?,1)",
                     ("campaign", "a" * 40))

        evidence_fields = {
            "campaign_id": "campaign", "spec_hash": "d" * 64,
            "source_snapshot_id": "b" * 40, "approval_digest": "e" * 64,
            "protocol_digest": "f" * 64, "candidate_snapshot_id": "a" * 40,
            "metric_field": "score", "direction": "MAXIMIZE",
            "baseline_metric": 1.0, "candidate_metric": 2.0,
            "baseline_run_receipt_digest": "1" * 64,
            "candidate_run_receipt_digest": "2" * 64,
            "budget_settlement_digest": "3" * 64,
            "artifact_integrity_digest": "4" * 64,
            "regression_policy_digest": "5" * 64,
            "check_results": {name: True for name in (
                "candidate_identity", "protocol_identity", "evaluation_receipt",
                "budget_receipt", "artifact_integrity", "regression_policy",
            )},
            "decision": "PASS",
        }
        evidence = IntegrationCoreEvidenceV1(
            evidence_digest=_digest(evidence_fields), **evidence_fields,
        )
        receipt_fields = {
            "campaign_id": "campaign", "spec_hash": "d" * 64,
            "source_snapshot_id": "b" * 40, "approval_digest": "e" * 64,
            "protocol_digest": "f" * 64, "candidate_snapshot_id": "a" * 40,
            "core_evidence_digest": evidence.evidence_digest,
            "verifier_job_id": "verifier-job", "verifier_fence": 1,
            "verifier_role_instance_id": "integration-verifier",
            "verifier_binding_digest": "6" * 64,
            "verifier_request_hash": "7" * 64,
            "verifier_output_digest": "8" * 64,
            "decision": "PASS", "checks": ("core_evidence",),
        }
        receipt = IntegrationVerifierReceiptV1(
            receipt_digest=_digest(receipt_fields), **receipt_fields,
        )
        conn.execute("INSERT INTO champion_promotion_history VALUES(1,?,?,?,?)",
                     ("campaign", "b" * 40, "a" * 40, receipt.receipt_digest))
        conn.execute(
            "INSERT INTO evaluator_integration_receipts VALUES(?,?,?,?,?,?)",
            (receipt.receipt_digest, "campaign", "a" * 40, "PASS",
             receipt.model_dump_json(), evidence.evidence_digest),
        )
        conn.execute(
            "INSERT INTO evaluator_integration_evidence VALUES(?,?)",
            (evidence.evidence_digest, evidence.model_dump_json()),
        )

    monkeypatch.setattr(
        "benchmarks.autonomous_v01.champion_recovery.resolve_champion",
        lambda *_args: ("a" * 40, "NO_IMPROVEMENT"),
    )
    with pytest.raises(V2OptimizationCLIError, match="not receipt-verified"):
        _t2_promotion_checkpoint(database, "campaign", 0)
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0

    monkeypatch.setattr(
        "benchmarks.autonomous_v01.champion_recovery.resolve_champion",
        lambda *_args: ("a" * 40, "CHAMPION_RECOVERED"),
    )
    expected = {
        "campaign_id": "campaign", "revision": 1, "snapshot_id": "a" * 40,
        "integration_receipt_digest": receipt.receipt_digest,
    }
    assert _t2_promotion_checkpoint(database, "campaign", 0) == expected
    assert _t2_promotion_checkpoint(database, "campaign", 0) == expected
    tied_evidence_fields = {**evidence_fields, "candidate_metric": 1.0}
    tied_evidence = IntegrationCoreEvidenceV1(
        evidence_digest=_digest(tied_evidence_fields), **tied_evidence_fields,
    )
    tied_receipt_fields = {
        **receipt_fields, "core_evidence_digest": tied_evidence.evidence_digest,
    }
    tied_receipt = IntegrationVerifierReceiptV1(
        receipt_digest=_digest(tied_receipt_fields), **tied_receipt_fields,
    )
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE evaluator_integration_evidence SET evidence_digest=?,evidence_json=?",
                     (tied_evidence.evidence_digest, tied_evidence.model_dump_json()))
        conn.execute(
            "UPDATE evaluator_integration_receipts SET receipt_digest=?,receipt_json=?,"
            "core_evidence_digest=?",
            (tied_receipt.receipt_digest, tied_receipt.model_dump_json(),
             tied_evidence.evidence_digest),
        )
        conn.execute("UPDATE champion_promotion_history SET integration_receipt_digest=?",
                     (tied_receipt.receipt_digest,))
        conn.execute("UPDATE events SET payload_json=? WHERE event_type='T2_TEST_PROMOTION_HANDOFF'",
                     (json.dumps({**expected,
                                  "integration_receipt_digest": tied_receipt.receipt_digest}),))
    with pytest.raises(V2OptimizationCLIError, match="does not prove strict improvement"):
        _t2_promotion_checkpoint(database, "campaign", 0)
    with sqlite3.connect(database) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='T2_TEST_PROMOTION_HANDOFF'",
        ).fetchone()[0] == 1


def test_t2_handoff_arm_is_durable_and_refuses_preexisting_promotion(tmp_path):
    import sqlite3

    from bananloop.v2_optimization_cli import (
        V2OptimizationCLIError, _arm_t2_promotion_handoff,
    )

    database = tmp_path / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE champion_state(id INTEGER PRIMARY KEY,campaign_id TEXT,
                snapshot_id TEXT,revision INTEGER);
            CREATE TABLE champion_promotion_history(revision INTEGER,campaign_id TEXT,
                previous_snapshot_id TEXT,promoted_snapshot_id TEXT,
                integration_receipt_digest TEXT);
        """)
    deadline = time.time() + 300
    assert _arm_t2_promotion_handoff(database, "campaign", deadline) == 0
    assert _arm_t2_promotion_handoff(database, "campaign", deadline) == 0
    with sqlite3.connect(database) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='T2_TEST_HANDOFF_ARMED'",
        ).fetchone()[0] == 1
    with pytest.raises(V2OptimizationCLIError, match="arm record changed identity"):
        _arm_t2_promotion_handoff(database, "campaign", deadline + 1)

    already_promoted = tmp_path / "already-promoted.sqlite3"
    with sqlite3.connect(already_promoted) as conn:
        conn.executescript("""
            CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE champion_state(id INTEGER PRIMARY KEY,campaign_id TEXT,
                snapshot_id TEXT,revision INTEGER);
            CREATE TABLE champion_promotion_history(revision INTEGER,campaign_id TEXT,
                previous_snapshot_id TEXT,promoted_snapshot_id TEXT,
                integration_receipt_digest TEXT);
            INSERT INTO champion_state VALUES(1,'campaign','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1);
            INSERT INTO champion_promotion_history VALUES(1,'campaign',
                'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc');
        """)
    with pytest.raises(V2OptimizationCLIError, match="before the first promotion"):
        _arm_t2_promotion_handoff(already_promoted, "campaign", deadline)
