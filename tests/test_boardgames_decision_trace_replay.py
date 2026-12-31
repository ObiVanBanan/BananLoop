from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from bananloop.graph_store import GraphRepository
from bananloop.roles import RoleRegistryV1
from bananloop.v2_research_runtime import V2ResearchRuntime, V2RuntimeError
from bananloop.worker_queue import DurableWorkerQueue
from benchmarks.discoverybench_boardgames.runner import run as run_boardgames_analysis


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "acceptance/evidence/bl014-boardgames-bg01-replay"
CAMPAIGN_ID = "c-3b046f6957ff39c5f314c20dd57e9191"
TASK_ID = "bg-01-strategies-tournament-win"


def _copy_evidence(tmp_path: Path, name: str) -> Path:
    state_root = tmp_path / name
    shutil.copytree(EVIDENCE, state_root)
    return state_root


def _generate_replayed_report(state_root: Path) -> dict:
    graph = GraphRepository.open(str(state_root / "campaign.sqlite3"), campaign_id=CAMPAIGN_ID)
    queue = DurableWorkerQueue(state_root / "registry.sqlite3")
    roles = RoleRegistryV1.model_validate_json(
        (state_root / "role-registry.json").read_text(encoding="utf-8"),
    )
    runtime = V2ResearchRuntime(
        graph=graph, queue=queue, campaign_id=CAMPAIGN_ID,
        state_root=state_root, role_registry=roles,
    )
    try:
        result = runtime._finish_campaign_run("ITERATION_LIMIT", [])
        assert queue.conn.execute("SELECT COUNT(*) FROM worker_jobs").fetchone()[0] == 0
        return json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    finally:
        graph.close()
        queue.close()


def _read_parent_trace(state_root: Path) -> dict:
    from bananloop.v2_research_runtime import _parent_campaign_decision_trace

    graph = GraphRepository.open(str(state_root / "campaign.sqlite3"), campaign_id=CAMPAIGN_ID)
    queue = DurableWorkerQueue(state_root / "registry.sqlite3")
    try:
        return _parent_campaign_decision_trace(
            conn=graph.conn, campaign_id=CAMPAIGN_ID,
            source_repo=graph.campaign_spec().source_repo, queue=queue,
        )
    finally:
        graph.close()
        queue.close()


