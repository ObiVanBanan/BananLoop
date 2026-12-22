"""Offline public Optimization admission against a real, recoverable pivot."""
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import time
import zipfile

import pytest

from bananloop import v2_campaign_cli, v2_optimization_cli
from bananloop.budget_ledger import BudgetLedgerError
from bananloop.cli import parser
from bananloop.contracts import AutonomyScopeV2, OptimizationCampaignSpecV2, RuntimePaths
from bananloop.evaluator_fixture import EvaluatorFixtureV1
from bananloop.evaluator_verification import (
    EvaluatorProtocolIntentV1, IntegrationVerifierOutputV1, ProtocolVerifierOutputV1,
)
from bananloop.graph_store import AddNode, GraphRepository, MutateGraph
from bananloop.registry import CampaignRegistry
from bananloop.roles import PinnedRoleExecutorV1
from bananloop.trusted_evaluator import TrustedEvaluatorAdapter, TrustedEvaluatorRunner
from bananloop.v2_campaign_cli import (
    _auto_child_pivot_status, _build_spec, _initialize_campaign, _record_current_run_pivot_handoffs,
    _record_provider_call,
)
from bananloop.v2_pivot_saga import _budget_caps
from bananloop.trusted_evaluator import _case_protocol_digest
from bananloop.worker_queue import DurableWorkerQueue, WorkerBudgetError, WorkerQueueError
from test_v2_campaign_cli import _repo
from test_v2_pivot_saga import _proposal_for_child, _saga, _seed_parent_protocol_approval


SOURCE = "src/optimizer/model/ranker.py"


def _source_repo(tmp_path):
    repo = _repo(tmp_path)
    target = repo / SOURCE
    target.parent.mkdir(parents=True)
    target.write_text("rank = 0\n")
    subprocess.run(["git", "-C", str(repo), "add", SOURCE], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "ranker"], check=True)
    return repo


def _pivot(tmp_path, *, crash=False, time_only=False, manual=False):
    repo = _source_repo(tmp_path)
    registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, tmp_path / "state"))
    spec, roles, _ = _build_spec(
        repo, "Improve ranker", (SOURCE,), optimization_write_paths=(SOURCE,),
        max_agent_calls=8, max_model_tokens=2000, model="gpt-6-luna",
        benchmark_auto_pivot=True, benchmark_time_only=time_only,
    )
    entry, parent_dir, _ = registry.reserve(spec.goal, "request-original", activate=False)
    database = parent_dir / "campaign.sqlite3"
    _initialize_campaign(database, spec)
    GraphRepository.open(str(database), campaign_id=entry.campaign_id).close()
    ledger = registry.budget_ledger()
    ledger.create_root(entry.campaign_id, _budget_caps(spec))
    ledger.close()
    setup = dict(repo=repo, registry=registry, state_root=registry.root, parent_db=database,
                 parent_id=entry.campaign_id, parent_spec=spec)
    protocol, _, receipt = _seed_parent_protocol_approval(setup)
    child = spec.model_dump(mode="json")
    child.update(mode="OPTIMIZATION", evaluation={
        "protocol_id": protocol.protocol_id, "version": protocol.version,
        "approval_digest": receipt.approval_digest, "content_sha256": protocol.content_digest(),
    })
    scope = AutonomyScopeV2(version=1, allowed_paths=(SOURCE,), max_child_depth=0, max_child_campaigns=0)
    child["autonomy"].update(scope=scope.model_dump(mode="json"), scope_digest=scope.content_digest())
    if not time_only:
        child["budget"].update(max_agent_calls=4, max_model_tokens=8000)
    proposal = _proposal_for_child(setup, child)
    _saga(setup).record_pivot_proposal(proposal)
    create = dict(idempotency_key="manual-pivot" if manual else f"benchmark-auto-{proposal.proposal_id}",
                  proposal=proposal, child_spec=child)
    if crash:
        def interrupt(boundary):
            if boundary == "AFTER_PARENT_ACTIVE":
                raise InterruptedError(boundary)
        with pytest.raises(InterruptedError, match="AFTER_PARENT_ACTIVE"):
            _saga(setup, interrupt).create_child(**create)
    result = _saga(setup).create_child(**create)
    assert result["state"] == "ACTIVE" and result["replayed"] is crash
    child_id = result["child_campaign_id"]
    child_dir, _ = registry.resolve_readonly(child_id)
    graph = GraphRepository.open(str(child_dir / "campaign.sqlite3"), campaign_id=child_id)
    try:
        graph.mutate(MutateGraph(
            command_id="seed-task", idempotency_key="seed-task",
            expected_graph_revision=graph.graph_revision(), changes=(AddNode(
                type="AddNode", node_id="improve", phase="OPTIMIZATION", payload={
                    "source_snapshot_id": spec.base_commit, "hypothesis_id": "improve",
                    "hypothesis": "Improve the bounded ranker.",
                },
            ),),
        ))
    finally:
        graph.close()
    registry.worker_queue().close()
    role_path = parent_dir / "roles.json"
    role_path.write_text(roles.model_dump_json())
    pivot = dict(status=_auto_child_pivot_status(result), proposal_id=proposal.proposal_id,
                 proposal_digest=proposal.digest, protocol_approval_digest=receipt.approval_digest,
                 child_campaign_id=child_id, child_spec_hash=result["child_spec_hash"],
                 allocation_id=result["allocation_id"])
    return setup, pivot, child_dir, [
        "v2", "optimize", "--repo", str(repo), "--state-dir", str(registry.root),
        "--campaign-id", child_id, "--role-registry", str(role_path),
        "--visible-path", SOURCE, "--write-path", SOURCE, "--resume",
        "--max-steps", "1", "--approve-up-to-calls", "8",
    ]


