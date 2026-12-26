from __future__ import annotations

import json
import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from bananloop.budget_ledger import BudgetLedger
from bananloop.contracts import ProtocolCase, ProtocolManifest, parse_campaign_spec_document
from bananloop.evaluator_verification import EvaluatorProtocolV1, EvaluatorTierManifestV1
from bananloop.trusted_evaluator import TrustedEvaluatorAdapter, TrustedEvaluatorError
from bananloop.worker_queue import DurableWorkerQueue
from bananloop.trusted_evaluator import _case_protocol_digest
from bananloop.v2_optimization_cli import (
    V2OptimizationCLIError, _evaluator_stop_evidence,
    _public_evaluator_failure_detail, _task_request_timeout,
)
from benchmarks.autoresearchexam.optimization_runner import AREPublicEvaluatorRunner
from benchmarks.autoresearchexam.public_grader import PublicAREGrader, PublicGraderError
from benchmarks.autoresearchexam import public_devkit


def _bundle(task_id="are-task", version="1.1.0", contract_sha="f" * 64,
            candidate_path="benchmarks/autoresearchexam/solutions/impute.py"):
    runner_source = (Path(__file__).parents[1]
                     / "benchmarks/autoresearchexam/public_devkit.py").read_bytes()
    backend_source = (Path(__file__).parents[1]
                      / "benchmarks/autoresearchexam/optimization_runner.py").read_bytes()
    grader_source = (Path(__file__).parents[1]
                     / "benchmarks/autoresearchexam/public_grader.py").read_bytes()
    mcp_client_source = (Path(__file__).parents[1]
                         / "benchmarks/autoresearchexam/are_public_mcp_client.py").read_bytes()
    task_source = b"public task devkit source"
    contract_source = json.dumps({
        "contract_sha256": contract_sha, "task_id": task_id,
        "task_version": version, "public_endpoint": "http://grader:8000/mcp",
        "discovered_tools": [{"name": "submit"}, {"name": "result"}],
    }, sort_keys=True).encode()
    value = {
        "schema_version": 1,
        "backend_id": AREPublicEvaluatorRunner.backend_id,
        "task_id": task_id,
        "task_version": version,
        "mcp_contract_sha256": contract_sha,
        "mcp_endpoint": "http://grader:8000/mcp",
        "candidate_path": candidate_path,
        "public_output_path": "/app/output/impute.py",
        "public_runner_sha256": hashlib.sha256(runner_source).hexdigest(),
        "optimization_runner_sha256": hashlib.sha256(backend_source).hexdigest(),
        "public_grader_sha256": hashlib.sha256(grader_source).hexdigest(),
        "mcp_client_sha256": hashlib.sha256(mcp_client_source).hexdigest(),
        "task_instruction_sha256": hashlib.sha256(b"Public task instruction\n").hexdigest(),
        "cellspec_sha256": hashlib.sha256(b"public cellspec source").hexdigest(),
        "cellrunner_sha256": hashlib.sha256(b"public cellrunner source").hexdigest(),
        "task_devkit_sha256": hashlib.sha256(task_source).hexdigest(),
        "mcp_contract_source_sha256": hashlib.sha256(contract_source).hexdigest(),
        "public_dev_image": AREPublicEvaluatorRunner.default_dev_image,
        "public_dev_image_id": AREPublicEvaluatorRunner.default_dev_image_id,
        "public_dev_cell_count": AREPublicEvaluatorRunner.default_dev_cell_count,
        "dev_execution": {
            "container_network": "none",
            "root_filesystem_read_only": True,
            "mounted_candidate_path": "/app/output/impute.py",
            "cpus": "8",
            "memory": "14g",
        },
        "aggregate_case_ids": {
            "dev": AREPublicEvaluatorRunner.dev_aggregate_case_id,
            "validation": AREPublicEvaluatorRunner.validation_aggregate_case_id,
        },
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("are-public-backend.json", json.dumps(value, sort_keys=True))
        archive.writestr("public_devkit.py", runner_source)
        archive.writestr("optimization_runner.py", backend_source)
        archive.writestr("public_grader.py", grader_source)
        archive.writestr("are_public_mcp_client.py", mcp_client_source)
        archive.writestr("task-instruction.md", b"Public task instruction\n")
        archive.writestr("cellspec.py", b"public cellspec source")
        archive.writestr("cellrunner.py", b"public cellrunner source")
        archive.writestr("task-devkit.py", task_source)
        archive.writestr("public-mcp-contract.json", contract_source)
    return buffer.getvalue()


def _protocol_and_manifest(bundle=None):
    bundle = bundle or _bundle()
    protocol = EvaluatorProtocolV1(
        protocol_id="are-public-imputation",
        version=1,
        source_snapshot_id="1" * 40,
        evaluator_bundle_sha256=hashlib.sha256(bundle).hexdigest(),
        execution_backend_id=AREPublicEvaluatorRunner.backend_id,
        entrypoint=("{evaluator}/dev-evaluate.py",),
        metric_id="imputation_r2",
        metric_field="imputation_r2",
        direction="MAXIMIZE",
        aggregation="MEAN",
        tiers=(
            EvaluatorTierManifestV1(tier="dev", manifest_sha256="b" * 64, case_count=1),
            EvaluatorTierManifestV1(tier="validation", manifest_sha256="c" * 64, case_count=1),
        ),
        repeatability_runs=2,
        timeout_seconds=300,
    )
    validation_input = AREPublicEvaluatorRunner.aggregate_case_input(
        tier="validation", task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        dev_image_id=AREPublicEvaluatorRunner.default_dev_image_id,
        dev_cell_count=AREPublicEvaluatorRunner.default_dev_cell_count,
    )
    manifest = ProtocolManifest(
        schema_version=1, protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(
            case_id=AREPublicEvaluatorRunner.validation_aggregate_case_id, repetition=1,
            input_sha256=hashlib.sha256(validation_input).hexdigest(),
        ),),
    )
    encoded = json.dumps(
        manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    protocol = protocol.model_copy(update={
        "tiers": tuple(
            item.model_copy(update={"manifest_sha256": hashlib.sha256(encoded).hexdigest()})
            if item.tier == "validation" else item
            for item in protocol.tiers
        ),
    })
    return protocol, encoded


def _protocol():
    return _protocol_and_manifest()[0]


def _protocol_for_path(candidate_path):
    bundle = _bundle(candidate_path=candidate_path)
    protocol, manifest = _protocol_and_manifest(bundle)
    return protocol, manifest, bundle


def _manifest():
    return _protocol_and_manifest()[1]


def _validation_inputs():
    return {(
        AREPublicEvaluatorRunner.validation_aggregate_case_id, 1,
    ): AREPublicEvaluatorRunner.aggregate_case_input(
        tier="validation", task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        dev_image_id=AREPublicEvaluatorRunner.default_dev_image_id,
        dev_cell_count=AREPublicEvaluatorRunner.default_dev_cell_count,
    )}


def test_optimizer_model_timeout_is_bounded_by_outer_task_deadline():
    assert _task_request_timeout(110.0, 300, now=100.0) == 10
    assert _task_request_timeout(1000.0, 300, now=100.0) == 300
    with pytest.raises(V2OptimizationCLIError, match="deadline expired before model dispatch"):
        _task_request_timeout(100.9, 300, now=100.0)


def test_public_score_rejects_validation_result_marked_with_grader_error():
    with pytest.raises(TrustedEvaluatorError, match="approved finite score"):
        AREPublicEvaluatorRunner._public_score({
            "status": "GRADED", "validation_score": 0.0, "grader_error": True,
        })


def test_validation_uploads_only_candidate_and_returns_sanitized_public_score(tmp_path):
    calls = []
    next_id = 0

    def tool(name, arguments):
        nonlocal next_id
        calls.append((name, arguments))
        if name == "submit":
            next_id += 1
            return {"id": next_id, "status": "queued"}
        return {"id": arguments["id"], "status": "graded", "validation_score": 0.23,
                "grading_seconds": 5.2, "grader_output_tail": "secret tail"}

    grader = PublicAREGrader(
        tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
        call_tool=tool,
    )
    uploaded = []
    runner = AREPublicEvaluatorRunner(
        grader=grader, publish_candidate=uploaded.append,
        task_id="are-task", task_version="1.1.0", contract_sha256="f" * 64,
        candidate_path="benchmarks/autoresearchexam/solutions/impute.py",
        poll_interval_seconds=0.05, sleep=lambda _: None,
    )
    kwargs = dict(
        protocol=_protocol(), approval_digest="2" * 64, campaign_id="c-1",
        spec_hash="3" * 64,
        evaluator_bundle=_bundle(), tier="validation", tier_manifest=_manifest(),
        case_inputs=_validation_inputs(),
    )
    baseline = runner.run(
        **kwargs, candidate_snapshot_id="1" * 40,
        candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"baseline"},
    )
    runner.run(
        **kwargs, candidate_snapshot_id="1" * 40,
        candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"baseline"},
    )
    result = runner.run(
        **kwargs, candidate_snapshot_id="4" * 40,
        candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"def impute(): pass\n"},
    )
    runner.run(
        **kwargs, candidate_snapshot_id="4" * 40,
        candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"def impute(): pass\n"},
    )
    baseline_cached = runner.run(
        **kwargs, candidate_snapshot_id="1" * 40,
        candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"baseline"},
    )
    assert baseline.tier == "validation"
    assert baseline_cached.result_digest == baseline.result_digest
    assert uploaded == [b"baseline", b"baseline",
                        b"def impute(): pass\n", b"def impute(): pass\n"]
    assert [name for name, _ in calls] == [
        "submit", "result", "submit", "result",
        "submit", "result", "submit", "result",
    ]
    assert result.tier == "validation"
    assert result.repeatability_runs == 2
    assert result.case_count == 1
    assert b"secret tail" not in result.private_result_bytes
    payload = json.loads(result.private_result_bytes)
    assert payload["metrics"]["imputation_r2"]["value"] == 0.23
    assert payload["cases"][0]["metrics"] == {}
    assert payload["diagnostics"]["split"] == "public_validation"