def test_boardgames_live_campaign_replays_registered_decision_trace(tmp_path):
    evidence_manifest = json.loads(
        (EVIDENCE / "evidence-manifest.json").read_text(encoding="utf-8"),
    )
    for relative_path, expected_digest in evidence_manifest["files"].items():
        assert hashlib.sha256((EVIDENCE / relative_path).read_bytes()).hexdigest() == expected_digest
    for relative_path, expected_digest in evidence_manifest["project_inputs"].items():
        assert hashlib.sha256((ROOT / relative_path).read_bytes()).hexdigest() == expected_digest
    captured_sources = {
        "benchmarks/discoverybench_boardgames/pilot_manifest.json": "source/pilot_manifest.json",
        "benchmarks/discoverybench_boardgames/runner.py": "source/runner.py",
    }
    for relative_path, captured_path in captured_sources.items():
        assert hashlib.sha256((EVIDENCE / captured_path).read_bytes()).hexdigest() == (
            evidence_manifest["project_inputs"][relative_path]
        )

    state_root = _copy_evidence(tmp_path, "boardgames-live-replay")
    report = _generate_replayed_report(state_root)
    source_report = json.loads((state_root / "source-report.json").read_text(encoding="utf-8"))
    with sqlite3.connect(state_root / "campaign.sqlite3") as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='V2_PROVIDER_CALL'",
        ).fetchone()[0] == 5
    trace = report["decision_trace"]

    assert report["campaign_id"] == CAMPAIGN_ID
    assert source_report["status"] == report["status"] == "ITERATION_LIMIT"
    assert len(source_report["completed_experiments"]) == len(trace) == 5
    assert all(row["trace_status"] == "AVAILABLE" for row in trace)
    assert {row["action"]["experiment_id"] for row in trace} == {
        "primary_association", "data_quality_audit", "outlier_sensitivity",
        "split_half_robustness", "permutation_test",
    }

    for row in trace:
        assert row["evidence_refs"]
        assert row["claim_key"] == "core_experiment." + row["action"]["experiment_id"]
        assert row["action"]["status"] == "COMPLETED"
        assert row["outcome"]["task_id"] == TASK_ID
        assert row["decision"]["stance"] in {"SUPPORTS", "REFUTES", "UNCERTAIN"}
        replayed = run_boardgames_analysis(
            TASK_ID, analysis_id=row["action"]["experiment_id"],
        )
        assert row["outcome"]["result"] == replayed["result"]
        assert row["outcome"]["result_sha256"] == replayed["result_sha256"]
    primary = next(row for row in trace
                   if row["action"]["experiment_id"] == "primary_association")
    assert primary["outcome"]["result"]["association_evidence"] == "SUPPORTED"
    assert primary["decision"]["stance"] == "SUPPORTS"

    parent_trace = report["parent_decision_trace"]
    assert parent_trace["schema"] == "bananloop.parent-research-decision-trace.v1"
    parent_completions = [
        row for row in parent_trace["records"]
        if row["record_type"] == "EXPLORATION_COMPLETION"
    ]
    assert len(parent_completions) == 5
    assert all(row["record_class"] == "EVIDENCE" for row in parent_completions)
    assert all(row["trace_status"] == "AVAILABLE" for row in parent_completions)
    assert all(row["decision_status"] == "NOT_A_DECISION" for row in parent_completions)
    unverified_findings = [
        row for row in parent_trace["records"] if row["record_type"] == "RESEARCH_FINDING"
    ]
    assert len(unverified_findings) == 5
    assert all(row["decision_status"] == "UNKNOWN" for row in unverified_findings)
    assert all(row["verification_status"] == "UNVERIFIED_ROLE_FINDING" for row in unverified_findings)
    for absent_category in (
        "pivot_proposal", "pivot_review_request", "owner_pivot_decision",
        "pivot_child_handoff", "verified_evaluation",
    ):
        assert parent_trace["coverage"][absent_category] == {
            "trace_status": "UNAVAILABLE", "decision_status": "UNKNOWN", "record_count": 0,
        }


def test_boardgames_decision_trace_rejects_missing_result_reference(tmp_path):
    state_root = _copy_evidence(tmp_path, "boardgames-missing-ref")
    database = state_root / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TRIGGER research_evidence_no_update")
        conn.execute(
            "UPDATE research_evidence SET evidence_refs_json='[]' "
            "WHERE campaign_id=? AND claim_key='core_experiment.primary_association'",
            (CAMPAIGN_ID,),
        )

    with pytest.raises(V2RuntimeError, match="missing its artifact reference"):
        _generate_replayed_report(state_root)


def test_boardgames_parent_trace_rejects_detached_completion_reference(tmp_path):
    state_root = _copy_evidence(tmp_path, "boardgames-detached-parent-completion")
    database = state_root / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT node_id,payload_json FROM research_nodes "
            "WHERE status='COMPLETED' ORDER BY node_id LIMIT 1",
        ).fetchone()
        payload = json.loads(row[1])
        payload["completion_evidence"]["evidence_refs"] = []
        conn.execute(
            "UPDATE research_nodes SET payload_json=? WHERE node_id=?",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), row[0]),
        )

    before_bytes = database.read_bytes()
    graph = GraphRepository.open(str(database), campaign_id=CAMPAIGN_ID)
    queue = DurableWorkerQueue(state_root / "registry.sqlite3")
    try:
        from bananloop.v2_research_runtime import _parent_campaign_decision_trace

        with pytest.raises(V2RuntimeError, match="completion is detached from its durable node"):
            _parent_campaign_decision_trace(
                conn=graph.conn, campaign_id=CAMPAIGN_ID,
                source_repo=graph.campaign_spec().source_repo, queue=queue,
            )
    finally:
        graph.close()
        queue.close()
    assert database.read_bytes() == before_bytes


