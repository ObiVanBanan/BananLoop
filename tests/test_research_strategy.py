"""Deterministic strategy fixtures over the real scheduler and durable tree.

The evaluator revalidation boundary is stubbed here; separate integrated tests
exercise genuine receipts and must not be inferred from these score fixtures.
"""
import pytest

pytestmark = pytest.mark.usefixtures("offline_lease_supervision")

from bananloop.graph_store import GraphRepository
from bananloop.research_strategy import ResearchStrategy, _diagnose
from bananloop.research_tree import ResearchTree, ResearchTreeError
from bananloop.v2_research_runtime import V2ResearchRuntime
from bananloop.worker_queue import DurableWorkerQueue
from test_v2_research_runtime import _runtime, make_researcher_invoke


@pytest.mark.parametrize(("branch_score", "probe_limit", "expect_stop"), [
    (1.01, 1, True), (1.01, 0, True), (1.2, 1, False),
])
def test_score_convergence_stops_only_one_branch_and_caps_probe(
        tmp_path, monkeypatch, branch_score, probe_limit, expect_stop):
    runtime, graph, queue = _runtime(tmp_path, max_agent_calls=4, role_calls_per_instance=4)
    calls = []

    def reply(_public_input, **_pin):
        calls.append(1)
        if len(calls) == 1:
            return {"hypotheses": [
                {"id": name, "hypothesis": f"Test {name}.", "rationale": "Separate direction.",
                 "next_experiment": f"Run {name}.", "falsification_condition": "Fails.",
                 "expected_evidence": "Observation."} for name in ("a", "b")],
                "selected_hypothesis_id": "a", "artifact_text": {"root.txt": "evidence"}}
        return {"next_experiment": "Run a further control.", "artifact_text": {"branch.txt": "result"}}

    scores = {}
    def verified(_self, node_id, child_id, receipt_digest):
        return {"schema": "research-verified-evaluation-v1", "research_node_id": node_id,
                "optimization_campaign_id": child_id, "verifier_receipt_digest": receipt_digest,
                "classification": "PUBLIC_DEV", "decision": "PASS", "source_snapshot_id": "a" * 40,
                "protocol_digest": "b" * 64, "metric_field": "quality", "direction": "MAXIMIZE",
                "candidate_metric": scores[node_id], "baseline_metric": 0.0}
    monkeypatch.setattr(ResearchTree, "_verified_evaluation", verified)
    try:
        runtime.run_one(node_id="explore", visible_paths=["README.md"], invoke=make_researcher_invoke(reply))
        tree = runtime.idea_tree()
        branch, sibling = tree.fork("explore", candidate_ids=("a", "b"))
        runtime.run_one(node_id=branch, visible_paths=["README.md"], invoke=make_researcher_invoke(reply))
        grandchildren = tree.fork(branch, candidate_ids=("memory_followup", "independent_alternative"))
        tree.policy(breadth=2, max_depth=2)
        strategy = ResearchStrategy(tree)
        strategy.policy(patience=1, min_improvement=0.1, probe_limit=probe_limit)
        scores["explore"] = 1.0
        scores[branch] = branch_score
        tree.record_evaluation("explore", "fixture-root", "a" * 64)
        # Missing later observation must not stop either branch.
        assert len(runtime.plan().candidates) == 2  # two calls remain in the real budget
        tree.record_evaluation(branch, "fixture-branch", "b" * 64)
        plan = runtime.plan()
        if not expect_stop:
            assert len(plan.candidates) == 2
            assert graph.conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_strategy_events'").fetchone() is None
            return
        assert [item.node_id for item in plan.candidates] == [sibling]
        assert {item[0] for item in plan.blocked_nodes} >= set(grandchildren)
        row = graph.conn.execute("SELECT event_json,probe_ran FROM research_strategy_events").fetchone()
        import json
        event = json.loads(row[0])
        assert event["reason"] == "VERIFIED_DEV_NO_PROGRESS"
        assert event["scores"] == [1.0, branch_score]
        assert len(event["evidence"]) == 2
        assert event["probe"]["status"] == ("COMPLETED" if probe_limit else "LIMIT_REACHED")
        if probe_limit:
            assert event["probe"]["trailing_stale"] == 1
            assert event["probe"]["comparisons"][0]["score"] == branch_score
            assert event["probe"]["comparisons"][0]["improved"] is False
        assert row[1] == probe_limit
        assert event["strategy"] == "CONTINUE_ELIGIBLE_SIBLINGS"
        assert event["automatic_pivot"] is False
        assert [item.node_id for item in runtime.plan().candidates] == [sibling]
        assert graph.conn.execute("SELECT COUNT(*) FROM research_strategy_events").fetchone()[0] == 1
        # A second valid link makes the lineage ambiguous, but cannot undo the stop.
        tree.record_evaluation(branch, "fixture-branch-second", "c" * 64)
        assert [item.node_id for item in runtime.plan().candidates] == [sibling]
        roles = runtime.role_registry
        graph.close()
        queue.close()
        graph = GraphRepository.open(str(tmp_path / "campaign.sqlite3"))
        queue = DurableWorkerQueue(tmp_path / "registry.sqlite3")
        runtime = V2ResearchRuntime(graph=graph, queue=queue, campaign_id="campaign-test",
                                    state_root=tmp_path, role_registry=roles)
        assert [item.node_id for item in runtime.plan().candidates] == [sibling]
        assert graph.conn.execute("SELECT COUNT(*) FROM research_strategy_events").fetchone()[0] == 1
        scores[branch] = 1.3
        with pytest.raises(ResearchTreeError, match="stale"):
            runtime.plan()
    finally:
        queue.close()
        graph.close()


def test_diagnostic_computes_stagnation_and_counter_case():
    policy = {"patience": 2, "min_improvement": 0.1}
    def evidence(values):
        return [{"digest": str(i), "candidate_metric": value, "direction": "MAXIMIZE"}
                for i, value in enumerate(values)]
    stagnant = _diagnose(evidence([1.0, 1.03, 1.04]), policy)
    assert stagnant["result"] == "NO_PROGRESS"
    assert stagnant["trailing_stale"] == 2
    assert stagnant["comparisons"][-1]["previous_best"] == 1.0
    counter = _diagnose(evidence([1.0, 1.03, 1.2]), policy)
    assert counter["result"] == "PROGRESS"
    assert counter["trailing_stale"] == 0
    assert counter["best_score"] == 1.2
