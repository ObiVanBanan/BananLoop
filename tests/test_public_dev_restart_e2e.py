"""Deterministic PUBLIC_DEV receipt → restart → next Researcher acceptance."""

import hashlib
import io
import json
import sqlite3
import subprocess
import zipfile

import pytest

pytestmark = pytest.mark.usefixtures("offline_lease_supervision")

from bananloop.budget_ledger import BudgetLedger
from bananloop.contracts import (
    AutonomyScopeV2, CapabilityPolicyV2, ExplorationCampaignSpecV2,
    FrozenEvaluatorRefV2, OptimizationCampaignSpecV2, OptimizationTaskV2,
    ParentCampaignRefV2, RuntimePaths,
)
from bananloop.evaluator_verification import (
    EvaluatorProtocolAuthority, EvaluatorProtocolV1, EvaluatorTierManifestV1,
    ProtocolVerifierOutputV1,
    make_verifier_receipt,
)
from bananloop.contracts import ProtocolCase, ProtocolManifest
from bananloop.graph_store import GraphRepository
from bananloop.migrations import create_v5_graph_schema
from bananloop.registry import CampaignRegistry
from bananloop.research_strategy import ResearchStrategy
from bananloop.roles import RoleDefinitionV1, RoleRegistryV1
from bananloop.research_tree import ResearchTree, ResearchTreeError
from bananloop.trusted_evaluator import TrustedEvaluatorRunner
from bananloop.v2_research_runtime import V2ResearchRuntime
from bananloop.worker_queue import DurableWorkerQueue
from test_evaluator_verification import _case_protocol_digest, build_full_optimization_runtime
from test_exploration_adapter import _role_registry, _source_repo
from test_v2_research_runtime import make_researcher_invoke


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _create_graph(state_root, spec, campaign_id):
    state_root.mkdir(parents=True, exist_ok=True)
    db_path = state_root / "campaign.sqlite3"
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,event_type TEXT NOT NULL,"
        "payload_json TEXT NOT NULL,created_at TEXT NOT NULL)"
    )
    conn.execute("BEGIN IMMEDIATE")
    create_v5_graph_schema(conn)
    conn.execute("PRAGMA user_version=5")
    conn.commit()
    conn.execute("CREATE TABLE campaigns(id INTEGER PRIMARY KEY,spec_json TEXT NOT NULL,spec_hash TEXT NOT NULL)")
    conn.execute("INSERT INTO campaigns VALUES(1,?,?)", (
        json.dumps(spec.model_dump(mode="json"), sort_keys=True), spec.approved_hash(),
    ))
    graph = GraphRepository(conn, campaign_id=campaign_id)
    return graph


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _create_local_public_dev_evaluation(*, registry, queue, parent_entry, parent_state,
                                        parent_spec, source_snapshot, candidate_snapshot,
                                        bundle_bytes, protocol_manifest, input_bytes,
                                        source_node, source_job, source_result, label,
                                        candidate_score):
    """Create and return one independently persisted PUBLIC_DEV child receipt."""
    from bananloop.evaluator_verification import MetricDiscoveryProposalV1, _digest

    bundle_digest = _sha(bundle_bytes)
    input_digest = _sha(input_bytes)
    manifest_bytes = json.dumps(
        protocol_manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    manifest_digest = _sha(manifest_bytes)
    protocol = EvaluatorProtocolV1(
        protocol_id="restart-public-dev", version=1, source_snapshot_id=source_snapshot,
        evaluator_bundle_sha256=bundle_digest, entrypoint=("python3", "{evaluator}/evaluate.py"),
        metric_id="quality", metric_field="quality", direction="MAXIMIZE", aggregation="MEAN",
        tiers=(EvaluatorTierManifestV1(tier="dev", manifest_sha256=manifest_digest, case_count=1),),
        repeatability_runs=1,
    )
    artifact = next(item for item in source_result["result"]["artifacts"]
                    if item["path"] == "research/hypothesis-portfolio.json")
    proposal_payload = {
        "schema_version": 1, "campaign_id": parent_entry.campaign_id,
        "spec_hash": parent_spec.approved_hash(), "source_snapshot_id": source_snapshot,
        "source_node_id": source_node, "source_job_id": source_job["job_id"],
        "source_fence": source_job["fence"], "source_request_hash": source_job["request_hash"],
        "source_output_digest": source_result["output_digest"], "source_event_cursor": 1,
        "proposer_role_id": "researcher",
        "proposer_role_instance_id": source_job["request"]["role_binding"]["role_instance_id"],
        "proposer_binding_digest": _sha(json.dumps(
            source_job["request"]["role_binding"], sort_keys=True, separators=(",", ":"),
        ).encode()),
        "protocol": protocol.model_dump(mode="json"),
        "evidence_refs": (f"artifact://sha256/{artifact['sha256']}",),
    }
    proposal = MetricDiscoveryProposalV1(proposal_digest=_digest(proposal_payload), **proposal_payload)
    review_checks = (
        "protocol_identity", "evaluator_bundle_review", "metric_contract", "tier_manifests",
        "frozen_case_scope", "no_hidden_data_dependency", "fair_comparison", "error_semantics",
    )
    review = ProtocolVerifierOutputV1(
        proposal_digest=proposal.proposal_digest, decision="APPROVE", checks=review_checks,
        rationale="Pinned deterministic local protocol fixture.",
    )
    # This protocol verifier receipt is the same offline approval fixture used
    # in the pre-existing public-DEV restart test. Candidate evaluator runs and
    # integration receipts below are produced by the real durable runtime.
    approval = make_verifier_receipt(
        proposal, verifier_job_id=f"protocol-review-{label}", verifier_fence=1,
        verifier_role_id="independent_verifier", verifier_role_instance_id="agent-" + "5" * 24,
        verifier_binding_digest="6" * 64, verifier_request_hash="7" * 64,
        verifier_output_digest="8" * 64, review_material_digest="9" * 64, output=review,
    )
    authority_conn = sqlite3.connect(parent_state / "campaign.sqlite3", isolation_level=None)
    try:
        parent_authority = EvaluatorProtocolAuthority(authority_conn)
        parent_authority._append_proposal(proposal)
        parent_authority._append_verified_receipt(approval)
        published_parent = parent_state / "rpdi05" / "published"
        published_parent.mkdir(parents=True, exist_ok=True)
        for digest, data in ((bundle_digest, bundle_bytes), (manifest_digest, manifest_bytes),
                             (input_digest, input_bytes)):
            (published_parent / digest).write_bytes(data)
        allocation_id = f"allocation-{label}"
        handoff = parent_authority.prepare_child_handoff(
            parent_campaign_id=parent_entry.campaign_id, parent_spec_hash=parent_spec.approved_hash(),
            allocation_id=allocation_id, protocol_id=protocol.protocol_id, version=protocol.version,
            protocol_digest=protocol.content_digest(), approval_digest=approval.approval_digest,
            published_artifact_root=published_parent,
        )
    finally:
        authority_conn.close()

    child_goal = f"Optimize the {label} research branch"
    child_entry, child_state, _ = registry.reserve(child_goal, label)
    budgets = registry.budget_ledger()
    try:
        budgets.create_root(child_entry.campaign_id, {
            "agent_calls": None, "model_tokens": None, "experiments": None,
            "attempts": None, "evaluator_calls": None,
        })
    finally:
        budgets.close()
    child_scope = AutonomyScopeV2(
        version=1, allowed_paths=("src/model.py",), max_child_depth=0, max_child_campaigns=0,
    )
    child_policy = CapabilityPolicyV2(
        tools=("read_file", "write_file", "commit_candidate"),
        read_paths=("README.md", "src/model.py"), write_paths=("src/model.py",), backend="LOCAL",
    )
    registry_graph = GraphRepository.open(
        str(parent_state / "campaign.sqlite3"), campaign_id=parent_entry.campaign_id,
    )
    source_tree = ResearchTree(
        graph=registry_graph,
        queue=queue, campaign_id=parent_entry.campaign_id, state_root=parent_state,
    )
    try:
        portfolio = source_tree._portfolio(source_result, source_job["job_id"])
    finally:
        registry_graph.close()
    selected_hypothesis_id = portfolio["core_selection"]["selected_hypothesis_id"]
    selected_hypothesis = next(
        item["hypothesis"] for item in portfolio["candidates"]
        if item["id"] == selected_hypothesis_id
    )
    task = OptimizationTaskV2(
        hypothesis_id=selected_hypothesis_id, hypothesis=selected_hypothesis,
        source_campaign_id=parent_entry.campaign_id, source_node_id=source_node,
        source_job_id=source_job["job_id"], source_snapshot_id=source_snapshot,
        source_artifact_sha256=artifact["sha256"],
        evidence_refs=(f"artifact://sha256/{artifact['sha256']}",),
    )
    child_role = RoleDefinitionV1(
        role_id="integration_verifier", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="test-pin", prompt_digest="d" * 64,
        capability_policy=CapabilityPolicyV2(
            tools=(), read_paths=(), write_paths=(), backend="ISOLATED", network_access=False,
        ), context_fields=("campaign_goal", "public_task"), priority=1,
        min_instances=1, max_instances=1, calls_per_instance=1, tokens_per_instance=100,
    )
    child_roles = RoleRegistryV1(registry_id=f"{label}-roles", version=1, roles=(child_role,))
    child_spec = OptimizationCampaignSpecV2.model_validate({
        "schema_version": 2, "mode": "OPTIMIZATION", "goal": child_goal,
        "source_repo": str(parent_spec.source_repo), "base_commit": source_snapshot,
        "autonomy": {
            "mode": "FULL_AUTO", "scope_digest": child_scope.content_digest(),
            "scope_version": child_scope.version, "scope": child_scope.model_dump(mode="json"),
            "capability_policy": child_policy.model_dump(mode="json"),
        },
        "budget": {
            "deadline_seconds": 3600, "max_experiments": None, "max_attempts": None,
            "max_agent_calls": None, "max_evaluator_calls": None, "max_model_tokens": None,
            "max_evaluation_units": None, "plateau_experiments": None,
            "model_token_reserve": None,
        },
        "time_only": True, "role_registry_digest": child_roles.digest(),
        "evaluator_fixture_digest": bundle_digest,
        "evaluation": {
            "protocol_id": protocol.protocol_id, "version": protocol.version,
            "content_sha256": protocol.content_digest(), "approval_digest": approval.approval_digest,
        },
        "optimization_task": task.model_dump(mode="json"),
        "benchmark_integration_tier": "dev",
        "parent": {
            "parent_campaign_id": parent_entry.campaign_id, "allocation_id": allocation_id,
            "parent_spec_hash": parent_spec.approved_hash(),
            "pivot_proposal_id": "pivot-" + "a" * 24,
            "pivot_proposal_digest": "b" * 64, "pivot_decision_id": f"decision-{label}",
            "protocol_handoff_digest": handoff["handoff_digest"],
        },
    })
    child_graph = _create_graph(child_state, child_spec, child_entry.campaign_id)
    EvaluatorProtocolAuthority(child_graph.conn).install_child_handoff(
        handoff, child_campaign_id=child_entry.campaign_id, child_spec=child_spec,
    )
    published = child_state / "rpdi05" / "published"
    published.mkdir(parents=True, exist_ok=True)
    for digest, data in ((bundle_digest, bundle_bytes), (manifest_digest, manifest_bytes),
                         (input_digest, input_bytes)):
        (published / digest).write_bytes(data)

    class LocalRunner(TrustedEvaluatorRunner):
        backend_id = "trusted-local"
        protocol_hash = protocol_manifest.protocol_sha256

        def __init__(self):
            super().__init__(bwrap_binary="not-used-in-test")

        def _sandbox_available(self):
            return True

        def _execute_isolated(self, argv, *, readonly, output, candidate_snapshot_id, tier, timeout):
            case_items = json.loads((readonly / "tier" / "input-map.json").read_text())
            score = 0.6 if candidate_snapshot_id == source_snapshot else candidate_score
            return json.dumps({
                "status": "ok", "metrics": {"quality": score},
                "protocol_sha256": self.protocol_hash,
                "cases": [{key: item[key] for key in ("case_id", "repetition", "input_sha256")}
                          for item in case_items], "diagnostics": {},
            })

    evaluator_roles = type(child_roles)(registry_id=child_roles.registry_id,
                                        version=child_roles.version, roles=child_roles.roles)
    coordinator, trusted, executor = build_full_optimization_runtime(
        graph=child_graph, queue=queue, campaign_id=child_entry.campaign_id,
        state_root=child_state, source_snapshot_id=source_snapshot,
        candidate_snapshot_id=candidate_snapshot, protocol=protocol,
        manifest=protocol_manifest, registry=evaluator_roles, runner=LocalRunner(),
    )
    child_graph.mutate({
        "command_id": "add-child-candidate", "idempotency_key": "add-child-candidate",
        "expected_graph_revision": 0,
        "changes": [{"type": "AddNode", "node_id": "candidate", "phase": "OPTIMIZATION",
                     "payload": {"source_snapshot_id": source_snapshot,
                                 "candidate_snapshot_id": candidate_snapshot}}],
    })
    child_graph.mutate({
        "command_id": "ready-child-candidate", "idempotency_key": "ready-child-candidate",
        "expected_graph_revision": 1,
        "changes": [{"type": "TransitionNodeStatus", "node_id": "candidate",
                     "expected_node_revision": 0, "expected_status": "PENDING", "to_status": "READY",
                     "guard": "SCHEDULER_READY", "actor": "CORE"}],
    })
    baseline_jobs = trusted.enqueue_repeatability(candidate_snapshot_id=source_snapshot, tier="dev")
    for job_id in baseline_jobs:
        trusted.run_one(job_id, worker_id=f"baseline-{label}")
    baseline = trusted.finalize_repeatability(baseline_jobs)
    candidate_receipt = coordinator.evaluate_candidate(node_id="candidate", worker_id=f"core-{label}")
    node = next(item for item in child_graph.scheduling_snapshot()["nodes"] if item["node_id"] == "candidate")
    child_graph.mutate({
        "command_id": "ready-child-verification", "idempotency_key": "ready-child-verification",
        "expected_graph_revision": child_graph.graph_revision(),
        "changes": [{"type": "TransitionNodeStatus", "node_id": "candidate",
                     "expected_node_revision": int(node["revision"]), "expected_status": "PENDING",
                     "to_status": "READY", "guard": "SCHEDULER_READY", "actor": "CORE"}],
    })
    integration_receipt = coordinator.verify_candidate(
        node_id="candidate", baseline_run_receipt_digest=baseline.receipt_digest,
        executor=executor, worker_id=f"integration-{label}",
    )
    assert child_spec.benchmark_integration_tier == "dev"
    return child_entry, child_graph, baseline, candidate_receipt, integration_receipt


def _create_e2e_parent(tmp_path, *, label):
    repo = tmp_path / "repo"
    _source_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "model.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "src/model.py")
    _git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "source")
    source_snapshot = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "model.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/model.py")
    _git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "candidate")
    candidate_snapshot = _git(repo, "rev-parse", "HEAD")
    base_roles = _role_registry(calls_per_instance=None, tokens_per_instance=None)
    researcher_role = base_roles.roles[0].model_copy(update={
        "capability_policy": base_roles.roles[0].capability_policy.model_copy(update={
            "read_paths": ("README.md", "src/model.py"),
        }),
    })
    roles = type(base_roles)(registry_id=f"{label}-researcher", version=base_roles.version,
                             roles=(researcher_role,))
    scope = AutonomyScopeV2(
        version=1, allowed_paths=("src",), max_child_depth=2, max_child_campaigns=4,
    )
    parent_policy = CapabilityPolicyV2(
        tools=("read_file", "list_files", "write_artifact", "write_file", "commit_candidate"),
        read_paths=("README.md", "src/model.py"), write_paths=("**",), backend="LOCAL",
    )
    bundle_io = io.BytesIO()
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "print('{}')\n")
    bundle_bytes = bundle_io.getvalue()
    fixture_digest = _sha(bundle_bytes)
    parent_spec = ExplorationCampaignSpecV2.model_validate({
        "schema_version": 2, "mode": "EXPLORATION", "goal": f"Test {label} research receipts",
        "source_repo": str(repo), "base_commit": source_snapshot,
        "autonomy": {
            "mode": "FULL_AUTO", "scope_digest": scope.content_digest(),
            "scope_version": scope.version, "scope": scope.model_dump(mode="json"),
            "capability_policy": parent_policy.model_dump(mode="json"),
        },
        "budget": {
            "deadline_seconds": 3600, "max_experiments": None, "max_attempts": None,
            "max_agent_calls": None, "max_evaluator_calls": None, "max_model_tokens": None,
            "max_evaluation_units": None, "plateau_experiments": None, "model_token_reserve": None,
        },
        "time_only": True, "role_registry_digest": roles.digest(),
        "evaluator_fixture_digest": fixture_digest, "evaluation": None,
    })
    registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, tmp_path / "runtime"))
    parent_entry, parent_state, _ = registry.reserve(parent_spec.goal, f"{label}-parent")
    graph = _create_graph(parent_state, parent_spec, parent_entry.campaign_id)
    graph.mutate({
        "command_id": "add-root-research", "idempotency_key": "add-root-research",
        "expected_graph_revision": 0,
        "changes": [{"type": "AddNode", "node_id": "research-root", "phase": "EXPLORATION"}],
    })
    budgets = registry.budget_ledger()
    try:
        budgets.create_root(parent_entry.campaign_id, {
            "agent_calls": None, "model_tokens": None, "experiments": None,
            "attempts": None, "evaluator_calls": None,
        })
    finally:
        budgets.close()
    queue = registry.worker_queue()
    # The protocol manifest is content-addressed from one frozen case; every
    # child campaign reuses this exact protocol so their metrics are comparable.
    input_bytes = b'{"input":"public dev case"}'
    input_digest = _sha(input_bytes)
    provisional = EvaluatorProtocolV1(
        protocol_id="restart-public-dev", version=1, source_snapshot_id=source_snapshot,
        evaluator_bundle_sha256=fixture_digest, entrypoint=("python3", "{evaluator}/evaluate.py"),
        metric_id="quality", metric_field="quality", direction="MAXIMIZE", aggregation="MEAN",
        tiers=(EvaluatorTierManifestV1(tier="dev", manifest_sha256="0" * 64, case_count=1),),
        repeatability_runs=1,
    )
    protocol_manifest = ProtocolManifest(
        protocol_sha256=_case_protocol_digest(provisional),
        cases=(ProtocolCase(case_id="public-case", repetition=0, input_sha256=input_digest),),
    )
    return {
        "repo": repo, "registry": registry, "parent_entry": parent_entry,
        "parent_state": parent_state, "parent_spec": parent_spec, "graph": graph,
        "queue": queue, "roles": roles, "source_snapshot": source_snapshot,
        "candidate_snapshot": candidate_snapshot, "bundle_bytes": bundle_bytes,
        "protocol_manifest": protocol_manifest, "input_bytes": input_bytes,
    }


