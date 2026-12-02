from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from bananloop.v2_optimization_runtime import (
    OptimizationCandidateProposalV1,
    V2OptimizationCandidateAdapter,
    V2OptimizationError,
    V2OptimizationRuntime,
    _candidate_iteration_limit_reached,
    _optimizer_role_allocation,
    _safe_path,
    make_optimizer_invoke,
)


def test_t2_promotion_handoff_stops_before_followup_runtime_step():
    from types import SimpleNamespace
    import time

    runtime = object.__new__(V2OptimizationRuntime)
    runtime.campaign_id = "t2-campaign"
    runtime.graph = SimpleNamespace(
        set_admission_deadline=lambda *_args: None,
        graph_revision=lambda: 7,
    )
    runtime.queue = SimpleNamespace(set_campaign_admission_deadline=lambda *_args: None)
    plan = SimpleNamespace(reason="READY", graph_revision=7, candidates=[object()])
    runtime.plan = lambda: plan
    runtime._repair_completed_invalid_optimizer_followups = lambda **_kwargs: None
    runtime._repair_unknown_candidate_followups = lambda **_kwargs: None
    runtime._finish_campaign_run = lambda result: result
    calls = {"run_one": 0, "checkpoint": 0}

    def run_one(**_kwargs):
        calls["run_one"] += 1
        return {"status": "INDEPENDENT_VERIFICATION_PASS",
                "champion": {"promoted": True}}

    runtime.run_one = run_one
    checkpoint = {
        "campaign_id": "t2-campaign", "revision": 1,
        "snapshot_id": "a" * 40, "integration_receipt_digest": "b" * 64,
    }

    def promotion_handoff():
        calls["checkpoint"] += 1
        return None if calls["checkpoint"] == 1 else checkpoint

    result = runtime.run_campaign(
        visible_paths=["src/model.py"], write_paths=["src/model.py"],
        max_steps=None, benchmark_time_only=True,
        deadline_epoch=time.time() + 60, promotion_handoff=promotion_handoff,
    )
    assert result["status"] == "T2_PROMOTION_HANDOFF"
    assert result["t2_promotion_handoff"] == checkpoint
    assert calls == {"run_one": 1, "checkpoint": 2}


def test_t2_promotion_handoff_deadline_and_failure_fail_closed_before_next_step():
    from types import SimpleNamespace
    import time

    def fake_runtime():
        runtime = object.__new__(V2OptimizationRuntime)
        runtime.campaign_id = "t2-campaign"
        runtime.graph = SimpleNamespace(
            set_admission_deadline=lambda *_args: None,
            graph_revision=lambda: 3,
        )
        runtime.queue = SimpleNamespace(set_campaign_admission_deadline=lambda *_args: None)
        runtime.plan = lambda: SimpleNamespace(reason="READY", graph_revision=3,
                                               candidates=[object()])
        runtime._repair_completed_invalid_optimizer_followups = lambda **_kwargs: None
        runtime._repair_unknown_candidate_followups = lambda **_kwargs: None
        runtime.stop = lambda **_kwargs: {"status": "STOP_REQUESTED"}
        runtime._finish_campaign_run = lambda result: result
        calls = []
        runtime.run_one = lambda **_kwargs: calls.append("run_one")
        return runtime, calls

    runtime, calls = fake_runtime()
    handoff_calls = []
    deadline_result = runtime.run_campaign(
        visible_paths=["src/model.py"], write_paths=["src/model.py"],
        max_steps=None, benchmark_time_only=True,
        deadline_epoch=time.time() + 60,
        deadline_stop_requested=lambda: True,
        promotion_handoff=lambda: handoff_calls.append("checkpoint"),
    )
    assert deadline_result["status"] == "DEADLINE_REACHED"
    assert calls == handoff_calls == []

    runtime, calls = fake_runtime()
    with pytest.raises(RuntimeError, match="checkpoint read failed"):
        runtime.run_campaign(
            visible_paths=["src/model.py"], write_paths=["src/model.py"],
            max_steps=None, benchmark_time_only=True,
            deadline_epoch=time.time() + 60,
            promotion_handoff=lambda: (_ for _ in ()).throw(
                RuntimeError("checkpoint read failed")),
        )
    assert calls == []


@pytest.mark.parametrize(("limit", "iteration", "reached"), [
    (None, 1, False), (None, 3, False),
    (1, 1, True), (2, 1, False), (2, 2, True),
])
def test_candidate_iteration_limit_none_means_no_iteration_cap(limit, iteration, reached):
    assert _candidate_iteration_limit_reached(limit, iteration) is reached