def test_public_runner_refuses_holdout_and_unpinned_backend(tmp_path):
    protocol, manifest, bundle = _protocol_for_path("solution.py")
    runner = AREPublicEvaluatorRunner(
        grader=PublicAREGrader(
            tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
            call_tool=lambda *_: {},
        ),
        publish_candidate=lambda _: None,
        task_id="are-task", task_version="1.1.0", contract_sha256="f" * 64,
        candidate_path="solution.py",
    )
    kwargs = {
        "protocol": protocol, "approval_digest": "2" * 64,
        "campaign_id": "c-1", "spec_hash": "3" * 64,
        "candidate_snapshot_id": "4" * 40,
        "candidate_files": {"solution.py": b"candidate"},
        "evaluator_bundle": bundle,
        "tier_manifest": manifest, "case_inputs": {},
    }
    with pytest.raises(TrustedEvaluatorError, match="no HOLDOUT"):
        runner.run(**kwargs, tier="holdout")
    wrong_backend = protocol.model_copy(update={"execution_backend_id": "trusted-local"})
    with pytest.raises(TrustedEvaluatorError, match="not pinned"):
        runner.run(**{**kwargs, "protocol": wrong_backend}, tier="validation")


def test_dev_uses_networkless_public_callback_and_returns_only_panel_aggregate(tmp_path, monkeypatch):
    bundle = _bundle()
    protocol, _ = _protocol_and_manifest(bundle)
    dev_input = AREPublicEvaluatorRunner.aggregate_case_input(
        tier="dev", task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        dev_image_id=AREPublicEvaluatorRunner.default_dev_image_id,
        dev_cell_count=AREPublicEvaluatorRunner.default_dev_cell_count,
    )
    dev_manifest_model = ProtocolManifest(
        schema_version=1,
        protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(
            case_id=AREPublicEvaluatorRunner.dev_aggregate_case_id, repetition=1,
            input_sha256=hashlib.sha256(dev_input).hexdigest(),
        ),),
    )
    dev_manifest = json.dumps(
        dev_manifest_model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    protocol = protocol.model_copy(update={
        "tiers": tuple(
            item.model_copy(update={"manifest_sha256": hashlib.sha256(dev_manifest).hexdigest()})
            if item.tier == "dev" else item for item in protocol.tiers
        ),
    })
    calls = []
    dispatch_events = []
    runner = AREPublicEvaluatorRunner(
        grader=PublicAREGrader(
            tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
            call_tool=lambda *_: pytest.fail("DEV must not contact the grader"),
            deadline_epoch=425.311,
            clock=lambda: 100.0,
        ),
        publish_candidate=lambda _: pytest.fail("DEV must not upload to the Harbor grader"),
        task_id="are-task", task_version="1.1.0", contract_sha256="f" * 64,
        candidate_path="benchmarks/autoresearchexam/solutions/impute.py",
        evaluate_dev=lambda candidate, timeout: dispatch_events.append("evaluator") or calls.append((candidate, timeout)) or {
            "status": "GRADED", "dev_score": 0.12, "dev_cells": 42,
        },
        clock=lambda: 100.0,
    )
    result = runner.run(
        protocol=protocol, approval_digest="2" * 64, campaign_id="c-1",
        spec_hash="3" * 64, candidate_snapshot_id="4" * 40,
        candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"candidate"},
        evaluator_bundle=bundle, tier="dev", tier_manifest=dev_manifest,
        case_inputs={(AREPublicEvaluatorRunner.dev_aggregate_case_id, 1): dev_input},
        before_external_dispatch=lambda: dispatch_events.append("checkpoint"),
    )
    payload = json.loads(result.private_result_bytes)
    assert result.tier == "dev"
    assert payload["metrics"]["imputation_r2"]["value"] == 0.12
    assert payload["diagnostics"]["split"] == "public_dev"
    assert len(calls) == 1 and calls[0][0] == b"candidate"
    assert calls[0][1] == protocol.timeout_seconds
    assert dispatch_events == ["checkpoint", "evaluator"]