def _transport_edges(monkeypatch, *, after_reply=None, optimizer_reply=None,
                     integration_reply=None, allow_trusted_evaluator=False):
    calls = []
    if os.name == "nt":
        # These tests exercise queue claims and the durable dispatch boundary
        # with fake transports, not the POSIX systemd lease supervisor.
        monkeypatch.setattr(DurableWorkerQueue, "_start_lease_reaper", lambda self, job_id, fence: None)

    class Auth:
        def status(self):
            return {"connected": True}

    class Model:
        def __init__(self, _auth, *, call_observer, **kwargs):
            self.call_observer = call_observer
            self.request_history = []
            self.timeout_seconds = kwargs.get("timeout_seconds", 60)
            self.last_usage = {"total_tokens": 10}

        def check_model(self):
            pass

        def __call__(self, public_input, *, timeout_seconds, **kwargs):
            calls.append(("optimizer", timeout_seconds))
            self.last_usage = {"total_tokens": 10}
            receipt = {"dispatched": True, "status": "COMPLETED", "usage": self.last_usage}
            self.request_history.append(receipt)
            self.call_observer(receipt)
            if after_reply is not None:
                after_reply()
            if optimizer_reply is not None:
                return optimizer_reply(public_input)
            return {"hypothesis_id": public_input["selected_hypothesis_id"],
                    "rationale": "Improve rank.", "changes": {SOURCE: "rank = 1\n"}}

        def _dispatch_verifier(self, request, gateway, **kwargs):
            if integration_reply is None:
                pytest.fail("unexpected verifier dispatch")
            calls.append(("integration_verifier", self.timeout_seconds))
            receipt = {
                "request_id": f"offline-integration-{len(calls)}", "status": "COMPLETED",
                "dispatched": True, "usage": self.last_usage,
            }
            self.request_history.append(receipt)
            self.call_observer(receipt)
            return integration_reply(request)

    def evaluate(*args, **kwargs):
        pytest.fail("unexpected evaluator dispatch")

    if not allow_trusted_evaluator:
        monkeypatch.setattr(TrustedEvaluatorRunner, "run", evaluate)
    monkeypatch.setattr(v2_optimization_cli, "ChatGPTPlanAuth", Auth)
    monkeypatch.setattr(v2_optimization_cli, "ChatGPTPlanOptimizer", Model)
    monkeypatch.setattr(v2_optimization_cli, "ChatGPTPlanIntegrationVerifier", Model)
    return calls


def _evidence(setup, child_dir):
    def rows(path, sql):
        with sqlite3.connect(path) as conn:
            return conn.execute(sql).fetchall()
    reports = {str(f): f.read_bytes() for root in (setup["parent_db"].parent, child_dir)
               for f in (root / "reports").glob("*") if f.is_file()}
    return (
        rows(setup["parent_db"], "SELECT * FROM events WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF'"),
        rows(setup["registry"].path, "SELECT * FROM budget_reservations ORDER BY reservation_id"),
        rows(setup["registry"].path, "SELECT * FROM worker_events ORDER BY event_id"),
        rows(child_dir / "campaign.sqlite3", "SELECT * FROM events ORDER BY seq"),
        reports,
    )


def _issue(setup, pivot, *, deadline, approved_calls, parent_calls=0,
           attempt_id="attempt-original", request_id="request-original"):
    for i in range(parent_calls):
        _record_provider_call(
            setup["parent_db"], {"attempt_id": attempt_id, "dispatched": True,
                                 "request_id": f"offline-{i}", "usage": {"total_tokens": 10}},
            per_call_limit=2000, campaign_limit=16000,
        )
    _record_current_run_pivot_handoffs(
        database=setup["parent_db"], campaign_id=setup["parent_id"], attempt_id=attempt_id,
        request_id=request_id, pivots=[pivot], deadline_epoch=deadline, approved_calls=approved_calls,
    )


def test_public_resume_recovers_active_child_without_original_handoff(tmp_path, monkeypatch, capsys):
    setup, _, child_dir, command = _pivot(tmp_path, crash=True)
    calls = _transport_edges(monkeypatch)
    monkeypatch.setattr(v2_optimization_cli, "ChatGPTPlanAuth",
                        lambda: pytest.fail("ungranted child reached auth"))
    before = _evidence(setup, child_dir)
    assert not before[0]
    for _ in range(2):
        args = parser().parse_args(command)
        code = args.func(args)
        report = json.loads(capsys.readouterr().out)
        assert (code, report["status"]) == (2, "RUN_FAILED"), report
        assert "original" in report["failure_detail"] and "handoff" in report["failure_detail"]
        assert calls == [] and _evidence(setup, child_dir) == before