@pytest.mark.parametrize(("calls", "tokens", "expected_calls", "expected_tokens"), [
    (None, None, 0, 0), (1, None, 1, 0), (None, 100, 0, 100), (4, 12, 4, 12),
])
def test_optimizer_role_allocation_encodes_unlimited_quotas(calls, tokens,
                                                             expected_calls, expected_tokens):
    from types import SimpleNamespace

    allocation = _optimizer_role_allocation(
        SimpleNamespace(manifest_digest="a" * 64),
        SimpleNamespace(instance_id="optimizer-instance", role=SimpleNamespace(
            calls_per_instance=calls, tokens_per_instance=tokens,
        )),
    )
    assert allocation["calls_limit"] == expected_calls
    assert allocation["tokens_limit"] == expected_tokens
    assert allocation["token_upper_bound"] == (max(1, tokens // calls)
                                                 if tokens is not None and calls is not None else 1)


@pytest.mark.parametrize(("calls", "tokens", "campaign_token_cap"), [
    (None, None, None), (2, 200, 200),
])
def test_optimization_enqueue_and_claim_support_time_only_and_supervised_roles(
        tmp_path, calls, tokens, campaign_token_cap):
    import hashlib
    from types import SimpleNamespace

    from bananloop.budget_ledger import BudgetLedger
    from bananloop.contracts import CapabilityPolicyV2
    from bananloop.roles import (
        RoleDefinitionV1, RoleRegistryV1, TeamFactoryV1, TeamManifestAuthority, TeamRequestV1,
    )
    from bananloop.v2_optimization_runtime import V2OptimizationCandidateAdapter
    from bananloop.worker_queue import DurableWorkerQueue

    campaign_id = "time-campaign" if calls is None else "supervised-campaign"
    spec_hash = "b" * 64
    policy = CapabilityPolicyV2(
        tools=("read_file", "write_artifact"), read_paths=("src/**",),
        write_paths=("src/**",), backend="ISOLATED", network_access=False,
    )
    optimizer = RoleDefinitionV1(
        role_id="optimizer", adapter="codex", provider="openai", model="gpt-6-luna",
        model_version="pin-2026-11-03", prompt_digest="a" * 64,
        capability_policy=policy, context_fields=("campaign_goal",),
        min_instances=1, max_instances=1, calls_per_instance=calls, tokens_per_instance=tokens,
    )
    registry = RoleRegistryV1(registry_id="optimizer-test", version=1, roles=(optimizer,))
    team_request = TeamRequestV1(
        campaign_id=campaign_id, spec_hash=spec_hash, requested_instances={"optimizer": 1},
        available_agent_calls=calls, available_model_tokens=tokens,
    )
    manifest = TeamFactoryV1.build(registry, team_request,
                                   expected_registry_digest=registry.digest())
    db_path = tmp_path / f"{campaign_id}.sqlite3"
    caps = {"agent_calls": 10, "experiments": 10, "attempts": 10}
    if campaign_token_cap is not None:
        caps["model_tokens"] = campaign_token_cap
    ledger = BudgetLedger(db_path)
    ledger.create_root(campaign_id, caps)
    ledger.close()
    authority = TeamManifestAuthority(db_path)
    authority.pin(manifest)
    authority.close()
    queue = DurableWorkerQueue(db_path)
    member = manifest.members[0]
    context_digest = hashlib.sha256(b"ctx").hexdigest()
    binding = manifest.job_binding(
        member.instance_id, action_id="optimization:test", context_digest=context_digest,
    )
    request = {
        "campaign_id": campaign_id, "node_id": "optimization-node", "hypothesis_id": "h1",
        "source_snapshot_id": "c" * 40, "spec_hash": spec_hash, "node_revision": 1,
        "capability_manifest": {"visible_paths": ["src/model.py"],
                                 "write_paths": ["src/model.py"]},
        "team_manifest_digest": manifest.manifest_digest, "role_binding": binding,
    }
    adapter = object.__new__(V2OptimizationCandidateAdapter)
    adapter.queue = queue
    adapter.campaign_id = campaign_id
    pinned = {"manifest": manifest, "member": member,
              "spec": SimpleNamespace(budget=SimpleNamespace(max_model_tokens=campaign_token_cap)),
              "role": member.role}
    adapter._pinned = lambda *_args, **_kwargs: (request, pinned)
    try:
        enqueued = adapter.enqueue(node_id="optimization-node", visible_paths=["src/model.py"],
                                   hypothesis_id="h1")
        assert enqueued["state"] == "READY"
        claim = queue.claim(enqueued["job_id"], "optimization-worker", lease_seconds=30)
        assert claim["fence"]
        assert queue.get_job(enqueued["job_id"])["state"] == "LEASED"
        allocation = queue.conn.execute(
            "SELECT calls_limit FROM team_role_call_allocations WHERE campaign_id=?",
            (campaign_id,),
        ).fetchone()[0]
        assert allocation == (0 if calls is None else calls)
    finally:
        queue.close()


@pytest.mark.parametrize("path", [
    "../outside.py", "/absolute.py", "C:\\outside.py", ".git/config",
    "src/secrets.py", "src/evaluation_helper.py", "src/my_credentials.py",
    "src/.env.local", "src\\windows.py",
])
def test_optimizer_path_scope_rejects_traversal_and_private_material(path):
    with pytest.raises(V2OptimizationError):
        _safe_path(path)


def test_optimizer_proposal_is_bounded_and_rejects_empty_replacements():
    with pytest.raises(ValueError):
        OptimizationCandidateProposalV1(
            hypothesis_id="h1", rationale="bounded change", changes={"src/app.py": ""},
        )
    with pytest.raises(ValueError):
        OptimizationCandidateProposalV1(
            hypothesis_id="h1", rationale="bounded change",
            changes={f"src/file-{index}.py": "x" for index in range(17)},
        )


def test_optimizer_proposal_normalizes_one_string_limitation_losslessly():
    proposal = OptimizationCandidateProposalV1.model_validate({
        "hypothesis_id": "h1", "rationale": "bounded change",
        "changes": {"src/app.py": "candidate\n"},
        "limitations": "Needs follow-up testing.",
    })
    assert proposal.limitations == ("Needs follow-up testing.",)


def test_candidate_commit_reports_noop_output_clearly(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
    source_file = source / "model.py"
    source_file.write_text("baseline\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source), "add", "model.py"], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-qm", "source"], check=True)
    source_sha = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True,
    ).strip()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "model.py").write_text("baseline\n", encoding="utf-8")
    adapter = object.__new__(V2OptimizationCandidateAdapter)
    adapter.state_root = tmp_path / "state"
    adapter.campaign_id = "campaign-noop"

    with pytest.raises(V2OptimizationError, match="no effective file changes"):
        adapter._commit_candidate(
            {"source_repo": str(source), "source_snapshot_id": source_sha,
             "hypothesis_id": "noop"},
            workspace, ("model.py",), build_id="noop-build",
        )