def _complete_conflicting_branches(context):
    runtime = V2ResearchRuntime(
        graph=context["graph"], queue=context["queue"],
        campaign_id=context["parent_entry"].campaign_id,
        state_root=context["parent_state"], role_registry=context["roles"],
    )
    root = runtime.run_one(
        node_id="research-root", visible_paths=("README.md", "src/model.py"),
        invoke=make_researcher_invoke(lambda *_args, **_kwargs: {
            "hypotheses": [
                {"id": "supports", "hypothesis": "Mechanism supports the measured effect.",
                 "rationale": "Test the control.", "next_experiment": "run supporting control",
                 "falsification_condition": "No effect.", "expected_evidence": "Public score."},
                {"id": "refutes", "hypothesis": "Mechanism does not support the measured effect.",
                 "rationale": "Test the alternative.", "next_experiment": "run refuting control",
                 "falsification_condition": "Effect persists.", "expected_evidence": "Public score."},
            ], "selected_hypothesis_id": "supports", "artifact_text": {"root.txt": "public evidence"},
        }),
    )
    tree = runtime.idea_tree()
    branches = tree.fork("research-root", candidate_ids=("supports", "refutes"))
    source_records = {
        "research-root": (context["queue"].get_job(root["job_id"]),
                          context["queue"].get_result(root["job_id"])),
    }
    for branch, stance in zip(branches, ("SUPPORTS", "REFUTES")):
        result = runtime.run_one(
            node_id=branch, visible_paths=("README.md", "src/model.py"),
            invoke=make_researcher_invoke(lambda *_args, _stance=stance, **_kwargs: {
                "next_experiment": f"repeat {stance.lower()} test",
                "artifact_text": {f"{stance.lower()}.txt": f"{stance.lower()} public evidence"},
                "research_findings": [{"claim_key": "mechanism:effect",
                                       "statement": "Controlled public DEV branch finding.",
                                       "stance": _stance, "kind": "CAUSAL_INFERENCE", "confidence": 0.4}],
            }),
        )
        source_records[branch] = (context["queue"].get_job(result["job_id"]),
                                  context["queue"].get_result(result["job_id"]))
    assert root["status"] == "EXPLORATION_COMPLETED"
    return runtime, branches, source_records