@pytest.mark.skipif(os.name == "nt", reason="trusted lease workers require Linux cgroup v2 process scopes")
def test_public_resume_spends_only_original_remaining_allowance(tmp_path, monkeypatch, capsys):
    setup, pivot, child_dir, command = _pivot(tmp_path)
    calls = _transport_edges(monkeypatch)
    deadline = time.time() + 90
    _issue(setup, pivot, deadline=deadline, approved_calls=3, parent_calls=2)
    before = _evidence(setup, child_dir)
    # Refuse a replacement deadline without changing the saved authority.
    args = parser().parse_args([*command, "--task-deadline-epoch", str(deadline + 3600)])
    assert args.func(args) == 2
    assert "deadline extends the original pivot handoff" in json.loads(capsys.readouterr().out)["failure_detail"]
    assert _evidence(setup, child_dir) == before and not calls
    args = parser().parse_args(command[:-2])
    assert args.func(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "STEP_LIMIT" and report["provider_call_attempts"] == 1
    assert len(calls) == 1 and calls[0][0] == "optimizer" and 0 < calls[0][1] <= 90
    after = _evidence(setup, child_dir)
    assert after[0] == before[0] and len(after[0]) == 1
    grant = json.loads(after[0][0][2])
    assert (grant["attempt_id"], grant["allocation_id"], grant["approved_calls"], grant["parent_calls"]) == (
        "attempt-original", pivot["allocation_id"], 3, 2,
    )
    with sqlite3.connect(setup["registry"].path) as conn:
        assert conn.execute("SELECT deadline_epoch,call_limit FROM pivot_call_grants").fetchall() == [(deadline, 1)]
        assert conn.execute(
            "SELECT state,actual FROM budget_reservations WHERE allocation_id=? AND resource='agent_calls'",
            (pivot["allocation_id"],),
        ).fetchall() == [("SETTLED", 1)]
    for _ in range(2):
        args = parser().parse_args(command)
        assert args.func(args) == 2
        assert "allowance is exhausted" in json.loads(capsys.readouterr().out)["failure_detail"]
        assert len(calls) == 1 and _evidence(setup, child_dir) == after


def test_time_only_public_resume_inherits_unlimited_grant(tmp_path, monkeypatch, capsys):
    setup, pivot, _, command = _pivot(tmp_path, time_only=True)
    _issue(setup, pivot, deadline=time.time() + 900, approved_calls=None, parent_calls=2)
    queue = setup["registry"].worker_queue()
    try:
        calls = _transport_edges(
            monkeypatch, after_reply=lambda: queue.set_campaign_control(
                pivot["child_campaign_id"], "STOPPED", reason="offline owner stop",
            ),
        )
        args = parser().parse_args(command[:-2])  # explicit resume, no new deadline or call approval
        code = args.func(args)
        report = json.loads(capsys.readouterr().out)
        assert (code, report["status"]) == (2, "RUN_FAILED"), report
        assert "fenced by operator control" in report["failure_detail"]
        assert queue.campaign_control(pivot["child_campaign_id"])["state"] == "STOPPED"
        assert len(calls) == 1
        assert tuple(queue.conn.execute(
            "SELECT call_limit,json_extract(original_handoff,'$.approved_calls') FROM pivot_call_grants",
        ).fetchone()) == (None, None)
    finally:
        queue.close()


@pytest.mark.skipif(os.name == "nt", reason="trusted lease workers require Linux cgroup v2 process scopes")
def test_manual_full_auto_pivot_keeps_explicit_call_approval(tmp_path, monkeypatch, capsys):
    setup, _, child_dir, command = _pivot(tmp_path, manual=True)
    calls = _transport_edges(monkeypatch)
    args = parser().parse_args(command)
    assert args.func(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "STEP_LIMIT"
    assert len(calls) == 1 and not _evidence(setup, child_dir)[0]


@pytest.mark.skipif(os.name == "nt", reason="trusted lease workers require Linux cgroup v2 process scopes")
def test_public_run_creates_and_uses_original_fresh_pivot_handoff(tmp_path, monkeypatch, capsys):
    repo = _source_repo(tmp_path)
    ranker = repo / SOURCE
    ranker.write_text(
        "THRESHOLD = 2\n\n"
        "def ranker(case):\n"
        "    return int(case['value'] >= THRESHOLD)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", SOURCE], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "deterministic ranker baseline"], check=True)
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("evaluate.py", "# Public ranker evaluator fixture.\n")
    fixture = EvaluatorFixtureV1.model_validate({
        "evaluator_bundle_base64": base64.b64encode(bundle.getvalue()).decode("ascii"),
        "entrypoint": ["python3", "{evaluator}/evaluate.py"],
        "tiers": [
            {"tier": tier, "cases": [{"case_id": tier, "input_base64": "eA=="}]}
            for tier in ("dev", "validation")
        ],
    })
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    intent = EvaluatorProtocolIntentV1(
        protocol_id="ranker-quality", version=1, metric_id="quality", metric_field="quality",
        direction="MAXIMIZE", aggregation="MEAN", repeatability_runs=1, timeout_seconds=30,
    )
    optimizer_inputs = []
    optimizer_calls = _transport_edges(
        monkeypatch,
        optimizer_reply=lambda public_input: (optimizer_inputs.append(public_input) or {
            "hypothesis_id": public_input["selected_hypothesis_id"],
            "rationale": f"Deterministic optimizer epoch {sum(c[0] == 'optimizer' for c in optimizer_calls) + 1}.",
            "changes": {SOURCE: (
                f"THRESHOLD = {98 if sum(c[0] == 'optimizer' for c in optimizer_calls) == 1 else 99 if sum(c[0] == 'optimizer' for c in optimizer_calls) == 2 else 1}\n\n"
                "def ranker(case):\n"
                "    return int(case['value'] >= THRESHOLD)\n"
            )},
        }),
        integration_reply=lambda request: IntegrationVerifierOutputV1(
            candidate_snapshot_id=request["candidate_snapshot_id"],
            protocol_digest=request["protocol_digest"],
            decision=json.loads(request["role_context"]["public_task"])["decision"],
            checks=("candidate_identity", "protocol_identity", "evaluation_receipt",
                    "budget_receipt", "artifact_integrity", "regression_policy"),
        ).model_dump(mode="json"),
        allow_trusted_evaluator=True,
    )
    parent_calls = []

    class Auth:
        def status(self):
            return {"connected": True}

    class ParentTransport:
        def __init__(self, _auth, *, call_observer, **kwargs):
            self.call_observer = call_observer
            self.dispatch_observer = None
            self.request_history = []

        def check_model(self):
            pass

        def record(self, role):
            parent_calls.append(role)
            self.dispatch_observer({"dispatch_id": role, "request_timeout_seconds": 30})
            usage = {"total_tokens": 10}
            receipt = {"dispatched": True, "status": "COMPLETED", "request_id": role, "usage": usage}
            self.last_usage = usage
            self.request_history.append(receipt)
            self.call_observer(receipt)

        def __call__(self, public_input, **kwargs):
            self.record("researcher")
            self.last_request_id = "offline-provider-researcher"
            observation = "Public ranker boundary observation."
            digest = hashlib.sha256(observation.encode()).hexdigest()
            return {
                "hypotheses": [{
                    "id": "improve-ranker",
                    "hypothesis": "Set rank to one for the public boundary case.",
                    "rationale": "The public case needs a positive rank.",
                    "next_experiment": "Score rank one on the public boundary.",
                    "falsification_condition": "Rank one fails the public case.",
                    "expected_evidence": "A higher public ranker score.",
                }, {
                    "id": "test-control",
                    "hypothesis": "Rank two may outperform rank zero.",
                    "rationale": "An independent alternative on the same boundary.",
                    "next_experiment": "Score rank two on the public boundary.",
                    "falsification_condition": "Rank two fails the public case.",
                    "expected_evidence": "The public ranker score at rank two.",
                }],
                "selected_hypothesis_id": "improve-ranker",
                "artifact_text": {"observation.txt": observation},
                "research_findings": [{
                    "claim_key": "ranker:boundary",
                    "statement": "Rank zero may miss the public boundary.",
                    "stance": "SUPPORTS", "kind": "OBSERVATION", "confidence": 0.4,
                    "evidence_refs": [f"artifact://sha256/{digest}"],
                }],
                "protocol_intent": intent.model_dump(mode="json"),
            }

        def executor(self, manifest, instance_id):
            return PinnedRoleExecutorV1.from_manifest(manifest, instance_id, self._dispatch_verifier)

        def _dispatch_verifier(self, request, gateway, **kwargs):
            self.record("independent_verifier")
            return ProtocolVerifierOutputV1(
                proposal_digest=request["proposal_digest"], decision="APPROVE",
                checks=("protocol_identity", "evaluator_bundle_review", "metric_contract",
                        "tier_manifests", "frozen_case_scope", "no_hidden_data_dependency",
                        "fair_comparison", "error_semantics"),
                rationale="The fixture defines a bounded public comparison.",
            ).model_dump(mode="json")

    monkeypatch.setattr(v2_campaign_cli, "ChatGPTPlanAuth", Auth)
    monkeypatch.setattr(v2_campaign_cli, "ChatGPTPlanResearcher", ParentTransport)
    monkeypatch.setattr(v2_campaign_cli, "ChatGPTPlanProtocolVerifier", ParentTransport)
    deadline = time.time() + 3600
    state = tmp_path / "state"
    args = parser().parse_args([
        "v2", "run", "--repo", str(repo), "--state-dir", str(state), "--request-id", "fresh",
        "--goal", "Improve the public ranker", "--read-path", SOURCE,
        "--optimization-write-path", SOURCE, "--evaluator-fixture", str(fixture_path),
        "--benchmark-auto-pivot", "--task-deadline-epoch", str(deadline),
        "--max-agent-calls", "8", "--max-iterations", "1",
        "--max-candidate-iterations", "3", "--max-optimization-steps", "7",
        "--approve-up-to-calls", "8",
    ])
    class DeterministicRunner(TrustedEvaluatorRunner):
        def __init__(self, protocol):
            super().__init__(bwrap_binary="not-used-in-test")
            self.protocol_hash = _case_protocol_digest(protocol)

        def _sandbox_available(self):
            return True

        def _execute_isolated(self, argv, *, readonly, output, candidate_snapshot_id, tier, timeout):
            case_map = json.loads((readonly / "tier" / "input-map.json").read_text())
            candidate_file = readonly / "candidate" / SOURCE
            content = candidate_file.read_text()
            score = 0.5 if "THRESHOLD = 2" in content else (1.0 if "THRESHOLD = 1" in content else 0.0)
            return json.dumps({
                "status": "ok", "metrics": {"quality": score},
                "protocol_sha256": self.protocol_hash,
                "cases": [{
                    "case_id": item["case_id"], "repetition": item["repetition"],
                    "input_sha256": item["input_sha256"], "metrics": {},
                } for item in case_map],
                "diagnostics": {},
            })

    approved_protocols = []

    def evaluator_runner_factory(protocol):
        approved_protocols.append(protocol)
        return DeterministicRunner(protocol)

    args.evaluator_runner_factory = evaluator_runner_factory
    code = args.func(args)
    result = json.loads(capsys.readouterr().out)
    assert (code, result["status"]) == (0, "PAUSED"), json.dumps(result, indent=2)
    assert result["owner_request_id"] == "fresh" and result["request_id"] == "offline-provider-researcher"
    assert parent_calls == ["researcher", "independent_verifier"]
    assert [kind for kind, _ in optimizer_calls] == [
        "optimizer", "integration_verifier", "optimizer", "integration_verifier", "optimizer",
    ]
    assert all(timeout <= 3600 for _, timeout in optimizer_calls)
    assert result["optimization"]["provider_call_attempts"] == 5
    assert [step["status"] for step in result["optimization"]["steps"]] == [
        "CANDIDATE_CREATED", "DEV_EVALUATED", "INDEPENDENT_VERIFICATION_FAIL",
        "CANDIDATE_CREATED", "DEV_EVALUATED", "INDEPENDENT_VERIFICATION_FAIL",
        "CANDIDATE_CREATED",
    ]
    assert [c[0] for c in optimizer_calls].count("optimizer") == 3
    pivot, = result["optimization_pivot"]
    child_id = result["optimization_campaign_id"]
    with sqlite3.connect(state / "campaigns" / child_id / "campaign.sqlite3") as conn:
        child = OptimizationCampaignSpecV2.model_validate_json(
            conn.execute("SELECT spec_json FROM campaigns WHERE id=1").fetchone()[0],
        )
    with sqlite3.connect(state / "campaigns" / result["campaign_id"] / "campaign.sqlite3") as conn:
        original, = conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF'",
        ).fetchone()
        proposal_json, = conn.execute("SELECT proposal_json FROM v2_pivot_proposals").fetchone()
    draft = json.loads(json.loads(proposal_json)["execution_plan"]["child_spec_json"])
    assert OptimizationCampaignSpecV2.model_validate(draft).approved_hash() != child.approved_hash()
    handoff = json.loads(original)
    assert child.approved_hash() == pivot["child_spec_hash"] == handoff["child_spec_hash"]
    assert child.parent.allocation_id == pivot["allocation_id"] == handoff["allocation_id"]
    assert child_id == handoff["child_campaign_id"]
    assert child.evaluation.approval_digest == pivot["protocol_approval_digest"]
    assert handoff["request_id"] == "fresh"
    assert (handoff["deadline_epoch"], handoff["approved_calls"], handoff["parent_calls"]) == (deadline, 8, 2)

    registry = CampaignRegistry(repo, paths=RuntimePaths.for_repo(repo, state))
    child_state, resolved_child = registry.resolve_readonly(child_id)
    assert resolved_child == child_id
    child_db = child_state / "campaign.sqlite3"
    child_graph = GraphRepository.open(str(child_db), campaign_id=child_id)
    child_queue = registry.worker_queue()
    try:
        assert child_queue.campaign_control(child_id)["state"] == "PAUSED"
        candidate_steps = [
            step for step in result["optimization"]["steps"]
            if step["status"] == "CANDIDATE_CREATED"
        ]
        candidate_ids = [step["candidate_snapshot_id"] for step in candidate_steps]
        assert len(candidate_ids) == 3 and len(set(candidate_ids)) == 3
        # Candidate snapshots are immutable Git commit IDs. BL-013 requires
        # checking applied commits themselves, not only semantic candidate rows.
        applied_commit_ids = candidate_ids
        assert all(re.fullmatch(r"[0-9a-f]{40}", commit_id) for commit_id in applied_commit_ids)
        assert len(applied_commit_ids) == len(set(applied_commit_ids))
        third_step = candidate_steps[-1]
        third_candidate = third_step["candidate_snapshot_id"]

        def evaluator_rows():
            return [(row["candidate_snapshot_id"], json.loads(row["receipt_json"]))
                    for row in child_graph.conn.execute(
                        "SELECT candidate_snapshot_id,receipt_json FROM evaluator_run_receipts "
                        "WHERE campaign_id=? ORDER BY rowid", (child_id,),
                    )]

        def dev_rows(snapshot_id):
            return [receipt for candidate_snapshot, receipt in evaluator_rows()
                    if candidate_snapshot == snapshot_id and receipt.get("tier") == "dev"]

        def assert_previous_epoch_handoff(inputs, previous_candidate_ids):
            assert len(inputs) >= len(previous_candidate_ids) + 1
            for input_index, candidate_snapshot_id in enumerate(previous_candidate_ids, start=1):
                integration_receipts = child_graph.conn.execute(
                    "SELECT receipt_digest FROM evaluator_integration_receipts "
                    "WHERE campaign_id=? AND candidate_snapshot_id=? ORDER BY rowid",
                    (child_id, candidate_snapshot_id),
                ).fetchall()
                assert len(integration_receipts) == 1
                receipt_ref = f"integration://receipt/{integration_receipts[0][0]}"
                assert receipt_ref in inputs[input_index]["role_context"]["evidence_refs"]

        def integration_rows():
            return child_graph.conn.execute(
                "SELECT candidate_snapshot_id,decision FROM evaluator_integration_receipts "
                "WHERE campaign_id=? ORDER BY rowid", (child_id,),
            ).fetchall()

        assert len(dev_rows(third_candidate)) == 0
        assert_previous_epoch_handoff(optimizer_inputs, candidate_ids[:2])
        assert [step["status"] for step in result["optimization"]["steps"]
                if step["status"].startswith("INDEPENDENT_VERIFICATION_")] == [
                    "INDEPENDENT_VERIFICATION_FAIL", "INDEPENDENT_VERIFICATION_FAIL",
                ]
        assert [row["decision"] for row in integration_rows()] == ["FAIL", "FAIL"]
        pre_resume_rows = evaluator_rows()
        pre_resume_integrations = integration_rows()
        before_ledger = registry.budget_ledger()
        try:
            before_budget = before_ledger.snapshot(child_id)
        finally:
            before_ledger.close()
    finally:
        child_queue.close()
        child_graph.close()

    def deterministic_adapter(**kwargs):
        runner = kwargs.pop("runner", None) or DeterministicRunner(approved_protocols[0])
        return TrustedEvaluatorAdapter(**kwargs, runner=runner)

    monkeypatch.setattr(v2_optimization_cli, "TrustedEvaluatorAdapter", deterministic_adapter)

    def resume_child(*, max_steps, approved_calls):
        resume_args = parser().parse_args([
            "v2", "optimize", "--repo", str(repo), "--state-dir", str(state),
            "--campaign-id", child_id, "--role-registry", pivot["role_registry_path"],
            "--visible-path", SOURCE, "--write-path", SOURCE,
            "--max-steps", str(max_steps), "--approve-up-to-calls", str(approved_calls),
            "--timeout-seconds", "120", "--resume",
        ])
        assert resume_args.func(resume_args) == 0
        return json.loads(capsys.readouterr().out)

    first_resume = resume_child(max_steps=1, approved_calls=1)
    assert first_resume["status"] == "STEP_LIMIT"
    assert [step["status"] for step in first_resume["steps"]] == ["DEV_EVALUATED"]
    assert first_resume["provider_call_attempts"] == 0
    assert [kind for kind, _ in optimizer_calls].count("optimizer") == 3
    assert [kind for kind, _ in optimizer_calls].count("integration_verifier") == 2
    child_graph = GraphRepository.open(str(child_db), campaign_id=child_id)
    child_queue = registry.worker_queue()
    try:
        third_dev_after_first_resume = dev_rows(third_candidate)
        assert len(third_dev_after_first_resume) == 1
        assert len({item["receipt_digest"] for item in third_dev_after_first_resume}) == 1
        after_first_rows = evaluator_rows()
        assert len(after_first_rows) > len(pre_resume_rows)
        assert after_first_rows[:len(pre_resume_rows)] == pre_resume_rows
        after_first_integrations = integration_rows()
        assert after_first_integrations == pre_resume_integrations
        middle_ledger = registry.budget_ledger()
        try:
            middle_budget = middle_ledger.snapshot(child_id)
        finally:
            middle_ledger.close()
        assert middle_budget["agent_calls"]["spent"] == before_budget["agent_calls"]["spent"]
        assert middle_budget["evaluator_calls"]["spent"] > before_budget["evaluator_calls"]["spent"]
    finally:
        child_queue.close()
        child_graph.close()

    second_resume = resume_child(max_steps=8, approved_calls=1)
    assert second_resume["status"] == "ALL_NODES_COMPLETE"
    assert second_resume["campaign_terminal_status"] == "GOAL_MET"
    assert second_resume["child_allocation_closed"] is True
    assert second_resume["provider_call_attempts"] == 1
    assert [kind for kind, _ in optimizer_calls].count("optimizer") == 3
    assert [kind for kind, _ in optimizer_calls].count("integration_verifier") == 3

    child_graph = GraphRepository.open(str(child_db), campaign_id=child_id)
    child_queue = registry.worker_queue()
    try:
        final_dev_rows = dev_rows(third_candidate)
        assert len(final_dev_rows) == 1
        all_evaluator_rows = evaluator_rows()
        assert all_evaluator_rows[:len(pre_resume_rows)] == pre_resume_rows
        all_receipt_digests = [receipt["receipt_digest"] for _, receipt in all_evaluator_rows]
        assert len(all_receipt_digests) == len(set(all_receipt_digests))
        final_integrations = integration_rows()
        assert [row["decision"] for row in final_integrations] == ["FAIL", "FAIL", "PASS"]
        assert len({row["candidate_snapshot_id"] for row in final_integrations}) == 3
        assert {row["candidate_snapshot_id"] for row in final_integrations} == set(applied_commit_ids)
        assert child_queue.campaign_control(child_id)["state"] == "RUNNING"
        final_ledger = registry.budget_ledger()
        try:
            final_budget = final_ledger.snapshot(child_id)
        finally:
            final_ledger.close()
        assert final_budget["agent_calls"]["spent"] - before_budget["agent_calls"]["spent"] == 1
        assert final_budget["evaluator_calls"]["spent"] > middle_budget["evaluator_calls"]["spent"]
        assert final_budget["agent_calls"]["reserved"] == 0
        assert final_budget["agent_calls"]["unknown"] == 0
        assert child.parent.allocation_id == pivot["allocation_id"]
        with sqlite3.connect(registry.path) as conn:
            allocation_rows = conn.execute(
                "SELECT state FROM child_allocations WHERE allocation_id=?",
                (pivot["allocation_id"],),
            ).fetchall()
            worker_rows = conn.execute(
                "SELECT job_id,action_id,state FROM worker_jobs WHERE campaign_id=? ORDER BY created_at",
                (child_id,),
            ).fetchall()
            call_job_ids = [row[0] for row in conn.execute(
                "SELECT job_id FROM team_role_call_jobs WHERE campaign_id=? ORDER BY job_id",
                (child_id,),
            )]
            reservation_rows = conn.execute(
                "SELECT action_id,resource,state,actual,dispatch_state FROM budget_reservations "
                "WHERE campaign_id=? ORDER BY created_at",
                (child_id,),
            ).fetchall()
        assert [row[0] for row in allocation_rows] == ["CLOSED"]
        assert len(worker_rows) == len({row[0] for row in worker_rows})
        assert len(worker_rows) == len({row[1] for row in worker_rows})
        assert all(row[2] == "COMPLETED" for row in worker_rows)
        assert len(call_job_ids) == 6 and len(call_job_ids) == len(set(call_job_ids))
        assert len(reservation_rows) == len({(row[0], row[1]) for row in reservation_rows})
        assert all(
            row[2] == "SETTLED" and row[3] is not None and row[4] == "DISPATCHED"
            for row in reservation_rows
        )
    finally:
        child_queue.close()
        child_graph.close()

    # Compare the resumed semantic trace and accounting with a fresh, uninterrupted
    # control run using the same deterministic transports and frozen public fixture.
    optimizer_calls.clear()
    optimizer_inputs.clear()
    parent_calls.clear()
    control_state = tmp_path / "control-state"
    control_args = parser().parse_args([
        "v2", "run", "--repo", str(repo), "--state-dir", str(control_state),
        "--request-id", "uninterrupted-control", "--goal", "Improve the public ranker",
        "--read-path", SOURCE, "--optimization-write-path", SOURCE,
        "--evaluator-fixture", str(fixture_path), "--benchmark-auto-pivot",
        "--task-deadline-epoch", str(time.time() + 3600), "--max-agent-calls", "8",
        "--max-iterations", "1", "--max-candidate-iterations", "3",
        "--max-optimization-steps", "20", "--approve-up-to-calls", "8",
    ])
    control_args.evaluator_runner_factory = evaluator_runner_factory
    control_code = control_args.func(control_args)
    control_result = json.loads(capsys.readouterr().out)
    assert control_code == 0, json.dumps(control_result, indent=2)
    assert control_result["optimization"]["status"] == "ALL_NODES_COMPLETE"
    assert parent_calls == ["researcher", "independent_verifier"]
    assert [kind for kind, _ in optimizer_calls] == [
        "optimizer", "integration_verifier", "optimizer", "integration_verifier",
        "optimizer", "integration_verifier",
    ]
    resumed_statuses = [step["status"] for step in result["optimization"]["steps"]]
    resumed_statuses.extend(step["status"] for step in first_resume["steps"])
    resumed_statuses.extend(step["status"] for step in second_resume["steps"])
    assert resumed_statuses == [step["status"] for step in control_result["optimization"]["steps"]]
    control_child_id = control_result["optimization_campaign_id"]
    control_db = control_state / "campaigns" / control_child_id / "campaign.sqlite3"
    control_graph = GraphRepository.open(str(control_db), campaign_id=control_child_id)
    resumed_graph = GraphRepository.open(str(child_db), campaign_id=child_id)
    try:
        control_candidates = [
            json.loads(row[0]) for row in control_graph.conn.execute(
                "SELECT payload_json FROM research_nodes WHERE phase='OPTIMIZATION' "
                "AND json_extract(payload_json,'$.candidate_snapshot_id') IS NOT NULL "
                "ORDER BY json_extract(payload_json,'$.candidate_iteration'),created_at",
            )
        ]
        resumed_candidates = [
            json.loads(row[0]) for row in resumed_graph.conn.execute(
                "SELECT payload_json FROM research_nodes WHERE phase='OPTIMIZATION' "
                "AND json_extract(payload_json,'$.candidate_snapshot_id') IS NOT NULL "
                "ORDER BY json_extract(payload_json,'$.candidate_iteration'),created_at",
            )
        ]
        stable_candidate_fields = ("candidate_iteration", "candidate_rationale", "changed_paths")
        assert [[row.get(key) for key in stable_candidate_fields] for row in resumed_candidates] == [
            [row.get(key) for key in stable_candidate_fields] for row in control_candidates
        ]
        control_integrations = control_graph.conn.execute(
            "SELECT decision FROM evaluator_integration_receipts WHERE campaign_id=? "
            "ORDER BY rowid", (control_child_id,),
        ).fetchall()
        assert [row[0] for row in control_integrations] == [row[1] for row in final_integrations]
        assert [row[0] for row in control_integrations] == ["FAIL", "FAIL", "PASS"]
        control_dev_candidates = [row[0] for row in control_graph.conn.execute(
            "SELECT candidate_snapshot_id FROM evaluator_run_receipts "
            "WHERE campaign_id=? AND json_extract(receipt_json,'$.tier')='dev' ORDER BY rowid",
            (control_child_id,),
        )]
        assert len(control_dev_candidates) == 3
        assert len(set(control_dev_candidates)) == 3
        control_ledger = CampaignRegistry(
            repo, paths=RuntimePaths.for_repo(repo, control_state),
        ).budget_ledger()
        try:
            control_budget = control_ledger.snapshot(control_child_id)
        finally:
            control_ledger.close()
        assert control_budget["agent_calls"]["spent"] == final_budget["agent_calls"]["spent"]
        assert control_budget["evaluator_calls"]["spent"] == final_budget["evaluator_calls"]["spent"]
        assert control_budget["agent_calls"]["reserved"] == 0
        assert control_budget["agent_calls"]["unknown"] == 0
    finally:
        control_graph.close()
        resumed_graph.close()


