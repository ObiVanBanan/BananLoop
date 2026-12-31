"""Research tree behavior through the real v2 graph, worker queue and ledger."""
import hashlib
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("offline_lease_supervision")

from bananloop.graph_store import GraphRepository
from bananloop.research_tree import ResearchTree, ResearchTreeError
from bananloop.v2_research_runtime import V2ResearchRuntime
from bananloop.worker_queue import DurableWorkerQueue
from test_v2_research_runtime import _runtime, make_researcher_invoke


def test_fork_and_child_evidence_survive_restart(tmp_path, monkeypatch):
    runtime, graph, queue = _runtime(tmp_path, max_agent_calls=4, role_calls_per_instance=4)
    observed = []

    def reply(public_input, **_pin):
        observed.append(public_input)
        if len(observed) == 1:
            return {
                "hypotheses": [
                    {"id": "a", "hypothesis": "Mechanism A matters.", "rationale": "Test A.",
                     "next_experiment": "Test mechanism A.", "falsification_condition": "A fails.",
                     "expected_evidence": "Observation A."},
                    {"id": "b", "hypothesis": "Mechanism B matters.", "rationale": "Test B.",
                     "next_experiment": "Test mechanism B.", "falsification_condition": "B fails.",
                     "expected_evidence": "Observation B."},
                ], "selected_hypothesis_id": "a", "artifact_text": {"root.txt": "root observation"},
            }
        return {"next_experiment": "Test a further control.",
                "artifact_text": {"child.txt": f"child observation {len(observed)}"},
                "research_findings": [{"claim_key": "mechanism:alpha",
                                       "statement": "A fallible branch observation.",
                                       "stance": "SUPPORTS" if len(observed) == 2 else "REFUTES",
                                       "kind": "CAUSAL_INFERENCE", "confidence": 0.4}]}

    try:
        runtime.run_one(node_id="explore", visible_paths=["README.md"],
                        invoke=make_researcher_invoke(reply))
        tree = runtime.idea_tree()
        children = tree.fork("explore", candidate_ids=("a", "b"))
        assert len(children) == 2 and len(set(children)) == 2
        assert tree.fork("explore", candidate_ids=("a", "b")) == children
        assert {candidate.node_id for candidate in runtime.plan().candidates} == set(children)
        with pytest.raises(ResearchTreeError, match="portfolio"):
            tree.fork("explore", candidate_ids=("does-not-exist",))
        run = runtime.run_campaign(visible_paths=["README.md"],
                                   invoke=make_researcher_invoke(reply), max_iterations=1)
        first = run["completed"][0]
        remaining = next(child for child in children if child != first["node_id"])
        evidence_before = tree.child_evidence("explore")
        assert {item["job_id"] for item in evidence_before} == {first["job_id"]}
        assert all(item["evidence_refs"] and item["verification_status"] == "UNVERIFIED_ROLE_FINDING"
                   for item in evidence_before)
        decision = tree.parent_decision("explore")
        assert decision["action"] == "FOLLOW_UP_SUPPORT"
        assert decision["evidence"] == evidence_before
        assert decision["status"] == "UNVERIFIED_RESEARCH_FOLLOWUP"
        assert tree.parent_decision("explore") == decision
        child_result = queue.get_result(first["job_id"])
        artifact = next(item for item in child_result["result"]["artifacts"]
                        if "artifact://sha256/" + item["sha256"] in evidence_before[0]["evidence_refs"])
        path = (tmp_path / "rpdi05" / "artifacts" /
                f"{first['job_id']}-f{child_result['fence']}" / artifact["path"])
        original = path.read_bytes()
        path.write_bytes(b"corrupt")
        with pytest.raises(ResearchTreeError, match="digest mismatch"):
            tree.parent_decision("explore")
        path.write_bytes(original)
        roles = runtime.role_registry
        graph.close()
        queue.close()
        graph = GraphRepository.open(str(tmp_path / "campaign.sqlite3"))
        queue = DurableWorkerQueue(tmp_path / "registry.sqlite3")
        runtime = V2ResearchRuntime(graph=graph, queue=queue, campaign_id="campaign-test",
                                    state_root=tmp_path, role_registry=roles)
        assert runtime.idea_tree().fork("explore", candidate_ids=("a", "b")) == children
        assert runtime.idea_tree().child_evidence("explore") == evidence_before
        assert runtime.idea_tree().parent_decision("explore") == decision
        assert {candidate.node_id for candidate in runtime.plan().candidates} == {remaining}
        runtime.run_one(node_id=remaining, visible_paths=["README.md"],
                        invoke=make_researcher_invoke(reply))
        assert any(item["evidence_id"] in str(observed[-1]["role_context"]) for item in evidence_before)
        assert decision["digest"] in observed[-1]["role_context"]["dev_summary"]
        assert {item["node_id"] for item in runtime.idea_tree().child_evidence("explore")} == set(children)
        conflict = runtime.idea_tree().parent_decision("explore")
        assert conflict["action"] == "INVESTIGATE_CONFLICT"
        assert {item["stance"] for item in conflict["evidence"]} == {"SUPPORTS", "REFUTES"}
        assert conflict["evaluator_arbitration"]["status"] == "INSUFFICIENT_COMPARABLE_EVALUATORS"
        assert conflict["evaluator_arbitration"]["claim_resolution"] == "NONE"
        assert decision["digest"] != conflict["digest"]
        assert graph.conn.execute("SELECT COUNT(*) FROM research_parent_decisions").fetchone()[0] == 2
        def verified(_self, node_id, child_id, receipt):
            job = _self._completed(_self._nodes()[0][node_id])[0]
            return {"research_node_id": node_id, "research_job_id": job["job_id"],
                    "optimization_campaign_id": child_id, "classification": "PUBLIC_DEV",
                    "decision": "PASS" if child_id == "child-pass" else "FAIL",
                    "metric_field": "quality", "direction": "MAXIMIZE", "baseline_metric": 1.0,
                    "candidate_metric": 1.2 if child_id == "child-pass" else 0.8,
                    "protocol_digest": "protocol-1", "source_snapshot_id": "source-1",
                    "baseline_receipt_digest": "base-" + child_id,
                    "candidate_receipt_digest": "candidate-" + child_id,
                    "verifier_receipt_digest": receipt}
        monkeypatch.setattr(ResearchTree, "_verified_evaluation", verified)
        tree = runtime.idea_tree()
        for child, campaign in zip(children, ("child-pass", "child-fail")):
            tree.record_evaluation(child, campaign, "verifier-" + campaign)
        conflict = tree.parent_decision("explore")
        assert conflict["action"] == "INVESTIGATE_CONFLICT"
        assert len(conflict["verified_dev_evaluations"]) == 2
        arbitration = conflict["evaluator_arbitration"]
        assert arbitration["status"] == "COMPARABLE"
        winner = next(item["research_node_id"] for item in conflict["verified_dev_evaluations"]
                      if item["optimization_campaign_id"] == "child-pass")
        assert arbitration["winner_node_id"] == winner
        assert arbitration["claim_resolution"] == "NONE"
        grandchildren = tree.fork(remaining, candidate_ids=("memory_followup", "independent_alternative"))
        graph.close()
        queue.close()
        graph = GraphRepository.open(str(tmp_path / "campaign.sqlite3"))
        queue = DurableWorkerQueue(tmp_path / "registry.sqlite3")
        runtime = V2ResearchRuntime(graph=graph, queue=queue, campaign_id="campaign-test",
                                    state_root=tmp_path, role_registry=roles)
        scheduled = next(item.node_id for item in runtime.plan().candidates if item.node_id in grandchildren)
        runtime.run_one(node_id=scheduled, visible_paths=["README.md"],
                        invoke=make_researcher_invoke(reply))
        summary = observed[-1]["role_context"]["dev_summary"]
        assert "INVESTIGATE_CONFLICT" in summary
        assert "Public DEV evaluator arbitration: status=COMPARABLE" in summary
        assert "claim_resolution=NONE" in summary
        for campaign in ("child-pass", "child-fail"):
            for detail in (campaign, "base-" + campaign, "candidate-" + campaign, "verifier-" + campaign):
                assert detail in summary
        assert "source_job=" in summary and "experiment=" in summary
        assert "baseline=1.0" in summary and "candidate=1.2" in summary and "candidate=0.8" in summary
        with pytest.raises(Exception, match="immutable"):
            graph.conn.execute("DELETE FROM research_parent_decisions")
    finally:
        queue.close()
        graph.close()