def test_public_only_protocol_reports_no_holdout_without_dispatch(monkeypatch):
    from types import SimpleNamespace
    import bananloop.v2_optimization_runtime as runtime_module

    protocol = SimpleNamespace(
        tiers=(SimpleNamespace(tier="dev"), SimpleNamespace(tier="validation")),
        content_digest=lambda: "a" * 64,
    )

    class Authority:
        def __init__(self, _connection):
            pass

        def approved_protocol(self, _digest):
            return SimpleNamespace(protocol=protocol), None

    monkeypatch.setattr(runtime_module, "EvaluatorProtocolAuthority", Authority)
    runtime = object.__new__(runtime_module.V2OptimizationRuntime)
    runtime.graph = SimpleNamespace(
        conn=object(),
        campaign_spec=lambda: SimpleNamespace(
            evaluation=SimpleNamespace(approval_digest="b" * 64),
        ),
    )
    runtime.trusted_evaluator = SimpleNamespace(
        enqueue_repeatability=lambda **_kwargs: pytest.fail("must not dispatch an evaluator job"),
    )
    result = runtime._finalize_holdout(worker_id="test")
    assert result == {
        "status": "NOT_CONFIGURED", "tier": "holdout",
        "protocol_digest": "a" * 64,
        "reason": "The independently approved evaluator protocol has no HOLDOUT tier; none was run.",
    }


