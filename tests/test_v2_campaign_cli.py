from __future__ import annotations

import json
import hashlib
import sqlite3
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ValidationError

from bananloop.budget_ledger import BudgetLedger
from bananloop.cli import cmd_v2_explore, cmd_v2_optimize, parser
from bananloop.capabilities import CapabilityPolicyV2
from bananloop.contracts import OptimizationCampaignSpecV2
from bananloop.contracts import RuntimePaths
from bananloop.graph_store import GraphRepository
from bananloop.registry import CampaignRegistry, RegistryError
from bananloop.v2_campaign_cli import (
    V2CampaignCLIError, _aggregate_reported_usage, _campaign_deadline,
    _model_token_budget_status,
    _optimization_hypothesis_is_executable,
    _protocol_review_terminal_status,
    _researcher_input_fields, _stage_protocol_review_attestation,
    _stage_local_content_review_evidence,
    _required_optimization_evaluator_calls,
    _minimum_fixture_optimization_evaluator_calls,
    _safe_failure_diagnostics,
    run_v2_explore,
)
from bananloop.v2_optimization_cli import (
    V2OptimizationCLIError, _record_provider_dispatch, _safe_paths,
    _saved_completed_run_report,
)
from bananloop.provider_observability import ProviderDispatchDeadlineExpired
from bananloop.v2_optimization_cli import run_v2_optimize


def test_model_token_budget_reports_per_call_and_campaign_overruns():
    status = _model_token_budget_status([
        {"dispatched": True, "usage": {"total_tokens": 9}},
        {"dispatched": True, "usage": {"total_tokens": 12}},
    ], per_call_limit=8, campaign_limit=20)

    assert status == {
        "model_token_usage_known": True,
        "model_tokens_observed": 21,
        "per_call_model_token_limit": 8,
        "campaign_model_token_limit": 20,
        "per_call_model_token_limit_breached": True,
        "campaign_model_token_limit_breached": True,
        "budget_breached": True,
    }


def test_provider_dispatch_event_is_durable_and_deadline_fenced(tmp_path):
    database = tmp_path / "campaign.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE events(event_type TEXT,payload_json TEXT,created_at TEXT)")
    _record_provider_dispatch(
        database,
        {"dispatch_id": "dispatch-1", "role_id": "optimizer", "model": "gpt-6-luna",
         "request_timeout_seconds": 12},
        deadline_epoch=time.time() + 60,
    )
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT event_type,payload_json,created_at FROM events"
        ).fetchone()
    assert row is not None and row[0] == "V2_PROVIDER_DISPATCH_ADMITTED"
    payload = json.loads(row[1])
    assert payload["dispatch_id"] == "dispatch-1"
    assert payload["role_id"] == "optimizer"
    assert payload["task_deadline_epoch"] > payload["admitted_at_epoch"]
    assert payload["admitted_at_utc"] == row[2]

    with pytest.raises(ProviderDispatchDeadlineExpired, match="deadline expired"):
        _record_provider_dispatch(
            database, {"dispatch_id": "late"}, deadline_epoch=time.time() - 1,
        )
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_model_token_budget_keeps_missing_provider_usage_unknown():
    status = _model_token_budget_status([
        {"dispatched": True, "usage": {"input_tokens": 10}},
    ], per_call_limit=8, campaign_limit=20)

    assert status["model_token_usage_known"] is False
    assert status["model_tokens_observed"] is None
    assert status["per_call_model_token_limit_breached"] is None
    assert status["budget_breached"] is False


def test_model_token_budget_retains_known_overrun_with_partial_receipts():
    status = _model_token_budget_status([
        {"role_id": "researcher", "dispatched": True, "usage": "UNKNOWN"},
        {"role_id": "independent_verifier", "dispatched": True,
         "usage": {"input_tokens": 3673, "output_tokens": 904, "total_tokens": 4577}},
        {"dispatched": False, "usage": {"total_tokens": 99999}},
    ], per_call_limit=2048, campaign_limit=5000)

    assert status["model_token_usage_known"] is False
    assert status["model_tokens_observed"] is None
    assert status["per_call_model_token_limit_breached"] is True
    assert status["campaign_model_token_limit_breached"] is None
    assert status["budget_breached"] is True


def test_partial_usage_cannot_claim_no_campaign_overrun_or_count_missing_as_zero():
    status = _model_token_budget_status([
        {"dispatched": True, "usage": {"total_tokens": 100}},
        {"dispatched": True, "usage": "UNKNOWN"},
    ], per_call_limit=2048, campaign_limit=200)
    assert status["model_tokens_observed"] is None
    assert status["campaign_model_token_limit_breached"] is None
    assert status["budget_breached"] is False
    assert status["per_call_model_token_limit_breached"] is None


def test_partial_history_campaign_lower_bound_can_prove_overrun():
    status = _model_token_budget_status([
        {"dispatched": True, "usage": {"total_tokens": 300}},
        {"dispatched": True, "usage": "UNKNOWN"},
    ], per_call_limit=2048, campaign_limit=250)
    assert status["model_token_usage_known"] is False
    assert status["model_tokens_observed"] is None
    assert status["campaign_model_token_limit_breached"] is True
    assert status["budget_breached"] is True


def test_equal_threshold_is_not_per_call_overrun():
    status = _model_token_budget_status([
        {"dispatched": True, "usage": {"total_tokens": 2048}},
    ], per_call_limit=2048, campaign_limit=5000)
    assert status["per_call_model_token_limit_breached"] is False


def test_protocol_review_status_matches_durable_approval_or_rejection():
    assert _protocol_review_terminal_status(
        pending=[], reviews=[{"decision": "APPROVE"}],
        approved_protocols=[{"approval_digest": "a" * 64}],
        has_write_scope=False,
    ) == "PROTOCOL_APPROVED_AWAITING_OPTIMIZATION_SCOPE"
    assert _protocol_review_terminal_status(
        pending=[], reviews=[{"decision": "REJECT"}],
        approved_protocols=[], has_write_scope=False,
    ) == "PROTOCOL_REJECTED"
    assert _protocol_review_terminal_status(
        pending=["b" * 64], reviews=[], approved_protocols=[],
        has_write_scope=False,
    ) == "PROTOCOL_REVIEW_PENDING"