def test_two_independent_public_dev_receipts_arbitrate_conflict_after_restart(tmp_path):
    context = _create_e2e_parent(tmp_path, label="conflict")
    runtime, branches, sources = _complete_conflicting_branches(context)
    children = []
    try:
        evaluations = {}
        # One real durable evaluator receipt must record a measured regression,
        # while the sibling records a measured improvement. This exercises the
        # success+failure memory contract without promoting either result to a
        # causal claim.
        for branch, score in zip(branches, (0.5, 0.9)):
            source_job, source_result = sources[branch]
            child, child_graph, baseline, candidate, integration = _create_local_public_dev_evaluation(
                registry=context["registry"], queue=context["queue"],
                parent_entry=context["parent_entry"], parent_state=context["parent_state"],
                parent_spec=context["parent_spec"], source_snapshot=context["source_snapshot"],
                candidate_snapshot=context["candidate_snapshot"], bundle_bytes=context["bundle_bytes"],
                protocol_manifest=context["protocol_manifest"], input_bytes=context["input_bytes"],
                source_node=branch, source_job=source_job, source_result=source_result,
                label=f"conflict-{branch}", candidate_score=score,
            )
            children.append(child_graph)
            assert baseline.tier == candidate.tier == "dev"
            assert integration.decision == ("FAIL" if score < 0.6 else "PASS")
            evaluations[branch] = (child.campaign_id, integration.receipt_digest)

        tree = runtime.idea_tree()
        assert {item["stance"] for item in tree.child_evidence("research-root")} == {"SUPPORTS", "REFUTES"}
        for branch, (child_id, receipt) in evaluations.items():
            imported = tree.record_evaluation(branch, child_id, receipt)
            assert imported["classification"] == "PUBLIC_DEV"
            assert imported["verifier_receipt_digest"] == receipt
        before = tree.parent_decision("research-root")
        arbitration = before["evaluator_arbitration"]
        assert before["action"] == "INVESTIGATE_CONFLICT"
        assert arbitration["status"] == "COMPARABLE"
        assert arbitration["winner_node_id"] == branches[1]
        assert arbitration["claim_resolution"] == "NONE"
        assert {item["candidate_metric"] for item in arbitration["evidence"]} == {0.5, 0.9}
        assert {item["decision"] for item in before["verified_dev_evaluations"]} == {"PASS", "FAIL"}
        assert len({item["verifier_receipt_digest"] for item in arbitration["evidence"]}) == 2

        with pytest.raises(ResearchTreeError):
            tree.record_evaluation(branches[0], evaluations[branches[1]][0], evaluations[branches[1]][1])
        with pytest.raises(ResearchTreeError):
            tree.record_evaluation(branches[0], evaluations[branches[0]][0], "0" * 64)
        count = context["graph"].conn.execute(
            "SELECT COUNT(*) FROM research_verified_evaluations"
        ).fetchone()[0]
        context["graph"].close()
        context["queue"].close()
        for child_graph in children:
            child_graph.close()
        children.clear()

        graph = GraphRepository.open(str(context["parent_state"] / "campaign.sqlite3"),
                                     campaign_id=context["parent_entry"].campaign_id)
        queue = context["registry"].worker_queue(recover=True)
        try:
            runtime = V2ResearchRuntime(
                graph=graph, queue=queue, campaign_id=context["parent_entry"].campaign_id,
                state_root=context["parent_state"], role_registry=context["roles"],
            )
            tree = runtime.idea_tree()
            for branch, (child_id, receipt) in evaluations.items():
                assert tree.record_evaluation(branch, child_id, receipt) == next(
                    item for item in before["verified_dev_evaluations"]
                    if item["optimization_campaign_id"] == child_id
                )
            assert graph.conn.execute(
                "SELECT COUNT(*) FROM research_verified_evaluations"
            ).fetchone()[0] == count
            after = tree.parent_decision("research-root")
            assert after == before
            assert after["evaluator_arbitration"] == arbitration

            grandchildren = tree.fork(branches[0], candidate_ids=("memory_followup", "independent_alternative"))
            observed = []
            continued = runtime.run_one(
                node_id=grandchildren[0], visible_paths=("README.md", "src/model.py"),
                invoke=make_researcher_invoke(lambda public_input, **_kwargs: (
                    observed.append(public_input) or {"next_experiment": "continue the public control"}
                )),
            )
            assert continued["status"] == "EXPLORATION_COMPLETED"
            summary = observed[0]["role_context"]["dev_summary"]
            assert "Public DEV evaluator arbitration: status=COMPARABLE" in summary
            assert "winner_branch=" + branches[1] in summary
            assert all(receipt in summary for _, receipt in evaluations.values())
            assert "claim_resolution=NONE" in summary
            assert "decision=PASS" in summary and "decision=FAIL" in summary
            for record in before["evidence"]:
                assert record["evidence_id"] in str(observed[0]["available_research_memory"])
        finally:
            queue.close()
            graph.close()
    finally:
        context["queue"].close()
        context["graph"].close()
        for child_graph in children:
            child_graph.close()


