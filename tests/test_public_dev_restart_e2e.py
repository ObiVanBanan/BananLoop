"""Deterministic PUBLIC_DEV receipt → restart → next Researcher acceptance."""

import hashlib
import io
import json
import sqlite3
import subprocess
import zipfile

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