@pytest.mark.parametrize("reason", ["expired", "breach", "unknown"])
def test_public_resume_denies_expired_breached_or_unknown_grant(tmp_path, monkeypatch, capsys, reason):
    setup, pivot, child_dir, command = _pivot(tmp_path)
    deadline = time.time() + (-1 if reason == "expired" else 900)
    _issue(setup, pivot, deadline=deadline, approved_calls=4)
    calls = _transport_edges(monkeypatch)
    if reason == "breach":
        _record_provider_call(
            setup["parent_db"], {"dispatched": True, "usage": {"total_tokens": 2001}},
            per_call_limit=2000, campaign_limit=16000,
        )
    elif reason == "unknown":
        queue = setup["registry"].worker_queue()
        try:
            queue.enqueue(job_id="lost-result", enqueue_key="lost-result", campaign_id=pivot["child_campaign_id"],
                          action_id="optimizer", resource="agent_calls", upper_bound=1, request={})
            lease = queue.claim("lost-result", "worker", lease_seconds=60, now=100)
            queue.mark_dispatched("lost-result", "worker", lease["fence"], now=101)
            queue.expire(now=161, job_id="lost-result", fence=lease["fence"])
            assert queue.get_job("lost-result")["state"] == "UNKNOWN"
        finally:
            queue.close()
    before = _evidence(setup, child_dir)
    for _ in range(2):
        args = parser().parse_args(command)
        assert args.func(args) == 2
        assert reason in json.loads(capsys.readouterr().out)["failure_detail"].lower()
        assert _evidence(setup, child_dir) == before and not calls