@pytest.mark.parametrize(("branch_score", "expect_stagnation"), [(0.82, True), (1.0, False)])
def test_real_public_dev_receipts_drive_stagnation_probe_through_runtime_restart(
        tmp_path, branch_score, expect_stagnation):
    context = _create_e2e_parent(tmp_path, label=f"stagnation-{branch_score}")
    runtime, branches, sources = _complete_conflicting_branches(context)
    child_graphs = []
    try:
        tree = runtime.idea_tree()
        tree.policy(breadth=2, max_depth=2)
        strategy = ResearchStrategy(tree)
        strategy.policy(patience=1, min_improvement=0.1, probe_limit=1)
        grandchildren = {
            branch: tree.fork(branch, candidate_ids=("memory_followup", "independent_alternative"))
            for branch in branches
        }
        scores = {"research-root": 0.8, branches[0]: branch_score}
        links = {}
        for node in ("research-root", branches[0]):
            source_job, source_result = sources[node]
            child, child_graph, baseline, candidate, integration = _create_local_public_dev_evaluation(
                registry=context["registry"], queue=context["queue"],
                parent_entry=context["parent_entry"], parent_state=context["parent_state"],
                parent_spec=context["parent_spec"], source_snapshot=context["source_snapshot"],
                candidate_snapshot=context["candidate_snapshot"], bundle_bytes=context["bundle_bytes"],
                protocol_manifest=context["protocol_manifest"], input_bytes=context["input_bytes"],
                source_node=node, source_job=source_job, source_result=source_result,
                label=f"strategy-{branch_score}-{node}", candidate_score=scores[node],
            )
            child_graphs.append(child_graph)
            assert baseline.tier == candidate.tier == "dev"
            assert integration.decision == "PASS"
            imported = tree.record_evaluation(node, child.campaign_id, integration.receipt_digest)
            links[node] = (child.campaign_id, integration.receipt_digest, imported["digest"])

        before_jobs = context["queue"].conn.execute(
            "SELECT COUNT(*) FROM worker_jobs"
        ).fetchone()[0]
        planned = runtime.plan()
        available = {item.node_id for item in planned.candidates}
        stagnant_descendants = set(grandchildren[branches[0]])
        progressing_sibling = set(grandchildren[branches[1]])
        if expect_stagnation:
            assert not (available & stagnant_descendants)
            assert available & progressing_sibling
            row = context["graph"].conn.execute(
                "SELECT event_json,probe_ran FROM research_strategy_events"
            ).fetchone()
            assert row is not None and row[1] == 1
            import json
            event = json.loads(row[0])
            assert event["reason"] == "VERIFIED_DEV_NO_PROGRESS"
            assert event["probe"]["name"] == "VERIFY_DEV_STAGNATION"
            assert event["probe"]["status"] == "COMPLETED"
            assert event["scores"] == [0.8, branch_score]
            assert event["evidence"] == [links["research-root"][2], links[branches[0]][2]]
            assert event["strategy"] == "CONTINUE_ELIGIBLE_SIBLINGS"
            assert event["automatic_pivot"] is False
        else:
            assert available & stagnant_descendants
            assert available & progressing_sibling
            assert context["graph"].conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_strategy_events'"
            ).fetchone() is None
        with pytest.raises(ResearchTreeError):
            tree.record_evaluation(branches[0], links[branches[0]][0], "0" * 64)

        context["graph"].close()
        context["queue"].close()
        for child_graph in child_graphs:
            child_graph.close()
        child_graphs.clear()
        graph = GraphRepository.open(str(context["parent_state"] / "campaign.sqlite3"),
                                     campaign_id=context["parent_entry"].campaign_id)
        queue = context["registry"].worker_queue(recover=True)
        try:
            resumed = V2ResearchRuntime(
                graph=graph, queue=queue, campaign_id=context["parent_entry"].campaign_id,
                state_root=context["parent_state"], role_registry=context["roles"],
            )
            for node, (child_id, receipt, _) in links.items():
                resumed.idea_tree().record_evaluation(node, child_id, receipt)
            assert queue.conn.execute("SELECT COUNT(*) FROM worker_jobs").fetchone()[0] == before_jobs
            after_plan = resumed.plan()
            after_available = {item.node_id for item in after_plan.candidates}
            if expect_stagnation:
                assert not (after_available & stagnant_descendants)
                assert after_available & progressing_sibling
                row = graph.conn.execute(
                    "SELECT event_json,probe_ran FROM research_strategy_events"
                ).fetchone()
                assert row is not None and row[1] == 1
                assert json.loads(row[0])["evidence"] == [
                    links["research-root"][2], links[branches[0]][2],
                ]
                assert graph.conn.execute(
                    "SELECT COUNT(*) FROM research_strategy_events"
                ).fetchone()[0] == 1
            else:
                assert after_available & stagnant_descendants
                assert after_available & progressing_sibling
                assert graph.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_strategy_events'"
                ).fetchone() is None
        finally:
            queue.close()
            graph.close()
    finally:
        context["queue"].close()
        context["graph"].close()
        for child_graph in child_graphs:
            child_graph.close()