def test_boardgames_parent_trace_uses_sqlite_event_sequence(tmp_path):
    state_root = _copy_evidence(tmp_path, "boardgames-sqlite-event-sequence")
    database = state_root / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT seq,payload_json FROM events "
            "WHERE event_type='EXPLORATION_COMPLETED' ORDER BY seq LIMIT 1",
        ).fetchone()
        payload = json.loads(row[1])
        payload["seq"] = 999999
        conn.execute(
            "UPDATE events SET payload_json=? WHERE seq=?",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), row[0]),
        )
    before_bytes = database.read_bytes()
    trace = _read_parent_trace(state_root)
    assert database.read_bytes() == before_bytes
    traced_sequences = {
        item["primary_refs"][0]["seq"] for item in trace["records"]
        if item["record_type"] == "EXPLORATION_COMPLETION"
    }
    with sqlite3.connect(database) as conn:
        durable_sequences = {
            item[0] for item in conn.execute(
                "SELECT seq FROM events WHERE event_type='EXPLORATION_COMPLETED'",
            )
        }
        assert traced_sequences == durable_sequences
        assert conn.execute("SELECT 1 FROM events WHERE seq=999999").fetchone() is None


def test_boardgames_parent_trace_rejects_missing_modern_completion_event(tmp_path):
    state_root = _copy_evidence(tmp_path, "boardgames-missing-completion-event")
    database = state_root / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT seq FROM events WHERE event_type='EXPLORATION_COMPLETED' ORDER BY seq LIMIT 1",
        ).fetchone()
        conn.execute("DELETE FROM events WHERE seq=?", (row[0],))
    before_bytes = database.read_bytes()
    with pytest.raises(V2RuntimeError, match="completion event coverage is incomplete"):
        _read_parent_trace(state_root)
    assert database.read_bytes() == before_bytes


def test_boardgames_parent_trace_keeps_legacy_completion_unavailable(tmp_path):
    state_root = _copy_evidence(tmp_path, "boardgames-legacy-completion")
    database = state_root / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT node_id,payload_json FROM research_nodes "
            "WHERE status='COMPLETED' ORDER BY node_id LIMIT 1",
        ).fetchone()
        payload = json.loads(row[1])
        payload["completion_evidence"] = {
            "status": "COMPLETED", "guard": "legacy", "evidence_refs": [],
        }
        conn.execute(
            "UPDATE research_nodes SET payload_json=? WHERE node_id=?",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), row[0]),
        )
        conn.execute(
            "DELETE FROM events WHERE event_type='EXPLORATION_COMPLETED' "
            "AND json_extract(payload_json,'$.node_id')=?",
            (row[0],),
        )
    before_bytes = database.read_bytes()
    trace = _read_parent_trace(state_root)
    assert database.read_bytes() == before_bytes
    legacy = [
        item for item in trace["records"]
        if item["trace_status"] == "UNAVAILABLE_LEGACY_FIELDS"
    ]
    assert len(legacy) == 1
    assert legacy[0]["decision_status"] == "UNKNOWN"
    assert trace["coverage"]["exploration_completion"] == {
        "trace_status": "PARTIAL_LEGACY_FIELDS",
        "decision_status": "UNKNOWN",
        "record_count": 4,
        "durable_completed_node_count": 5,
        "legacy_unavailable_count": 1,
    }