@pytest.mark.parametrize("remaining", [20.0, 25.0, 31.0, 324.999])
def test_dev_deadline_reserve_refusal_is_before_dispatch_checkpoint(tmp_path, remaining):
    from bananloop.trusted_evaluator import EvaluatorDispatchNotStarted

    bundle = _bundle()
    protocol, _ = _protocol_and_manifest(bundle)
    dev_input = AREPublicEvaluatorRunner.aggregate_case_input(
        tier="dev", task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        dev_image_id=AREPublicEvaluatorRunner.default_dev_image_id,
        dev_cell_count=AREPublicEvaluatorRunner.default_dev_cell_count,
    )
    dev_manifest = ProtocolManifest(
        schema_version=1, protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(case_id=AREPublicEvaluatorRunner.dev_aggregate_case_id,
                            repetition=1, input_sha256=hashlib.sha256(dev_input).hexdigest()),),
    )
    encoded = json.dumps(dev_manifest.model_dump(mode="json"), sort_keys=True,
                         separators=(",", ":")).encode()
    protocol = protocol.model_copy(update={"tiers": tuple(
        item.model_copy(update={"manifest_sha256": hashlib.sha256(encoded).hexdigest()})
        if item.tier == "dev" else item for item in protocol.tiers
    )})
    grader = PublicAREGrader(
        tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
        call_tool=lambda *_: pytest.fail("DEV must not contact the grader"),
    )
    dispatched, evaluated = [], []
    runner = AREPublicEvaluatorRunner(
        grader=grader, publish_candidate=lambda _: pytest.fail("DEV must not upload"),
        task_id="are-task", task_version="1.1.0", contract_sha256="f" * 64,
        candidate_path="benchmarks/autoresearchexam/solutions/impute.py",
        evaluate_dev=lambda *_: evaluated.append(True),
        clock=lambda: grader.deadline_epoch - remaining,
    )
    with pytest.raises(EvaluatorDispatchNotStarted, match="too close"):
        runner.run(
            protocol=protocol, approval_digest="2" * 64, campaign_id="c-1",
            spec_hash="3" * 64, candidate_snapshot_id="4" * 40,
            candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"candidate"},
            evaluator_bundle=bundle, tier="dev", tier_manifest=encoded,
            case_inputs={(AREPublicEvaluatorRunner.dev_aggregate_case_id, 1): dev_input},
            before_external_dispatch=lambda: dispatched.append(True),
        )
    assert dispatched == []
    assert evaluated == []