@pytest.mark.parametrize("dispatch_first", [False, True])
def test_stop_between_claim_and_dispatch(tmp_path, dispatch_first):
    setup, pivot, _, _ = _pivot(tmp_path)
    child_id = pivot["child_campaign_id"]
    queue = setup["registry"].worker_queue()
    operator = setup["registry"].worker_queue()
    try:
        queue.enqueue(job_id="resume-race", enqueue_key="race", campaign_id=child_id,
                      action_id="optimizer", resource="agent_calls", upper_bound=1, request={})
        lease = queue.claim("resume-race", "worker", lease_seconds=60, now=100)
        fence = lease["fence"]
        if dispatch_first:
            queue.mark_dispatched("resume-race", "worker", fence, now=101)
        operator.set_campaign_control(child_id, "STOPPED", reason="owner stop")
        if not dispatch_first:
            with pytest.raises(WorkerQueueError, match="dispatch admission is closed"):
                queue.mark_dispatched("resume-race", "worker", fence, now=102)
        queue.expire(now=161, job_id="resume-race", fence=fence, campaign_id=child_id)
        assert queue.get_job("resume-race")["state"] == ("UNKNOWN" if dispatch_first else "READY")
        with pytest.raises(WorkerQueueError):
            queue.claim("resume-race", "worker-2", lease_seconds=60, now=162)
        assert sum(e["event_type"] == "JOB_DISPATCHED" for e in queue.events("resume-race")) == int(dispatch_first)
        assert queue.ledger.snapshot(child_id)["agent_calls"]["unknown"] == int(dispatch_first)
        if dispatch_first:
            with pytest.raises(WorkerQueueError, match="no committed result"):
                queue.get_result("resume-race")
    finally:
        operator.close()
        queue.close()