def test_protocol_review_attestation_is_pinned_and_reused_from_campaign_state(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "attestation.json"
    source.write_text(json.dumps({
        "schema": "public-evaluator-attestation-v1",
        "summary": "Official public grader boundary.",
        "sources": [{
            "url": "https://github.com/bespokelabsai/AutoResearchExam/blob/"
                   "23c0d92e11af1dea821f972b5f0a739060958002/README.md",
            "commit": "23c0d92e11af1dea821f972b5f0a739060958002",
            "sha256": "f" * 64,
        }],
    }), encoding="utf-8")
    state_root = tmp_path / "state" / "campaign"
    spec_hash = "a" * 64

    digests = _stage_protocol_review_attestation(
        repo=repo, state_root=state_root, spec_hash=spec_hash,
        requested_path="attestation.json",
    )
    assert len(digests) == 1
    stored = state_root / "rpdi05" / "published" / digests[0]
    assert hashlib.sha256(stored.read_bytes()).hexdigest() == digests[0]
    assert _stage_protocol_review_attestation(
        repo=repo, state_root=state_root, spec_hash=spec_hash, requested_path=None,
    ) == digests

    stored.chmod(0o600)
    stored.write_text("tampered", encoding="utf-8")
    with pytest.raises(V2CampaignCLIError, match="missing or changed"):
        _stage_protocol_review_attestation(
            repo=repo, state_root=state_root, spec_hash=spec_hash, requested_path=None,
        )


def _repo(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    (repo / "README.md").write_text("public research task context\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "v2@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "v2 test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "public baseline"], check=True)
    return repo


def test_v2_usage_aggregation_keeps_scalar_tokens_from_nested_siwc_usage():
    calls = [
        {"dispatched": True, "usage": {"input_tokens": 993, "output_tokens": 972,
                                          "total_tokens": 1965, "attribution": {"a": {}}}},
        {"dispatched": True, "usage": {"input_tokens": 1163, "output_tokens": 1136,
                                          "total_tokens": 2299, "attribution": {"b": {}}}},
    ]
    assert _aggregate_reported_usage(calls) == {
        "input_tokens": 2156, "output_tokens": 2108, "total_tokens": 4264,
    }
    assert _aggregate_reported_usage([{"dispatched": True, "usage": "UNKNOWN"}]) == "UNKNOWN"


def test_failure_diagnostics_report_schema_location_without_echoing_model_input():
    class StrictOutput(BaseModel):
        decision: str

    with pytest.raises(ValidationError) as caught:
        StrictOutput.model_validate({"decision": {"private": "untrusted model payload"}})
    diagnostics = _safe_failure_diagnostics(caught.value)
    assert diagnostics
    assert "decision" in diagnostics[0]["location"]
    assert all("private" not in json.dumps(item) for item in diagnostics)


def test_failure_diagnostics_include_fixed_core_runtime_contract_message():
    from bananloop.v2_research_runtime import V2RuntimeError

    diagnostics = _safe_failure_diagnostics(
        V2RuntimeError("researcher must select exactly one registered experiment_id"),
    )
    assert diagnostics == [{
        "location": [],
        "type": "v2_runtime_contract",
        "message": "researcher must select exactly one registered experiment_id",
    }]
    assert "model response" not in json.dumps(diagnostics)


def test_failure_diagnostics_capture_code_location_without_exception_payload():
    def fail_with_untrusted_message():
        raise TypeError("private provider payload must not be copied")

    try:
        fail_with_untrusted_message()
    except TypeError as exc:
        diagnostics = _safe_failure_diagnostics(exc)
    assert diagnostics[0]["type"] == "python_exception"
    assert diagnostics[0]["message"] == "exception message omitted"
    assert "fail_with_untrusted_message" in json.dumps(diagnostics)
    assert "private provider payload" not in json.dumps(diagnostics)


def _args(repo, state_dir, **overrides):
    values = {
        "repo": str(repo), "state_dir": str(state_dir), "request_id": "owner-request-1",
        "goal": "Investigate a controlled toy mechanism", "read_path": ["README.md"],
        "max_agent_calls": 6, "max_model_tokens": 128, "max_iterations": 2,
        "optimization_write_path": [],
        "approve_up_to_calls": 0, "timeout_seconds": 60, "model": "gpt-6-luna",
        "protocol_review_attestation": None,
    }
    values.update(overrides)
    return Namespace(**values)


def test_cli_explore_is_a_separate_v2_route():
    args = parser().parse_args([
        "v2", "explore", "--goal", "test goal", "--read-path", "README.md",
    ])
    assert args.func is cmd_v2_explore
    assert args.approve_up_to_calls == 0
    assert args.model == "gpt-6-luna"
    assert args.max_agent_calls == 8
    assert args.max_evaluator_calls == 16
    assert args.evaluator_fixture is None
    assert args.approve_time_only_unlimited_calls is False
    assert args.protocol_review_attestation is None
    assert _researcher_input_fields(allow_registered_experiments=False) == frozenset({
        "protocol", "role_context", "visible_documents", "instruction",
        "available_research_memory",
    })
    assert "requires_protocol_intent" in _researcher_input_fields(
        allow_registered_experiments=False, require_protocol_intent=True,
    )
    assert "registered_experiments" in _researcher_input_fields(
        allow_registered_experiments=True,
    )


def test_cli_optimization_accepts_inherited_absolute_task_deadline():
    args = parser().parse_args([
        "v2", "optimize", "--campaign-id", "child-1", "--role-registry", "roles.json",
        "--visible-path", "src/model.py", "--write-path", "src/model.py",
        "--task-deadline-epoch", "1790000000.5",
    ])
    assert args.task_deadline_epoch == 1790000000.5


def test_v2_explore_stages_owner_attestation_before_no_model_preflight(tmp_path):
    repo = _repo(tmp_path)
    attestation_path = repo / "public-attestation.json"
    raw = json.dumps({
        "schema": "public-evaluator-attestation-v1",
        "summary": "Official public validation boundary.",
        "sources": [{
            "url": "https://github.com/bespokelabsai/AutoResearchExam/blob/"
                   "23c0d92e11af1dea821f972b5f0a739060958002/README.md",
            "commit": "23c0d92e11af1dea821f972b5f0a739060958002",
            "sha256": "f" * 64,
        }],
    }, sort_keys=True).encode("utf-8")
    attestation_path.write_bytes(raw)
    args = _args(
        repo, tmp_path / "campaign-state",
        protocol_review_attestation="public-attestation.json",
    )

    first = run_v2_explore(args)
    digest = hashlib.sha256(raw).hexdigest()
    assert first["protocol_review_evidence_digests"] == [digest]
    state_root = Path(first["state_dir"])
    stored = state_root / "rpdi05" / "published" / digest
    assert stored.read_bytes() == raw
    assert _stage_protocol_review_attestation(
        repo=repo, state_root=state_root, spec_hash=first["spec_hash"], requested_path=None,
    ) == (digest,)

    resumed = run_v2_explore(args)
    assert resumed["campaign_id"] == first["campaign_id"]
    assert resumed["protocol_review_evidence_digests"] == [digest]


@pytest.mark.parametrize(("repeats", "expected"), [(2, 8), (3, 12), (10, 40)])
def test_one_candidate_optimization_budget_covers_all_trusted_tiers(repeats, expected):
    assert _required_optimization_evaluator_calls(repeats) == expected


@pytest.mark.parametrize(("repeats", "expected"), [(2, 6), (3, 9), (10, 30)])
def test_public_only_optimization_budget_does_not_reserve_private_holdout(repeats, expected):
    assert _required_optimization_evaluator_calls(repeats, has_holdout=False) == expected


@pytest.mark.parametrize(("tiers", "expected"), [
    ((SimpleNamespace(tier="dev"), SimpleNamespace(tier="validation")), 3),
    ((SimpleNamespace(tier="dev"), SimpleNamespace(tier="validation"),
      SimpleNamespace(tier="holdout")), 4),
])
def test_fixture_parent_budget_minimum_includes_optional_holdout(tiers, expected):
    fixture = SimpleNamespace(tiers=tiers)
    assert _minimum_fixture_optimization_evaluator_calls(fixture) == expected


@pytest.mark.parametrize("repeats", [True, 0, 11, 3.0])
def test_optimization_budget_rejects_invalid_protocol_repeatability(repeats):
    with pytest.raises(V2CampaignCLIError, match="repeatability count is invalid"):
        _required_optimization_evaluator_calls(repeats)


@pytest.mark.parametrize(("selected", "expected"), [
    ({"id": "protocol_only", "experiment_id": None}, False),
    ({"id": "protocol_only", "experiment_id": ""}, False),
    ({"id": "registered_experiment", "experiment_id": "bench_public_seeds"}, True),
    ({"id": "legacy_hypothesis"}, True),
    ({"id": "public_candidate_plan", "experiment_id": None,
      "hypothesis": "Fusing elementwise ops reduces temporary allocation.",
      "next_experiment": "Implement one fusion and run the frozen public DEV panel.",
      "expected_evidence": "Aggregate speedup and equivalence status.",
      "falsification_condition": "Equivalence fails or speedup does not improve."}, True),
    ({"id": "incomplete_candidate_plan", "experiment_id": None,
      "hypothesis": "Fusing elementwise ops may help.",
      "next_experiment": "Try a fusion."}, False),
])
def test_protocol_only_hypothesis_does_not_start_optimization_child(selected, expected):
    assert _optimization_hypothesis_is_executable(selected) is expected


def test_optimization_budget_rejects_non_boolean_holdout_declaration():
    with pytest.raises(V2CampaignCLIError, match="HOLDOUT declaration is invalid"):
        _required_optimization_evaluator_calls(2, has_holdout=1)


@pytest.mark.parametrize("has_holdout", [False, True])
def test_completed_report_recovery_checks_frozen_holdout_policy(tmp_path, monkeypatch, has_holdout):
    import bananloop.v2_optimization_cli as cli_module

    state_root = tmp_path / "state"
    reports = state_root / "reports"
    reports.mkdir(parents=True)
    campaign_id = "c-" + "1" * 32
    (state_root / "campaign.sqlite3").write_bytes(b"test database placeholder")
    protocol_digest = "a" * 64
    report = {
        "campaign_id": campaign_id,
        "status": "ALL_NODES_COMPLETE",
        "baseline_candidate_delta": {"status": "VERIFIED"},
        "verification": [{"status": "INDEPENDENT_VERIFICATION_PASS"}],
        "integration_evidence": [],
        "holdout": {
            "status": "NOT_CONFIGURED", "tier": "holdout",
            "protocol_digest": protocol_digest,
        },
    }
    (reports / f"v2-optimization-{campaign_id}.json").write_text(
        json.dumps(report), encoding="utf-8",
    )

    class FakeSpec:
        evaluation = SimpleNamespace(
            protocol_id="are.public", version=1, content_sha256=protocol_digest,
            approval_digest="b" * 64,
        )

        def approved_hash(self):
            return "c" * 64

    class FakeGraph:
        conn = object()

        @staticmethod
        def campaign_spec():
            return FakeSpec()

        @staticmethod
        def close():
            pass

    protocol = SimpleNamespace(
        tiers=tuple(SimpleNamespace(tier=tier) for tier in (
            ("dev", "validation", "holdout") if has_holdout else ("dev", "validation")
        )),
        content_digest=lambda: protocol_digest,
    )

    class Authority:
        def __init__(self, _connection):
            pass

        @staticmethod
        def require_frozen_reference(*_args, **_kwargs):
            pass

        @staticmethod
        def approved_protocol(_digest):
            return SimpleNamespace(protocol=protocol), None

    monkeypatch.setattr(cli_module, "OptimizationCampaignSpecV2", FakeSpec)
    monkeypatch.setattr(cli_module.GraphRepository, "open", lambda *_args, **_kwargs: FakeGraph())
    monkeypatch.setattr(cli_module, "EvaluatorProtocolAuthority", Authority)
    result = _saved_completed_run_report(state_root, campaign_id)
    assert (result is None) is has_holdout


def test_evaluator_fixture_is_frozen_and_persisted_before_any_live_call(tmp_path):
    import base64
    import hashlib

    from bananloop.evaluator_fixture import EvaluatorFixtureV1
    from bananloop.graph_store import GraphRepository

    repo = _repo(tmp_path)
    state_dir = tmp_path / "campaign-state"
    fixture_path = tmp_path / "fixture.json"
    encode = lambda raw: base64.b64encode(raw).decode("ascii")
    fixture = EvaluatorFixtureV1.model_validate({
        "schema_version": 1,
        "evaluator_bundle_base64": encode(b"evaluator bundle"),
        "entrypoint": ["python3", "{evaluator}/evaluate.py"],
        "tiers": [
            {"tier": tier, "cases": [{"case_id": f"{tier}-1", "input_base64": encode(tier.encode())}]}
            for tier in ("dev", "holdout", "validation")
        ],
    })
    fixture_path.write_bytes(fixture.canonical_bytes())

    result = run_v2_explore(_args(
        repo, state_dir, evaluator_fixture=str(fixture_path),
    ))

    assert result["status"] == "READY_FOR_OWNER_APPROVAL"
    assert result["live_model_called"] is False
    state_root = Path(result["state_dir"])
    graph = GraphRepository.open(str(state_root / "campaign.sqlite3"), campaign_id=result["campaign_id"])
    try:
        spec = graph.campaign_spec()
        assert spec.evaluator_fixture_digest == fixture.content_digest()
        assert (state_root / "trusted-evaluator-fixture.json").is_file()
        published = state_root / "rpdi05" / "published" / fixture.content_digest()
        assert hashlib.sha256(published.read_bytes()).hexdigest() == fixture.content_digest()
    finally:
        graph.close()


def test_v2_exploration_budget_reserves_one_tool_free_protocol_review_call(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    spec, roles, _policy = _build_spec(
        repo, "Inspect a controlled task", ("README.md",),
        max_agent_calls=6, max_model_tokens=128, model="gpt-6-luna",
        optimization_write_paths=("README.md",),
    )
    researcher = roles.role("researcher")
    verifier = roles.role("independent_verifier")
    optimizer = roles.role("optimizer")
    integration_verifier = roles.role("integration_verifier")
    assert sum(role.calls_per_instance for role in roles.roles) <= spec.budget.max_agent_calls
    assert sum(role.tokens_per_instance for role in roles.roles) <= spec.budget.max_model_tokens
    assert researcher.calls_per_instance == 2
    assert verifier.calls_per_instance == 1
    assert optimizer.calls_per_instance == 1
    assert integration_verifier.calls_per_instance == 1
    assert researcher.min_instances == verifier.min_instances == 0
    assert optimizer.min_instances == integration_verifier.min_instances == 0
    assert verifier.capability_policy.tools == ()
    assert verifier.capability_policy.read_paths == ()
    assert verifier.capability_policy.write_paths == ()
    assert verifier.capability_policy.network_access is False


def test_v2_default_call_budget_preserves_exploration_and_funds_two_paired_epochs(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    spec, roles, _policy = _build_spec(
        repo, "Explore then optimize", ("README.md",),
        max_agent_calls=8, max_model_tokens=128, model="gpt-6-luna",
        optimization_write_paths=("README.md",),
    )
    assert spec.budget.max_agent_calls == 8
    assert spec.budget.max_evaluator_calls == 16
    assert roles.role("researcher").calls_per_instance == 2
    assert roles.role("independent_verifier").calls_per_instance == 1
    assert roles.role("optimizer").calls_per_instance == 2
    assert roles.role("integration_verifier").calls_per_instance == 2
    assert sum(role.calls_per_instance for role in roles.roles) == 7


def test_benchmark_auto_pivot_is_explicit_and_limited_to_one_exact_write_path(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    auto, _, _ = _build_spec(
        repo, "Benchmark-only auto pivot", ("README.md",),
        max_agent_calls=6, max_model_tokens=128, model="gpt-6-luna",
        optimization_write_paths=("README.md",), benchmark_auto_pivot=True,
    )
    assert auto.autonomy.mode == "FULL_AUTO"
    assert auto.autonomy.authorize_pivot(("README.md",)) == "AUTO_ALLOWED"
    assert auto.autonomy.authorize_pivot(("pyproject.toml",)) == "DENIED"
    assert auto.autonomy.scope.max_child_depth == 1
    assert auto.autonomy.scope.max_child_campaigns == 1
    assert "write_file" in auto.autonomy.capability_policy.tools
    assert "README.md" in auto.autonomy.capability_policy.write_paths

    supervised, _, _ = _build_spec(
        repo, "Ordinary supervised campaign", ("README.md",),
        max_agent_calls=6, max_model_tokens=128, model="gpt-6-luna",
        optimization_write_paths=("README.md",),
    )
    assert supervised.autonomy.mode == "SUPERVISED"
    assert supervised.autonomy.authorize_pivot(("README.md",)) == "APPROVAL_REQUIRED"


def test_benchmark_auto_pivot_rejects_missing_or_protected_write_scope(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    args = dict(max_agent_calls=6, max_model_tokens=128, model="gpt-6-luna",
                benchmark_auto_pivot=True)
    with pytest.raises(V2CampaignCLIError, match="exact Optimization write path"):
        _build_spec(repo, "No path", ("README.md",), **args)
    with pytest.raises(Exception):
        _build_spec(repo, "Protected path", ("validation/data.py",),
                    optimization_write_paths=("validation/data.py",), **args)


def test_benchmark_time_only_spec_has_no_resource_or_iteration_caps(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    spec, roles, _ = _build_spec(
        repo, "Public task time-only benchmark", ("candidate.py",),
        max_agent_calls=1000, max_model_tokens=128, model="gpt-6-luna",
        max_evaluator_calls=1000, max_iterations=1000,
        max_candidate_iterations=None, deadline_seconds=3600,
        max_experiments=1000, optimization_write_paths=("candidate.py",),
        evaluator_fixture_digest="a" * 64, benchmark_auto_pivot=True,
        benchmark_time_only=True,
    )

    assert spec.max_candidate_iterations is None
    assert spec.budget.deadline_seconds == 3600
    assert spec.time_only is True
    assert spec.budget.max_experiments is None
    assert spec.budget.max_attempts is None
    assert spec.budget.max_agent_calls is None
    assert spec.budget.max_evaluator_calls is None
    assert spec.budget.max_model_tokens is None
    assert roles.role("researcher").calls_per_instance is None
    assert roles.role("researcher").tokens_per_instance is None
    assert roles.role("optimizer").calls_per_instance is None
    assert roles.role("integration_verifier").calls_per_instance is None


def test_time_only_mode_rejects_supervised_or_capped_campaign(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    with pytest.raises(V2CampaignCLIError, match="time-only mode requires"):
        _build_spec(
            repo, "Invalid benchmark", ("candidate.py",),
            max_agent_calls=1000, max_model_tokens=128, model="gpt-6-luna",
            max_evaluator_calls=1000, max_iterations=1000,
            max_candidate_iterations=None, max_experiments=1000,
            optimization_write_paths=("candidate.py",),
            evaluator_fixture_digest="a" * 64, benchmark_time_only=True,
        )


def test_v2_explicit_candidate_iteration_cap_is_frozen_and_funded(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    spec, roles, _policy = _build_spec(
        repo, "Explore then optimize for two candidates", ("README.md",),
        max_agent_calls=7, max_model_tokens=128, model="gpt-6-luna",
        max_candidate_iterations=2,
        optimization_write_paths=("README.md",),
    )
    assert spec.max_candidate_iterations == 2
    assert spec.budget.max_experiments == 4
    assert roles.role("optimizer").calls_per_instance == 2
    assert roles.role("integration_verifier").calls_per_instance == 2
    restored = type(spec).model_validate_json(spec.model_dump_json())
    assert restored.approved_hash() == spec.approved_hash()


def test_optimization_child_agent_budget_scales_with_candidate_cap():
    from bananloop.v2_campaign_cli import (
        V2CampaignCLIError, _required_optimization_agent_calls,
    )

    assert _required_optimization_agent_calls(2, 2, 1) == 4
    assert _required_optimization_agent_calls(18, 18, 5) == 36
    with pytest.raises(V2CampaignCLIError, match="role call vector is invalid"):
        _required_optimization_agent_calls(2, 2, True)
    with pytest.raises(V2CampaignCLIError, match="cannot fund its candidate cap"):
        _required_optimization_agent_calls(4, 4, 5)


def test_v2_nine_call_budget_funds_three_paired_optimization_epochs(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    spec, roles, _policy = _build_spec(
        repo, "Explore then optimize", ("README.md",),
        max_agent_calls=9, max_model_tokens=128, model="gpt-6-luna",
        optimization_write_paths=("README.md",),
    )
    assert spec.budget.max_agent_calls == 9
    assert roles.role("researcher").calls_per_instance == 2
    assert roles.role("independent_verifier").calls_per_instance == 1
    assert roles.role("optimizer").calls_per_instance == 3
    assert roles.role("integration_verifier").calls_per_instance == 3
    assert sum(role.calls_per_instance for role in roles.roles) == 9


def test_v2_exploration_only_budget_funds_requested_five_iterations(tmp_path):
    from bananloop.v2_campaign_cli import _build_spec

    repo = _repo(tmp_path)
    spec, roles, _policy = _build_spec(
        repo, "Run five registered analyses", ("README.md",),
        max_agent_calls=6, max_model_tokens=60_000, model="gpt-6-luna",
        max_iterations=5,
    )

    assert {role.role_id for role in roles.roles} == {
        "researcher", "independent_verifier",
    }
    assert roles.role("researcher").calls_per_instance == 5
    assert roles.role("independent_verifier").calls_per_instance == 1
    assert sum(role.calls_per_instance for role in roles.roles) == spec.budget.max_agent_calls
    assert sum(role.tokens_per_instance for role in roles.roles) == spec.budget.max_model_tokens


def test_cli_optimize_is_a_separate_owner_approved_v2_route():
    args = parser().parse_args([
        "v2", "optimize", "--campaign-id", "child-123", "--role-registry", "roles.json",
        "--visible-path", "data/train.csv", "--visible-path", "src/model.json",
        "--write-path", "src/model.json",
    ])
    assert args.func is cmd_v2_optimize
    assert args.approve_up_to_calls is None
    assert args.max_steps == 8


def test_v2_optimization_cli_paths_preserve_read_write_boundary():
    visible, writable = _safe_paths(
        ["src/model.json", "data/train.csv"], ["src/model.json"],
    )
    assert visible == ["data/train.csv", "src/model.json"]
    assert writable == ["src/model.json"]

    with pytest.raises(V2OptimizationCLIError, match="members of visible paths"):
        _safe_paths(["data/train.csv"], ["src/model.json"])


def test_v2_optimization_cli_preflight_uses_frozen_spec_without_provider_auth(tmp_path, monkeypatch):
    import json

    from bananloop.roles import RoleDefinitionV1, RoleRegistryV1
    from bananloop.graph_store import AddNode, GraphRepository, MutateGraph
    from test_v2_pivot_saga import _campaign_db

    repo = _repo(tmp_path)
    (repo / "data").mkdir()
    (repo / "src").mkdir()
    (repo / "data" / "train.csv").write_text("x,target\n1,0\n", encoding="utf-8")
    (repo / "src" / "model.json").write_text('{"weight":0}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "data/train.csv", "src/model.json"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "bounded optimization source"], check=True)
    state_dir = tmp_path / "state"
    paths = RuntimePaths.for_repo(repo, state_dir)
    registry = CampaignRegistry(repo, paths=paths)
    goal = "Improve the bounded toy ranker using the frozen evaluator"
    entry, state_root, _ = registry.reserve(goal, "v2-optimize-preflight", activate=False)
    roles = RoleRegistryV1(
        registry_id="v2-optimize-preflight", version=1,
        roles=(
            RoleDefinitionV1(
                role_id="optimizer", adapter="codex", provider="openai",
                model="gpt-6-luna", model_version="offline-v1", prompt_digest="a" * 64,
                capability_policy=CapabilityPolicyV2(
                    tools=("read_file", "write_file", "commit_candidate"),
                    read_paths=("data/**", "src/**"), write_paths=("src/**",),
                    backend="LOCAL", network_access=False,
                ),
                context_fields=("campaign_goal", "node_id", "node_phase", "public_task",
                                "constraints", "evidence_refs", "dev_summary", "budget_remaining"),
                min_instances=0, max_instances=1,
                calls_per_instance=4, tokens_per_instance=400,
            ),
            RoleDefinitionV1(
                role_id="integration_verifier", adapter="codex", provider="openai",
                model="gpt-6-luna", model_version="offline-v1", prompt_digest="b" * 64,
                capability_policy=CapabilityPolicyV2(
                    tools=(), read_paths=(), write_paths=(), backend="ISOLATED",
                    network_access=False,
                ),
                context_fields=("campaign_goal", "public_task"),
                min_instances=0, max_instances=1,
                calls_per_instance=4, tokens_per_instance=400,
            ),
        ),
    )
    spec = OptimizationCampaignSpecV2.model_validate({
        "schema_version": 2, "mode": "OPTIMIZATION", "goal": goal,
        "source_repo": str(repo),
        "base_commit": subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
        ).strip(),
        "autonomy": {
            "mode": "SUPERVISED", "scope_digest": "c" * 64, "scope_version": 1,
            "capability_policy": {
                "tools": ["read_file", "write_file", "commit_candidate"],
                "read_paths": ["data/**", "src/**"], "write_paths": ["src/**"],
                "backend": "LOCAL", "network_access": False,
            },
        },
        "budget": {"max_agent_calls": 12, "max_evaluator_calls": 20},
        "role_registry_digest": roles.digest(),
        "evaluation": {
            "protocol_id": "preflight-protocol", "version": 1,
            "content_sha256": "d" * 64, "approval_digest": "e" * 64,
        },
    })
    _campaign_db(state_root / "campaign.sqlite3", spec)
    graph = GraphRepository.open(str(state_root / "campaign.sqlite3"), campaign_id=entry.campaign_id)
    try:
        graph.mutate(MutateGraph(
            command_id="add-cli-optimization-node", idempotency_key="add-cli-optimization-node",
            expected_graph_revision=graph.graph_revision(),
            changes=(AddNode(
                type="AddNode", node_id="cli-optimization", phase="OPTIMIZATION",
                payload={"source_snapshot_id": spec.base_commit,
                         "hypothesis_id": "improve-weight", "hypothesis": "Adjust the bounded model weight."},
            ),),
        ))
    finally:
        graph.close()
    budget = registry.budget_ledger()
    try:
        budget.create_root(entry.campaign_id, {
            "agent_calls": 12, "evaluator_calls": 20, "experiments": 5, "attempts": 8,
        })
    finally:
        budget.close()
    role_path = tmp_path / "roles.json"
    role_path.write_text(roles.model_dump_json(), encoding="utf-8")

    class NoAuthAllowed:
        def __init__(self):
            raise AssertionError("preflight must not read ChatGPT auth or dispatch a call")

    monkeypatch.setattr("bananloop.v2_optimization_cli.ChatGPTPlanAuth", NoAuthAllowed)
    frozen_bindings = []

    def accept_frozen_fixture(self, *args, **kwargs):
        frozen_bindings.append((args, kwargs))

    monkeypatch.setattr(
        "bananloop.v2_optimization_cli.EvaluatorProtocolAuthority.require_frozen_reference",
        accept_frozen_fixture,
    )
    # This fixture intentionally skips durable protocol approval persistence;
    # return the frozen protocol payload expected by the CLI's backend check.
    from types import SimpleNamespace
    monkeypatch.setattr(
        "bananloop.v2_optimization_cli.EvaluatorProtocolAuthority.approved_protocol",
        lambda _self, _digest: (
            SimpleNamespace(protocol=SimpleNamespace(execution_backend_id=None)),
            None,
        ),
    )
    result = run_v2_optimize(Namespace(
        repo=str(repo), state_dir=str(state_dir), campaign_id=entry.campaign_id,
        role_registry=str(role_path), visible_path=["data/train.csv", "src/model.json"],
        write_path=["src/model.json"], approve_up_to_calls=0, max_steps=8,
        timeout_seconds=60,
    ))
    assert result["status"] == "READY_FOR_OWNER_APPROVAL"
    assert result["scheduler_status"] != "NO_REMAINING_WORK"
    assert result["live_model_called"] is False
    assert frozen_bindings[0][1]["campaign_id"] == entry.campaign_id
    assert frozen_bindings[0][1]["spec_hash"] == spec.approved_hash()

    class MockAuth:
        def status(self):
            return {"connected": True}

    class MockOptimizer:
        def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer):
            assert approved_model == "gpt-6-luna" and timeout_seconds == 60
            self.call_observer = call_observer
            self.request_history = []

        def check_model(self):
            return None

        def __call__(self, public_input, **_pin):
            assert public_input == {"offline_cli_check": True}
            self.last_usage = {"total_tokens": 31}
            receipt = {
                "request_id": "resp_offline_cli_optimizer", "status": "COMPLETED",
                "dispatched": True, "usage": {"total_tokens": 31},
            }
            self.request_history.append(receipt)
            self.call_observer(receipt)
            return {
                "hypothesis_id": "improve-weight", "rationale": "Bounded offline CLI integration check.",
                "changes": {"src/model.json": '{"weight":1}\n'},
            }

    class MockVerifier:
        def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer):
            assert approved_model == "gpt-6-luna" and timeout_seconds == 60
            self.request_history = []

        def check_model(self):
            return None

        def _dispatch_verifier(self, *_args, **_kwargs):
            pytest.fail("the shared one-call allowance must stop before verifier dispatch")

    class RuntimeAfterPreflight:
        def __init__(self, **_kwargs):
            pass

        def plan(self):
            return SimpleNamespace(reason="READY")

        def run_campaign(self, **kwargs):
            kwargs["model_reply"](
                {"offline_cli_check": True}, adapter="codex", provider="openai",
                model="gpt-6-luna", model_version="offline-v1",
                prompt_digest="a" * 64, max_model_tokens=100,
            )
            assert kwargs["model_reply"].last_usage == {"total_tokens": 31}
            executor = kwargs["integration_verifier_executor"]
            member = executor.member
            kwargs["integration_verifier_executor"].dispatch({
                "role_binding": {
                    "team_manifest_digest": executor.manifest_digest,
                    "role_instance_id": member.instance_id,
                    "role_id": member.role.role_id, "provider": member.role.provider,
                    "model": member.role.model, "model_version": member.role.model_version,
                    "adapter": member.role.adapter, "prompt_digest": member.role.prompt_digest,
                },
            }, None)
            return {"status": "SHOULD_NOT_REACH"}

    monkeypatch.setattr("bananloop.v2_optimization_cli.ChatGPTPlanAuth", MockAuth)
    monkeypatch.setattr("bananloop.v2_optimization_cli.V2OptimizationRuntime", RuntimeAfterPreflight)
    approved = run_v2_optimize(Namespace(
        repo=str(repo), state_dir=str(state_dir), campaign_id=entry.campaign_id,
        role_registry=str(role_path), visible_path=["data/train.csv", "src/model.json"],
        write_path=["src/model.json"], approve_up_to_calls=1, max_steps=1,
        timeout_seconds=60,
    ), optimizer_factory=MockOptimizer, verifier_factory=MockVerifier)
    assert approved["status"] == "OWNER_APPROVAL_REQUIRED"
    assert approved["provider_call_attempts"] == 1
    assert approved["live_model_called"] is True
    assert approved["automatic_replay"] is False
    assert Path(approved["report_path"]).is_file()
    assert approved["request_history"]["optimizer"][0]["request_id"] == "resp_offline_cli_optimizer"
    transport_marker = object()
    forwarded_transport = []

    class ProductionAdapterWithInjectedTransport(MockOptimizer):
        def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer,
                     transport_factory, dispatch_observer, dispatch_guard,
                     http_invocation_observer):
            assert transport_factory is transport_marker
            assert callable(dispatch_observer) and callable(dispatch_guard)
            assert callable(http_invocation_observer)
            forwarded_transport.append(transport_factory)
            super().__init__(
                _auth, approved_model=approved_model, timeout_seconds=timeout_seconds,
                call_observer=call_observer,
            )

    monkeypatch.setattr(
        "bananloop.v2_optimization_cli.ChatGPTPlanOptimizer",
        ProductionAdapterWithInjectedTransport,
    )
    injected = run_v2_optimize(Namespace(
        repo=str(repo), state_dir=str(state_dir), campaign_id=entry.campaign_id,
        role_registry=str(role_path), visible_path=["data/train.csv", "src/model.json"],
        write_path=["src/model.json"], approve_up_to_calls=1, max_steps=1,
        timeout_seconds=60,
    ), verifier_factory=MockVerifier, optimizer_transport_factory=transport_marker)
    assert forwarded_transport == [transport_marker]
    assert injected["provider_call_attempts"] == 1
    assert injected["automatic_replay"] is False
    conn = __import__("sqlite3").connect(state_root / "campaign.sqlite3")
    try:
        receipt = json.loads(conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_PROVIDER_CALL'",
        ).fetchone()[0])
        assert receipt["role_id"] == "optimizer"
        assert receipt["request_id"] == "resp_offline_cli_optimizer"
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='V2_PROVIDER_CALL'",
        ).fetchone()[0] == 2
    finally:
        conn.close()

    class ErrorOptimizer(MockOptimizer):
        def __call__(self, *_args, **_kwargs):
            from bananloop.chatgpt_responses import ChatGPTPlanResponseError

            receipt = {
                "request_id": "resp_fake_plan_error", "status": "FAILED",
                "dispatched": True, "usage": "UNKNOWN",
            }
            self.request_history.append(receipt)
            self.call_observer(receipt)
            raise ChatGPTPlanResponseError(
                "ChatGPT model request did not complete: PRIVATE_PROVIDER_PAYLOAD",
            )

    failed = run_v2_optimize(Namespace(
        repo=str(repo), state_dir=str(state_dir), campaign_id=entry.campaign_id,
        role_registry=str(role_path), visible_path=["data/train.csv", "src/model.json"],
        write_path=["src/model.json"], approve_up_to_calls=1, max_steps=1,
        timeout_seconds=60,
    ), optimizer_factory=ErrorOptimizer, verifier_factory=MockVerifier)
    assert failed["status"] == "RUN_FAILED"
    assert failed["failure_type"] == "ChatGPTPlanResponseError"
    assert failed["failure_diagnostics"] == [{
        "location": [], "type": "chatgpt_response",
        "message": "provider failure, details withheld",
    }]
    assert "PRIVATE_PROVIDER_PAYLOAD" not in json.dumps(failed)
    failed_report = json.loads(Path(failed["report_path"]).read_text(encoding="utf-8"))
    assert failed_report["failure_diagnostics"] == failed["failure_diagnostics"]
    assert failed_report["request_history"]["optimizer"][0]["request_id"] == "resp_fake_plan_error"
    assert "PRIVATE_PROVIDER_PAYLOAD" not in json.dumps(failed_report)
    assert failed["provider_call_attempts"] == 1
    assert failed["automatic_replay"] is False

    # Simulate a process/reporting failure after the runtime durably completed
    # the graph. Recovery must finalize from the saved trusted evidence without
    # reconstructing provider clients or dispatching another request.
    saved_report = {
        "campaign_id": entry.campaign_id,
        "status": "ALL_NODES_COMPLETE",
        "baseline_candidate_delta": {"status": "VERIFIED"},
        "integration_evidence": [{"decision": "PASS"}],
        "holdout": {"status": "VERIFIED"},
        "provider_calls": [
            {"request_id": "previous-live-call"},
            {"request_id": "resp_fake_plan_error"},
        ],
    }
    reports_dir = state_root / "reports"
    reports_dir.mkdir(exist_ok=True)
    (reports_dir / f"v2-optimization-{entry.campaign_id}.json").write_text(
        json.dumps(saved_report), encoding="utf-8",
    )
    reset_conn = __import__("sqlite3").connect(state_root / "campaign.sqlite3")
    try:
        reset_conn.execute("ALTER TABLE campaigns ADD COLUMN updated_at TEXT")
        reset_conn.execute("UPDATE campaigns SET status='READY' WHERE id=1")
        reset_conn.commit()
    finally:
        reset_conn.close()

    class CompletedRuntime:
        def __init__(self, **_kwargs):
            pass

        def plan(self):
            return SimpleNamespace(reason="ALL_NODES_COMPLETE")

        def run_campaign(self, **kwargs):
            assert "model_reply" not in kwargs
            assert "integration_verifier_executor" not in kwargs
            return {"status": "ALL_NODES_COMPLETE", "campaign_id": entry.campaign_id}

    monkeypatch.setattr("bananloop.v2_optimization_cli.ChatGPTPlanAuth", NoAuthAllowed)
    monkeypatch.setattr("bananloop.v2_optimization_cli.V2OptimizationRuntime", CompletedRuntime)
    recovered = run_v2_optimize(Namespace(
        repo=str(repo), state_dir=str(state_dir), campaign_id=entry.campaign_id,
        role_registry=str(role_path), visible_path=["data/train.csv", "src/model.json"],
        write_path=["src/model.json"], approve_up_to_calls=0, max_steps=8,
        timeout_seconds=60,
    ))
    assert recovered["status"] == "ALL_NODES_COMPLETE"
    assert recovered["recovery_mode"] == "FINALIZATION_ONLY"
    assert recovered["provider_call_attempts"] == 0
    assert recovered["campaign_provider_call_count"] == 2
    assert recovered["live_model_called"] is False
    assert recovered["campaign_terminal_status"] == "GOAL_MET"
    assert Path(recovered["recovery_report_path"]).is_file()
    recovery_json = json.loads(Path(recovered["recovery_report_path"]).read_text(encoding="utf-8"))
    assert recovery_json["recovery_report_path"] == recovered["recovery_report_path"]
    assert recovery_json["campaign_provider_call_count"] == 2
    terminal_conn = __import__("sqlite3").connect(state_root / "campaign.sqlite3")
    try:
        assert terminal_conn.execute("SELECT status FROM campaigns WHERE id=1").fetchone()[0] == "GOAL_MET"
    finally:
        terminal_conn.close()


@pytest.mark.parametrize(
    ("full_auto", "saga_mutation"),
    [(False, None), (True, None), (True, "inactive"), (True, "proposal")],
)
def test_completed_pivot_child_finalizes_parent_from_frozen_approval_lineage(
    tmp_path, full_auto, saga_mutation,
):
    from types import SimpleNamespace

    from bananloop.v2_optimization_cli import (
        V2OptimizationCLIError, _mark_parent_campaign_complete,
    )

    repo = _repo(tmp_path)
    state_dir = tmp_path / "registry-state"
    registry = CampaignRegistry(repo, paths=RuntimePaths.for_repo(repo, state_dir))
    parent, parent_state, _ = registry.reserve("Complete approved research campaign", "parent-finalize")
    child_entry, child_state, _ = registry.reserve("Completed child", "child-finalize")
    child_id = child_entry.campaign_id
    parent_spec_hash = "1" * 64
    child_spec_hash = "2" * 64
    proposal_id = "pivot-" + "3" * 24
    proposal_digest = "4" * 64
    decision_id = f"auto:{proposal_digest}" if full_auto else "owner-approval-1"
    handoff_digest = "5" * 64
    protocol_approval = "6" * 64
    parent_db = parent_state / "campaign.sqlite3"
    conn = __import__("sqlite3").connect(parent_db)
    try:
        conn.executescript("""
            CREATE TABLE campaigns (
                id INTEGER PRIMARY KEY, spec_hash TEXT NOT NULL, status TEXT NOT NULL,
                updated_at TEXT NOT NULL, spec_json TEXT NOT NULL
            );
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE v2_pivot_decisions (
                request_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, digest TEXT NOT NULL,
                decision TEXT NOT NULL, status TEXT NOT NULL
            );
        """)
        mode = "FULL_AUTO" if full_auto else "SUPERVISED"
        status = "READY" if full_auto else "PAUSED_NEEDS_INPUT"
        conn.execute("INSERT INTO campaigns VALUES(1,?,?,'now',?)",
                     (parent_spec_hash, status, json.dumps({"autonomy": {"mode": mode}})))
        if full_auto:
            conn.execute("""CREATE TABLE v2_pivot_sagas (
                allocation_id TEXT, parent_campaign_id TEXT, parent_spec_hash TEXT,
                child_id TEXT, child_spec_hash TEXT, state TEXT, decision_json TEXT, proposal_json TEXT
            )""")
            conn.execute("INSERT INTO v2_pivot_sagas VALUES(?,?,?,?,?,?,?,?)", (
                "allocation-1", parent.campaign_id, parent_spec_hash, child_id, child_spec_hash,
                "STALE" if saga_mutation == "inactive" else "ACTIVE",
                json.dumps({"authorization": "FULL_AUTO_SCOPE", "approval": None, "decision_id": decision_id}),
                json.dumps({
                    "proposal_id": proposal_id,
                    "digest": "0" * 64 if saga_mutation == "proposal" else proposal_digest,
                    "spec_hash": parent_spec_hash,
                }),
            ))
        else:
            conn.execute(
                "INSERT INTO v2_pivot_decisions VALUES(?,?,?,?,?)",
                (decision_id, proposal_id, proposal_digest, "approve", "APPROVED"),
            )
        conn.commit()
    finally:
        conn.close()
    child_db = __import__("sqlite3").connect(child_state / "campaign.sqlite3")
    try:
        child_db.executescript("""
            CREATE TABLE campaigns (id INTEGER PRIMARY KEY, spec_hash TEXT, status TEXT);
            CREATE TABLE evaluator_protocol_handoffs (
                handoff_digest TEXT NOT NULL, child_spec_hash TEXT NOT NULL,
                approval_digest TEXT NOT NULL, parent_campaign_id TEXT NOT NULL,
                child_campaign_id TEXT NOT NULL
            );
        """)
        child_db.execute(
            "INSERT INTO campaigns VALUES(1,?,'GOAL_MET')", (child_spec_hash,),
        )
        child_db.execute(
            "INSERT INTO evaluator_protocol_handoffs VALUES(?,?,?,?,?)",
            (handoff_digest, child_spec_hash, protocol_approval,
             parent.campaign_id, child_id),
        )
        child_db.commit()
    finally:
        child_db.close()
    reports = parent_state / "reports"
    reports.mkdir()
    report_path = reports / f"v2-final-{parent.campaign_id}.json"
    report_path.write_text(json.dumps({
        "campaign_id": parent.campaign_id, "status": "ALL_NODES_COMPLETE",
        "optimization_campaign_id": child_id,
        "exploration_report": {"protocol_review": {"approval_digest": protocol_approval}},
    }), encoding="utf-8")

    parent_ref = SimpleNamespace(
            parent_campaign_id=parent.campaign_id,
            parent_spec_hash=parent_spec_hash,
            allocation_id="allocation-1",
            pivot_decision_id=decision_id,
            approval_request_id=None if full_auto else decision_id,
            pivot_proposal_id=proposal_id,
            pivot_proposal_digest=proposal_digest,
            protocol_handoff_digest=handoff_digest,
        )

    class ChildSpec:
        parent = parent_ref
        benchmark_integration_tier = "validation" if full_auto else None

        def approved_hash(self):
            return child_spec_hash

    result_payload = {
        "campaign_id": child_id, "status": "ALL_NODES_COMPLETE",
    }
    if saga_mutation is not None:
        with pytest.raises(V2OptimizationCLIError, match="frozen child lineage"):
            _mark_parent_campaign_complete(
                result_payload, spec=ChildSpec(),
                database=child_state / "campaign.sqlite3", registry=registry,
            )
        parent_conn = __import__("sqlite3").connect(parent_db)
        try:
            assert parent_conn.execute("SELECT status FROM campaigns WHERE id=1").fetchone()[0] == "READY"
            assert parent_conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='V2_CAMPAIGN_TERMINAL'",
            ).fetchone()[0] == 0
        finally:
            parent_conn.close()
        return

    result = _mark_parent_campaign_complete(
        result_payload, spec=ChildSpec(), database=child_state / "campaign.sqlite3", registry=registry,
    )
    assert result["parent_campaign_terminal_status"] == "GOAL_MET"
    final_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert final_report["campaign_terminal_status"] == "GOAL_MET"
    parent_conn = __import__("sqlite3").connect(parent_db)
    try:
        assert parent_conn.execute("SELECT status FROM campaigns WHERE id=1").fetchone()[0] == "GOAL_MET"
        assert parent_conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='V2_CAMPAIGN_TERMINAL'",
        ).fetchone()[0] == 1
    finally:
        parent_conn.close()

    _mark_parent_campaign_complete({
        "campaign_id": child_id, "status": "ALL_NODES_COMPLETE",
    }, spec=ChildSpec(), database=child_state / "campaign.sqlite3", registry=registry)
    parent_conn = __import__("sqlite3").connect(parent_db)
    try:
        assert parent_conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='V2_CAMPAIGN_TERMINAL'",
        ).fetchone()[0] == 1
    finally:
        parent_conn.close()


def test_cli_entrypoint_creates_persisted_v2_campaign_without_auth(tmp_path):
    repo = _repo(tmp_path)
    command = [
        sys.executable, "-m", "bananloop.cli", "v2", "explore",
        "--repo", str(repo), "--state-dir", str(tmp_path / "state"),
        "--request-id", "cli-entrypoint", "--goal", "Test a controlled toy question",
        "--read-path", "README.md",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "READY_FOR_OWNER_APPROVAL"
    assert payload["profile"] == "FULL" and payload["live_model_called"] is False
    assert (tmp_path / "state" / "campaigns" / payload["campaign_id"] / "campaign.sqlite3").is_file()


def test_v2_cli_prepares_full_campaign_without_provider_call_and_resumes_same_spec(tmp_path):
    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"
    args = _args(repo, state_dir)
    registry = CampaignRegistry(repo, paths=RuntimePaths.for_repo(repo, state_dir))
    active_entry, _, _ = registry.reserve("Keep existing selected campaign", "existing-active")
    first = run_v2_explore(args)
    assert first["status"] == "READY_FOR_OWNER_APPROVAL"
    assert first["profile"] == "FULL" and first["live_model_called"] is False

    registry_conn = registry._connect()
    try:
        assert registry_conn.execute(
            "SELECT active_campaign_id FROM project_meta WHERE id=1",
        ).fetchone()[0] == active_entry.campaign_id
    finally:
        registry_conn.close()
    entry, state_root, _ = registry.reserve(args.goal, args.request_id)
    graph = GraphRepository.open(str(state_root / "campaign.sqlite3"), campaign_id=entry.campaign_id)
    queue = registry.worker_queue()
    ledger = registry.budget_ledger()
    try:
        assert graph.campaign_spec().approved_hash() == first["spec_hash"]
        nodes = graph.scheduling_snapshot()["nodes"]
        assert len(nodes) == 1 and nodes[0]["node_id"] == "explore-initial"
        assert queue.campaign_control(entry.campaign_id)["state"] == "RUNNING"
        assert ledger.snapshot(entry.campaign_id)["agent_calls"]["cap"] == 6
        assert ledger.snapshot(entry.campaign_id)["model_tokens"]["cap"] == 768
    finally:
        ledger.close()
        queue.close()
        graph.close()

    replay = run_v2_explore(args)
    assert replay["campaign_id"] == first["campaign_id"]
    assert replay["spec_hash"] == first["spec_hash"]


def test_v2_cli_requires_exact_owner_call_approval_before_auth_or_inference(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"

    class NoAuthAllowed:
        def __init__(self):
            raise AssertionError("auth must not be read without explicit call approval")

    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanAuth", NoAuthAllowed)
    result = run_v2_explore(_args(repo, state_dir))
    assert result["status"] == "READY_FOR_OWNER_APPROVAL"


def test_time_only_requires_explicit_unlimited_call_authorization_and_keeps_supervised_gate(
        tmp_path, monkeypatch):
    from bananloop.evaluator_fixture import EvaluatorFixtureV1

    repo = _repo(tmp_path)
    fixture_path = tmp_path / "fixture.json"
    fixture = EvaluatorFixtureV1.model_validate({
        "schema_version": 1, "evaluator_bundle_base64": "eyJmYWtlIjoxfQ==",
        "execution_backend_id": "autoresearchexam-public-v1",
        "entrypoint": ["python3", "{evaluator}/evaluate.py"],
        "tiers": [
            {"tier": tier, "cases": [{"case_id": tier, "input_base64": "eA=="}]}
            for tier in ("dev", "validation")
        ],
    })
    fixture_path.write_bytes(fixture.canonical_bytes())
    scoped = {
        "benchmark_auto_pivot": True, "benchmark_time_only": True,
        "optimization_write_path": ["README.md"],
        "evaluator_fixture": str(fixture_path), "deadline_seconds": 300,
        "task_deadline_epoch": time.time() + 300,
    }

    class UnexpectedAuth:
        def __init__(self):
            raise AssertionError("unapproved Time Only campaign must not access model auth")

    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanAuth", UnexpectedAuth)
    waiting = run_v2_explore(_args(repo, tmp_path / "state-waiting", **scoped))
    assert waiting["status"] == "READY_FOR_OWNER_APPROVAL"
    assert waiting["live_model_called"] is False
    root_ledger = BudgetLedger(tmp_path / "state-waiting" / "campaign-registry.sqlite3")
    try:
        snapshot = root_ledger.snapshot(waiting["campaign_id"])
        assert set(snapshot) == {
            "agent_calls", "evaluator_calls", "evaluation_units",
            "experiments", "attempts", "model_tokens",
        }
        assert all(item["cap"] is None for item in snapshot.values())
    finally:
        root_ledger.close()
    # Emulate the registry created by the pre-fix CLI, which omitted this
    # resource dimension. A same-request replay safely materializes the
    # authorized unlimited dimension before pivot escrow.
    root_ledger = BudgetLedger(tmp_path / "state-waiting" / "campaign-registry.sqlite3")
    root_ledger.conn.execute(
        "DELETE FROM budget_accounts WHERE campaign_id=? AND resource='evaluation_units'",
        (waiting["campaign_id"],),
    )
    root_ledger.close()
    replayed = run_v2_explore(_args(repo, tmp_path / "state-waiting", **scoped))
    assert replayed["campaign_id"] == waiting["campaign_id"]
    assert replayed["live_model_called"] is False
    root_ledger = BudgetLedger(tmp_path / "state-waiting" / "campaign-registry.sqlite3")
    try:
        assert root_ledger.snapshot(waiting["campaign_id"])["evaluation_units"]["cap"] is None
    finally:
        root_ledger.close()

    class AuthReached(RuntimeError):
        pass

    def authorized_auth():
        raise AuthReached("explicit Time Only authorization reached provider auth boundary")

    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanAuth", authorized_auth)
    with pytest.raises(AuthReached, match="explicit Time Only authorization"):
        run_v2_explore(_args(
            repo, tmp_path / "state-approved", **scoped,
            approve_time_only_unlimited_calls=True,
        ))


def test_v2_cli_live_allowance_uses_pinned_mock_transport_and_resumes(
        tmp_path, monkeypatch, capsys, offline_lease_supervision):
    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"
    calls = []

    class MockAuth:
        def status(self):
            return {"connected": True}

    class MockResearcher:
        last_usage = None
        last_request_id = None

        def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer=None,
                     input_fields=None):
            assert approved_model == "gpt-6-luna" and timeout_seconds == 60
            self.call_observer = call_observer
            self.request_history = []

        def check_model(self):
            return None

        def __call__(self, public_input, **pin):
            calls.append(public_input)
            receipt = {"request_id": None, "status": "COMPLETED",
                       "dispatched": True, "usage": "UNKNOWN"}
            self.request_history.append(receipt)
            if self.call_observer:
                self.call_observer(receipt)
            assert pin["provider"] == "openai" and pin["model"] == "gpt-6-luna"
            text = f"controlled public observation {len(calls)}"
            if public_input["role_context"].get("evidence_refs"):
                evidence_id = public_input["role_context"]["evidence_refs"][0]
                return {
                    "hypotheses": [{
                        "id": "evidence_followup", "hypothesis": "Follow up on the prior observation.",
                        "rationale": "This candidate is tied to the available public finding.",
                        "next_experiment": f"test a distinct condition after observation {len(calls)}",
                        "falsification_condition": "The predicted follow-up observation is absent.",
                        "expected_evidence": "A bounded follow-up result.",
                        "evidence_refs": [evidence_id], "target_claim_key": "mock:observation",
                    }, {
                        "id": "independent_option", "hypothesis": "Test another public condition.",
                        "rationale": "An independently bounded alternative.",
                        "next_experiment": "test an independent condition",
                        "falsification_condition": "The alternative prediction is absent.",
                        "expected_evidence": "A bounded independent observation.",
                    }],
                    "selected_hypothesis_id": "evidence_followup",
                    "artifact_text": {"observation.txt": text},
                    "research_findings": [{
                        "claim_key": "mock:observation",
                        "statement": "An unverified mock follow-up observation; no result is asserted.",
                        "stance": "UNCERTAIN", "kind": "OBSERVATION", "confidence": 0.1,
                    }],
                }
            return {
                "next_experiment": f"test a distinct condition after observation {len(calls)}",
                "artifact_text": {"observation.txt": text},
                "research_findings": [{
                    "claim_key": "mock:observation",
                    "statement": "An unverified mock observation is recorded; no outcome is asserted.",
                    "stance": "UNCERTAIN", "kind": "OBSERVATION", "confidence": 0.1,
                }],
            }

    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanAuth", MockAuth)
    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanResearcher", MockResearcher)
    args = _args(repo, state_dir, approve_up_to_calls=1)

    def invoke_cli():
        argv = [
            "v2", "explore", "--repo", args.repo, "--state-dir", args.state_dir,
            "--request-id", args.request_id, "--goal", args.goal,
            "--read-path", "README.md", "--max-agent-calls", str(args.max_agent_calls),
            "--max-model-tokens", str(args.max_model_tokens), "--max-iterations",
            str(args.max_iterations), "--approve-up-to-calls", str(args.approve_up_to_calls),
            "--timeout-seconds", str(args.timeout_seconds), "--model", args.model,
        ]
        parsed = parser().parse_args(argv)
        assert parsed.func is cmd_v2_explore
        assert parsed.func(parsed) == 0
        return json.loads(capsys.readouterr().out)

    first = invoke_cli()
    assert first["status"] == "ITERATION_LIMIT"
    assert first["live_model_called"] is True and len(calls) == 1
    assert calls[0]["protocol"] == "rpdi13r-researcher-one-shot-v1"

    second = invoke_cli()
    assert second["status"] == "ITERATION_LIMIT"
    assert second["campaign_id"] == first["campaign_id"]
    assert len(calls) == 2
    assert calls[1]["role_context"]["public_task"].startswith("test a distinct condition")

    registry = CampaignRegistry(repo, paths=RuntimePaths.for_repo(repo, state_dir))
    _entry, state_root, _ = registry.reserve(args.goal, args.request_id)
    queue = registry.worker_queue()
    try:
        assert queue.conn.execute(
            "SELECT COUNT(*) FROM worker_results WHERE job_id IN "
            "(SELECT job_id FROM worker_jobs WHERE campaign_id=?)",
            (first["campaign_id"],),
        ).fetchone()[0] == 2
        assert queue.conn.execute(
            "SELECT COUNT(*) FROM worker_events e JOIN worker_jobs j USING(job_id) "
            "WHERE j.campaign_id=? AND e.event_type='JOB_COMPLETED'",
            (first["campaign_id"],),
        ).fetchone()[0] == 2
    finally:
        queue.close()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="full v2 exploration lease supervision requires Linux cgroup v2 process scopes",
)
def test_v2_cli_persists_provider_receipt_when_runtime_rejects_reply(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"

    class MockAuth:
        def status(self):
            return {"connected": True}

    class MockResearcher:
        last_usage = {"total_tokens": 17}
        last_request_id = "resp_schema_rejected"

        def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer=None,
                     input_fields=None):
            receipt = {"request_id": "resp_schema_rejected", "status": "COMPLETED",
                       "dispatched": True, "usage": {"total_tokens": 17}}
            self.request_history = [receipt]
            if call_observer:
                call_observer(receipt)

        def check_model(self):
            return None

        def __call__(self, *_args, **_kwargs):
            return {}

    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanAuth", MockAuth)
    monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanResearcher", MockResearcher)
    exit_code = cmd_v2_explore(_args(repo, state_dir, approve_up_to_calls=1))
    result = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert result["status"] == "RUN_FAILED"
    assert result["failure_type"] == "V2RuntimeError", result
    assert result["automatic_replay"] is False
    report = json.loads(__import__("pathlib").Path(result["report_path"]).read_text())
    assert report["failure_type"] == "V2RuntimeError"
    assert "invalid researcher reply" not in json.dumps(report)
    assert report["request_history"][0]["request_id"] == "resp_schema_rejected"
    assert report.get("optimization_pivot", []) == []

    campaign_db = __import__("pathlib").Path(result["state_dir"]) / "campaign.sqlite3"
    conn = __import__("sqlite3").connect(campaign_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='V2_PROVIDER_CALL'",
        ).fetchone()[0] == 1
    finally:
        conn.close()
    published = __import__("pathlib").Path(result["state_dir"]) / "rpdi05" / "published"
    assert not published.exists() or not list(published.iterdir())
    conn = __import__("sqlite3").connect(campaign_db)
    try:
        evidence_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_evidence'",
        ).fetchone()
        if evidence_table is not None:
            assert conn.execute("SELECT COUNT(*) FROM research_evidence").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("path", ["../outside.txt", ".env", "tests/evaluator.py", "/etc/passwd"])
def test_v2_cli_rejects_protected_or_traversing_read_paths_before_campaign_creation(tmp_path, path):
    repo = _repo(tmp_path)
    with pytest.raises(V2CampaignCLIError, match="read path"):
        run_v2_explore(_args(repo, tmp_path / "state", read_path=[path]))
    assert not (tmp_path / "state").exists()


def test_v2_cli_rejects_request_reuse_with_different_goal(tmp_path):
    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"
    first = run_v2_explore(_args(repo, state_dir))
    assert first["status"] == "READY_FOR_OWNER_APPROVAL"
    with pytest.raises(RegistryError, match="different goal"):
        run_v2_explore(_args(repo, state_dir, goal="A different frozen campaign objective"))


def test_boardgames_explore_preflight_requires_committed_runner_and_pins_task(tmp_path):
    import shutil
    import sqlite3

    repo = _repo(tmp_path)
    relative_inputs = (
        "benchmarks/discoverybench_boardgames/runner.py",
        "benchmarks/discoverybench_boardgames/pilot_manifest.json",
        "examples/exploration_diagnostic_v1/discoverybench_boardgames/data.csv",
    )
    for relative in relative_inputs:
        source = Path(__file__).resolve().parents[1] / relative
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    subprocess.run(["git", "-C", str(repo), "add", *relative_inputs], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "pin boardgames pilot inputs"], check=True)
    result = run_v2_explore(_args(
        repo, tmp_path / "state", request_id="boardgames-preflight",
        goal="Is unique strategy count associated with tournament win ratio?",
        boardgames_task_id="bg-01-strategies-tournament-win",
        max_iterations=5, deadline_seconds=3600,
    ))
    assert result["status"] == "READY_FOR_OWNER_APPROVAL"
    assert result["live_model_called"] is False
    conn = sqlite3.connect(Path(result["state_dir"]) / "campaign.sqlite3")
    try:
        spec = json.loads(conn.execute("SELECT spec_json FROM campaigns").fetchone()[0])
        assert spec["budget"]["deadline_seconds"] == 3600
    finally:
        conn.close()


def test_active_campaign_deadline_is_persisted_once_and_tamper_evident(tmp_path):
    state = tmp_path / "campaign-state"
    state.mkdir()
    first = _campaign_deadline(
        state, campaign_id="c-deadline", spec_hash="a" * 64,
        time_limit_seconds=3600,
    )
    second = _campaign_deadline(
        state, campaign_id="c-deadline", spec_hash="a" * 64,
        time_limit_seconds=3600,
    )
    assert first == second
    record_path = state / "campaign-run-deadline.json"
    record = json.loads(record_path.read_text())
    record["deadline_epoch"] += 1
    record_path.write_text(json.dumps(record))
    with pytest.raises(V2CampaignCLIError, match="deadline record is invalid"):
        _campaign_deadline(
            state, campaign_id="c-deadline", spec_hash="a" * 64,
            time_limit_seconds=3600,
        )


def test_benchmark_arm_absolute_deadline_is_inherited_without_reset(tmp_path):
    deadline = __import__("time").time() + 1800
    state = tmp_path / "inherited-state"
    state.mkdir()
    actual = _campaign_deadline(
        state, campaign_id="c-inherited", spec_hash="b" * 64,
        time_limit_seconds=1800, inherited_deadline_epoch=deadline,
    )
    record = json.loads((state / "campaign-run-deadline.json").read_text())
    assert actual == deadline
    assert record["started_epoch"] == deadline - 1800
    assert _campaign_deadline(
        state, campaign_id="c-inherited", spec_hash="b" * 64,
        time_limit_seconds=1800, inherited_deadline_epoch=deadline,
    ) == deadline
    with pytest.raises(V2CampaignCLIError, match="deadline record is invalid"):
        _campaign_deadline(
            state, campaign_id="c-inherited", spec_hash="b" * 64,
            time_limit_seconds=1800, inherited_deadline_epoch=deadline - 10,
        )


def test_benchmark_pivot_accepts_opaque_zip_bundle_before_hypothesis_selection(tmp_path, monkeypatch):
    import base64
    import hashlib
    import io
    import zipfile
    import time
    from types import SimpleNamespace
    import bananloop.v2_campaign_cli as cli
    import bananloop.evaluator_verification as verification
    from bananloop.evaluator_fixture import EvaluatorFixtureV1

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('evaluate.py', '# public evaluator\n')
    bundle = stream.getvalue()
    fixture = EvaluatorFixtureV1.model_validate({
        'evaluator_bundle_base64': base64.b64encode(bundle).decode(),
        'execution_backend_id': 'autoresearchexam-sketched-newton-v1',
        'entrypoint': ['python3', '{evaluator}/evaluate.py'],
        'tiers': [{'tier': 'dev', 'cases': [{'case_id': 'dev', 'input_base64': 'ZGV2'}]}],
    })
    (tmp_path / 'trusted-evaluator-fixture.json').write_bytes(fixture.canonical_bytes())
    binding = dict(deadline_seconds=3600, evaluator_fixture_sha256=fixture.content_digest(),
                   evaluator_bundle_sha256=hashlib.sha256(bundle).hexdigest(),
                   execution_backend_id=fixture.execution_backend_id,
                   permissions={'read': ['.benchmark-task-instruction.md', 'candidate.py'],
                                'write': ['candidate.py']},
                   candidate_path='candidate.py', adapter_id='sketched-newton-public-v1',
                   metric_field='task_score', metric_direction='MAXIMIZE', model='fake')
    spec = SimpleNamespace(time_only=True, autonomy=SimpleNamespace(mode='FULL_AUTO',
        capability_policy=SimpleNamespace(network_access=False,
            read_paths=('.benchmark-task-instruction.md', 'candidate.py')),
        scope=SimpleNamespace(allowed_paths=('candidate.py',), max_child_depth=1, max_child_campaigns=1)),
        max_candidate_iterations=None, budget=SimpleNamespace(max_experiments=None, max_attempts=None,
        deadline_seconds=3600), goal='fake', evaluator_fixture_digest=fixture.content_digest())
    protocol = SimpleNamespace(evaluator_bundle_sha256=binding['evaluator_bundle_sha256'],
                               metric_field='task_score', direction='MAXIMIZE')
    monkeypatch.setattr(cli, '_read_benchmark_binding', lambda goal: binding)
    monkeypatch.setattr(verification, 'EvaluatorProtocolAuthority', lambda conn:
        SimpleNamespace(approved_protocol=lambda digest: (SimpleNamespace(protocol=protocol), None)))
    monkeypatch.setattr(cli, '_selected_optimization_task', lambda **kwargs: None)
    result = cli._record_verified_optimization_pivot(
        repo=tmp_path, state_root=tmp_path, registry_root=tmp_path, campaign_id='fake', parent_spec=spec,
        graph=SimpleNamespace(conn=None), queue=None,
        roles=SimpleNamespace(role=lambda name: SimpleNamespace(model='fake')),
        visible_paths=('.benchmark-task-instruction.md', 'candidate.py'),
        write_paths=('candidate.py',),
        approval_digest='a'*64, deadline_epoch=time.time()+3600)
    assert result['status'] == 'NO_EXECUTABLE_RESEARCH_HYPOTHESIS'


def test_chatgpt_failure_diagnostics_exclude_provider_content():
    from bananloop.chatgpt_responses import ChatGPTPlanResponseError
    assert _safe_failure_diagnostics(ChatGPTPlanResponseError('ChatGPT Responses admission failed (HTTP 429)'))[0]['message'] == 'admission HTTP 429'
    assert _safe_failure_diagnostics(ChatGPTPlanResponseError('model did not produce strict JSON'))[0]['message'] == 'model did not produce strict JSON'
    assert 'private-payload' not in str(_safe_failure_diagnostics(ChatGPTPlanResponseError('ChatGPT model request did not complete: private-payload')))


def test_carps_review_survives_resume_without_public_authority(tmp_path):
    from bananloop.local_content_review import CARPS_REVIEW_PATH, CARPS_REVIEW_SHA256
    from benchmarks.autonomous_v01 import full_arm_worker, single_full

    repo = _repo(tmp_path)
    source = Path(__file__).parents[1] / CARPS_REVIEW_PATH
    path = repo / CARPS_REVIEW_PATH
    path.parent.mkdir(parents=True)
    path.write_bytes(source.read_bytes())
    binding = json.loads(path.read_bytes())["binding"]
    values = (repo, binding["task_id"], binding["pinned_image_id"], binding["audit_sha256"])
    with pytest.raises(single_full.SingleFullAdmissionError, match="mismatched"):
        single_full._carps_review_args(*values, "0" * 64)
    flag, relative = single_full._carps_review_args(*values, binding["aux_cache_review_material_sha256"])
    assert flag == "--local-content-review-evidence"
    args = _args(repo, tmp_path / "campaign-state", local_content_review_evidence=relative)
    first = run_v2_explore(args)
    assert first["protocol_review_evidence_digests"] == []
    assert first["local_content_review_evidence_digests"] == [CARPS_REVIEW_SHA256]
    args.local_content_review_evidence = None
    resumed = run_v2_explore(args)
    assert resumed["campaign_id"] == first["campaign_id"]
    assert resumed["local_content_review_evidence_digests"] == [CARPS_REVIEW_SHA256]
    root = Path(first["state_dir"])
    stored = root / "rpdi05" / "published" / CARPS_REVIEW_SHA256
    stored.chmod(0o600)
    stored.write_bytes(b"{}")
    with pytest.raises(V2CampaignCLIError):
        _stage_local_content_review_evidence(
            repo=repo, state_root=root, spec_hash=first["spec_hash"], requested_path=None,
        )
    descriptor = {"local_content_review_evidence_path": str(path),
                  "local_content_review_evidence_sha256": CARPS_REVIEW_SHA256}
    materialized = full_arm_worker._materialize_local_content_review_evidence(repo, descriptor)
    assert materialized[0].read_bytes() == source.read_bytes()
    full_arm_worker._remove_materialized_protocol_review_attestation(materialized)
    assert not materialized[0].exists()
    path.write_bytes(source.read_bytes() + b" ")
    with pytest.raises(ValueError):
        full_arm_worker._materialize_local_content_review_evidence(repo, descriptor)
    with pytest.raises(single_full.SingleFullAdmissionError):
        single_full._carps_review_args(*values, binding["aux_cache_review_material_sha256"])


def test_carps_benchmark_binding_accepts_valid_review_and_rejects_overclaim():
    import json
    import bananloop.v2_campaign_cli as cli

    digest = 'a' * 64
    candidate, instruction = 'candidate.py', 'instruction.md'
    binding = {
        'schema': 'bananloop-autonomous-v01-pivot-binding-v1',
        'manifest_sha256': digest, 'task_id': 'carps-star-discrepancy-subset-select',
        'task_sha256': digest, 'instruction_sha256': digest, 'adapter_id': 'carps-public-v1',
        'execution_backend_id': 'backend', 'evaluator_fixture_sha256': digest,
        'evaluator_bundle_sha256': digest, 'candidate_path': candidate,
        'instruction_path': instruction, 'public_output_path': '/app/output',
        'public_dev_image_id': 'sha256:' + digest, 'metric_field': 'score',
        'metric_direction': 'MAXIMIZE', 'model': 'gpt-6-luna', 'deadline_seconds': 600,
        'permissions': {'read': sorted([candidate, instruction]), 'write': [candidate], 'network_access': False},
        'pair_image_review': {'schema': 'bananloop-carps-pair-review-binding-v1',
                              'pair_preflight_sha256': digest, 'audit_sha256': digest,
                              'review_material_sha256': digest,
                              'authority': 'operator_generated_local_content_review_not_publisher_authenticated'},
    }
    goal = lambda: 'BANANLOOP_BENCHMARK_BINDING_V1:' + json.dumps(binding) + '\nobjective'
    assert cli._read_benchmark_binding(goal()) == binding
    binding['pair_image_review']['authority'] = 'publisher_authenticated'
    with pytest.raises(cli.V2CampaignCLIError, match='image review binding'):
        cli._read_benchmark_binding(goal())


def test_continuation_preserves_review_binding_and_rejects_scope_changes():
    import json
    import bananloop.v2_campaign_cli as cli
    from benchmarks.autonomous_v01.runner import _bind_continuation_image_review

    digest = 'a' * 64
    candidate, instruction = 'candidate.py', 'instruction.md'
    base = {'schema': 'bananloop-autonomous-v01-pivot-binding-v1',
            'manifest_sha256': digest, 'task_id': 'carps-star-discrepancy-subset-select',
            'task_sha256': digest, 'instruction_sha256': digest, 'adapter_id': 'carps-public-v1',
            'execution_backend_id': 'backend', 'evaluator_fixture_sha256': digest,
            'evaluator_bundle_sha256': digest, 'candidate_path': candidate,
            'instruction_path': instruction, 'public_output_path': '/app/output',
            'public_dev_image_id': 'sha256:' + digest, 'metric_field': 'score',
            'metric_direction': 'MAXIMIZE', 'model': 'gpt-6-luna', 'deadline_seconds': 600,
            'permissions': {'read': sorted([candidate, instruction]), 'write': [candidate], 'network_access': False}}
    approved = {**base, 'pair_image_review': {'schema': 'bananloop-carps-pair-review-binding-v1',
                'pair_preflight_sha256': digest, 'audit_sha256': digest, 'review_material_sha256': digest,
                'authority': 'operator_generated_local_content_review_not_publisher_authenticated'}}
    assert _bind_continuation_image_review(base, approved) == approved
    with pytest.raises(ValueError, match='scope'):
        _bind_continuation_image_review({**base, 'model': 'other'}, approved)
    malformed = {**approved, 'pair_image_review': {**approved['pair_image_review'], 'audit_sha256': 'wrong'}}
    with pytest.raises(cli.V2CampaignCLIError):
        _bind_continuation_image_review(base, malformed)