def test_completed_child_without_source_finding_is_rejected_end_to_end(tmp_path, monkeypatch):
    runtime, graph, queue = _runtime(tmp_path, max_agent_calls=3, role_calls_per_instance=3)
    calls = 0

    def reply(public_input, **_pin):
        nonlocal calls
        calls += 1
        if calls == 1:
            observation = "root observation"
            digest = hashlib.sha256(observation.encode()).hexdigest()
            return {
                "hypotheses": [{
                    "id": "child", "hypothesis": "Check a branch.", "rationale": "Need a child.",
                    "next_experiment": "Run the child check.", "falsification_condition": "It fails.",
                    "expected_evidence": "A child observation.",
                }, {
                    "id": "alternate", "hypothesis": "Check another branch.", "rationale": "Need a control.",
                    "next_experiment": "Run the alternate check.", "falsification_condition": "It fails.",
                    "expected_evidence": "An alternate observation.",
                }],
                "selected_hypothesis_id": "child", "artifact_text": {"root.txt": observation},
                "research_findings": [{
                    "claim_key": "mechanism:root", "statement": "Root source observation.",
                    "stance": "SUPPORTS", "kind": "OBSERVATION", "confidence": 0.5,
                    "evidence_refs": [f"artifact://sha256/{digest}"],
                }],
            }
        return {"next_experiment": "Run the child check.", "artifact_text": {"child.txt": "child ran"}}

    try:
        runtime.run_one(node_id="explore", visible_paths=["README.md"],
                        invoke=make_researcher_invoke(reply))
        child_id = runtime.idea_tree().fork("explore", candidate_ids=("child",))[0]
        child_run = runtime.run_one(node_id=child_id, visible_paths=["README.md"],
                                    invoke=make_researcher_invoke(reply))
        assert child_run["status"] == "EXPLORATION_COMPLETED"
        assert runtime.idea_tree()._nodes()[0][child_id]["payload"].get("portfolio_candidate_id") == "child"
        assert runtime.idea_tree()._nodes()[0][child_id]["payload"].get("parent_node_id") == "explore"
        assert runtime.idea_tree()._nodes()[0][child_id]["status"] == "COMPLETED"
        assert calls == 2
        child_job_id = child_run["job_id"]
        project = ResearchTree._projection

        def omit_child_source(tree, job):
            projection = project(tree, job)
            if job["job_id"] == child_job_id:
                return SimpleNamespace(evidence=[])
            return projection

        monkeypatch.setattr(ResearchTree, "_projection", omit_child_source)
        with pytest.raises(ResearchTreeError, match="completed child has no verified source record"):
            runtime.idea_tree().parent_decision("explore")
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='research_parent_decisions'"
        ).fetchone()[0] == 0
    finally:
        queue.close()
        graph.close()