def test_close_after_claim_fences_durable_dispatch(tmp_path):
    setup, pivot, child_dir, _ = _pivot(tmp_path)
    child_id = pivot["child_campaign_id"]
    database = child_dir / "campaign.sqlite3"
    graph = GraphRepository.open(str(database), campaign_id=child_id)
    try:
        spec = graph.campaign_spec()
    finally:
        graph.close()
    queue = setup["registry"].worker_queue()
    owner = setup["registry"].budget_ledger()
    try:
        queue.enqueue(job_id="close-race", enqueue_key="close-race", campaign_id=child_id,
                      action_id="optimizer", resource="agent_calls", upper_bound=1, request={})
        lease = queue.claim("close-race", "worker", lease_seconds=60, now=100)
        v2_optimization_cli._mark_optimization_complete(
            database, spec, {"status": "ALL_NODES_COMPLETE", "campaign_id": child_id},
        )
        with pytest.raises(BudgetLedgerError, match="reserved or UNKNOWN work"):
            owner.close_child(pivot["allocation_id"], terminal_status="GOAL_MET")
        # Reconcile a hold whose dispatch boundary has provably never committed.
        owner.release_action(lease["reservation_id"], fence=lease["fence"], dispatch_proven_absent=True)
        owner.close_child(pivot["allocation_id"], terminal_status="GOAL_MET")
        with pytest.raises(WorkerBudgetError, match="allocation is closed to dispatch"):
            queue.mark_dispatched("close-race", "worker", lease["fence"], now=101)
        assert queue.get_job("close-race")["state"] == "LEASED"
        assert [event["event_type"] for event in queue.events("close-race")] == ["JOB_ENQUEUED", "JOB_LEASED"]
        assert queue.ledger.snapshot(child_id)["agent_calls"]["spent"] == 0
    finally:
        owner.close()
        queue.close()
