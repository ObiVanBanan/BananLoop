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