def test_public_dev_receipt_reaches_next_researcher_after_full_auto_time_only_restart(tmp_path):
    repo = tmp_path / "repo"
    _source_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "model.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "src/model.py")
    _git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "source")
    source_snapshot = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "model.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/model.py")
    _git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "candidate")
    candidate_snapshot = _git(repo, "rev-parse", "HEAD")

    base_roles = _role_registry(calls_per_instance=None, tokens_per_instance=None)
    researcher_role = base_roles.roles[0].model_copy(update={
        "capability_policy": base_roles.roles[0].capability_policy.model_copy(update={
            "read_paths": ("README.md", "src/model.py"),
        }),
    })
    roles = type(base_roles)(registry_id=base_roles.registry_id, version=base_roles.version,
                             roles=(researcher_role,))
    scope = AutonomyScopeV2(
        version=1, allowed_paths=("src",), max_child_depth=1, max_child_campaigns=1,
    )
    parent_policy = CapabilityPolicyV2(
        tools=("read_file", "list_files", "write_artifact", "write_file", "commit_candidate"),
        read_paths=("README.md", "src/model.py"), write_paths=("**",), backend="LOCAL",
    )
    bundle_io = io.BytesIO()
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "print('{}')\n")
    bundle_bytes = bundle_io.getvalue()
    bundle_digest = _sha(bundle_bytes)
    fixture_digest = bundle_digest
    parent_spec = ExplorationCampaignSpecV2.model_validate({
        "schema_version": 2, "mode": "EXPLORATION",
        "goal": "Test restart propagation of a public DEV result",
        "source_repo": str(repo), "base_commit": source_snapshot,
        "autonomy": {
            "mode": "FULL_AUTO", "scope_digest": scope.content_digest(),
            "scope_version": scope.version, "scope": scope.model_dump(mode="json"),
            "capability_policy": parent_policy.model_dump(mode="json"),
        },
        "budget": {
            "deadline_seconds": 3600, "max_experiments": None, "max_attempts": None,
            "max_agent_calls": None, "max_evaluator_calls": None, "max_model_tokens": None,
            "max_evaluation_units": None, "plateau_experiments": None,
            "model_token_reserve": None,
        },
        "time_only": True, "role_registry_digest": roles.digest(),
        "evaluator_fixture_digest": fixture_digest, "evaluation": None,
    })
    registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, tmp_path / "runtime"))
    parent_entry, parent_state, _ = registry.reserve(parent_spec.goal, "public-dev-parent")
    parent_graph = _create_graph(parent_state, parent_spec, parent_entry.campaign_id)
    parent_graph.mutate({
        "command_id": "add-root-research", "idempotency_key": "add-root-research",
        "expected_graph_revision": 0,
        "changes": [{"type": "AddNode", "node_id": "research-root", "phase": "EXPLORATION"}],
    })
    ledger = registry.budget_ledger()
    try:
        ledger.create_root(parent_entry.campaign_id, {
            "agent_calls": None, "model_tokens": None, "experiments": None,
            "attempts": None, "evaluator_calls": None,
        })
    finally:
        ledger.close()
    queue = registry.worker_queue()
    state_root = parent_state
    child_graph = None
    try:
        observed = []

        def initial_researcher(public_input, **_pin):
            observed.append(public_input)
            return {
                "hypotheses": [
                    {"id": "matched-control", "hypothesis": "Check the public result with a control.",
                     "rationale": "The first branch needs a direct control.",
                     "next_experiment": "run a matched public control", "falsification_condition": "No change.",
                     "expected_evidence": "A public controlled result."},
                    {"id": "alternate", "hypothesis": "Check an alternate public condition.",
                     "rationale": "A separate branch tests another possibility.",
                     "next_experiment": "test an alternate public condition", "falsification_condition": "No change.",
                     "expected_evidence": "An alternate public result."},
                ],
                "selected_hypothesis_id": "matched-control",
                "artifact_text": {"observation.txt": "public source observation"},
            }

        runtime = V2ResearchRuntime(
            graph=parent_graph, queue=queue, campaign_id=parent_entry.campaign_id,
            state_root=state_root, role_registry=roles,
        )
        completed = runtime.run_one(
            node_id="research-root", visible_paths=("README.md", "src/model.py"),
            invoke=make_researcher_invoke(initial_researcher),
        )
        assert completed["status"] == "EXPLORATION_COMPLETED"
        source_job = queue.get_job(completed["job_id"])
        source_result = queue.get_result(completed["job_id"])
        portfolio_artifact = next(
            item for item in source_result["result"]["artifacts"]
            if item["path"] == "research/hypothesis-portfolio.json"
        )
        portfolio_digest = portfolio_artifact["sha256"]
        tree = ResearchTree(
            graph=parent_graph, queue=queue, campaign_id=parent_entry.campaign_id,
            state_root=state_root,
        )
        branches = tree.fork("research-root", candidate_ids=("matched-control", "alternate"))
        branch_run = runtime.run_one(
            node_id=branches[0], visible_paths=("README.md", "src/model.py"),
            invoke=make_researcher_invoke(initial_researcher),
        )
        assert branch_run["status"] == "EXPLORATION_COMPLETED"
        source_node = branches[0]
        source_job = queue.get_job(branch_run["job_id"])
        source_result = queue.get_result(branch_run["job_id"])
        portfolio_artifact = next(
            item for item in source_result["result"]["artifacts"]
            if item["path"] == "research/hypothesis-portfolio.json"
        )
        portfolio_digest = portfolio_artifact["sha256"]

        # A DEV-only frozen protocol is approved in the parent and handed off
        # using the same evaluator authority methods consumed by the child.
        input_bytes = b'{"input":"public dev case"}'
        input_digest = _sha(input_bytes)
        provisional = EvaluatorProtocolV1(
            protocol_id="restart-public-dev", version=1, source_snapshot_id=source_snapshot,
            evaluator_bundle_sha256=bundle_digest, entrypoint=("python3", "{evaluator}/evaluate.py"),
            metric_id="quality", metric_field="quality", direction="MAXIMIZE", aggregation="MEAN",
            tiers=(EvaluatorTierManifestV1(tier="dev", manifest_sha256="0" * 64, case_count=1),),
            repeatability_runs=1,
        )
        protocol_manifest = ProtocolManifest(
            protocol_sha256=_case_protocol_digest(provisional),
            cases=(ProtocolCase(case_id="public-case", repetition=0, input_sha256=input_digest),),
        )
        manifest_bytes = json.dumps(
            protocol_manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
        ).encode()
        manifest_digest = _sha(manifest_bytes)
        protocol = provisional.model_copy(update={
            "tiers": (EvaluatorTierManifestV1(tier="dev", manifest_sha256=manifest_digest, case_count=1),),
        })
        proposal_payload = {
            "schema_version": 1, "campaign_id": parent_entry.campaign_id,
            "spec_hash": parent_spec.approved_hash(), "source_snapshot_id": source_snapshot,
            "source_node_id": source_node, "source_job_id": source_job["job_id"],
            "source_fence": source_job["fence"], "source_request_hash": source_job["request_hash"],
            "source_output_digest": source_result["output_digest"], "source_event_cursor": 1,
            "proposer_role_id": "researcher",
            "proposer_role_instance_id": source_job["request"]["role_binding"]["role_instance_id"],
            "proposer_binding_digest": _sha(json.dumps(
                source_job["request"]["role_binding"], sort_keys=True, separators=(",", ":"),
            ).encode()),
            "protocol": protocol.model_dump(mode="json"),
            "evidence_refs": (f"artifact://sha256/{portfolio_digest}",),
        }
        from bananloop.evaluator_verification import MetricDiscoveryProposalV1, _digest
        proposal = MetricDiscoveryProposalV1(proposal_digest=_digest(proposal_payload), **proposal_payload)
        reviewer_checks = (
            "protocol_identity", "evaluator_bundle_review", "metric_contract", "tier_manifests",
            "frozen_case_scope", "no_hidden_data_dependency", "fair_comparison", "error_semantics",
        )
        review = ProtocolVerifierOutputV1(
            proposal_digest=proposal.proposal_digest, decision="APPROVE", checks=reviewer_checks,
            rationale="Pinned deterministic local protocol fixture.",
        )
        approval = make_verifier_receipt(
            proposal, verifier_job_id="local-protocol-review", verifier_fence=1,
            verifier_role_id="independent_verifier", verifier_role_instance_id="agent-" + "5" * 24,
            verifier_binding_digest="6" * 64, verifier_request_hash="7" * 64,
            verifier_output_digest="8" * 64, review_material_digest="9" * 64, output=review,
        )
        parent_authority = EvaluatorProtocolAuthority(parent_graph.conn)
        parent_authority._append_proposal(proposal)
        parent_authority._append_verified_receipt(approval)
        allocation_id = "allocation-public-dev-child"

        child_goal = "Optimize the Researcher-selected public control hypothesis"
        child_entry, child_state, _ = registry.reserve(child_goal, "public-dev-child")
        ledger = registry.budget_ledger()
        try:
            ledger.create_root(child_entry.campaign_id, {
                "agent_calls": None, "model_tokens": None, "experiments": None,
                "attempts": None, "evaluator_calls": None,
            })
        finally:
            ledger.close()
        published_parent = state_root / "rpdi05" / "published"
        published_parent.mkdir(parents=True, exist_ok=True)
        (published_parent / bundle_digest).write_bytes(bundle_bytes)
        (published_parent / manifest_digest).write_bytes(manifest_bytes)
        (published_parent / input_digest).write_bytes(input_bytes)
        handoff = parent_authority.prepare_child_handoff(
            parent_campaign_id=parent_entry.campaign_id,
            parent_spec_hash=parent_spec.approved_hash(), allocation_id=allocation_id,
            protocol_id=protocol.protocol_id, version=protocol.version,
            protocol_digest=protocol.content_digest(), approval_digest=approval.approval_digest,
            published_artifact_root=published_parent,
        )
        child_scope = AutonomyScopeV2(
            version=1, allowed_paths=("src/model.py",), max_child_depth=0, max_child_campaigns=0,
        )
        child_policy = CapabilityPolicyV2(
            tools=("read_file", "write_file", "commit_candidate"),
            read_paths=("README.md", "src/model.py"), write_paths=("src/model.py",), backend="LOCAL",
        )
        task = OptimizationTaskV2(
            hypothesis_id="matched-control", hypothesis="Check the public result with a control.",
            source_campaign_id=parent_entry.campaign_id, source_node_id=source_node,
            source_job_id=source_job["job_id"], source_snapshot_id=source_snapshot,
            source_artifact_sha256=portfolio_digest,
            evidence_refs=(f"artifact://sha256/{portfolio_digest}",),
        )
        child_role = RoleDefinitionV1(
            role_id="integration_verifier", adapter="codex", provider="openai",
            model="gpt-6-luna", model_version="test-pin", prompt_digest="d" * 64,
            capability_policy=CapabilityPolicyV2(
                tools=(), read_paths=(), write_paths=(), backend="ISOLATED", network_access=False,
            ),
            context_fields=("campaign_goal", "public_task"), priority=1,
            min_instances=1, max_instances=1, calls_per_instance=1, tokens_per_instance=100,
        )
        child_roles = RoleRegistryV1(
            registry_id="public-dev-child-roles", version=1, roles=(child_role,),
        )
        child_spec = OptimizationCampaignSpecV2.model_validate({
            "schema_version": 2, "mode": "OPTIMIZATION", "goal": child_goal,
            "source_repo": str(repo), "base_commit": source_snapshot,
            "autonomy": {
                "mode": "FULL_AUTO", "scope_digest": child_scope.content_digest(),
                "scope_version": child_scope.version, "scope": child_scope.model_dump(mode="json"),
                "capability_policy": child_policy.model_dump(mode="json"),
            },
            "budget": {
                "deadline_seconds": 3600, "max_experiments": None, "max_attempts": None,
                "max_agent_calls": None, "max_evaluator_calls": None, "max_model_tokens": None,
                "max_evaluation_units": None, "plateau_experiments": None,
                "model_token_reserve": None,
            },
            "time_only": True, "role_registry_digest": child_roles.digest(),
            "evaluator_fixture_digest": fixture_digest,
            "evaluation": {
                "protocol_id": protocol.protocol_id, "version": protocol.version,
                "content_sha256": protocol.content_digest(), "approval_digest": approval.approval_digest,
            },
            "optimization_task": task.model_dump(mode="json"),
            "benchmark_integration_tier": "dev",
            "parent": {
                "parent_campaign_id": parent_entry.campaign_id, "allocation_id": allocation_id,
                "parent_spec_hash": parent_spec.approved_hash(),
                "pivot_proposal_id": "pivot-" + "a" * 24,
                "pivot_proposal_digest": "b" * 64, "pivot_decision_id": "decision-public-dev",
                "protocol_handoff_digest": handoff["handoff_digest"],
            },
        })
        child_graph = _create_graph(child_state, child_spec, child_entry.campaign_id)
        child_authority = EvaluatorProtocolAuthority(child_graph.conn)
        child_authority.install_child_handoff(
            handoff, child_campaign_id=child_entry.campaign_id, child_spec=child_spec,
        )

        # The evaluator runs through real queue jobs, budget proofs and frozen
        # protocol receipts; only its local deterministic runner is controlled.
        published = child_state / "rpdi05" / "published"
        published.mkdir(parents=True, exist_ok=True)
        for digest, data in ((bundle_digest, bundle_bytes), (manifest_digest, manifest_bytes),
                             (input_digest, input_bytes)):
            (published / digest).write_bytes(data)
        evaluator_roles = type(roles)(registry_id=child_roles.registry_id, version=child_roles.version,
                                      roles=child_roles.roles)

        class LocalRunner(TrustedEvaluatorRunner):
            backend_id = "trusted-local"
            protocol_hash = protocol_manifest.protocol_sha256

            def __init__(self):
                super().__init__(bwrap_binary="not-used-in-test")

            def _sandbox_available(self):
                return True

            def _execute_isolated(self, argv, *, readonly, output, candidate_snapshot_id, tier, timeout):
                case_items = json.loads((readonly / "tier" / "input-map.json").read_text())
                score = 0.6 if candidate_snapshot_id == source_snapshot else 0.8
                return json.dumps({
                    "status": "ok", "metrics": {"quality": score},
                    "protocol_sha256": self.protocol_hash,
                    "cases": [{key: item[key] for key in ("case_id", "repetition", "input_sha256")}
                              for item in case_items], "diagnostics": {},
                })

        coordinator, trusted, executor = build_full_optimization_runtime(
            graph=child_graph, queue=queue, campaign_id=child_entry.campaign_id,
            state_root=child_state, source_snapshot_id=source_snapshot,
            candidate_snapshot_id=candidate_snapshot, protocol=protocol,
            manifest=protocol_manifest, registry=evaluator_roles, runner=LocalRunner(),
        )
        child_graph.mutate({
            "command_id": "add-child-candidate", "idempotency_key": "add-child-candidate",
            "expected_graph_revision": 0,
            "changes": [{"type": "AddNode", "node_id": "candidate", "phase": "OPTIMIZATION",
                         "payload": {"source_snapshot_id": source_snapshot,
                                     "candidate_snapshot_id": candidate_snapshot}}],
        })
        child_graph.mutate({
            "command_id": "ready-child-candidate", "idempotency_key": "ready-child-candidate",
            "expected_graph_revision": 1,
            "changes": [{"type": "TransitionNodeStatus", "node_id": "candidate",
                         "expected_node_revision": 0, "expected_status": "PENDING", "to_status": "READY",
                         "guard": "SCHEDULER_READY", "actor": "CORE"}],
        })
        baseline_jobs = trusted.enqueue_repeatability(candidate_snapshot_id=source_snapshot, tier="dev")
        for job_id in baseline_jobs:
            trusted.run_one(job_id, worker_id="baseline-evaluator")
        baseline = trusted.finalize_repeatability(baseline_jobs)
        candidate_receipt = coordinator.evaluate_candidate(node_id="candidate", worker_id="core-evaluator")
        assert candidate_receipt.tier == "dev"
        node = next(item for item in child_graph.scheduling_snapshot()["nodes"] if item["node_id"] == "candidate")
        child_graph.mutate({
            "command_id": "ready-child-verification", "idempotency_key": "ready-child-verification",
            "expected_graph_revision": child_graph.graph_revision(),
            "changes": [{"type": "TransitionNodeStatus", "node_id": "candidate",
                         "expected_node_revision": int(node["revision"]), "expected_status": "PENDING",
                         "to_status": "READY", "guard": "SCHEDULER_READY", "actor": "CORE"}],
        })
        integration_receipt = coordinator.verify_candidate(
            node_id="candidate", baseline_run_receipt_digest=baseline.receipt_digest,
            executor=executor, worker_id="integration-verifier",
        )
        assert integration_receipt.decision == "PASS"
        assert child_spec.benchmark_integration_tier == "dev"

        # Import using the production provenance validator, then close every
        # open store and recover the same durable state before the next call.
        tree = ResearchTree(
            graph=parent_graph, queue=queue, campaign_id=parent_entry.campaign_id,
            state_root=state_root,
        )
        verified = tree.record_evaluation(source_node, child_entry.campaign_id,
                                          integration_receipt.receipt_digest)
        assert verified["classification"] == "PUBLIC_DEV"
        assert verified["decision"] == "PASS"
        assert verified["baseline_receipt_digest"] == baseline.receipt_digest
        assert verified["candidate_receipt_digest"] == candidate_receipt.receipt_digest
        evaluation_count = parent_graph.conn.execute(
            "SELECT COUNT(*) FROM research_verified_evaluations"
        ).fetchone()[0]

        child_graph.close()
        parent_graph.close()
        queue.close()
        parent_graph = GraphRepository.open(str(parent_state / "campaign.sqlite3"),
                                            campaign_id=parent_entry.campaign_id)
        child_graph = GraphRepository.open(str(child_state / "campaign.sqlite3"),
                                           campaign_id=child_entry.campaign_id)
        queue = registry.worker_queue(recover=True)
        restored_tree = ResearchTree(
            graph=parent_graph, queue=queue, campaign_id=parent_entry.campaign_id,
            state_root=parent_state,
        )
        assert restored_tree.record_evaluation(
            source_node, child_entry.campaign_id, integration_receipt.receipt_digest,
        ) == verified
        assert parent_graph.conn.execute(
            "SELECT COUNT(*) FROM research_verified_evaluations"
        ).fetchone()[0] == evaluation_count
        assert child_graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_integration_receipts"
        ).fetchone()[0] == 1
        persisted_decision = restored_tree.parent_decision("research-root")
        assert persisted_decision["verified_dev_evaluations"]
        assert parent_graph.scheduling_snapshot()["nodes"]

        # A wrong digest and a child campaign from another registry entry must
        # be refused before they can become researcher context.
        try:
            restored_tree.record_evaluation(source_node, child_entry.campaign_id, "0" * 64)
        except ResearchTreeError:
            pass
        else:
            raise AssertionError("a fabricated evaluator receipt digest was accepted")
        try:
            restored_tree.record_evaluation(source_node, "foreign-child", integration_receipt.receipt_digest)
        except ResearchTreeError:
            pass
        else:
            raise AssertionError("a receipt from another child campaign was accepted")
        portfolio_path = (
            parent_state / "rpdi05" / "artifacts"
            / f"{source_job['job_id']}-f{source_result['fence']}" / portfolio_artifact["path"]
        )
        portfolio_bytes = portfolio_path.read_bytes()
        portfolio_path.write_bytes(b"corrupt source portfolio")
        try:
            try:
                restored_tree.record_evaluation(
                    source_node, child_entry.campaign_id, integration_receipt.receipt_digest,
                )
            except ResearchTreeError as exc:
                assert "digest mismatch" in str(exc)
            else:
                raise AssertionError("corrupt source portfolio bytes were accepted")
        finally:
            portfolio_path.write_bytes(portfolio_bytes)

        next_turns = []

        def next_researcher(public_input, **_pin):
            next_turns.append(public_input)
            return {"next_experiment": "continue the matched public control"}

        resumed_runtime = V2ResearchRuntime(
            graph=parent_graph, queue=queue, campaign_id=parent_entry.campaign_id,
            state_root=parent_state, role_registry=roles,
        )
        result = resumed_runtime.run_one(
            node_id=branches[1], visible_paths=("README.md", "src/model.py"),
            invoke=make_researcher_invoke(next_researcher),
        )
        assert result["status"] == "EXPLORATION_COMPLETED"
        assert len(next_turns) == 1
        summary = next_turns[0]["role_context"]["dev_summary"]
        for expected in (
            "Independent public DEV candidate evaluation", child_entry.campaign_id,
            integration_receipt.receipt_digest, baseline.receipt_digest,
            candidate_receipt.receipt_digest, "decision=PASS", "metric=quality",
        ):
            assert expected in summary
        assert "holdout" not in summary.lower()
        assert "validation" not in summary.lower()
    finally:
        queue.close()
        parent_graph.close()
        if child_graph:
            child_graph.close()