@pytest.mark.parametrize("runner_mode", ["base", "checkpoint"])
@pytest.mark.parametrize("scenario", [
    "expired", "reserve", "short_dev_window", "checkpoint_delay",
    "transport_unknown", "public_candidate_timeout", "public_wall_timeout",
    "timeout_cleanup_unverified", "cleanup_unverified",
])
def test_adapter_accounts_only_real_are_dispatches_durably(
        tmp_path, monkeypatch, runner_mode, scenario, offline_lease_supervision):
    from types import SimpleNamespace

    from bananloop.trusted_evaluator import EvaluatorDispatchNotStarted

    class CheckpointRunner(AREPublicEvaluatorRunner):
        pass

    bundle = _bundle()
    protocol, _ = _protocol_and_manifest(bundle)
    dev_input = AREPublicEvaluatorRunner.aggregate_case_input(
        tier="dev", task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        dev_image_id=AREPublicEvaluatorRunner.default_dev_image_id,
        dev_cell_count=AREPublicEvaluatorRunner.default_dev_cell_count,
    )
    dev_manifest = ProtocolManifest(
        schema_version=1, protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(
            case_id=AREPublicEvaluatorRunner.dev_aggregate_case_id, repetition=1,
            input_sha256=hashlib.sha256(dev_input).hexdigest(),
        ),),
    )
    manifest_bytes = json.dumps(
        dev_manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    protocol = protocol.model_copy(update={"tiers": tuple(
        item.model_copy(update={"manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()})
        if item.tier == "dev" else item for item in protocol.tiers
    )})
    campaign_id = "adapter-deadline-campaign"
    approval_digest = "2" * 64
    spec = parse_campaign_spec_document({
        "schema_version": 2, "mode": "OPTIMIZATION",
        "goal": "Account only actual public evaluator dispatches",
        "source_repo": str(tmp_path), "base_commit": "1" * 40,
        "autonomy": {
            "mode": "SUPERVISED", "scope_digest": "b" * 64, "scope_version": 1,
            "capability_policy": {
                "tools": ["read_file"], "read_paths": ["**"], "write_paths": [],
                "backend": "LOCAL", "network_access": False,
            },
        },
        "budget": {
            "max_experiments": 5, "max_attempts": 8, "max_agent_calls": 20,
            "max_evaluator_calls": 20, "deadline_seconds": 600,
            "plateau_experiments": 3,
        },
        "role_registry_digest": "c" * 64,
        "evaluation": {
            "protocol_id": protocol.protocol_id, "version": protocol.version,
            "content_sha256": protocol.content_digest(), "approval_digest": approval_digest,
        },
        "parent": None, "max_candidate_iterations": 4,
    })
    now, deadline = {
        "expired": (120.0, 120.0),
        "reserve": (100.0, 120.0),
        "short_dev_window": (100.0, 131.0),
        "checkpoint_delay": (100.0, 425.0),
        "transport_unknown": (100.0, 425.0),
        "timeout_cleanup_unverified": (100.0, 425.0),
        "cleanup_unverified": (100.0, 425.0),
        "public_candidate_timeout": (100.0, 425.0),
        "public_wall_timeout": (100.0, 425.0),
    }[scenario]
    called = []
    timeouts = []
    grader = PublicAREGrader(
        tmp_path / f"{runner_mode}-{scenario}-grader.sqlite3",
        task_id="are-task", contract_sha256="f" * 64,
        call_tool=lambda *_args: called.append("grader") or {},
        deadline_epoch=deadline, clock=lambda: min(now, deadline - 1),
    )
    runner_class = AREPublicEvaluatorRunner if runner_mode == "base" else CheckpointRunner
    def evaluate_dev(*args):
        called.append("dev")
        timeouts.append(args[1])
        if scenario == "public_candidate_timeout":
            from benchmarks.autoresearchexam.public_devkit import PublicDevkitTimeoutError

            raise PublicDevkitTimeoutError("public ARE DEV container timed out", cleanup_receipt={
                "status": "VERIFIED_STOPPED", "container_absent": True,
                "evaluator_process_group_absent": True, "candidate_mount_readonly": True,
            })
        if scenario == "public_wall_timeout":
            from bananloop.trusted_evaluator import TrustedPublicEvaluatorFailure

            raise TrustedPublicEvaluatorFailure("PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT")
        if scenario in {"timeout_cleanup_unverified", "cleanup_unverified"}:
            from benchmarks.autoresearchexam.public_devkit import PublicDevkitCleanupError

            raise PublicDevkitCleanupError(
                "private cleanup diagnostics",
                timeout_observed=scenario == "timeout_cleanup_unverified",
            )
        raise RuntimeError("synthetic transport uncertainty")

    runner = runner_class(
        grader=grader, publish_candidate=lambda _candidate: pytest.fail("DEV must not publish"),
        task_id="are-task", task_version="1.1.0", contract_sha256="f" * 64,
        candidate_path="benchmarks/autoresearchexam/solutions/impute.py",
        evaluate_dev=evaluate_dev,
        deadline_epoch=deadline, clock=lambda: now,
    )
    runner._verify_backend_bundle = lambda _protocol, _bundle: None
    assert runner.supports_dispatch_checkpoint is True

    db_path = tmp_path / f"{runner_mode}-{scenario}-queue.sqlite3"
    ledger = BudgetLedger(db_path)
    ledger.create_root(campaign_id, {"evaluator_calls": 5})
    queue = DurableWorkerQueue(db_path)
    spec_hash = spec.approved_hash()
    request = {
        "schema": TrustedEvaluatorAdapter._JOB_SCHEMA, "campaign_id": campaign_id,
        "spec_hash": spec_hash, "approval_digest": approval_digest,
        "protocol_id": protocol.protocol_id, "protocol_version": protocol.version,
        "protocol_digest": protocol.content_digest(),
        "source_snapshot_id": protocol.source_snapshot_id,
        "candidate_snapshot_id": "4" * 40, "tier": "dev", "repeatability_runs": 2,
        "resource_bounds": {"evaluator_calls": 1},
        "evaluator_bundle_sha256": protocol.evaluator_bundle_sha256,
        "tier_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(), "run_index": 0,
    }
    job_id = f"eval-{runner_mode}-{scenario}"
    queue.enqueue(
        job_id=job_id, enqueue_key=job_id, campaign_id=campaign_id,
        action_id=f"evaluator:{job_id}", resource="evaluator_calls", upper_bound=1,
        resource_bounds={"evaluator_calls": 1}, request=request,
    )

    class Authority:
        def __init__(self, _conn):
            pass

        def require_frozen_reference(self, *_args, **_kwargs):
            return None

        def approved_protocol(self, _approval):
            return SimpleNamespace(protocol=protocol), None

    monkeypatch.setattr("bananloop.evaluator_verification.EvaluatorProtocolAuthority", Authority)
    graph = SimpleNamespace(
        bind_campaign_id=lambda _campaign: None, campaign_spec=lambda: spec,
        conn=object(),
    )
    adapter = TrustedEvaluatorAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id,
        state_root=tmp_path, runner=runner,
    )
    adapter._resolve_frozen_assets = lambda *_args: (
        bundle, manifest_bytes,
        {(AREPublicEvaluatorRunner.dev_aggregate_case_id, 1): dev_input},
    )
    adapter._snapshot_files = lambda *_args: {
        runner.candidate_path: b"candidate",
    }
    if scenario == "checkpoint_delay":
        mark_dispatched = queue.mark_dispatched

        def delayed_checkpoint(*args, **kwargs):
            nonlocal now
            mark_dispatched(*args, **kwargs)
            now += 1

        monkeypatch.setattr(queue, "mark_dispatched", delayed_checkpoint)

    if scenario in {"expired", "reserve", "short_dev_window"}:
        with pytest.raises(EvaluatorDispatchNotStarted):
            adapter.run_one(job_id)
        expected = "CANCELLED"
        assert called == []
        events = queue.events(job_id)
        assert "JOB_DISPATCHED" not in {event["event_type"] for event in events}
        assert any("EVALUATOR_REFUSED_BEFORE_DISPATCH" in event["payload"].get("reason", "")
                   for event in events)
    else:
        with pytest.raises(TrustedEvaluatorError) as raised:
            adapter.run_one(job_id)
        expected = "UNKNOWN"
        assert called == ([] if scenario == "checkpoint_delay" else ["dev"])
        events = queue.events(job_id)
        assert "JOB_DISPATCHED" in {event["event_type"] for event in events}
        assert sum(event["event_type"] == "JOB_DISPATCHED" for event in events) == 1
        if scenario == "public_candidate_timeout":
            assert _public_evaluator_failure_detail(raised.value) == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
            assert timeouts == [protocol.timeout_seconds]
            assert any("PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH" in event["payload"].get("reason", "")
                       and "UNKNOWN" in event["payload"].get("reason", "") for event in events)
        elif scenario == "public_wall_timeout":
            from bananloop.worker_queue import WorkerQueueError

            with pytest.raises(WorkerQueueError, match="no committed result"):
                queue.get_result(job_id)
            assert _public_evaluator_failure_detail(raised.value) == "PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT"
            assert timeouts == [protocol.timeout_seconds]
            assert any("PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT_AFTER_DISPATCH" in event["payload"].get("reason", "")
                       and "UNKNOWN" in event["payload"].get("reason", "") for event in events)
        elif scenario in {"timeout_cleanup_unverified", "cleanup_unverified"}:
            expected_detail = (
                "PUBLIC_DEV_TIMEOUT_CLEANUP_UNVERIFIED"
                if scenario == "timeout_cleanup_unverified"
                else "PUBLIC_DEV_CLEANUP_UNVERIFIED"
            )
            assert _public_evaluator_failure_detail(raised.value) == expected_detail
            assert "private cleanup diagnostics" not in str(raised.value)
            stop = _evaluator_stop_evidence(raised.value)
            assert stop == {
                "dispatch_state": "DISPATCHED", "outcome": "UNKNOWN",
                "stop_reason": expected_detail + "_AFTER_DISPATCH",
            }
            assert any(stop["stop_reason"] in event["payload"].get("reason", "")
                       and "UNKNOWN" in event["payload"].get("reason", "") for event in events)
        else:
            assert _public_evaluator_failure_detail(raised.value) is None

    assert queue.get_job(job_id)["state"] == expected
    accounting = BudgetLedger(db_path)
    account = accounting.snapshot(campaign_id)["evaluator_calls"]
    if expected == "CANCELLED":
        assert account["spent"] == 0 and account["reserved"] == 0 and account["unknown"] == 0
    else:
        assert account["spent"] == 0 and account["reserved"] == 0 and account["unknown"] == 1
    queue.close()
    accounting.close()
    ledger.close()


def test_dev_rejects_changed_frozen_input_without_running_container(tmp_path):
    bundle = _bundle()
    protocol, _ = _protocol_and_manifest(bundle)
    candidate_input = AREPublicEvaluatorRunner.aggregate_case_input(
        tier="dev", task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        dev_image_id=AREPublicEvaluatorRunner.default_dev_image_id,
        dev_cell_count=AREPublicEvaluatorRunner.default_dev_cell_count,
    )
    model = ProtocolManifest(
        schema_version=1, protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(case_id=AREPublicEvaluatorRunner.dev_aggregate_case_id, repetition=1,
                            input_sha256=hashlib.sha256(candidate_input).hexdigest()),),
    )
    encoded = json.dumps(model.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    protocol = protocol.model_copy(update={"tiers": tuple(
        item.model_copy(update={"manifest_sha256": hashlib.sha256(encoded).hexdigest()})
        if item.tier == "dev" else item for item in protocol.tiers
    )})
    called = []
    runner = AREPublicEvaluatorRunner(
        grader=PublicAREGrader(
            tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
            call_tool=lambda *_: {},
        ),
        publish_candidate=lambda _: None, task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64,
        candidate_path="benchmarks/autoresearchexam/solutions/impute.py",
        evaluate_dev=lambda *_: called.append(True),
    )
    with pytest.raises(TrustedEvaluatorError, match="aggregate scope"):
        runner.run(
            protocol=protocol, approval_digest="2" * 64, campaign_id="c-1",
            spec_hash="3" * 64, candidate_snapshot_id="4" * 40,
            candidate_files={"benchmarks/autoresearchexam/solutions/impute.py": b"candidate"},
            evaluator_bundle=bundle, tier="dev", tier_manifest=encoded,
            case_inputs={(AREPublicEvaluatorRunner.dev_aggregate_case_id, 1): b"tampered"},
        )
    assert called == []


def test_validation_rejects_casewise_manifest_for_one_aggregate_score(tmp_path):
    bundle = _bundle(candidate_path="solution.py")
    protocol, _ = _protocol_and_manifest(bundle)
    aggregate_input = next(iter(_validation_inputs().values()))
    digest = hashlib.sha256(aggregate_input).hexdigest()
    cases = tuple(
        ProtocolCase(
            case_id=AREPublicEvaluatorRunner.validation_aggregate_case_id,
            repetition=rep, input_sha256=digest,
        )
        for rep in (1, 2)
    )
    manifest_model = ProtocolManifest(
        schema_version=1, protocol_sha256=_case_protocol_digest(protocol), cases=cases,
    )
    encoded = json.dumps(
        manifest_model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    protocol = protocol.model_copy(update={"tiers": tuple(
        item.model_copy(update={
            "manifest_sha256": hashlib.sha256(encoded).hexdigest(), "case_count": 2,
        }) if item.tier == "validation" else item for item in protocol.tiers
    )})
    grader_calls = []
    runner = AREPublicEvaluatorRunner(
        grader=PublicAREGrader(
            tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
            call_tool=lambda *args: grader_calls.append(args) or {},
        ),
        publish_candidate=lambda _: None, task_id="are-task", task_version="1.1.0",
        contract_sha256="f" * 64, candidate_path="solution.py",
    )
    with pytest.raises(TrustedEvaluatorError, match="exactly one aggregate case"):
        runner.run(
            protocol=protocol, approval_digest="2" * 64, campaign_id="c-1",
            spec_hash="3" * 64, candidate_snapshot_id="4" * 40,
            candidate_files={"solution.py": b"candidate"}, evaluator_bundle=bundle,
            tier="validation", tier_manifest=encoded,
            case_inputs={
                (AREPublicEvaluatorRunner.validation_aggregate_case_id, 1): aggregate_input,
                (AREPublicEvaluatorRunner.validation_aggregate_case_id, 2): aggregate_input,
            },
        )
    assert grader_calls == []


def test_public_submission_resumes_by_pinned_id_without_duplicate_submit(tmp_path):
    protocol, manifest, bundle = _protocol_for_path("solution.py")
    now = [100.0]
    calls = []
    next_submission_id = [11]

    def tool(name, arguments):
        calls.append((name, arguments))
        if name == "submit":
            next_submission_id[0] += 1
            return {"id": next_submission_id[0], "status": "queued"}
        result_calls = len([call for call in calls if call[0] == "result"])
        submission_id = arguments["id"]
        if result_calls == 1:
            return {"id": submission_id, "status": "grading"}
        return {"id": submission_id, "status": "graded", "validation_score": 0.2,
                "grading_seconds": 2.0, "grader_output_tail": "not retained"}

    grader = PublicAREGrader(
        tmp_path / "ledger.sqlite3", task_id="are-task", contract_sha256="f" * 64,
        call_tool=tool, time_limit_seconds=10, clock=lambda: 100.0,
    )
    common = dict(
        grader=grader, publish_candidate=lambda _: None, task_id="are-task",
        task_version="1.1.0", contract_sha256="f" * 64, candidate_path="solution.py",
        poll_interval_seconds=0.05, clock=lambda: now[0],
    )
    first = AREPublicEvaluatorRunner(**common, sleep=lambda _: now.__setitem__(0, 111.0))
    args = dict(
        protocol=protocol, approval_digest="2" * 64, campaign_id="c-1",
        spec_hash="3" * 64, candidate_snapshot_id="1" * 40,
        candidate_files={"solution.py": b"baseline"}, evaluator_bundle=bundle,
        tier="validation", tier_manifest=manifest, case_inputs=_validation_inputs(),
    )
    with pytest.raises(PublicGraderError, match="deadline expired while public validation was pending"):
        first.run(**args)
    assert grader.pending_snapshot("1" * 40)["submission_id"] == 12

    now[0] = 102.0
    resumed = AREPublicEvaluatorRunner(**common, sleep=lambda _: None)
    result = resumed.run(**args)
    assert result.tier == "validation"
    assert [name for name, _ in calls].count("submit") == 2
    assert [name for name, _ in calls].count("result") == 3
    assert [arguments["id"] for name, arguments in calls if name == "result"] == [12, 12, 13]
    assert grader.completed_snapshot_result("1" * 40, b"baseline")["repetitions"] == 2