def test_automatic_tree_policy_is_pinned_and_recovered(tmp_path):
    runtime, graph, queue = _runtime(tmp_path, max_agent_calls=4, role_calls_per_instance=4)
    observed = []

    def reply(public_input, **_pin):
        observed.append(public_input)
        if len(observed) == 1:
            return {"hypotheses": [
                {"id": "first", "hypothesis": "Try first.", "rationale": "Distinct path.",
                 "next_experiment": "Run first.", "falsification_condition": "Fails first.",
                 "expected_evidence": "First result."},
                {"id": "second", "hypothesis": "Try second.", "rationale": "Another path.",
                 "next_experiment": "Run second.", "falsification_condition": "Fails second.",
                 "expected_evidence": "Second result."}],
                "selected_hypothesis_id": "first", "artifact_text": {"root.txt": "evidence"}}
        return {"next_experiment": "Run further control.", "artifact_text": {"child.txt": "result"}}

    try:
        run = runtime.run_campaign(visible_paths=["README.md"], invoke=make_researcher_invoke(reply),
                                   max_iterations=1, idea_breadth=2, idea_max_depth=1)
        assert run["iterations_this_call"] == 1
        snapshot = graph.scheduling_snapshot()
        children = {node["node_id"] for node in snapshot["nodes"]
                    if node["payload"].get("parent_node_id") == "explore"}
        assert len(children) == 2
        assert runtime.idea_tree().policy() == (2, 1)
        roles = runtime.role_registry
        graph.close()
        queue.close()
        graph = GraphRepository.open(str(tmp_path / "campaign.sqlite3"))
        queue = DurableWorkerQueue(tmp_path / "registry.sqlite3")
        runtime = V2ResearchRuntime(graph=graph, queue=queue, campaign_id="campaign-test",
                                    state_root=tmp_path, role_registry=roles)
        with pytest.raises(ResearchTreeError, match="already pinned"):
            runtime.run_campaign(visible_paths=["README.md"], invoke=make_researcher_invoke(reply),
                                 max_iterations=1, idea_breadth=3, idea_max_depth=1)
        resumed = runtime.run_campaign(visible_paths=["README.md"], invoke=make_researcher_invoke(reply),
                                       max_iterations=1)
        assert resumed["completed"][0]["node_id"] in children
        assert len(graph.scheduling_snapshot()["nodes"]) == 3
        assert len(runtime.plan().candidates) == 1
    finally:
        queue.close()
        graph.close()