def test_final_optimization_report_resolves_parent_from_custom_registry_root(tmp_path, monkeypatch):
    from bananloop.contracts import RuntimePaths
    from bananloop.registry import CampaignRegistry
    from bananloop.v2_optimization_runtime import V2OptimizationRuntime

    repo = tmp_path / "source"
    repo.mkdir()
    custom_state = tmp_path / "custom-state"
    registry = CampaignRegistry(repo, paths=RuntimePaths.for_repo(repo, custom_state))
    parent, parent_state, _ = registry.reserve("parent goal", "parent-request")
    child, child_state, _ = registry.reserve("child goal", "child-request")
    parent_report_dir = parent_state / "reports"
    parent_report_dir.mkdir(parents=True)
    (parent_report_dir / f"v2-exploration-{parent.campaign_id}.json").write_text(
        json.dumps({"campaign_id": parent.campaign_id, "status": "PERSISTED_GRAPH_SNAPSHOT"}),
        encoding="utf-8",
    )
    parent_db = sqlite3.connect(parent_state / "campaign.sqlite3")
    try:
        parent_db.executescript("""
            CREATE TABLE campaigns (id INTEGER PRIMARY KEY, spec_hash TEXT, status TEXT);
            CREATE TABLE events (seq INTEGER PRIMARY KEY, event_type TEXT, payload_json TEXT);
            CREATE TABLE evaluator_verifier_receipts (
                proposal_digest TEXT, protocol_digest TEXT, approval_digest TEXT,
                decision TEXT, receipt_digest TEXT, campaign_id TEXT
            );
        """)
        parent_db.execute("INSERT INTO campaigns VALUES(1,'parent-spec','PAUSED_NEEDS_INPUT')")
        for role, request_id in (("researcher", "research-request"),
                                 ("independent_verifier", "protocol-review-request")):
            parent_db.execute(
                "INSERT INTO events VALUES(NULL,'V2_PROVIDER_CALL',?)",
                (json.dumps({"role_id": role, "request_id": request_id,
                             "status": "COMPLETED", "dispatched": True,
                             "usage": {"input_tokens": 10, "output_tokens": 5,
                                       "total_tokens": 15}}),),
            )
        parent_db.execute(
            "INSERT INTO evaluator_verifier_receipts VALUES(?,?,?,?,?,?)",
            ("proposal", "protocol", "approval", "APPROVE", "verifier-receipt",
             parent.campaign_id),
        )
        parent_db.commit()
    finally:
        parent_db.close()

    class ParentRef:
        parent_campaign_id = parent.campaign_id
        allocation_id = "allocation-1"

        def model_dump(self, *, mode):
            assert mode == "json"
            return {"parent_campaign_id": self.parent_campaign_id,
                    "allocation_id": self.allocation_id}

    class Spec:
        goal = "child goal"
        source_repo = str(repo)
        parent = ParentRef()

    class Graph:
        campaign_id = child.campaign_id

        def __init__(self):
            self.conn = sqlite3.connect(":memory:")
            self.conn.row_factory = sqlite3.Row
            self.conn.execute(
                "CREATE TABLE events (seq INTEGER PRIMARY KEY, event_type TEXT, payload_json TEXT)"
            )
            self.conn.execute(
                "CREATE TABLE evaluator_run_receipts (receipt_digest TEXT, "
                "candidate_snapshot_id TEXT, receipt_json TEXT, campaign_id TEXT)"
            )
            self.conn.execute(
                "CREATE TABLE evaluator_integration_evidence (evidence_digest TEXT, "
                "decision TEXT, baseline_run_receipt_digest TEXT, "
                "candidate_run_receipt_digest TEXT, campaign_id TEXT)"
            )

        def scheduling_snapshot(self):
            return {"nodes": [], "graph_revision": 0}

        def campaign_spec(self):
            return Spec()

    class NoChampion:
        def __init__(self, *_args):
            pass

        def current(self):
            return {"campaign_id": child.campaign_id, "snapshot_id": "candidate"}

    monkeypatch.setattr("bananloop.v2_optimization_runtime.EvaluatorProtocolAuthority", lambda _conn: object())
    monkeypatch.setattr("bananloop.champion_promotion.ChampionPromotionService", NoChampion)
    queue = registry.worker_queue()
    graph = Graph()
    for role, request_id in (("optimizer", "optimizer-request"),
                             ("integration_verifier", "integration-request")):
        graph.conn.execute(
            "INSERT INTO events(event_type,payload_json) VALUES('V2_PROVIDER_CALL',?)",
            (json.dumps({"role_id": role, "request_id": request_id,
                         "status": "COMPLETED", "dispatched": True,
                         "usage": {"input_tokens": 20, "output_tokens": 5,
                                   "total_tokens": 25}}),),
        )
    runtime = object.__new__(V2OptimizationRuntime)
    runtime.graph = graph
    runtime.queue = queue
    runtime.campaign_id = child.campaign_id
    runtime.state_root = child_state
    runtime._build_baseline_candidate_delta = lambda _champion: {
        "status": "INCOMPLETE", "comparison_table": [],
    }
    try:
        result = runtime._finish_campaign_run({
            "status": "ALL_NODES_COMPLETE", "steps": [], "holdout": {"status": "VERIFIED"},
        })
        final_report = json.loads(Path(result["final_report_path"]).read_text(encoding="utf-8"))
        assert final_report["campaign_id"] == parent.campaign_id
        assert final_report["optimization_campaign_id"] == child.campaign_id
        assert final_report["exploration_report"]["status"] == "PERSISTED_GRAPH_SNAPSHOT"
        assert [call["role_id"] for call in final_report["provider_calls"]] == [
            "researcher", "independent_verifier", "optimizer", "integration_verifier",
        ]
        rendered = Path(result["final_report_markdown_path"]).read_text(encoding="utf-8")
        for role in ("researcher", "independent_verifier", "optimizer", "integration_verifier"):
            assert f"| {role} |" in rendered
    finally:
        graph.conn.close()
        queue.close()


def test_deadline_finalization_stops_before_dispatching_another_step():
    from types import SimpleNamespace

    from bananloop.v2_optimization_runtime import V2OptimizationRuntime

    runtime = object.__new__(V2OptimizationRuntime)
    runtime.campaign_id = "campaign-deadline"
    runtime.plan = lambda: SimpleNamespace(
        candidates=[{"node_id": "next-optimization"}],
        reason="READY",
        graph_revision=7,
    )
    runtime.graph = SimpleNamespace(
        campaign_spec=lambda: SimpleNamespace(benchmark_integration_tier="dev"),
        set_admission_deadline=lambda *_args: None,
    )
    runtime.queue = SimpleNamespace(set_campaign_admission_deadline=lambda *_args: None)
    stopped = []
    runtime.stop = lambda *, reason: stopped.append(reason)
    runtime.run_one = lambda **_kwargs: (_ for _ in ()).throw(
        AssertionError("deadline reserve must prevent another dispatched step")
    )
    runtime._finish_campaign_run = lambda result: result

    result = runtime.run_campaign(
        visible_paths=["src"],
        benchmark_time_only=True,
        deadline_stop_requested=lambda: True,
        deadline_epoch=150,
    )

    assert result["status"] == "DEADLINE_REACHED"
    assert result["campaign_id"] == "campaign-deadline"
    assert result["steps_this_call"] == 0
    assert result["steps"] == []
    assert result["graph_revision"] == 7
    assert stopped == ["campaign deadline reached"]