def test_child_verified_evaluation_reference_validation_is_read_only(tmp_path):
    from bananloop.v2_research_runtime import _validate_child_verified_evaluation_refs
    from bananloop.evaluator_verification import (
        IntegrationCoreEvidenceV1, IntegrationVerifierReceiptV1, _digest,
    )

    child_id = "c-" + "1" * 32
    spec_hash = "e" * 64
    approval_digest = "f" * 64
    protocol_digest = "1" * 64
    source_snapshot = "2" * 40
    candidate_snapshot = "3" * 40
    baseline_digest = "a" * 64
    candidate_digest = "b" * 64
    evidence_fields = {
        "campaign_id": child_id, "spec_hash": spec_hash,
        "source_snapshot_id": source_snapshot, "approval_digest": approval_digest,
        "protocol_digest": protocol_digest, "candidate_snapshot_id": candidate_snapshot,
        "metric_field": "score", "direction": "MAXIMIZE", "baseline_metric": 1.0,
        "candidate_metric": 2.0, "baseline_run_receipt_digest": baseline_digest,
        "candidate_run_receipt_digest": candidate_digest,
        "budget_settlement_digest": "4" * 64, "artifact_integrity_digest": "5" * 64,
        "regression_policy_digest": "6" * 64,
        "check_results": {name: True for name in (
            "candidate_identity", "protocol_identity", "evaluation_receipt",
            "budget_receipt", "artifact_integrity", "regression_policy",
        )}, "decision": "PASS",
    }
    evidence = IntegrationCoreEvidenceV1(
        evidence_digest=_digest(evidence_fields), **evidence_fields,
    )
    receipt_fields = {
        "campaign_id": child_id, "spec_hash": spec_hash,
        "source_snapshot_id": source_snapshot, "approval_digest": approval_digest,
        "protocol_digest": protocol_digest, "candidate_snapshot_id": candidate_snapshot,
        "core_evidence_digest": evidence.evidence_digest, "verifier_job_id": "verifier-job",
        "verifier_fence": 1, "verifier_role_instance_id": "role-instance",
        "verifier_binding_digest": "7" * 64, "verifier_request_hash": "8" * 64,
        "verifier_output_digest": "9" * 64, "decision": "PASS",
        "checks": ("candidate_identity", "protocol_identity", "evaluation_receipt",
                   "budget_receipt", "artifact_integrity", "regression_policy"),
    }
    receipt = IntegrationVerifierReceiptV1(
        receipt_digest=_digest(receipt_fields), **receipt_fields,
    )
    record = {
        "verifier_receipt_digest": receipt.receipt_digest,
        "decision": "PASS",
        "candidate_snapshot_id": candidate_snapshot,
        "source_snapshot_id": source_snapshot,
        "optimization_spec_hash": spec_hash,
        "protocol_digest": protocol_digest,
        "baseline_receipt_digest": baseline_digest,
        "candidate_receipt_digest": candidate_digest,
    }

    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    missing_db = missing_dir / "campaign.sqlite3"
    with pytest.raises(V2RuntimeError, match="database is missing"):
        _validate_child_verified_evaluation_refs(
            database=missing_db, child_id=child_id, record=record,
        )
    assert not missing_db.exists()
    assert list(missing_dir.iterdir()) == []

    unbound_dir = tmp_path / "unbound"
    unbound_dir.mkdir()
    unbound_db = unbound_dir / "campaign.sqlite3"
    with sqlite3.connect(unbound_db) as conn:
        conn.execute("PRAGMA user_version=5")
    unbound_before = unbound_db.read_bytes()
    with pytest.raises(V2RuntimeError, match="identity is unavailable"):
        _validate_child_verified_evaluation_refs(
            database=unbound_db, child_id=child_id, record=record,
        )
    assert unbound_db.read_bytes() == unbound_before
    with sqlite3.connect(unbound_db) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
    assert sorted(path.name for path in unbound_dir.iterdir()) == ["campaign.sqlite3"]

    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    valid_db = valid_dir / "campaign.sqlite3"
    with sqlite3.connect(valid_db) as conn:
        conn.executescript("""
            PRAGMA user_version=5;
            CREATE TABLE graph_campaign_identity(id INTEGER PRIMARY KEY, campaign_id TEXT);
            CREATE TABLE evaluator_integration_receipts(
                receipt_digest TEXT, campaign_id TEXT, decision TEXT,receipt_json TEXT,
                spec_hash TEXT,source_snapshot_id TEXT,approval_digest TEXT,protocol_digest TEXT,
                candidate_snapshot_id TEXT,core_evidence_digest TEXT
            );
            CREATE TABLE evaluator_integration_evidence(
                evidence_digest TEXT,evidence_json TEXT,campaign_id TEXT,spec_hash TEXT,
                approval_digest TEXT,protocol_digest TEXT,candidate_snapshot_id TEXT,
                baseline_run_receipt_digest TEXT,candidate_run_receipt_digest TEXT,decision TEXT
            );
            CREATE TABLE evaluator_run_receipts(
                receipt_digest TEXT,campaign_id TEXT,spec_hash TEXT,approval_digest TEXT,
                protocol_digest TEXT,candidate_snapshot_id TEXT
            );
        """)
        conn.execute("INSERT INTO graph_campaign_identity VALUES(1,?)", (child_id,))
        conn.execute(
            "INSERT INTO evaluator_integration_receipts VALUES(?,?,?,?,?,?,?,?,?,?)",
            (receipt.receipt_digest, child_id, receipt.decision, receipt.model_dump_json(),
             spec_hash, source_snapshot, approval_digest, protocol_digest, candidate_snapshot,
             evidence.evidence_digest),
        )
        conn.execute(
            "INSERT INTO evaluator_integration_evidence VALUES(?,?,?,?,?,?,?,?,?,?)",
            (evidence.evidence_digest, evidence.model_dump_json(), child_id, spec_hash,
             approval_digest, protocol_digest, candidate_snapshot, baseline_digest,
             candidate_digest, "PASS"),
        )
        conn.executemany(
            "INSERT INTO evaluator_run_receipts VALUES(?,?,?,?,?,?)",
            [(baseline_digest, child_id, spec_hash, approval_digest, protocol_digest, source_snapshot),
             (candidate_digest, child_id, spec_hash, approval_digest, protocol_digest, candidate_snapshot)],
        )
    valid_before = valid_db.read_bytes()
    before_tables = None
    with sqlite3.connect(valid_db) as conn:
        before_tables = conn.execute(
            "SELECT name,sql FROM sqlite_master ORDER BY type,name",
        ).fetchall()
        before_content = conn.execute(
            "SELECT * FROM graph_campaign_identity UNION ALL "
            "SELECT evidence_digest,campaign_id FROM evaluator_integration_evidence",
        ).fetchall()
    _validate_child_verified_evaluation_refs(
        database=valid_db, child_id=child_id, record=record,
    )
    assert valid_db.read_bytes() == valid_before
    with sqlite3.connect(valid_db) as conn:
        assert conn.execute(
            "SELECT name,sql FROM sqlite_master ORDER BY type,name",
        ).fetchall() == before_tables
        assert conn.execute(
            "SELECT * FROM graph_campaign_identity UNION ALL "
            "SELECT evidence_digest,campaign_id FROM evaluator_integration_evidence",
        ).fetchall() == before_content
    assert sorted(path.name for path in valid_dir.iterdir()) == ["campaign.sqlite3"]

    for label, column, value in (
        ("foreign-campaign", "campaign_id", "c-" + "9" * 32),
        ("foreign-snapshot", "candidate_snapshot_id", "4" * 40),
    ):
        bad_dir = tmp_path / label
        bad_dir.mkdir()
        bad_db = bad_dir / "campaign.sqlite3"
        shutil.copyfile(valid_db, bad_db)
        with sqlite3.connect(bad_db) as conn:
            conn.execute(
                f"UPDATE evaluator_integration_evidence SET {column}=? WHERE evidence_digest=?",
                (value, evidence.evidence_digest),
            )
        before_bytes = bad_db.read_bytes()
        with pytest.raises(V2RuntimeError, match="unresolved"):
            _validate_child_verified_evaluation_refs(
                database=bad_db, child_id=child_id, record=record,
            )
        assert bad_db.read_bytes() == before_bytes
        assert sorted(path.name for path in bad_dir.iterdir()) == ["campaign.sqlite3"]

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    corrupt_db = corrupt_dir / "campaign.sqlite3"
    corrupt_db.write_bytes(b"not a sqlite database")
    corrupt_before = corrupt_db.read_bytes()
    with pytest.raises(V2RuntimeError, match="database is missing or damaged"):
        _validate_child_verified_evaluation_refs(
            database=corrupt_db, child_id=child_id, record=record,
        )
    assert corrupt_db.read_bytes() == corrupt_before
    assert sorted(path.name for path in corrupt_dir.iterdir()) == ["campaign.sqlite3"]