def test_automatic_tree_binds_registered_experiment_and_remembers_it_after_restart(tmp_path):
    from bananloop.v2_research_runtime import make_researcher_invoke as real_invoke

    runtime, graph, queue = _runtime(tmp_path, max_agent_calls=4, role_calls_per_instance=4)
    observed, executed = [], []
    catalog = tuple({"id": name, "description": f"Test {name}"} for name in ("first", "second", "third"))

    def reply(public_input, **_pin):
        observed.append(public_input)
        available = [item["id"] for item in public_input["registered_experiments"]]
        if len(observed) == 1:
            ids = available
            selected = "first"
        else:
            assert len(available) == 1
            ids = [available[0], available[0]]
            selected = "candidate0"
        hypotheses = []
        for index, experiment_id in enumerate(ids):
            item = {"id": experiment_id if len(observed) == 1 else f"candidate{index}",
                    "hypothesis": f"Check {experiment_id} option {index}.",
                    "rationale": "Public bounded comparison.",
                    "next_experiment": f"Run {experiment_id} option {index}.",
                    "falsification_condition": "The predicted observation is absent.",
                    "expected_evidence": "A bounded measured outcome.",
                    "experiment_id": experiment_id}
            if len(observed) > 1 and index == 0:
                memory = public_input["available_research_memory"][0]
                item["target_claim_key"] = memory["claim_key"]
                item["evidence_refs"] = [memory["evidence_ids"][0]]
            hypotheses.append(item)
        return {"hypotheses": hypotheses, "selected_hypothesis_id": selected,
                "artifact_text": {"observation.txt": "public observation"},
                "research_findings": [{"claim_key": "fixture:observation",
                    "statement": "An unverified observation.", "stance": "UNCERTAIN",
                    "kind": "OBSERVATION", "confidence": 0.1}]}

    def execute(experiment_id, _context):
        executed.append(experiment_id)
        return {"status": "COMPLETED", "summary": f"Measured {experiment_id}.",
                "stance": "SUPPORTS" if experiment_id == "second" else "REFUTES"}

    invoke = real_invoke(reply, experiment_executor=execute, experiment_catalog=catalog)
    try:
        runtime.run_campaign(visible_paths=["README.md"], invoke=invoke, max_iterations=1,
                             idea_breadth=2, idea_max_depth=2)
        assert executed == ["first"]
        children = [node for node in graph.scheduling_snapshot()["nodes"]
                    if node["payload"].get("parent_node_id") == "explore"]
        assert {node["payload"]["registered_experiment_id"] for node in children} == {"second", "third"}
        runtime.run_campaign(visible_paths=["README.md"], invoke=invoke, max_iterations=1)
        assert len(executed) == 2 and executed[1] in {"second", "third"}
        stop = graph.conn.execute("SELECT stop_json FROM research_branch_stops").fetchone()
        assert stop is not None and "INSUFFICIENT_DISTINCT_PORTFOLIO" in stop[0]
        assert len(runtime.plan().candidates) == 1
        evidence_before = runtime.idea_tree().child_evidence("explore")
        assert any(item["claim_key"] == "core_experiment." + executed[1] for item in evidence_before)
        roles = runtime.role_registry
        graph.close()
        queue.close()
        graph = GraphRepository.open(str(tmp_path / "campaign.sqlite3"))
        queue = DurableWorkerQueue(tmp_path / "registry.sqlite3")
        runtime = V2ResearchRuntime(graph=graph, queue=queue, campaign_id="campaign-test",
                                    state_root=tmp_path, role_registry=roles)
        assert runtime.idea_tree().child_evidence("explore") == evidence_before
        runtime.run_campaign(visible_paths=["README.md"], invoke=invoke, max_iterations=1)
        assert set(executed) == {"first", "second", "third"}
        assert any(item["evidence_id"] in str(observed[-1]["role_context"]) for item in evidence_before)
    finally:
        queue.close()
        graph.close()