@pytest.mark.parametrize("handoff", [False, True])
def test_time_only_drains_after_dev_refusal(monkeypatch, handoff):
    from types import SimpleNamespace

    from bananloop import v2_optimization_runtime as module
    from bananloop.trusted_evaluator import EvaluatorDeadlineAdmissionClosed

    runtime = object.__new__(module.V2OptimizationRuntime)
    runtime.campaign_id = "campaign"
    runtime.graph = SimpleNamespace(
        set_admission_deadline=lambda *_: None,
        graph_revision=lambda: 7,
    )
    runtime.queue = SimpleNamespace(set_campaign_admission_deadline=lambda *_: None)
    runtime.plan = lambda: SimpleNamespace(candidates=[object()], graph_revision=7)
    runtime._repair_completed_invalid_optimizer_followups = lambda **_: None
    runtime._repair_unknown_candidate_followups = lambda **_: None
    now = 100.0
    attempts = []
    stops = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def refuse(**_):
        attempts.append(now)
        raise EvaluatorDeadlineAdmissionClosed("not enough time")

    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now, sleep=sleep))
    runtime.run_one = refuse
    runtime.stop = lambda **_: stops.append(now)
    runtime._finish_campaign_run = lambda result: result

    result = runtime.run_campaign(
        visible_paths=["src"], benchmark_time_only=True, deadline_epoch=131.0,
        deadline_cleanup_handoff=handoff,
    )

    assert attempts == [100.0]
    assert stops == ([100.0] if handoff else [131.0])
    assert result["status"] == ("DEADLINE_DRAINING" if handoff else "DEADLINE_REACHED")
    assert result["steps"][0]["status"] == "EVALUATOR_REFUSED_BEFORE_DISPATCH"


def test_optimizer_model_bridge_exposes_only_allowlisted_text_and_gateway_writes():
    class Gateway:
        def __init__(self):
            self.writes = {}

        def read_file(self, path):
            assert path == "src/app.py"
            return "base\n"

        def write_file(self, path, content):
            self.writes[path] = content

    seen = {}

    def model_reply(public_input, **pinned):
        seen["input"] = public_input
        seen["pinned"] = pinned
        return {
            "hypothesis_id": "h1", "rationale": "improve ranker",
            "changes": {"src/app.py": "candidate\n"},
        }

    model_reply.last_usage = {"total_tokens": 12}
    gateway = Gateway()
    invoke = make_optimizer_invoke(model_reply)
    request = {
        "hypothesis_id": "h1",
        "role_binding": {
            "role_id": "optimizer", "adapter": "codex", "provider": "openai",
            "model": "gpt-6-luna", "model_version": "pin-1",
            "prompt_digest": "a" * 64,
        },
        "capability_manifest": {"visible_paths": ["src/app.py"]},
        "role_context": {"public_task": "improve the ranker"},
        "private_path": "/home/user/.ssh/id_ed25519",
        "evaluator_secret": "must-not-be-forwarded",
    }
    result = invoke(
        request, gateway, adapter="codex", provider="openai", model="gpt-6-luna",
        model_version="pin-1", prompt_digest="a" * 64, max_model_tokens=500,
    )

    assert seen["input"]["visible_documents"] == {"src/app.py": "base\n"}
    assert "private_path" not in seen["input"] and "evaluator_secret" not in seen["input"]
    assert gateway.writes == {"src/app.py": "candidate\n"}


def test_invalid_completed_optimizer_response_never_reaches_gateway_write():
    from bananloop.chatgpt_responses import CompletedInvalidModelResponse

    class Gateway:
        writes = []

        def read_file(self, _path):
            return "baseline\n"

        def write_file(self, path, content):
            self.writes.append((path, content))

    def malformed_reply(_public_input, **_pinned):
        raise CompletedInvalidModelResponse(
            "model did not produce strict JSON", request_id="resp-completed-invalid",
            usage={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            response_sha256="a" * 64,
        )

    malformed_reply.last_usage = {
        "input_tokens": 5, "output_tokens": 2, "total_tokens": 7,
    }
    invoke = make_optimizer_invoke(malformed_reply)
    request = {
        "hypothesis_id": "h1", "role_binding": {
            "role_id": "optimizer", "adapter": "codex", "provider": "openai",
            "model": "gpt-6-luna", "model_version": "pin",
            "prompt_digest": "b" * 64,
        },
        "capability_manifest": {"visible_paths": ["src/app.py"],
                                "write_paths": ["src/app.py"]},
        "role_context": {},
    }
    gateway = Gateway()
    with pytest.raises(CompletedInvalidModelResponse):
        invoke(request, gateway, adapter="codex", provider="openai", model="gpt-6-luna",
               model_version="pin", prompt_digest="b" * 64, max_model_tokens=100)
    assert gateway.writes == []


def test_completed_invalid_optimizer_restart_repair_and_deadline_fence(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bananloop.budget_ledger import BudgetLedger
    from bananloop.v2_optimization_runtime import V2OptimizationRuntime
    from bananloop.worker_queue import DurableWorkerQueue
    from bananloop.graph_store import GraphStoreError

    db = tmp_path / "registry.sqlite3"
    ledger = BudgetLedger(db)
    ledger.create_root("campaign-root", {"agent_calls": 3, "experiments": 3, "attempts": 3})
    ledger.close()
    queue = DurableWorkerQueue(db)
    queue.enqueue(
        job_id="opt-terminal-invalid", enqueue_key="enqueue-terminal-invalid",
        campaign_id="campaign-root", action_id="optimization:terminal-invalid",
        resource="agent_calls", upper_bound=1,
        resource_bounds={"agent_calls": 1, "experiments": 1, "attempts": 1},
        request={"node_id": "task-root", "source_snapshot_id": "a" * 40},
    )
    import time
    now = time.time()
    lease = queue.claim("opt-terminal-invalid", "worker", lease_seconds=300, now=now)
    queue.mark_dispatched("opt-terminal-invalid", "worker", lease["fence"], now=now + 1)
    from bananloop.chatgpt_responses import CompletedInvalidModelResponse
    from bananloop.v2_optimization_runtime import _settle_completed_invalid_optimizer_response
    _settle_completed_invalid_optimizer_response(
        queue, job_id="opt-terminal-invalid", worker_id="worker", lease=lease,
        node_id="task-root", error=CompletedInvalidModelResponse(
            "model did not produce strict JSON", request_id="resp-invalid",
            usage={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            response_sha256="c" * 64,
        ),
    )

    class Graph:
        def __init__(self, *, mutation_fails=False):
            class Connection:
                def execute(self, _sql):
                    return self

                @staticmethod
                def fetchone():
                    return (0,)

            self.conn = Connection()
            self.evaluator_protocols = object()
            self.responses = {}
            self.mutations = []
            self.mutation_fails = mutation_fails

        def campaign_spec(self):
            return SimpleNamespace(max_candidate_iterations=None)

        def scheduling_snapshot(self):
            return {"nodes": [{
                "node_id": "task-root", "phase": "OPTIMIZATION", "status": "READY",
                "payload": {"source_snapshot_id": "a" * 40,
                            "hypothesis_id": "h1", "hypothesis": "improve",
                            "candidate_iteration": 1},
            }]}

        def command_response(self, command):
            return self.responses.get(command)

        def graph_revision(self):
            return 0

        def mutate(self, request):
            if self.mutation_fails:
                raise GraphStoreError("graph node admission is closed at the campaign deadline")
            self.mutations.append(request)
            self.responses[request.idempotency_key] = {"status": "COMMITTED"}

    champion = {"campaign_id": "campaign-root", "snapshot_id": "a" * 40, "revision": 0}
    champion_state = {"value": None}
    monkeypatch.setattr("bananloop.v2_optimization_runtime.EvaluatorProtocolAuthority", lambda _conn: object())
    class Champion:
        def __init__(self, *_args):
            pass

        def current(self):
            if champion_state["value"] is None:
                from bananloop.champion_promotion import ChampionPromotionError
                raise ChampionPromotionError("champion has not been initialized")
            return champion_state["value"]

        def initialize(self, *, campaign_id, source_snapshot_id):
            assert campaign_id == "campaign-root"
            assert source_snapshot_id == "a" * 40
            champion_state["value"] = champion
            return champion
    monkeypatch.setattr("bananloop.champion_promotion.ChampionPromotionService", Champion)
    monkeypatch.setattr("bananloop.v2_optimization_runtime._run_git", lambda *_args: champion["snapshot_id"])
    monkeypatch.setattr("bananloop.v2_optimization_runtime.time.time", lambda: 10)
    monkeypatch.setattr("bananloop.worker_queue.time.time", lambda: 10)

    graph = Graph()
    runtime = object.__new__(V2OptimizationRuntime)
    runtime.graph, runtime.queue = graph, queue
    runtime.campaign_id, runtime.state_root = "campaign-root", tmp_path
    runtime._repair_completed_invalid_optimizer_followups(deadline_epoch=100)
    assert len(graph.mutations) == 1
    intent = queue.completed_invalid_optimizer_followup_intents("campaign-root")[0]
    assert intent["followup_payload"]["source_snapshot_id"] == champion["snapshot_id"]
    assert intent["champion_revision"] == 0
    non_scoring_summary = json.loads(intent["followup_payload"]["dev_summary"])
    assert non_scoring_summary["prior_outcome"] == "COMPLETED_INVALID_MODEL_RESPONSE"
    assert non_scoring_summary["scoring"] is False
    assert queue.get_job("opt-terminal-invalid")["state"] == "COMPLETED"
    runtime._repair_completed_invalid_optimizer_followups(deadline_epoch=100)
    assert len(graph.mutations) == 1

    restarted_graph = Graph()
    restarted_graph.responses = dict(graph.responses)
    restarted = object.__new__(V2OptimizationRuntime)
    restarted.graph, restarted.queue = restarted_graph, queue
    restarted.campaign_id, restarted.state_root = "campaign-root", tmp_path
    restarted._repair_completed_invalid_optimizer_followups(deadline_epoch=100)
    assert restarted_graph.mutations == []
    assert restarted_graph.command_response(intent["graph_command_id"]) is not None

    late_graph = Graph(mutation_fails=True)
    late = object.__new__(V2OptimizationRuntime)
    late.graph, late.queue = late_graph, queue
    late.campaign_id, late.state_root = "campaign-root", tmp_path
    # This intent already exists; the graph authority remains the last fence
    # if its deadline crosses after the durable intent but before mutation.
    try:
        late._repair_completed_invalid_optimizer_followups(deadline_epoch=100)
    except GraphStoreError:
        pass
    else:
        raise AssertionError("graph deadline fence must reject the crossed admission")
    assert late_graph.mutations == []
    monkeypatch.setattr("bananloop.v2_optimization_runtime.time.time", lambda: 100)
    late._repair_completed_invalid_optimizer_followups(deadline_epoch=100)
    assert late_graph.mutations == []
    queue.close()


def test_time_only_run_continues_after_settled_invalid_job_without_retry(monkeypatch):
    from types import SimpleNamespace

    from bananloop.v2_optimization_runtime import (
        CompletedInvalidOptimizerResponse, V2OptimizationRuntime,
    )

    runtime = object.__new__(V2OptimizationRuntime)
    runtime.campaign_id = "campaign"
    plans = [
        SimpleNamespace(candidates=[SimpleNamespace(node_id="task-root")],
                        reason="READY", graph_revision=1),
        SimpleNamespace(candidates=[SimpleNamespace(node_id="task-root")],
                        reason="READY", graph_revision=1),
        SimpleNamespace(candidates=[], reason="ALL_NODES_COMPLETE", graph_revision=2),
        SimpleNamespace(candidates=[], reason="ALL_NODES_COMPLETE", graph_revision=2),
    ]
    runtime.plan = lambda: plans.pop(0)
    runtime.graph = SimpleNamespace(
        campaign_spec=lambda: SimpleNamespace(benchmark_integration_tier="dev"),
        set_admission_deadline=lambda *_args: None,
        graph_revision=lambda: 2,
        command_response=lambda _command: {"status": "COMMITTED"},
    )
    intent = {"job_id": "opt-invalid", "graph_command_id": "followup-command",
              "followup_node_id": "task-followup"}
    runtime.queue = SimpleNamespace(
        set_campaign_admission_deadline=lambda *_args: None,
        completed_invalid_optimizer_followup_intents=lambda _campaign: [intent],
    )
    runtime._repair_completed_invalid_optimizer_followups = lambda **_kwargs: None
    runtime._repair_unknown_candidate_followups = lambda **_kwargs: None
    runtime._finalize_holdout = lambda **_kwargs: {"status": "NOT_CONFIGURED"}
    runtime._finish_campaign_run = lambda result: result
    calls = []

    def failed_once(**_kwargs):
        calls.append("dispatch")
        raise CompletedInvalidOptimizerResponse("opt-invalid", "task-root")

    runtime.run_one = failed_once
    monkeypatch.setattr("bananloop.v2_optimization_runtime.time.time", lambda: 100)
    result = runtime.run_campaign(
        visible_paths=["src"], benchmark_time_only=True, deadline_epoch=150,
    )
    assert calls == ["dispatch"]
    assert result["status"] == "ALL_NODES_COMPLETE"
    assert result["steps"] == [{
        "status": "OPTIMIZER_INVALID_OUTPUT_CONTINUED", "scoring": False,
        "job_id": "opt-invalid", "node_id": "task-root",
        "followup": {"status": "SCHEDULED", "node_id": "task-followup"},
    }]


def test_optimizer_receives_pinned_task_contract_read_only_outside_candidate_write_scope():
    from types import SimpleNamespace

    from bananloop.contracts import CapabilityPolicyV2
    from bananloop.v2_optimization_runtime import _validate_optimizer_paths

    instruction_path = ".benchmark-task-instruction.md"
    candidate_path = "benchmarks/autoresearchexam/solutions/sketched_newton/estimator.py"
    spec = SimpleNamespace(autonomy=SimpleNamespace(
        capability_policy=CapabilityPolicyV2(
            tools=("read_file", "write_file"),
            read_paths=(instruction_path, candidate_path),
            write_paths=(candidate_path,), backend="LOCAL", network_access=False,
        ),
        scope=SimpleNamespace(allowed_paths=(candidate_path,)),
    ))

    _validate_optimizer_paths(spec, (instruction_path, candidate_path), (candidate_path,))
    with pytest.raises(V2OptimizationError, match="write policy"):
        _validate_optimizer_paths(spec, (instruction_path, candidate_path), (instruction_path,))


def test_optimizer_can_read_training_data_without_write_capability():
    class Gateway:
        def __init__(self):
            self.writes = {}

        def read_file(self, path):
            return {"data/train.csv": "sex,survived\nfemale,1\n",
                    "src/model.json": '{"schema":"titanic-linear-v1"}',
                    ".benchmark-task-instruction.md": "records use g and H"}[path]

        def write_file(self, path, content):
            self.writes[path] = content

    seen = {}

    def model_reply(public_input, **_pinned):
        seen["input"] = public_input
        return {
            "hypothesis_id": "h1", "rationale": "fit bounded model weights",
            "changes": {"src/model.json": '{"schema":"titanic-linear-v1","weights":{}}'},
        }

    gateway = Gateway()
    request = {
        "hypothesis_id": "h1",
        "role_binding": {
            "role_id": "optimizer", "adapter": "codex", "provider": "openai",
            "model": "gpt-6-luna", "model_version": "pin-1",
            "prompt_digest": "a" * 64,
        },
        "capability_manifest": {
            "visible_paths": [".benchmark-task-instruction.md", "data/train.csv", "src/model.json"],
            "write_paths": ["src/model.json"],
        },
        "role_context": {"public_task": "improve Titanic accuracy"},
    }
    invoke = make_optimizer_invoke(model_reply)
    invoke(request, gateway, adapter="codex", provider="openai", model="gpt-6-luna",
           model_version="pin-1", prompt_digest="a" * 64, max_model_tokens=500)

    assert "female,1" in seen["input"]["visible_documents"]["data/train.csv"]
    assert seen["input"]["visible_documents"][".benchmark-task-instruction.md"] == "records use g and H"
    assert seen["input"]["writable_paths"] == ["src/model.json"]
    assert gateway.writes == {
        "src/model.json": '{"schema":"titanic-linear-v1","weights":{}}',
    }


def test_optimizer_cannot_write_read_only_training_data():
    class Gateway:
        def read_file(self, _path):
            return "training data"

        def write_file(self, *_args):
            pytest.fail("read-only training data must not reach write_file")

    def model_reply(_public_input, **_pinned):
        return {
            "hypothesis_id": "h1", "rationale": "try to tamper with training data",
            "changes": {"data/train.csv": "changed\n"},
        }

    request = {
        "hypothesis_id": "h1",
        "role_binding": {
            "role_id": "optimizer", "adapter": "codex", "provider": "openai",
            "model": "gpt-6-luna", "model_version": "pin-1",
            "prompt_digest": "a" * 64,
        },
        "capability_manifest": {
            "visible_paths": ["data/train.csv", "src/model.json"],
            "write_paths": ["src/model.json"],
        },
        "role_context": {"public_task": "improve Titanic accuracy"},
    }
    invoke = make_optimizer_invoke(model_reply)
    with pytest.raises(V2OptimizationError, match="write allowlist"):
        invoke(request, Gateway(), adapter="codex", provider="openai", model="gpt-6-luna",
               model_version="pin-1", prompt_digest="a" * 64, max_model_tokens=500)


def test_optimizer_model_bridge_rejects_changed_role_or_unapproved_path():
    def model_reply(*_args, **_kwargs):
        return {"hypothesis_id": "h1", "rationale": "x", "changes": {"src/app.py": "y"}}

    invoke = make_optimizer_invoke(model_reply)
    request = {
        "hypothesis_id": "h1", "role_binding": {"role_id": "optimizer"},
        "capability_manifest": {"visible_paths": ["src/app.py"]},
        "role_context": {},
    }
    with pytest.raises(V2OptimizationError, match="pinned OpenAI role"):
        invoke(request, object(), adapter="legacy", provider="openai", model="x",
               model_version="v", prompt_digest="a" * 64, max_model_tokens=10)



def test_final_report_labels_dev_comparison_without_claiming_validation():
    from bananloop.v2_optimization_runtime import _render_final_report_markdown
    report = {'campaign_id': 'dev-campaign', 'optimization_report': {
        'baseline_candidate_delta': {'status':'VERIFIED','tier':'dev','comparison_table':[{
            'tier':'DEV','metric_id':'task_score','baseline':-0.5,'candidate':-0.2,
            'delta':0.3,'directional_improvement':0.3}]}}}
    text = _render_final_report_markdown(report)
    assert '## DEV baseline / candidate / delta' in text
    assert '| DEV | task_score |' in text
    assert 'Validation baseline' not in text