def test_graph_fork_cli_uses_registered_campaign(tmp_path, monkeypatch, capsys):
    import json
    from bananloop.budget_ledger import BudgetLedger
    from bananloop.cli import parser
    from bananloop.contracts import ExplorationCampaignSpecV2
    from bananloop.registry import CampaignRegistry
    from test_exploration_adapter import _graph, _role_registry, _source_repo

    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "source"
    _source_repo(source)
    roles = _role_registry(calls_per_instance=3)
    spec = ExplorationCampaignSpecV2.model_validate({
        "schema_version": 2, "mode": "EXPLORATION", "goal": "CLI research tree",
        "source_repo": str(source), "base_commit": "HEAD",
        "autonomy": {"mode": "SUPERVISED", "scope_digest": "a" * 64,
                     "scope_version": 1, "capability_policy": {
                         "policy_version": 1, "tools": ["read_file", "list_files", "write_artifact", "commit_candidate"],
                         "read_paths": ["README.md"], "write_paths": ["**"], "backend": "LOCAL"}},
        "budget": {"max_agent_calls": 3}, "role_registry_digest": roles.digest(), "evaluation": None,
    })
    registry = CampaignRegistry(source)
    entry, state_root, _ = registry.reserve(spec.goal, "tree-cli")
    state_root.mkdir(parents=True, exist_ok=True)
    graph = _graph(state_root / "campaign.sqlite3", spec)
    ledger = BudgetLedger(registry.path)
    ledger.create_root(entry.campaign_id, {"agent_calls": 3})
    ledger.close()
    queue = registry.worker_queue()
    runtime = V2ResearchRuntime(graph=graph, queue=queue, campaign_id=entry.campaign_id,
                                state_root=state_root, role_registry=roles)

    def reply(_public_input, **_pin):
        return {"hypotheses": [
            {"id": name, "hypothesis": f"Test {name}.", "rationale": "Separate direction.",
             "next_experiment": f"Run {name}.", "falsification_condition": "Fails.",
             "expected_evidence": "Observation."} for name in ("one", "two")],
            "selected_hypothesis_id": "one", "artifact_text": {"root.txt": "evidence"}}
    try:
        runtime.run_one(node_id="explore", visible_paths=["README.md"],
                        invoke=make_researcher_invoke(reply))
        args = parser().parse_args(["graph", "fork", "--repo", str(source), "--campaign-id", entry.campaign_id,
                                    "--parent-node-id", "explore", "--candidate", "one", "--candidate", "two"])
        assert args.func(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["campaign_id"] == entry.campaign_id
        assert len(result["children"]) == 2
        assert set(result["children"]) == {item.node_id for item in runtime.plan().candidates}
        assert args.func(args) == 0
        assert json.loads(capsys.readouterr().out)["children"] == result["children"]
    finally:
        queue.close()
        graph.close()
