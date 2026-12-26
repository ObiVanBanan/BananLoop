from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import zipfile
from types import SimpleNamespace
from dataclasses import replace

import pytest
from pydantic import ValidationError

from bananloop.chatgpt_responses import (
    INSTRUCTIONS, INTEGRATION_VERIFIER_INSTRUCTIONS, PROTOCOL_VERIFIER_INSTRUCTIONS,
)
from bananloop.evaluator_verification import (
    _MAX_VERIFIER_CONTEXT_CHARS,
    _build_protocol_review_material,
    _validate_public_image_rebuild_evidence,
    _safe_failure_detail,
    EvaluatorProtocolAuthority,
    EvaluatorProtocolDraftV1,
    EvaluatorProtocolV1,
    EvaluatorVerificationAdapter,
    EvaluatorTierManifestV1,
    EvaluatorVerificationError,
    IntegrationCoreEvidenceV1,
    IntegrationVerificationAdapter,
    IntegrationVerifierOutputV1,
    MetricDiscoveryProposalV1,
    ProtocolVerifierOutputV1,
    VerifierReceiptV1,
    make_verifier_receipt,
)
from bananloop.contracts import (
    CapabilityPolicyV2, ExplorationCampaignSpecV2, ProtocolCase, ProtocolManifest,
    parse_campaign_spec_document,
)
from bananloop.exploration import EvidenceOnlyOutputV2
from bananloop.budget_ledger import BudgetLedger
from bananloop.graph_store import (
    AddNode, ExplorationCompletionV2, GraphRepository, MutateGraph,
    TransitionNodeStatus,
)
from bananloop.migrations import create_v5_graph_schema
from bananloop.roles import (
    PinnedRoleExecutorV1, RoleContextSourceV1, RoleContextValueV1,
    RoleDefinitionV1, RoleRegistryV1, TeamFactoryV1, TeamManifestAuthority,
    TeamRequestV1, build_role_context,
)
from bananloop.worker_queue import DurableWorkerQueue
from bananloop.optimization_lifecycle import OptimizationAttemptCoordinator
from bananloop.trusted_evaluator import (
    EvaluatorBudgetProofV1,
    EvaluatorExecutionV1,
    EvaluatorRunReceiptV1,
    TrustedEvaluatorRunner,
    TrustedEvaluatorError,
    _case_protocol_digest,
    TrustedEvaluatorAdapter,
)


def _protocol() -> EvaluatorProtocolV1:
    return EvaluatorProtocolV1(
        protocol_id="retrieval-quality", version=1, source_snapshot_id="a" * 40,
        evaluator_bundle_sha256="b" * 64, entrypoint=("python", "evaluate.py"),
        metric_id="answer_quality", metric_field="quality", direction="MAXIMIZE",
        aggregation="MEAN", tiers=(EvaluatorTierManifestV1(
            tier="dev", manifest_sha256="c" * 64, case_count=12,
        ), EvaluatorTierManifestV1(
            tier="holdout", manifest_sha256="d" * 64, case_count=20,
        ), EvaluatorTierManifestV1(
            tier="validation", manifest_sha256="9" * 64, case_count=16,
        )), repeatability_runs=3,
    )


def test_researcher_protocol_draft_instructions_preserve_private_tier_boundary():
    assert "protocol_draft" in INSTRUCTIONS
    assert "source_snapshot_id must copy the exact trusted value" in INSTRUCTIONS
    assert "never include, request, infer, or generate validation or HOLDOUT case data" in INSTRUCTIONS
    assert "omit protocol_draft" in INSTRUCTIONS


def _review_material_for_source(tmp_path: Path, source: str, *, dev_only: bool = False) -> dict:
    protocol = _protocol().model_copy(update={
        "entrypoint": ("python", "evaluate.py"),
        "execution_backend_id": None,
    })
    if dev_only:
        protocol = protocol.model_copy(update={
            "tiers": (next(tier for tier in protocol.tiers if tier.tier == "dev"),),
        })
    bundle_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("evaluate.py", source)
    bundle_bytes = bundle_path.read_bytes()
    bundle_digest = hashlib.sha256(bundle_bytes).hexdigest()
    protocol = protocol.model_copy(update={"evaluator_bundle_sha256": bundle_digest})
    case_digest = _case_protocol_digest(protocol)
    input_bytes = b"public test input"
    input_digest = hashlib.sha256(input_bytes).hexdigest()
    tier_digests = {}
    for tier in protocol.tiers:
        manifest = ProtocolManifest(
            protocol_sha256=case_digest,
            cases=(ProtocolCase(case_id=f"{tier.tier}-case", repetition=0,
                                input_sha256=input_digest),),
        )
        raw = json.dumps(manifest.model_dump(mode="json"), sort_keys=True,
                         separators=(",", ":")).encode()
        tier_digests[tier.tier] = hashlib.sha256(raw).hexdigest()
        (tmp_path / tier_digests[tier.tier]).write_bytes(raw)
    protocol = protocol.model_copy(update={
        "tiers": tuple(tier.model_copy(update={"manifest_sha256": tier_digests[tier.tier],
                                               "case_count": 1})
                        for tier in protocol.tiers),
    })
    (tmp_path / bundle_digest).write_bytes(bundle_bytes)
    (tmp_path / input_digest).write_bytes(input_bytes)
    proposal = _proposal().model_copy(update={
        "protocol": protocol,
        "evidence_refs": (f"artifact://sha256/{bundle_digest}",),
    })
    allowed = {bundle_digest, input_digest, *tier_digests.values()}
    return _build_protocol_review_material(
        proposal, published_artifact_root=tmp_path,
        allowed_artifact_digests=allowed,
    )


def test_protocol_review_keeps_complete_cpu_sized_source_within_explicit_bound(tmp_path):
    source = "# complete source\n" + ("x = 1\n" * 28_000)
    material = _review_material_for_source(tmp_path, source)
    serialized = json.dumps(material, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False)

    assert material["evaluator_source_files"] == [{"path": "evaluate.py", "content": source}]
    assert len(serialized) <= _MAX_VERIFIER_CONTEXT_CHARS


def test_single_system_dev_review_defines_baseline_candidate_fair_comparison(tmp_path):
    material = _review_material_for_source(
        tmp_path, "def score(candidate, input):\n    return candidate(input)\n", dev_only=True,
    )

    comparison = material["sandbox_contract"]["single_system_baseline_candidate_comparison"]
    assert comparison["scope"] == "frozen source snapshot baseline versus candidate snapshots within one system"
    assert comparison["baseline_and_candidate_receipts_share_tier_manifest_case_count_and_evaluator_bundle"]
    assert comparison["integration_compares_case_repetition_input_digests_for_both_receipts"]
    assert comparison["promotion_requires_durable_integration_verifier_pass"]
    assert comparison["does_not_establish_paired_codex_or_independent_benchmark_comparison"]
    assert "fair_comparison means comparing the frozen source baseline with candidate snapshots" in material["instructions"]


def test_protocol_review_rejects_source_above_explicit_bound_without_truncating(tmp_path):
    source = "# complete source\n" + ("x = 1\n" * 41_000)

    with pytest.raises(EvaluatorVerificationError,
                       match="complete evaluator source exceeds the independent verifier source limit"):
        _review_material_for_source(tmp_path, source)


def test_protocol_supports_single_trial_for_noisy_public_pilots():
    protocol = _protocol().model_copy(update={"repeatability_runs": 1})
    assert protocol.repeatability_runs == 1


def _proposal() -> MetricDiscoveryProposalV1:
    protocol = _protocol()
    payload = {
        "schema_version": 1, "campaign_id": "source-campaign", "spec_hash": "e" * 64,
        "source_snapshot_id": "a" * 40, "source_node_id": "metric-node",
        "source_job_id": "research-job", "source_fence": 2,
        "source_request_hash": "f" * 64, "source_output_digest": "1" * 64,
        "source_event_cursor": 9, "proposer_role_id": "researcher",
        "proposer_role_instance_id": "agent-" + "2" * 24,
        "proposer_binding_digest": "3" * 64, "protocol": protocol.model_dump(mode="json"),
        "evidence_refs": ("artifact://sha256/" + "4" * 64,),
    }
    digest = hashlib.sha256(__import__("json").dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    return MetricDiscoveryProposalV1(proposal_digest=digest, **payload)


def _authority() -> tuple[sqlite3.Connection, EvaluatorProtocolAuthority]:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA user_version=5")
    return conn, EvaluatorProtocolAuthority(conn)


def _receipt(proposal, *, decision="APPROVE", verifier_instance="agent-" + "5" * 24):
    checks = (
        "protocol_identity", "evaluator_bundle_review", "metric_contract", "tier_manifests",
        "frozen_case_scope", "no_hidden_data_dependency", "fair_comparison", "error_semantics",
    )
    output = ProtocolVerifierOutputV1(
        proposal_digest=proposal.proposal_digest, decision=decision, checks=checks,
        rationale="Protocol bytes and tier-specific evaluator behavior verified.",
    )
    return make_verifier_receipt(
        proposal, verifier_job_id="verify-job-1", verifier_fence=3,
        verifier_role_id="independent_verifier", verifier_role_instance_id=verifier_instance,
        verifier_binding_digest="6" * 64, verifier_request_hash="7" * 64,
        verifier_output_digest="8" * 64, review_material_digest="9" * 64,
        output=output,
    )


def build_full_optimization_runtime(
    *, graph, queue, campaign_id, state_root, source_snapshot_id,
    candidate_snapshot_id, protocol, manifest, registry, runner=None,
    available_model_tokens=1000,
):
    """Build the real evaluator/integration adapters used by lifecycle E2E tests."""
    class DeterministicRunner(TrustedEvaluatorRunner):
        def __init__(self):
            super().__init__(bwrap_binary="not-used-in-test")
            self.protocol_hash = manifest.protocol_sha256

        def _sandbox_available(self):
            return True

        def _execute_isolated(
            self, argv, *, readonly, output, candidate_snapshot_id, tier, timeout,
        ):
            private_map = json.loads(
                (readonly / "tier" / "input-map.json").read_text(encoding="utf-8")
            )
            measured_cases = [{
                "case_id": item["case_id"], "repetition": item["repetition"],
                "input_sha256": item["input_sha256"], "metrics": {},
            } for item in private_map]
            if candidate_snapshot_id == source_snapshot_id:
                score = 0.6
            else:
                snapshot_key = hashlib.sha256(candidate_snapshot_id.encode("ascii")).hexdigest()[:16]
                candidate_file = (state_root / "s" / campaign_id / snapshot_key
                                  / "src" / "app.py")
                try:
                    score = 0.5 if "regression candidate" in candidate_file.read_text() else 0.8
                except FileNotFoundError:
                    score = 0.8
            return json.dumps({
                "status": "ok", "metrics": {"quality": score},
                "protocol_sha256": self.protocol_hash, "cases": measured_cases,
                "diagnostics": {},
            })

    trusted = TrustedEvaluatorAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id,
        state_root=state_root, runner=runner or DeterministicRunner(),
    )
    team = TeamFactoryV1.build(
        registry,
        TeamRequestV1(
            campaign_id=campaign_id, spec_hash=graph.campaign_spec().approved_hash(),
            requested_instances={
                "integration_verifier": 1,
                **({"optimizer": 1} if any(role.role_id == "optimizer" for role in registry.roles) else {}),
            }, specializations=(),
            available_agent_calls=20, available_model_tokens=available_model_tokens,
        ),
        expected_registry_digest=registry.digest(),
    )
    manifest_authority = TeamManifestAuthority(queue.path)
    manifest_authority.pin(team)
    manifest_authority.close()
    member = next(item for item in team.members if item.role.role_id == "integration_verifier")

    def invoke(request, _gateway, **_pinned):
        public_evidence = json.loads(request["role_context"]["public_task"])
        return IntegrationVerifierOutputV1(
            candidate_snapshot_id=request["candidate_snapshot_id"],
            protocol_digest=request["protocol_digest"], decision=public_evidence["decision"],
            checks=(
                "candidate_identity", "protocol_identity", "evaluation_receipt",
                "budget_receipt", "artifact_integrity", "regression_policy",
            ),
        ).model_dump(mode="json")

    executor = PinnedRoleExecutorV1.from_manifest(team, member.instance_id, invoke)
    integration = IntegrationVerificationAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id,
        trusted_evaluator=trusted,
    )
    coordinator = OptimizationAttemptCoordinator(
        graph=graph, trusted_evaluator=trusted, integration_verifier=integration,
    )
    return coordinator, trusted, executor


def test_integration_verifier_prompt_matches_strict_check_array_contract():
    assert "JSON array of check-name strings" in INTEGRATION_VERIFIER_INSTRUCTIONS
    assert "never an object/map of names to booleans" in INTEGRATION_VERIFIER_INSTRUCTIONS
    assert "diagnostics as a JSON array of strings" in INTEGRATION_VERIFIER_INSTRUCTIONS
    for name in (
        "candidate_identity", "protocol_identity", "evaluation_receipt",
        "budget_receipt", "artifact_integrity", "regression_policy",
    ):
        assert name in INTEGRATION_VERIFIER_INSTRUCTIONS


def test_integration_verifier_validation_diagnostics_omit_response_values():
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as raised:
        IntegrationVerifierOutputV1.model_validate({
            "candidate_snapshot_id": "a" * 40,
            "protocol_digest": "b" * 64,
            "decision": "private decision text",
            "checks": ["candidate_identity"],
            "private extra field": "private value",
        })
    detail = _safe_failure_detail(raised.value)
    assert "ValidationError: IntegrationVerifierOutputV1" in detail
    assert "decision (literal_error)" in detail
    assert "private" not in detail


def test_verifier_transport_failure_diagnostics_omit_arbitrary_provider_text():
    error = RuntimeError("remote response included user@example.invalid and pin 1234")
    assert _safe_failure_detail(error) == "RuntimeError"


def test_protocol_verifier_prompt_matches_strict_output_schema():
    assert "no markdown, prose outside JSON, nulls, or extra keys" in PROTOCOL_VERIFIER_INSTRUCTIONS
    assert "The exact keys are schema_version, proposal_digest, decision, checks, rationale, and public_diagnostics" in PROTOCOL_VERIFIER_INSTRUCTIONS
    assert "64-character lowercase hexadecimal digest" in PROTOCOL_VERIFIER_INSTRUCTIONS
    assert "checks is an array of strings, never an object" in PROTOCOL_VERIFIER_INSTRUCTIONS
    digest = "a" * 64
    checks = (
        "protocol_identity", "evaluator_bundle_review", "metric_contract", "tier_manifests",
        "frozen_case_scope", "no_hidden_data_dependency", "fair_comparison", "error_semantics",
    )
    output = {
        "schema_version": 1, "proposal_digest": digest, "decision": "APPROVE",
        "checks": checks, "rationale": "All required protocol evidence is present.",
        "public_diagnostics": [],
    }
    assert ProtocolVerifierOutputV1.model_validate(output).proposal_digest == digest
    output["diagnostics"] = []
    with pytest.raises(ValidationError, match="diagnostics"):
        ProtocolVerifierOutputV1.model_validate(output)


def test_protocol_digest_is_canonical_and_protected_tiers_have_manifest_identity():
    protocol = _protocol()
    assert protocol.content_digest() == _protocol().content_digest()
    assert {item.tier for item in protocol.tiers} == {"dev", "validation", "holdout"}
    with pytest.raises(ValidationError, match="DEV tier"):
        EvaluatorProtocolV1(
            protocol_id="no-dev", version=1, source_snapshot_id="a" * 40,
            evaluator_bundle_sha256="b" * 64, entrypoint=("python", "eval.py"),
            metric_id="quality", metric_field="quality", direction="MAXIMIZE",
            aggregation="MEAN", tiers=(EvaluatorTierManifestV1(
                tier="holdout", manifest_sha256="d" * 64, case_count=1,
            ),),
        )
    with pytest.raises(ValidationError, match="command shell"):
        EvaluatorProtocolV1(
            protocol_id="shell", version=1, source_snapshot_id="a" * 40,
            evaluator_bundle_sha256="b" * 64, entrypoint=("bash", "run.sh"),
            metric_id="quality", metric_field="quality", direction="MAXIMIZE",
            aggregation="MEAN", tiers=(EvaluatorTierManifestV1(
                tier="dev", manifest_sha256="c" * 64, case_count=1,
            ),),
        )


def test_approval_requires_complete_verifier_checkset_and_cannot_self_approve():
    proposal = _proposal()
    with pytest.raises(ValidationError, match="every independent"):
        ProtocolVerifierOutputV1(
            proposal_digest=proposal.proposal_digest, decision="APPROVE",
            checks=("protocol_identity",), rationale="looks good",
        )
    with pytest.raises(ValidationError, match="cannot verify their own"):
        _receipt(proposal, verifier_instance=proposal.proposer_role_instance_id)


def test_frozen_reference_requires_matching_immutable_approval_receipt():
    proposal = _proposal()
    receipt = _receipt(proposal)
    conn, authority = _authority()
    try:
        authority._append_proposal(proposal)
        authority._append_verified_receipt(receipt)
        frozen, stored = authority.approved_protocol(receipt.approval_digest)
        assert frozen == proposal
        assert stored == receipt
        assert authority.require_frozen_reference(
            proposal.protocol.protocol_id, proposal.protocol.version,
            proposal.protocol.content_digest(), receipt.approval_digest,
            campaign_id=proposal.campaign_id,
        ) == receipt
        with pytest.raises(EvaluatorVerificationError, match="does not match"):
            authority.require_frozen_reference(
                proposal.protocol.protocol_id, proposal.protocol.version,
                "9" * 64, receipt.approval_digest, campaign_id=proposal.campaign_id,
            )
        with pytest.raises(EvaluatorVerificationError, match="does not match"):
            authority.require_frozen_reference(
                proposal.protocol.protocol_id, proposal.protocol.version,
                proposal.protocol.content_digest(), receipt.approval_digest,
                campaign_id="different-campaign",
            )
        with pytest.raises(EvaluatorVerificationError, match="no independent verifier approval"):
            authority.approved_protocol("0" * 64)
    finally:
        conn.close()


def test_verifier_receipt_cannot_be_replayed_against_another_campaign_or_protocol():
    proposal = _proposal()
    receipt = _receipt(proposal)
    conn, authority = _authority()
    try:
        authority._append_proposal(proposal)
        authority._append_verified_receipt(receipt)
        changed = receipt.model_copy(update={"campaign_id": "another-campaign"})
        with pytest.raises(ValidationError, match="digest"):
            VerifierReceiptV1.model_validate(changed.model_dump(mode="json"))
        changed_source = proposal.model_copy(update={"source_snapshot_id": "9" * 40})
        with pytest.raises(ValidationError, match="source snapshots differ"):
            MetricDiscoveryProposalV1.model_validate(changed_source.model_dump(mode="json"))
    finally:
        conn.close()


def test_proposals_and_verifier_decisions_are_append_only():
    proposal = _proposal()
    receipt = _receipt(proposal)
    conn, authority = _authority()
    try:
        authority._append_proposal(proposal)
        authority._append_verified_receipt(receipt)
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE evaluator_protocol_proposals SET protocol_id='tampered'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("DELETE FROM evaluator_verifier_receipts")
    finally:
        conn.close()


def test_rejection_is_durable_but_never_yields_an_approval_digest():
    proposal = _proposal()
    receipt = _receipt(proposal, decision="REJECT")
    assert receipt.decision == "REJECT"
    assert receipt.approval_digest is None
    assert receipt.rationale == "Protocol bytes and tier-specific evaluator behavior verified."
    assert receipt.public_diagnostics == ()
    conn, authority = _authority()
    try:
        authority._append_proposal(proposal)
        authority._append_verified_receipt(receipt)
        stored = json.loads(conn.execute(
            "SELECT receipt_json FROM evaluator_verifier_receipts WHERE receipt_digest=?",
            (receipt.receipt_digest,),
        ).fetchone()[0])
        assert stored["rationale"] == receipt.rationale
        assert stored["public_diagnostics"] == []
        with pytest.raises(EvaluatorVerificationError, match="no independent verifier approval"):
            authority.approved_protocol("a" * 64)
    finally:
        conn.close()


def test_durable_evaluator_run_receipt_requires_and_binds_frozen_approval():
    proposal = _proposal()
    approval = _receipt(proposal)
    conn, authority = _authority()
    try:
        authority._append_proposal(proposal)
        authority._append_verified_receipt(approval)
        protocol = proposal.protocol
        optimization_spec = parse_campaign_spec_document({
            "schema_version": 2, "mode": "OPTIMIZATION",
            "goal": "Run the approved evaluator against candidate snapshots",
            "source_repo": "https://example.invalid/repo", "base_commit": "a" * 40,
            "autonomy": {"mode": "SUPERVISED", "scope_digest": "b" * 64, "scope_version": 1},
            "budget": {"max_experiments": 5, "max_attempts": 8, "max_agent_calls": 20,
                       "max_evaluator_calls": 10, "deadline_seconds": 3600,
                       "plateau_experiments": 3},
            "role_registry_digest": "c" * 64,
            "evaluation": {
                "protocol_id": protocol.protocol_id, "version": protocol.version,
                "content_sha256": protocol.content_digest(),
                "approval_digest": approval.approval_digest,
            },
            "parent": None,
        })
        runtime_spec_hash = optimization_spec.approved_hash()
        assert optimization_spec.evaluation.approval_digest == approval.approval_digest
        assert runtime_spec_hash != proposal.spec_hash
        assert authority.require_frozen_reference(
            protocol.protocol_id, protocol.version, protocol.content_digest(),
            approval.approval_digest, campaign_id=proposal.campaign_id,
            spec_hash=proposal.spec_hash,
        ) == approval
        with pytest.raises(EvaluatorVerificationError, match="does not match"):
            authority.require_frozen_reference(
                protocol.protocol_id, protocol.version, protocol.content_digest(),
                approval.approval_digest, campaign_id=proposal.campaign_id,
                spec_hash=runtime_spec_hash,
            )
        executions = tuple(EvaluatorExecutionV1(
            campaign_id=proposal.campaign_id, spec_hash=runtime_spec_hash,
            approval_digest=approval.approval_digest, protocol_id=protocol.protocol_id,
            protocol_version=protocol.version, protocol_digest=protocol.content_digest(),
            source_snapshot_id=protocol.source_snapshot_id,
            candidate_snapshot_id="b" * 40, tier="validation",
            evaluator_bundle_sha256=protocol.evaluator_bundle_sha256,
            tier_manifest_sha256=protocol.tiers[2].manifest_sha256,
            case_count=protocol.tiers[2].case_count, result_digest="9" * 64,
            repeatability_runs=protocol.repeatability_runs,
            output_artifact_digests=(),
        ) for _ in range(protocol.repeatability_runs))
        proofs = tuple(EvaluatorBudgetProofV1(
            campaign_id=proposal.campaign_id, spec_hash=runtime_spec_hash,
            job_id=f"evaluator-job-{index}", fence=1,
            receipt_digest=str(index) * 64, actual_amount=1,
            actual_usage={"evaluator_calls": 1},
        ) for index in range(1, protocol.repeatability_runs + 1))
        run_receipt = EvaluatorRunReceiptV1.from_completed_runs(executions, proofs)
        assert authority.append_run_receipt(run_receipt) == run_receipt
        assert authority.require_run_receipt(
            run_receipt.receipt_digest, campaign_id=proposal.campaign_id,
            spec_hash=runtime_spec_hash, approval_digest=approval.approval_digest,
            protocol_digest=protocol.content_digest(), candidate_snapshot_id="b" * 40,
        ) == run_receipt
        with pytest.raises(EvaluatorVerificationError, match="cross-bound"):
            authority.require_run_receipt(
                run_receipt.receipt_digest, campaign_id=proposal.campaign_id,
                spec_hash=runtime_spec_hash, approval_digest=approval.approval_digest,
                protocol_digest=protocol.content_digest(), candidate_snapshot_id="c" * 40,
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("DELETE FROM evaluator_run_receipts")

        baseline_executions = tuple(replace(
            item, candidate_snapshot_id=protocol.source_snapshot_id,
        ) for item in executions)
        baseline_proofs = tuple(EvaluatorBudgetProofV1(
            campaign_id=proposal.campaign_id, spec_hash=runtime_spec_hash,
            job_id=f"baseline-job-{index}", fence=1,
            receipt_digest=f"{index + 3:x}" * 64, actual_amount=1,
            actual_usage={"evaluator_calls": 1},
        ) for index in range(1, protocol.repeatability_runs + 1))
        baseline_receipt = EvaluatorRunReceiptV1.from_completed_runs(
            baseline_executions, baseline_proofs,
        )
        authority.append_run_receipt(baseline_receipt)
        from bananloop.evaluator_verification import _digest
        evidence_fields = {
            "campaign_id": proposal.campaign_id, "spec_hash": runtime_spec_hash,
            "source_snapshot_id": protocol.source_snapshot_id,
            "approval_digest": approval.approval_digest,
            "protocol_digest": protocol.content_digest(),
            "candidate_snapshot_id": "b" * 40,
            "metric_field": protocol.metric_field, "direction": protocol.direction,
            "baseline_metric": 0.5, "candidate_metric": 0.8,
            "baseline_run_receipt_digest": baseline_receipt.receipt_digest,
            "candidate_run_receipt_digest": run_receipt.receipt_digest,
            "budget_settlement_digest": "1" * 64,
            "artifact_integrity_digest": "2" * 64,
            "regression_policy_digest": "3" * 64,
            "check_results": {
                "candidate_identity": True, "protocol_identity": True,
                "evaluation_receipt": True, "budget_receipt": True,
                "artifact_integrity": True, "regression_policy": True,
            },
            "decision": "PASS",
        }
        evidence = IntegrationCoreEvidenceV1(
            evidence_digest=_digest(evidence_fields), **evidence_fields,
        )
        assert authority._append_integration_evidence(evidence) == evidence

        holdout_tier = protocol.tiers[1]
        holdout_candidate = EvaluatorRunReceiptV1.from_completed_runs(tuple(
            replace(item, tier="holdout", tier_manifest_sha256=holdout_tier.manifest_sha256,
                    case_count=holdout_tier.case_count) for item in executions
        ), proofs)
        holdout_baseline = EvaluatorRunReceiptV1.from_completed_runs(tuple(
            replace(item, candidate_snapshot_id=protocol.source_snapshot_id, tier="holdout",
                    tier_manifest_sha256=holdout_tier.manifest_sha256,
                    case_count=holdout_tier.case_count) for item in executions
        ), baseline_proofs)
        authority.append_run_receipt(holdout_candidate)
        authority.append_run_receipt(holdout_baseline)
        holdout_fields = {
            **evidence_fields,
            "baseline_run_receipt_digest": holdout_baseline.receipt_digest,
            "candidate_run_receipt_digest": holdout_candidate.receipt_digest,
        }
        holdout_evidence = IntegrationCoreEvidenceV1(
            evidence_digest=_digest(holdout_fields), **holdout_fields,
        )
        with pytest.raises(EvaluatorVerificationError, match="HOLDOUT cannot feed graph decisions"):
            authority._append_integration_evidence(holdout_evidence)
    finally:
        conn.close()


def test_core_integration_evidence_digest_binds_every_deterministic_check():
    from bananloop.evaluator_verification import _digest

    payload = {
        "campaign_id": "campaign-1", "spec_hash": "1" * 64,
        "source_snapshot_id": "a" * 40, "approval_digest": "2" * 64,
        "protocol_digest": "3" * 64, "candidate_snapshot_id": "b" * 40,
        "metric_field": "quality", "direction": "MAXIMIZE",
        "baseline_metric": 0.5, "candidate_metric": 0.5,
        "baseline_run_receipt_digest": "4" * 64,
        "candidate_run_receipt_digest": "5" * 64,
        "budget_settlement_digest": "6" * 64,
        "artifact_integrity_digest": "7" * 64,
        "regression_policy_digest": "8" * 64,
        "check_results": {
            "candidate_identity": True, "protocol_identity": True,
            "evaluation_receipt": True, "budget_receipt": True,
            "artifact_integrity": True, "regression_policy": True,
        },
        "decision": "PASS",
    }
    evidence = IntegrationCoreEvidenceV1(evidence_digest=_digest(payload), **payload)
    assert evidence.decision == "PASS"
    tampered = {**payload, "check_results": {**payload["check_results"], "budget_receipt": False}}
    with pytest.raises(ValidationError, match="decision"):
        IntegrationCoreEvidenceV1(evidence_digest=_digest(payload), **tampered)



@pytest.mark.parametrize(
    ("candidate_quality", "reviewer_decision", "decision", "phase", "status", "guard"),
    [
        (0.8, "PASS", "PASS", "CONSOLIDATION", "COMPLETED", "VERIFIED_RESULT"),
        (0.5, "PASS", "FAIL", "OPTIMIZATION", "PENDING", "REGRESSION_FAILED"),
        (0.5, "FAIL", "FAIL", "OPTIMIZATION", "PENDING", "REGRESSION_FAILED"),
        (0.8, "FAIL", "FAIL", "OPTIMIZATION", "PENDING", "REGRESSION_FAILED"),
    ],
)
@pytest.mark.parametrize("unlimited_role_quotas", [False, True])
def test_real_integration_adapter_queue_receipt_graph_transition_and_replay(
    tmp_path, candidate_quality, reviewer_decision, decision, phase, status, guard,
    unlimited_role_quotas, offline_lease_supervision,
):
    proposal = _proposal()
    approval = _receipt(proposal)
    protocol = proposal.protocol
    campaign_id = proposal.campaign_id
    role_definition = RoleDefinitionV1(
        role_id="integration_verifier", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="pin-test",
        prompt_digest="a" * 64,
        capability_policy=CapabilityPolicyV2(
            tools=(), read_paths=(), write_paths=(), backend="ISOLATED",
            network_access=False,
        ),
        context_fields=("campaign_goal", "public_task"),
        priority=1, min_instances=1, max_instances=1,
        calls_per_instance=None if unlimited_role_quotas else 1,
        tokens_per_instance=None if unlimited_role_quotas else 100,
    )
    registry = RoleRegistryV1(
        registry_id="test-integration-registry", version=1,
        roles=(role_definition,),
    )
    spec = parse_campaign_spec_document({
        "schema_version": 2, "mode": "OPTIMIZATION",
        "goal": "Verify a candidate with the frozen protocol",
        "source_repo": "https://example.invalid/repo", "base_commit": "a" * 40,
        "autonomy": {
            "mode": "SUPERVISED", "scope_digest": "b" * 64, "scope_version": 1,
            "capability_policy": {
                "tools": [], "read_paths": ["src/**"], "write_paths": [],
                "backend": "ISOLATED", "network_access": False,
            },
        },
        "budget": {
            "max_experiments": None if unlimited_role_quotas else 5,
            "max_attempts": None if unlimited_role_quotas else 8,
            "max_agent_calls": None if unlimited_role_quotas else 20,
            "max_evaluator_calls": None if unlimited_role_quotas else 10,
            "deadline_seconds": 3600,
            "plateau_experiments": 3,
            "max_model_tokens": None if unlimited_role_quotas else 1_000,
        },
        "role_registry_digest": registry.digest(),
        "evaluation": {
            "protocol_id": protocol.protocol_id, "version": protocol.version,
            "content_sha256": protocol.content_digest(),
            "approval_digest": approval.approval_digest,
        },
        "parent": None,
    })
    spec_hash = spec.approved_hash()
    db_path = tmp_path / "campaign.sqlite3"
    ledger = BudgetLedger(db_path)
    ledger.create_root(campaign_id, {
        "agent_calls": None if unlimited_role_quotas else 20,
        "model_tokens": None if unlimited_role_quotas else 1_000,
    })
    ledger.close()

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
    conn.execute(
        "CREATE TABLE campaigns(id INTEGER PRIMARY KEY, spec_json TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO campaigns(id,spec_json) VALUES(1,?)",
        (json.dumps(spec.model_dump(mode="json")),),
    )
    graph = GraphRepository(conn, campaign_id=campaign_id)
    queue = DurableWorkerQueue(db_path)
    protocol_authority = EvaluatorProtocolAuthority(graph.conn)
    protocol_authority._append_proposal(proposal)
    protocol_authority._append_verified_receipt(approval)

    validation_tier = next(tier for tier in protocol.tiers if tier.tier == "validation")
    cases = tuple(
        SimpleNamespace(case_id=f"case-{index}", repetition=0,
                        input_sha256=f"{index:064x}")
        for index in range(validation_tier.case_count)
    )
    baseline_result = SimpleNamespace(
        metrics={"quality": SimpleNamespace(value=0.75)}, cases=cases,
    )
    candidate_result = SimpleNamespace(
        metrics={"quality": SimpleNamespace(value=candidate_quality)}, cases=cases,
    )

    def make_run(candidate_snapshot_id, prefix):
        execution = EvaluatorExecutionV1(
            campaign_id=campaign_id, spec_hash=spec_hash,
            approval_digest=approval.approval_digest,
            protocol_id=protocol.protocol_id, protocol_version=protocol.version,
            protocol_digest=protocol.content_digest(),
            source_snapshot_id=protocol.source_snapshot_id,
            candidate_snapshot_id=candidate_snapshot_id, tier="validation",
            evaluator_bundle_sha256=protocol.evaluator_bundle_sha256,
            tier_manifest_sha256=validation_tier.manifest_sha256,
            case_count=validation_tier.case_count, result_digest=prefix * 64,
            repeatability_runs=protocol.repeatability_runs,
            output_artifact_digests=(),
        )
        proofs = tuple(EvaluatorBudgetProofV1(
            campaign_id=campaign_id, spec_hash=spec_hash,
            job_id=f"{prefix}-proof-{index}", fence=1,
            receipt_digest=f"{index:x}" * 64, actual_amount=1,
            actual_usage={"evaluator_calls": 1},
        ) for index in range(1, protocol.repeatability_runs + 1))
        run = EvaluatorRunReceiptV1.from_completed_runs(
            tuple(execution for _ in range(protocol.repeatability_runs)), proofs,
        )
        protocol_authority.append_run_receipt(run)
        return run

    baseline = make_run(protocol.source_snapshot_id, "5")
    candidate = make_run("b" * 40, "6")
    trusted = TrustedEvaluatorAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id, state_root=tmp_path,
    )
    trusted._snapshot_files = lambda *_args: None
    trusted._manifest_for_receipt = lambda _receipt: SimpleNamespace(cases=cases)
    trusted._load_evaluation_result = lambda digest: (
        baseline_result if digest == baseline.result_digest else candidate_result
    )
    trusted._verify_budget_proofs = lambda *_args, **_kwargs: True
    # This focused adapter test seeds the VALIDATION receipt; the full lifecycle
    # test below exercises real evaluator enqueue/dispatch/settlement.
    trusted.queue = SimpleNamespace(get_job=lambda _job_id: {"state": "COMPLETED"})
    trusted.enqueue_repeatability = lambda **_kwargs: ("validation-1", "validation-2")
    trusted.finalize_repeatability = lambda _job_ids: candidate

    team = TeamFactoryV1.build(
        registry,
        TeamRequestV1(
            campaign_id=campaign_id, spec_hash=spec_hash,
            requested_instances={"integration_verifier": 1}, specializations=(),
            available_agent_calls=None if unlimited_role_quotas else 10,
            available_model_tokens=None if unlimited_role_quotas else 1000,
        ),
        expected_registry_digest=registry.digest(),
    )
    manifest_authority = TeamManifestAuthority(db_path)
    manifest_authority.pin(team)
    manifest_authority.close()
    member = team.members[0]

    class IntegrationTransport:
        last_usage = {"total_tokens": 59}

        def dispatch(self, request, _gateway, **_pinned):
            response = IntegrationVerifierOutputV1(
                candidate_snapshot_id=request["candidate_snapshot_id"],
                protocol_digest=request["protocol_digest"], decision=reviewer_decision,
                checks=(
                    "candidate_identity", "protocol_identity", "evaluation_receipt",
                    "budget_receipt", "artifact_integrity", "regression_policy",
                ),
            ).model_dump(mode="json")
            if reviewer_decision == "FAIL":
                response["diagnostics"] = "One or more Core checks failed."
            return response

    transport = IntegrationTransport()
    executor = PinnedRoleExecutorV1.from_manifest(
        team, member.instance_id, transport.dispatch,
    )
    integration = IntegrationVerificationAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id,
        trusted_evaluator=trusted,
    )
    coordinator = OptimizationAttemptCoordinator(
        graph=graph, trusted_evaluator=trusted, integration_verifier=integration,
    )
    graph.mutate(MutateGraph(
        command_id="add-verification-node", idempotency_key="add-verification-node",
        expected_graph_revision=0,
        changes=(AddNode(
            type="AddNode", node_id="candidate-node", phase="VERIFICATION",
            payload={
                "source_snapshot_id": protocol.source_snapshot_id,
                "candidate_snapshot_id": candidate.candidate_snapshot_id,
                "last_phase_transition": {
                    "from_phase": "OPTIMIZATION", "to_phase": "VERIFICATION",
                    "guard": "CANDIDATE_READY", "actor": "CORE",
                    "evidence_refs": [f"evaluator://receipt/{candidate.receipt_digest}"],
                },
            },
        ),),
    ))
    graph.mutate(MutateGraph(
        command_id="ready-verification-node", idempotency_key="ready-verification-node",
        expected_graph_revision=1,
        changes=(TransitionNodeStatus(
            type="TransitionNodeStatus", node_id="candidate-node",
            expected_node_revision=0, expected_status="PENDING", to_status="READY",
            guard="SCHEDULER_READY", actor="CORE",
        ),),
    ))
    try:
        receipt = coordinator.verify_candidate(
            node_id="candidate-node",
            baseline_run_receipt_digest=baseline.receipt_digest,
            executor=executor, worker_id="integration-worker",
        )
        graph_revision = graph.graph_revision()
        replay = coordinator.verify_candidate(
            node_id="candidate-node",
            baseline_run_receipt_digest=baseline.receipt_digest,
            executor=executor, worker_id="integration-worker",
        )
        assert receipt.decision == decision
        assert replay == receipt
        node = next(
            node for node in graph.scheduling_snapshot()["nodes"]
            if node["node_id"] == "candidate-node"
        )
        assert (node["phase"], node["status"]) == (phase, status)
        assert node["payload"]["last_phase_transition"]["guard"] == guard
        assert node["payload"]["last_phase_transition"]["evidence_refs"] == [
            f"integration://receipt/{receipt.receipt_digest}"
        ]
        assert graph.graph_revision() == graph_revision == 3
        job_ids = [row["job_id"] for row in queue.conn.execute(
            "SELECT job_id FROM worker_jobs WHERE request_json LIKE '%integration-verification-v1%'"
        )]
        assert len(job_ids) == 1
        assert queue.get_job(job_ids[0])["state"] == "COMPLETED"
        integration_result = queue.get_result(job_ids[0])["response"]
        if unlimited_role_quotas:
            assert "model_tokens" not in integration_result["actual_usage"]
        else:
            assert integration_result["actual_usage"]["model_tokens"] == 59
        if reviewer_decision == "FAIL":
            assert integration_result["result"]["diagnostics"] == [
                "One or more Core checks failed."
            ]
        assert [event["event_type"] for event in queue.events(job_ids[0])] == [
            "JOB_ENQUEUED", "JOB_LEASED", "JOB_DISPATCHED", "JOB_COMPLETED",
        ]
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_integration_receipts"
        ).fetchone()[0] == 1
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_integration_evidence"
        ).fetchone()[0] == 1
        # A successful local integration transition records evidence only.
        # Global champion promotion is a separate explicit Core CAS command.
        assert graph.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='champion_state'"
        ).fetchone() is None
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            graph.conn.execute(
                "UPDATE evaluator_integration_receipts SET decision='FAIL' "
                "WHERE receipt_digest=?",
                (receipt.receipt_digest,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            graph.conn.execute(
                "UPDATE evaluator_integration_evidence SET decision='FAIL' "
                "WHERE evidence_digest=(SELECT core_evidence_digest "
                "FROM evaluator_integration_receipts WHERE receipt_digest=?)",
                (receipt.receipt_digest,),
            )
    finally:
        queue.close()
        graph.close()



@pytest.mark.parametrize(
    ("real_isolation", "verifier_unknown"),
    [
        pytest.param(False, False, id="test-runner"),
        pytest.param(True, False, id="real-bwrap",
                     marks=pytest.mark.skipif(os.name == "nt",
                                              reason="bubblewrap process isolation is Linux-only")),
        pytest.param(False, True, id="verifier-unknown"),
    ],
)
def test_optimization_lifecycle_integrates_durable_evaluator_and_verification_queues(
    tmp_path, monkeypatch, real_isolation, verifier_unknown, offline_lease_supervision,
):
    repo = tmp_path / "source-repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], stderr=subprocess.PIPE,
        ).decode().strip()

    git("init", "-q")
    git("config", "user.email", "rpdi11@example.invalid")
    git("config", "user.name", "RPDI-11 test")
    (repo / "src").mkdir()
    (repo / "data").mkdir()
    (repo / "data" / "train.csv").write_text("sex,survived\nfemale,1\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("base\n", encoding="utf-8")
    git("add", "src/app.py", "data/train.csv")
    git("commit", "-qm", "source snapshot")
    source_snapshot_id = git("rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("candidate\n", encoding="utf-8")
    git("add", "src/app.py")
    git("commit", "-qm", "candidate snapshot")
    candidate_snapshot_id = git("rev-parse", "HEAD")

    input_bytes = b'{"prompt":"controlled case","label":"ok"}'
    input_sha = hashlib.sha256(input_bytes).hexdigest()
    holdout_input_bytes = b'{"prompt":"separate final holdout case","label":"holdout"}'
    holdout_input_sha = hashlib.sha256(holdout_input_bytes).hexdigest()
    bundle_io = __import__("io").BytesIO()
    evaluator = b'''import json, os
from pathlib import Path
tier = Path(os.environ["BANANLOOP_TIER"])
manifest = json.loads((tier / "manifest.json").read_text())
cases = json.loads((tier / "input-map.json").read_text())
candidate = Path(os.environ["BANANLOOP_CANDIDATE"]) / "src/app.py"
source = candidate.read_text()
quality = 0.5 if "regression candidate" in source else (0.6 if source == "base\\n" else 0.8)
print(json.dumps({
    "status": "ok", "metrics": {"quality": quality},
    "protocol_sha256": manifest["protocol_sha256"],
    "cases": [{key: item[key] for key in ("case_id", "repetition", "input_sha256")} for item in cases],
}))
'''
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", evaluator)
    bundle_bytes = bundle_io.getvalue()
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
    preliminary = EvaluatorProtocolV1(
        protocol_id="lifecycle-quality", version=1,
        source_snapshot_id=source_snapshot_id,
        evaluator_bundle_sha256=bundle_sha,
        entrypoint=("python3", "{evaluator}/evaluate.py"),
        metric_id="quality", metric_field="quality",
        direction="MAXIMIZE", aggregation="MEAN",
        tiers=(
            EvaluatorTierManifestV1(
                tier="dev", manifest_sha256="0" * 64, case_count=1,
            ),
            EvaluatorTierManifestV1(
                tier="holdout", manifest_sha256="0" * 64, case_count=1,
            ),
            EvaluatorTierManifestV1(
                tier="validation", manifest_sha256="0" * 64, case_count=1,
            ),
        ),
        repeatability_runs=2,
    )
    manifest = ProtocolManifest(
        protocol_sha256=_case_protocol_digest(preliminary),
        cases=(ProtocolCase(
            case_id="controlled-case", repetition=0, input_sha256=input_sha,
        ),),
    )
    manifest_bytes = json.dumps(
        manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    holdout_manifest = ProtocolManifest(
        protocol_sha256=_case_protocol_digest(preliminary),
        cases=(ProtocolCase(
            case_id="controlled-holdout-case", repetition=0,
            input_sha256=holdout_input_sha,
        ),),
    )
    holdout_manifest_bytes = json.dumps(
        holdout_manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    holdout_manifest_sha = hashlib.sha256(holdout_manifest_bytes).hexdigest()
    protocol = preliminary.model_copy(update={
        "tiers": (
            EvaluatorTierManifestV1(
                tier="dev", manifest_sha256=manifest_sha, case_count=1,
            ),
            EvaluatorTierManifestV1(
                tier="holdout", manifest_sha256=holdout_manifest_sha, case_count=1,
            ),
            EvaluatorTierManifestV1(
                tier="validation", manifest_sha256=manifest_sha, case_count=1,
            ),
        ),
    })

    campaign_id = "campaign-1"
    proposal_payload = {
        "schema_version": 1, "campaign_id": campaign_id, "spec_hash": "e" * 64,
        "source_snapshot_id": source_snapshot_id, "source_node_id": "metric-node",
        "source_job_id": "research-job", "source_fence": 2,
        "source_request_hash": "f" * 64, "source_output_digest": "1" * 64,
        "source_event_cursor": 9, "proposer_role_id": "researcher",
        "proposer_role_instance_id": "agent-" + "2" * 24,
        "proposer_binding_digest": "3" * 64,
        "protocol": protocol.model_dump(mode="json"),
        "evidence_refs": ("artifact://sha256/" + "4" * 64,),
    }
    proposal_digest = hashlib.sha256(json.dumps(
        proposal_payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    ).encode()).hexdigest()
    proposal = MetricDiscoveryProposalV1(
        proposal_digest=proposal_digest, **proposal_payload,
    )
    approval = _receipt(proposal)

    role_definition = RoleDefinitionV1(
        role_id="integration_verifier", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="pin-test",
        prompt_digest="a" * 64,
        capability_policy=CapabilityPolicyV2(
            tools=(), read_paths=(), write_paths=(), backend="ISOLATED",
            network_access=False,
        ),
        context_fields=("campaign_goal", "public_task"),
        priority=1, min_instances=1, max_instances=1,
        calls_per_instance=5, tokens_per_instance=500,
    )
    optimizer_role = RoleDefinitionV1(
        role_id="optimizer", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="pin-test", prompt_digest="b" * 64,
        capability_policy=CapabilityPolicyV2(
            tools=("read_file", "write_file", "commit_candidate"),
            read_paths=("data/**", "src/**"), write_paths=("src/**",), backend="LOCAL",
            network_access=False,
        ),
        context_fields=("campaign_goal", "node_id", "node_phase", "public_task",
                        "constraints", "evidence_refs", "dev_summary"),
        priority=1, min_instances=1, max_instances=1,
        calls_per_instance=5, tokens_per_instance=500,
    )
    registry = RoleRegistryV1(
        registry_id="full-lifecycle-registry", version=1,
        roles=(role_definition, optimizer_role),
    )
    spec = parse_campaign_spec_document({
        "schema_version": 2, "mode": "OPTIMIZATION",
        "goal": "Run trusted evaluator lifecycle end to end",
        "source_repo": str(repo), "base_commit": source_snapshot_id,
        "autonomy": {
            "mode": "SUPERVISED", "scope_digest": "b" * 64, "scope_version": 1,
            "capability_policy": {
                "tools": ["read_file", "write_file", "commit_candidate"],
                "read_paths": ["data/**", "src/**"], "write_paths": ["src/**"],
                "backend": "LOCAL", "network_access": False,
            },
        },
        "budget": {
            "max_experiments": 5, "max_attempts": 8, "max_agent_calls": 20,
            "max_evaluator_calls": 20, "deadline_seconds": 3600,
            "plateau_experiments": 3,
        },
        "role_registry_digest": registry.digest(),
        "evaluation": {
            "protocol_id": protocol.protocol_id, "version": protocol.version,
            "content_sha256": protocol.content_digest(),
            "approval_digest": approval.approval_digest,
        },
        "parent": None,
        # Bound the approved task lineage while leaving room for the
        # initial candidate, one regression, and its recovery.
        "max_candidate_iterations": 4,
    })
    spec_hash = spec.approved_hash()

    state_root = tmp_path / "state"
    published = state_root / "rpdi05" / "published"
    published.mkdir(parents=True)
    for data, digest in (
        (bundle_bytes, bundle_sha), (manifest_bytes, manifest_sha),
        (input_bytes, input_sha), (holdout_manifest_bytes, holdout_manifest_sha),
        (holdout_input_bytes, holdout_input_sha),
    ):
        (published / digest).write_bytes(data)

    db_path = state_root / "campaign.sqlite3"
    ledger = BudgetLedger(db_path)
    ledger.create_root(
        campaign_id, {"agent_calls": 20, "evaluator_calls": 20,
                      "experiments": 10, "attempts": 20},
    )
    ledger.close()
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
    conn.execute(
        "CREATE TABLE campaigns(id INTEGER PRIMARY KEY,spec_json TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO campaigns(id,spec_json) VALUES(1,?)",
        (json.dumps(spec.model_dump(mode="json")),),
    )
    graph = GraphRepository(conn, campaign_id=campaign_id)
    queue = DurableWorkerQueue(db_path)
    protocol_authority = EvaluatorProtocolAuthority(graph.conn)
    protocol_authority._append_proposal(proposal)
    protocol_authority._append_verified_receipt(approval)

    real_runner = TrustedEvaluatorRunner() if real_isolation else None
    if real_runner is not None and not real_runner._sandbox_available():
        pytest.skip("host does not permit production bubblewrap namespaces")
    coordinator, trusted, executor = build_full_optimization_runtime(
        graph=graph, queue=queue, campaign_id=campaign_id, state_root=state_root,
        source_snapshot_id=source_snapshot_id, candidate_snapshot_id=candidate_snapshot_id,
        protocol=protocol, manifest=manifest, registry=registry, runner=real_runner,
    )
    try:
        graph.mutate(MutateGraph(
            command_id="add-lifecycle-candidate", idempotency_key="add-lifecycle-candidate",
            expected_graph_revision=0,
            changes=(AddNode(
                type="AddNode", node_id="lifecycle-candidate", phase="OPTIMIZATION",
                payload={
                    "source_snapshot_id": source_snapshot_id,
                    "candidate_snapshot_id": candidate_snapshot_id,
                },
            ),),
        ))
        graph.mutate(MutateGraph(
            command_id="ready-lifecycle-candidate", idempotency_key="ready-lifecycle-candidate",
            expected_graph_revision=1,
            changes=(TransitionNodeStatus(
                type="TransitionNodeStatus", node_id="lifecycle-candidate",
                expected_node_revision=0, expected_status="PENDING", to_status="READY",
                guard="SCHEDULER_READY", actor="CORE",
            ),),
        ))

        dev_receipt = coordinator.evaluate_candidate(
            node_id="lifecycle-candidate", worker_id="core-evaluator",
        )
        assert dev_receipt.tier == "dev"
        assert dev_receipt.candidate_snapshot_id == candidate_snapshot_id
        public_dev_summary = trusted.public_dev_metric_summary(dev_receipt)
        assert public_dev_summary == {
            "metric_id": "quality", "metric_field": "quality",
            "direction": "MAXIMIZE", "value": 0.8, "unit": None, "n": None,
        }

        baseline_jobs = trusted.enqueue_repeatability(
            candidate_snapshot_id=source_snapshot_id, tier="validation",
        )
        for job_id in baseline_jobs:
            trusted.run_one(job_id, worker_id="baseline-evaluator")
        baseline = trusted.finalize_repeatability(baseline_jobs)
        assert baseline.tier == "validation"
        assert baseline.candidate_snapshot_id == source_snapshot_id
        with pytest.raises(TrustedEvaluatorError, match="requires a DEV receipt"):
            trusted.public_dev_metric_summary(baseline)

        node = next(
            node for node in graph.scheduling_snapshot()["nodes"]
            if node["node_id"] == "lifecycle-candidate"
        )
        graph.mutate(MutateGraph(
            command_id="ready-lifecycle-verification",
            idempotency_key="ready-lifecycle-verification",
            expected_graph_revision=graph.graph_revision(),
            changes=(TransitionNodeStatus(
                type="TransitionNodeStatus", node_id="lifecycle-candidate",
                expected_node_revision=int(node["revision"]),
                expected_status="PENDING", to_status="READY",
                guard="SCHEDULER_READY", actor="CORE",
            ),),
        ))

        integration_receipt = coordinator.verify_candidate(
            node_id="lifecycle-candidate",
            baseline_run_receipt_digest=baseline.receipt_digest,
            executor=executor, worker_id="integration-worker",
        )
        graph_revision = graph.graph_revision()
        run_count = graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_run_receipts"
        ).fetchone()[0]
        queue_event_count = len(queue.events_after(0))

        replay = coordinator.verify_candidate(
            node_id="lifecycle-candidate",
            baseline_run_receipt_digest=baseline.receipt_digest,
            executor=executor, worker_id="integration-worker",
        )
        assert replay == integration_receipt
        assert integration_receipt.decision == "PASS"
        assert graph.graph_revision() == graph_revision
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_run_receipts"
        ).fetchone()[0] == run_count
        assert len(queue.events_after(0)) == queue_event_count

        node = next(
            node for node in graph.scheduling_snapshot()["nodes"]
            if node["node_id"] == "lifecycle-candidate"
        )
        assert (node["phase"], node["status"]) == ("CONSOLIDATION", "COMPLETED")
        assert node["payload"]["last_phase_transition"]["guard"] == "VERIFIED_RESULT"
        assert node["payload"]["last_phase_transition"]["evidence_refs"] == [
            f"integration://receipt/{integration_receipt.receipt_digest}"
        ]
        assert queue.conn.execute(
            "SELECT COUNT(*) FROM worker_jobs WHERE resource='evaluator_calls'"
        ).fetchone()[0] == 6
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_run_receipts"
        ).fetchone()[0] == 3
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM evaluator_integration_receipts"
        ).fetchone()[0] == 1

        # Keep the approved proposal at the graph's maximum node ID size. The
        # legacy iteration key appended to its candidate ID and receipt digest
        # would exceed Graph's 200 character command key limit.
        proposal_node_id = "v2-runtime-proposal-" + "x" * (200 - len("v2-runtime-proposal-"))
        assert len(proposal_node_id) == 200
        graph.mutate(MutateGraph(
            command_id="add-v2-runtime-proposal", idempotency_key="add-v2-runtime-proposal",
            expected_graph_revision=graph.graph_revision(),
            changes=(AddNode(
                type="AddNode", node_id=proposal_node_id, phase="OPTIMIZATION",
                payload={"source_snapshot_id": source_snapshot_id,
                         "hypothesis_id": "ranker-hypothesis",
                         "hypothesis": "Improve the deterministic ranker.",
                         "owner_approved_task": True,
                         "candidate_iteration": 1,
                         "scheduler": {"priority": 5}},
            ),),
        ))
        from bananloop.v2_optimization_runtime import V2OptimizationRuntime

        runtime = V2OptimizationRuntime(
            graph=graph, queue=queue, campaign_id=campaign_id, state_root=state_root,
            role_registry=registry, trusted_evaluator=trusted,
            integration_verifier=coordinator.integration_verifier,
        )

        def optimizer_reply(public_input, **_pinned):
            assert "visible_documents" in public_input
            assert public_input["visible_documents"]["data/train.csv"] == (
                "sex,survived\nfemale,1\n"
            )
            assert public_input["writable_paths"] == ["src/app.py"]
            encoded = json.dumps(public_input).lower()
            assert "controlled-case" not in encoded
            assert "controlled case" not in encoded
            return {
                "hypothesis_id": "ranker-hypothesis",
                "rationale": "Use the improved deterministic ranker implementation.",
                "changes": {"src/app.py": "optimized candidate\n"},
            }

        proposed = runtime.run_one(
            visible_paths=["src/app.py", "data/train.csv"],
            write_paths=["src/app.py"], hypothesis_id="ranker-hypothesis",
            model_reply=optimizer_reply, worker_id="v2-optimizer-test",
        )
        assert proposed["status"] == "CANDIDATE_CREATED"
        assert proposed["candidate_snapshot_id"] != source_snapshot_id
        published_revision = graph.graph_revision()
        published_events = len(queue.events_after(0))
        replayed = runtime.candidate_adapter.publish_completed(proposed["job_id"])
        assert replayed["replayed"] is True
        assert graph.graph_revision() == published_revision
        assert len(queue.events_after(0)) == published_events
        assert runtime.run_one(
            visible_paths=["src/app.py"], worker_id="v2-optimization-cycle",
        )["status"] == "DEV_EVALUATED"
        verified = runtime.run_one(
            visible_paths=["src/app.py"], integration_verifier_executor=executor,
            worker_id="v2-optimization-cycle",
        )
        assert verified["status"] == "INDEPENDENT_VERIFICATION_PASS"
        assert verified["champion"]["snapshot_id"] == proposed["candidate_snapshot_id"]
        legacy_schedule_key = (
            f"schedule-optimization-iteration:{proposed['candidate_node_id']}:"
            f"{verified['integration_receipt_digest']}"
        )
        assert len(legacy_schedule_key) > 200
        schedule_identity = hashlib.sha256(
            f"{proposed['candidate_node_id']}\0{verified['integration_receipt_digest']}".encode()
        ).hexdigest()
        compact_schedule_key = f"schedule-optimization-iteration:{schedule_identity}"
        assert len(compact_schedule_key) <= 200
        schedule_response = graph.command_response(compact_schedule_key)
        assert schedule_response is not None
        assert graph.command_response(legacy_schedule_key) is None
        schedule_event = graph.conn.execute(
            "SELECT payload_json FROM events WHERE seq=?",
            (schedule_response["event_cursor"],),
        ).fetchone()
        assert schedule_event is not None
        scheduled_additions = [
            change["node_id"] for change in json.loads(schedule_event[0])["changes"]
            if change.get("type") == "AddNode"
        ]
        assert len(scheduled_additions) == 1
        scheduled_node_id = scheduled_additions[0]
        assert any(node["node_id"] == scheduled_node_id for node in
                   graph.scheduling_snapshot()["nodes"])

        def regressing_reply(_public_input, **_pinned):
            return {
                "hypothesis_id": "ranker-hypothesis",
                "rationale": "This candidate is deliberately worse for the rejection test.",
                "changes": {"src/app.py": "regression candidate\n"},
            }

        regressing = runtime.run_one(
            visible_paths=["src/app.py"],
            model_reply=regressing_reply, worker_id="v2-regression-optimizer",
        )
        assert regressing["status"] == "CANDIDATE_CREATED"
        assert runtime.run_one(
            visible_paths=["src/app.py"], worker_id="v2-regression-evaluator",
        )["status"] == "DEV_EVALUATED"
        rejected = runtime.run_one(
            visible_paths=["src/app.py"], integration_verifier_executor=executor,
            worker_id="v2-regression-verifier",
        )
        assert rejected["status"] == "INDEPENDENT_VERIFICATION_FAIL"
        assert rejected["champion"] is None
        core, = graph.conn.execute(
            "SELECT e.evidence_json FROM evaluator_integration_evidence e "
            "JOIN evaluator_integration_receipts r ON r.core_evidence_digest=e.evidence_digest "
            "WHERE r.receipt_digest=?", (rejected["integration_receipt_digest"],),
        ).fetchone()
        rejected_evidence = json.loads(core)
        assert rejected_evidence["decision"] == "FAIL"
        assert rejected_evidence["check_results"]["regression_policy"] is False
        rejected_snapshot = regressing["candidate_snapshot_id"]
        archived_repo = state_root / "s" / campaign_id / hashlib.sha256(
            rejected_snapshot.encode("ascii"),
        ).hexdigest()[:16]
        assert subprocess.check_output(
            ["git", "-C", str(archived_repo), "rev-parse", "--verify",
             f"{rejected_snapshot}^{{commit}}"], text=True,
        ).strip() == rejected_snapshot
        archived_runs = graph.conn.execute(
            "SELECT receipt_json FROM evaluator_run_receipts "
            "WHERE campaign_id=? AND candidate_snapshot_id=? ORDER BY rowid",
            (campaign_id, rejected_snapshot),
        ).fetchall()
        archived_receipts = [json.loads(row[0]) for row in archived_runs]
        assert {item["tier"] for item in archived_receipts} >= {"dev", "validation"}
        rejected_receipt = graph.conn.execute(
            "SELECT candidate_snapshot_id,decision,core_evidence_digest "
            "FROM evaluator_integration_receipts WHERE receipt_digest=?",
            (rejected["integration_receipt_digest"],),
        ).fetchone()
        assert rejected_receipt[0] == rejected_snapshot
        assert rejected_receipt[1] == "FAIL"
        assert rejected_receipt[2] == rejected_evidence["evidence_digest"]
        assert rejected_evidence["candidate_run_receipt_digest"] in {
            row["receipt_digest"] for row in archived_receipts
        }
        champion = graph.conn.execute(
            "SELECT snapshot_id, revision FROM champion_state",
        ).fetchone()
        assert tuple(champion) == (proposed["candidate_snapshot_id"], verified["champion"]["revision"])

        # Reopen the durable graph and queue after the rejected attempt. The
        # next role context must still carry the persisted failure evidence.
        restarted_graph = GraphRepository.open(str(db_path), campaign_id=campaign_id)
        restarted_queue = DurableWorkerQueue(db_path)
        restarted_trusted = TrustedEvaluatorAdapter(
            graph=restarted_graph, queue=restarted_queue, campaign_id=campaign_id,
            state_root=state_root, runner=trusted.runner,
        )
        restarted_integration = IntegrationVerificationAdapter(
            graph=restarted_graph, queue=restarted_queue, campaign_id=campaign_id,
            trusted_evaluator=restarted_trusted,
        )
        runtime = V2OptimizationRuntime(
            graph=restarted_graph, queue=restarted_queue, campaign_id=campaign_id,
            state_root=state_root, role_registry=registry,
            trusted_evaluator=restarted_trusted,
            integration_verifier=restarted_integration,
        )

        def memory_guided_reply(public_input, **_pinned):
            constraints = public_input["role_context"]["constraints"]
            assert any("previous candidate did not pass" in item.lower() for item in constraints)
            assert public_input["role_context"]["evidence_refs"]
            return {
                "hypothesis_id": "revised-hypothesis",
                "rationale": "Use the prior rejection evidence to revise the implementation.",
                "changes": {"src/app.py": "recovered optimized candidate\n"},
            }

        revised = runtime.run_one(
            visible_paths=["src/app.py"], hypothesis_id="revised-hypothesis",
            model_reply=memory_guided_reply, worker_id="v2-recovery-optimizer",
        )
        assert revised["status"] == "CANDIDATE_CREATED"
        assert runtime.run_one(
            visible_paths=["src/app.py"], worker_id="v2-recovery-evaluator",
        )["status"] == "DEV_EVALUATED"
        if verifier_unknown:
            from bananloop.champion_promotion import ChampionPromotionService
            from bananloop.optimization_lifecycle import OptimizationLifecycleError
            from benchmarks.autonomous_v01.runner import _verified_champion_from_state

            dispatches = []

            def failed_dispatch(_executor, request, *_args, **_kwargs):
                dispatches.append(request["candidate_snapshot_id"])
                raise RuntimeError("sensitive response with pin 1234")

            monkeypatch.setattr(type(executor), "dispatch", failed_dispatch)
            run_verification = {
                "visible_paths": ["src/app.py"], "integration_verifier_executor": executor,
                "worker_id": "v2-unknown-verifier",
            }
            with pytest.raises(OptimizationLifecycleError, match="durable receipt recovery failed"):
                runtime.run_one(**run_verification)
            unknown, = [
                event for event in restarted_queue.events_after(0, limit=1000)
                if event["event_type"] == "JOB_UNKNOWN"
            ]
            job_id = unknown["job_id"]
            assert "provider call failed; RuntimeError" in unknown["payload"]["reason"]
            assert "1234" not in unknown["payload"]["reason"]
            assert restarted_queue.get_job(job_id)["state"] == "UNKNOWN"
            reservations = restarted_queue.conn.execute(
                "SELECT r.state, r.actual FROM budget_reservations r "
                "JOIN worker_job_reservations j ON r.reservation_id=j.reservation_id "
                "WHERE j.job_id=?", (job_id,),
            ).fetchall()
            assert reservations and all(tuple(row) == ("UNKNOWN", None) for row in reservations)
            assert restarted_graph.conn.execute(
                "SELECT COUNT(*) FROM evaluator_integration_receipts WHERE verifier_job_id=?",
                (job_id,),
            ).fetchone()[0] == 0

            runtime.pause(reason="offline recovery test")
            assert runtime.run_one(**run_verification)["status"] == "PAUSED"
            runtime.resume()
            with pytest.raises(OptimizationLifecycleError, match="UNKNOWN.*indeterminate"):
                runtime.run_one(**run_verification)
            assert dispatches == [revised["candidate_snapshot_id"]]
            runtime.stop(reason="offline terminal stop test")
            assert runtime.run_one(**run_verification)["status"] == "STOP_REQUESTED"
            champion = ChampionPromotionService(
                restarted_graph.conn, restarted_graph.evaluator_protocols,
            ).current()
            assert champion["snapshot_id"] == proposed["candidate_snapshot_id"]
            assert champion["revision"] == verified["champion"]["revision"]
            assert _verified_champion_from_state(state_root, campaign_id) == champion["snapshot_id"]
            assert _verified_champion_from_state(state_root, "different-campaign") is None
            restarted_queue.close()
            restarted_graph.close()
            return

        recovered = runtime.run_one(
            visible_paths=["src/app.py"], integration_verifier_executor=executor,
            worker_id="v2-recovery-verifier",
        )
        assert recovered["status"] == "INDEPENDENT_VERIFICATION_PASS"
        assert recovered["champion"]["promoted"] is False
        assert recovered["champion"]["snapshot_id"] == proposed["candidate_snapshot_id"]
        finalized = runtime.run_campaign(
            visible_paths=["src/app.py"], integration_verifier_executor=executor,
            max_steps=1, worker_id="v2-optimization-finalize",
        )
        assert finalized["status"] == "ALL_NODES_COMPLETE"
        assert finalized["holdout"]["status"] == "VERIFIED"
        assert finalized["holdout"]["candidate_snapshot_id"] == proposed["candidate_snapshot_id"]
        assert finalized["holdout"]["metric"]["metric_id"] == "quality"
        assert finalized["holdout"]["metric"]["value"] == 0.8
        optimization_report = json.loads(Path(finalized["report_path"]).read_text())
        assert optimization_report["campaign_id"] == campaign_id
        assert optimization_report["status"] == finalized["status"]
        assert optimization_report["champion"]["snapshot_id"] == proposed["candidate_snapshot_id"]
        assert optimization_report["holdout"]["tier"] == "holdout"
        assert optimization_report["holdout"]["metric"]["value"] == 0.8
        assert {item["tier"] for item in optimization_report["evaluation_receipts"]} == {
            "dev", "validation",
        }
        assert not any("holdout" in item.lower() for node in optimization_report["nodes"]
                       for item in node["evidence_refs"])
        restarted_queue.close()
        restarted_graph.close()
    finally:
        queue.close()
        graph.close()



@pytest.mark.parametrize("time_only_unlimited", [False, True], ids=["finite", "time-only-unlimited"])
def test_protocol_proposal_and_approval_use_real_pinned_queue_workflow(
        tmp_path, time_only_unlimited, offline_lease_supervision):
    campaign_id = "research-campaign-unlimited" if time_only_unlimited else "research-campaign"
    source_snapshot_id = "a" * 40
    input_bytes = b'{"private":"CASE_BYTES_SENTINEL"}'
    input_sha = hashlib.sha256(input_bytes).hexdigest()
    bundle_io = __import__("io").BytesIO()
    with zipfile.ZipFile(bundle_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "SOURCE_REVIEW_SENTINEL = True\\n")
    bundle_bytes = bundle_io.getvalue()
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
    preliminary = EvaluatorProtocolV1(
        protocol_id="independently-reviewed", version=1,
        source_snapshot_id=source_snapshot_id,
        evaluator_bundle_sha256=bundle_sha,
        entrypoint=("python", "evaluate.py"),
        metric_id="quality", metric_field="quality",
        direction="MAXIMIZE", aggregation="MEAN",
        tiers=(EvaluatorTierManifestV1(
            tier="dev", manifest_sha256="0" * 64, case_count=1,
        ),),
    )
    manifest = ProtocolManifest(
        protocol_sha256=_case_protocol_digest(preliminary),
        cases=(ProtocolCase(case_id="PRIVATE_CASE_ID_SENTINEL", repetition=0,
                            input_sha256=input_sha),),
    )
    manifest_bytes = json.dumps(
        manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    protocol = preliminary.model_copy(update={"tiers": (EvaluatorTierManifestV1(
        tier="dev", manifest_sha256=manifest_sha, case_count=1,
    ),)})
    reviewer_policy = CapabilityPolicyV2(
        tools=(), read_paths=(), write_paths=(), backend="ISOLATED",
        network_access=False,
    )
    researcher_role = RoleDefinitionV1(
        role_id="researcher", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="pin-test",
        prompt_digest="1" * 64, capability_policy=reviewer_policy,
        context_fields=("campaign_goal", "node_id", "public_task"),
        priority=1, min_instances=1, max_instances=1,
        calls_per_instance=None if time_only_unlimited else 2,
        tokens_per_instance=None if time_only_unlimited else 200,
    )
    verifier_role = RoleDefinitionV1(
        role_id="independent_verifier", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="pin-test",
        prompt_digest="2" * 64, capability_policy=reviewer_policy,
        context_fields=("campaign_goal", "public_task"),
        priority=2, min_instances=1, max_instances=1,
        calls_per_instance=None if time_only_unlimited else 2,
        tokens_per_instance=None if time_only_unlimited else 200,
    )
    registry = RoleRegistryV1(
        registry_id="protocol-workflow-registry", version=1,
        roles=(researcher_role, verifier_role),
    )
    spec = parse_campaign_spec_document({
        "schema_version": 2, "mode": "EXPLORATION",
        "goal": "Draft and independently verify a metric protocol",
        "source_repo": "https://example.invalid/source",
        "base_commit": source_snapshot_id,
        "autonomy": {
            "mode": "FULL_AUTO" if time_only_unlimited else "SUPERVISED",
            "scope_digest": "3" * 64,
            "scope_version": 1,
            "capability_policy": {
                "tools": [], "read_paths": [], "write_paths": [],
                "backend": "ISOLATED", "network_access": False,
            },
        },
        "budget": (
            {"deadline_seconds": 3600, "max_experiments": None, "max_attempts": None,
             "max_agent_calls": None, "max_evaluator_calls": None,
             "max_model_tokens": None, "max_evaluation_units": None,
             "plateau_experiments": None, "model_token_reserve": None}
            if time_only_unlimited else
            {"max_agent_calls": 20, "max_model_tokens": 1_000}
        ),
        **({"time_only": True} if time_only_unlimited else {}),
        "role_registry_digest": registry.digest(),
        "evaluation": None,
    })
    spec_hash = spec.approved_hash()
    db_path = tmp_path / "protocol-workflow.sqlite3"
    ledger = BudgetLedger(db_path)
    ledger.create_root(campaign_id, {
        "agent_calls": None if time_only_unlimited else 20,
        "model_tokens": None if time_only_unlimited else 1_000,
    })
    ledger.close()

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
    conn.execute("CREATE TABLE campaigns(id INTEGER PRIMARY KEY,spec_json TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO campaigns(id,spec_json) VALUES(1,?)",
        (json.dumps(spec.model_dump(mode="json")),),
    )
    graph = GraphRepository(conn, campaign_id=campaign_id)
    queue = DurableWorkerQueue(db_path)
    published_root = tmp_path / "rpdi05" / "published"
    published_root.mkdir(parents=True)
    attestation_bytes = json.dumps({
        "schema": "public-evaluator-attestation-v1",
        "summary": "The official benchmark docs state that the agent receives public validation results while the private test score and output stay outside its environment. This is a published trust-boundary claim, not a cryptographic implementation audit.",
        "scope": {
            "task_id": "sopcc-online-chance-constrained-policy",
            "task_version": "1.1.0",
            "validation_endpoint": "http://grader:8000/mcp",
            "trust_boundary": "official_public_validation_endpoint",
        },
        "sources": [{
            "url": "https://github.com/bespokelabsai/AutoResearchExam/blob/"
                   "23c0d92e11af1dea821f972b5f0a739060958002/README.md",
            "commit": "23c0d92e11af1dea821f972b5f0a739060958002",
            "sha256": "f" * 64,
        }],
    }, sort_keys=True, separators=(",", ":")).encode()
    attestation_bytes = attestation_bytes.ljust(2_340)
    attestation_sha = hashlib.sha256(attestation_bytes).hexdigest()
    for digest, content in (
        (bundle_sha, bundle_bytes), (manifest_sha, manifest_bytes),
        (input_sha, input_bytes), (attestation_sha, attestation_bytes),
    ):
        (published_root / digest).write_bytes(content)

    manifest = TeamFactoryV1.build(
        registry,
        TeamRequestV1(
            campaign_id=campaign_id, spec_hash=spec_hash,
            requested_instances={"researcher": 1, "independent_verifier": 1},
            specializations=(),
            available_agent_calls=None if time_only_unlimited else 10,
            available_model_tokens=None if time_only_unlimited else 1000,
        ),
        expected_registry_digest=registry.digest(),
    )
    pinned_manifest_authority = TeamManifestAuthority(db_path)
    pinned_manifest_authority.pin(manifest)
    pinned_manifest_authority.close()
    researcher = next(member for member in manifest.members
                      if member.role.role_id == "researcher")
    verifier = next(member for member in manifest.members
                    if member.role.role_id == "independent_verifier")
    assert researcher.instance_id != verifier.instance_id

    graph.mutate(MutateGraph(
        command_id="add-metric-node", idempotency_key="add-metric-node",
        expected_graph_revision=0,
        changes=(AddNode(
            type="AddNode", node_id="metric-node", phase="EXPLORATION",
            payload={"source_snapshot_id": source_snapshot_id},
        ),),
    ))
    graph.mutate(MutateGraph(
        command_id="ready-metric-node", idempotency_key="ready-metric-node",
        expected_graph_revision=1,
        changes=(TransitionNodeStatus(
            type="TransitionNodeStatus", node_id="metric-node",
            expected_node_revision=0, expected_status="PENDING", to_status="READY",
            guard="SCHEDULER_READY", actor="CORE",
        ),),
    ))

    researcher_action = "research:metric-node"
    researcher_context = build_role_context(
        researcher,
        RoleContextSourceV1(
            campaign_goal=RoleContextValueV1(
                value=spec.goal, classification="PUBLIC_SPEC",
                source_ref="campaign://spec/goal",
            ),
            fields={
                "node_id": RoleContextValueV1(
                    value="metric-node", classification="PUBLIC_NODE",
                    source_ref="graph://nodes/metric-node",
                ),
                "public_task": RoleContextValueV1(
                    value="Draft a bounded evaluator protocol",
                    classification="PUBLIC_NODE", source_ref="graph://nodes/metric-node",
                ),
            },
        ),
    )
    researcher_binding = manifest.job_binding(
        researcher.instance_id, action_id=researcher_action,
        context_digest=researcher_context.digest(),
    )
    role_allocation = {
        "manifest_digest": manifest.manifest_digest,
        "role_instance_id": researcher.instance_id, "role_id": researcher.role.role_id,
        "calls_limit": researcher.role.calls_per_instance or 0,
        "tokens_limit": researcher.role.tokens_per_instance or 0,
        "token_upper_bound": (
            researcher.role.tokens_per_instance // researcher.role.calls_per_instance
            if researcher.role.tokens_per_instance is not None
            and researcher.role.calls_per_instance is not None else 1
        ),
    }
    researcher_request = {
        "schema": "evidence-only-research-v2", "campaign_id": campaign_id,
        "spec_hash": spec_hash, "node_id": "metric-node",
        "base_commit": source_snapshot_id,
        "capability_manifest": {"base_commit": source_snapshot_id},
        "role_binding": researcher_binding,
        "role_context": researcher_context.model_dump(mode="json", exclude_unset=True),
        "team_manifest_digest": manifest.manifest_digest,
        "role_registry_digest": registry.digest(),
    }
    queue.enqueue(
        job_id="researcher-job-1", enqueue_key="researcher-job-1",
        campaign_id=campaign_id, action_id=researcher_action,
        resource="agent_calls", upper_bound=1, request=researcher_request,
        role_allocation=role_allocation,
    )

    bundle_ref = f"artifact://sha256/{bundle_sha}"
    manifest_ref = f"artifact://sha256/{manifest_sha}"
    input_ref = f"artifact://sha256/{input_sha}"
    draft = EvaluatorProtocolDraftV1(
        protocol=protocol, evidence_refs=(bundle_ref, manifest_ref, input_ref),
    )
    output = EvidenceOnlyOutputV2(
        node_id="metric-node", evidence_refs=(bundle_ref, manifest_ref, input_ref),
        artifacts=(
            {"path": "evaluator_bundle.zip", "sha256": bundle_sha},
            {"path": "protocol_manifest.json", "sha256": manifest_sha},
            {"path": "case_input.json", "sha256": input_sha},
        ),
        limitations=("test protocol bytes are deterministic",),
        next_experiment="run independent protocol review",
        protocol_draft=draft,
    )
    result_payload = output.model_dump(mode="json")
    output_digest = hashlib.sha256(json.dumps(
        result_payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    ).encode()).hexdigest()
    lease = queue.claim("researcher-job-1", "research-worker", lease_seconds=30)
    queue.mark_dispatched("researcher-job-1", "research-worker", lease["fence"],
                          now=lease["lease_until"] - 1)
    queue.complete(
        "researcher-job-1", "research-worker", lease["fence"],
        output_digest=output_digest, actual_amount=1,
        receipt_digest="4" * 64, result_payload=result_payload,
    )
    job = queue.get_job("researcher-job-1")
    graph.complete_exploration(ExplorationCompletionV2(
        command_id="complete-metric-node", idempotency_key="complete-metric-node",
        expected_graph_revision=2, node_id="metric-node", node_revision=1,
        job_id="researcher-job-1", worker_fence=lease["fence"],
        source_request_hash=job["request_hash"], output_digest=output_digest,
        spec_hash=spec_hash, evidence_refs=(bundle_ref,),
        artifact_digests=(bundle_sha, manifest_sha, input_sha, attestation_sha),
        limitations=output.limitations,
        next_experiment=output.next_experiment,
    ))

    protocol_authority = EvaluatorProtocolAuthority(graph.conn)
    proposal = protocol_authority.record_completed_proposal(
        graph, queue, "researcher-job-1",
    )
    assert proposal.source_job_id == "researcher-job-1"
    assert proposal.source_fence == lease["fence"]
    assert proposal.proposer_role_instance_id == researcher.instance_id

    verification = EvaluatorVerificationAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id,
        published_artifact_root=published_root,
        trusted_public_evidence_digests=(attestation_sha,),
    )
    verifier_job = verification.enqueue_verifier(proposal.proposal_digest)
    assert verifier_job["state"] == "READY"
    public_task = verifier_job["request"]["role_context"]["public_task"]
    assert "SOURCE_REVIEW_SENTINEL" in public_task
    assert "evaluate.py" in public_task
    assert manifest_sha in public_task
    assert "PRIVATE_CASE_ID_SENTINEL" not in public_task
    assert input_sha not in public_task
    assert "CASE_BYTES_SENTINEL" not in public_task
    assert input_ref not in public_task
    assert attestation_sha in public_task
    assert "published trust-boundary claim" in public_task
    assert "cryptographic implementation audit" in public_task
    assert "https://github.com/bespokelabsai/AutoResearchExam/blob/" in public_task
    assert "23c0d92e11af1dea821f972b5f0a739060958002" in public_task
    assert '"task_id":"sopcc-online-chance-constrained-policy"' in public_task
    assert '"protocol_binding":{"researcher_intent_bound_by_core":false' in public_task
    for contract_fact in (
        "evaluator_wall_timeout_seconds",
        "evaluator_per_process_cpu_seconds_max",
        "evaluator_per_process_address_space_bytes_max",
        "evaluator_child_process_limit_increment_max",
        "evaluator_regular_file_write_bytes_max",
        "evaluator_result_stdout_bytes_max",
        "evaluator_stderr_bytes_max",
    ):
        assert contract_fact in public_task
    (published_root / input_sha).write_bytes(b"tampered private input")
    with pytest.raises(EvaluatorVerificationError, match="do not match their digest"):
        verification.enqueue_verifier(proposal.proposal_digest)
    (published_root / input_sha).write_bytes(input_bytes)
    assert verifier_job["request"]["role_binding"]["role_instance_id"] == verifier.instance_id
    assert verifier.instance_id != proposal.proposer_role_instance_id
    checks = (
        "protocol_identity", "evaluator_bundle_review", "metric_contract",
        "tier_manifests", "frozen_case_scope", "no_hidden_data_dependency",
        "fair_comparison", "error_semantics",
    )

    class VerifierTransport:
        last_usage = {"total_tokens": 73}

        def dispatch(self, request, _gateway, **_pinned):
            return ProtocolVerifierOutputV1(
                proposal_digest=request["proposal_digest"], decision="APPROVE",
                checks=checks, rationale="Independent deterministic protocol review.",
            ).model_dump(mode="json")

    invoke_verifier = VerifierTransport()

    wrong_executor = PinnedRoleExecutorV1.from_manifest(
        manifest, researcher.instance_id, invoke_verifier.dispatch,
    )
    with pytest.raises(EvaluatorVerificationError, match="pinned independent verifier"):
        verification.run_verifier_one(
            verifier_job_id=verifier_job["job_id"], worker_id="verify-worker",
            executor=wrong_executor,
        )
    assert queue.get_job(verifier_job["job_id"])["state"] == "READY"

    unpinned_executor = SimpleNamespace(
        manifest_digest=None, member=verifier,
        dispatch=lambda *_args, **_kwargs: invoke_verifier.dispatch(
            verifier_job["request"], None,
        ),
    )
    with pytest.raises(EvaluatorVerificationError, match="pinned independent verifier"):
        verification.run_verifier_one(
            verifier_job_id=verifier_job["job_id"], worker_id="verify-worker",
            executor=unpinned_executor,
        )
    assert queue.get_job(verifier_job["job_id"])["state"] == "READY"

    verifier_executor = PinnedRoleExecutorV1.from_manifest(
        manifest, verifier.instance_id, invoke_verifier.dispatch,
    )
    receipt = verification.run_verifier_one(
        verifier_job_id=verifier_job["job_id"], worker_id="verify-worker",
        executor=verifier_executor,
    )
    assert receipt.decision == "APPROVE"
    assert receipt.verifier_role_instance_id == verifier.instance_id
    assert receipt.verifier_role_instance_id != proposal.proposer_role_instance_id
    assert receipt.approval_digest
    verifier_result = queue.get_result(verifier_job["job_id"])["response"]
    if time_only_unlimited:
        assert verifier_result["actual_usage"] == {"agent_calls": 1}
    else:
        assert verifier_result["actual_usage"]["model_tokens"] == 73

    approved_proposal, stored_receipt = protocol_authority.approved_protocol(
        receipt.approval_digest,
    )
    assert approved_proposal == proposal
    assert stored_receipt == receipt
    assert protocol_authority.require_frozen_reference(
        protocol.protocol_id, protocol.version, protocol.content_digest(),
        receipt.approval_digest, campaign_id=campaign_id,
    ) == receipt

    queue.conn.execute(
        "UPDATE worker_jobs SET fence=fence+1 WHERE job_id='researcher-job-1'"
    )
    with pytest.raises(EvaluatorVerificationError, match="fence or request"):
        protocol_authority.record_completed_proposal(graph, queue, "researcher-job-1")

    queue.close()
    graph.close()
    reopened = sqlite3.connect(db_path, isolation_level=None)
    reloaded_authority = EvaluatorProtocolAuthority(reopened)
    reloaded_proposal, reloaded_receipt = reloaded_authority.approved_protocol(
        receipt.approval_digest,
    )
    assert reloaded_proposal.proposal_digest == proposal.proposal_digest
    assert reloaded_receipt.receipt_digest == receipt.receipt_digest
    reopened.close()


@pytest.mark.parametrize('tiers', [('dev','validation'), ('holdout','holdout'), ('dev','dev')])
def test_integration_authority_rejects_nonvalidation_without_frozen_dev_policy(tiers, monkeypatch):
    from types import SimpleNamespace
    from bananloop.evaluator_verification import EvaluatorProtocolAuthority, EvaluatorVerificationError
    conn=sqlite3.connect(':memory:')
    conn.execute('PRAGMA user_version=5')
    authority=EvaluatorProtocolAuthority(conn)
    protocol=SimpleNamespace(protocol_id='test',version=1,tiers=(SimpleNamespace(tier='dev'),))
    monkeypatch.setattr(authority,'approved_protocol',lambda _digest:(SimpleNamespace(protocol=protocol),None))
    monkeypatch.setattr(authority,'require_frozen_reference',lambda **kwargs:None)
    receipts=iter([SimpleNamespace(tier=tiers[0]),SimpleNamespace(tier=tiers[1])])
    monkeypatch.setattr(authority,'require_run_receipt',lambda *args,**kwargs:next(receipts))
    evidence=SimpleNamespace(approval_digest='a'*64,protocol_digest='b'*64,campaign_id='c',
        baseline_run_receipt_digest='c'*64,candidate_run_receipt_digest='d'*64,
        spec_hash='e'*64,source_snapshot_id='f'*40,candidate_snapshot_id='a'*40)
    with pytest.raises(EvaluatorVerificationError,match='VALIDATION or explicitly approved DEV-only'):
        authority._append_integration_evidence(evidence)
    conn.close()


def test_registered_are_json_bundle_review_pins_runner_and_scorer(tmp_path):
    from bananloop.evaluator_verification import _project_are_json_review_bundle
    from benchmarks.autoresearchexam.public_task_evaluator import AREPublicTaskEvaluatorRunner

    adapter_id = "act-tensor-public-v1"
    spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
    task_sha = "a" * 64
    instruction_sha = "b" * 64
    dev_files = [
        {"path": f"environment/app/data/dev/instance_{index:02d}.npz",
         "sha256": "c" * 64, "size_bytes": 10}
        for index in range(spec["count"])
    ]
    digest = AREPublicTaskEvaluatorRunner.task_contract_digest(
        adapter_id=adapter_id, task_version="1.1.0", task_sha256=task_sha,
        instruction_sha256=instruction_sha, dev_files=dev_files,
    )
    bundle = AREPublicTaskEvaluatorRunner.build_bundle(
        adapter_id=adapter_id, task_id=spec["task_id"], task_version="1.1.0",
        contract_sha256=digest, dev_image_id=spec["image_id"], task_sha256=task_sha,
        instruction_sha256=instruction_sha, dev_files=dev_files,
    )
    backend = f"autoresearchexam-{adapter_id}"
    root = tmp_path / "review"
    _project_are_json_review_bundle(bundle, root, backend)
    assert (root / "manifest.json").read_bytes() == bundle
    manifest = json.loads(bundle)
    for filename, field in (
        ("public_task_evaluator.py", "backend_source_files"),
        ("public_task_runner.py", "public_task_dev_runner_sha256"),
        ("public_task_dev.py", "public_task_dev_scorer_sha256"),
    ):
        digest = hashlib.sha256((root / filename).read_bytes()).hexdigest()
        if filename == "public_task_evaluator.py":
            record = next(item for item in manifest[field]
                          if item["path"] == "benchmarks/autoresearchexam/public_task_evaluator.py")
            assert digest == record["sha256"]
        else:
            assert digest == manifest[field]

    manifest["public_task_dev_scorer_sha256"] = "e" * 64
    with pytest.raises(ValueError, match="does not match the frozen task and source"):
        _project_are_json_review_bundle(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(),
            tmp_path / "tampered", backend,
        )
    manifest = json.loads(bundle)
    manifest["backend_source_files"][0]["sha256"] = "f" * 64
    with pytest.raises(ValueError, match="does not match the frozen task and source"):
        _project_are_json_review_bundle(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(),
            tmp_path / "tampered-backend", backend,
        )


@pytest.mark.parametrize("bundle_version", [1, 2])
def test_causalpfn_json_bundle_review_is_bounded_and_version_compatible(
    tmp_path, bundle_version,
):
    from benchmarks.autoresearchexam.public_task_evaluator import (
        ARECausalPFNPublicEvaluatorRunner,
        AREPublicTaskEvaluatorRunner,
    )
    from bananloop.evaluator_verification import _project_are_json_review_bundle

    adapter_id = "causalpfn-public-v1"
    spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
    task_sha, instruction_sha = "a" * 64, "b" * 64
    dev_files = [{"path": f"environment/app/data/dev/realization_{i:03d}.npz",
                  "sha256": f"{i:064x}", "size_bytes": 12}
                 for i in range(spec["count"])]
    contract = AREPublicTaskEvaluatorRunner.task_contract_digest(
        adapter_id=adapter_id, task_version="1.1.0", task_sha256=task_sha,
        instruction_sha256=instruction_sha, dev_files=dev_files,
    )
    bundle = AREPublicTaskEvaluatorRunner.build_bundle(
        adapter_id=adapter_id, task_id=spec["task_id"], task_version="1.1.0",
        contract_sha256=contract, dev_image_id=spec["image_id"],
        task_sha256=task_sha, instruction_sha256=instruction_sha, dev_files=dev_files,
        bundle_version=bundle_version,
    )
    assert len(bundle) < 65_536
    root = tmp_path / f"review-v{bundle_version}"
    _project_are_json_review_bundle(
        bundle, root, ARECausalPFNPublicEvaluatorRunner.backend_id,
    )
    expected_sources = {"public_task_runner.py", "public_task_dev.py"}
    if bundle_version == 2:
        expected_sources.add("public_task_evaluator.py")
    assert {path.name for path in root.glob("*.py")} == expected_sources
    for path in root.glob("*.py"):
        assert path.stat().st_size > 0
    if bundle_version == 2:
        source = (root / "public_task_dev.py").read_text(encoding="utf-8")
        assert "if task_id == CATE" in source
        adapter_source = (root / "public_task_evaluator.py").read_text(encoding="utf-8")
        assert "autoresearchexam-causalpfn-public-v1" in adapter_source


def test_causalpfn_full_protocol_review_contains_complete_bounded_sources(tmp_path):
    from benchmarks.autoresearchexam.public_task_evaluator import (
        ARECausalPFNPublicEvaluatorRunner,
        AREPublicTaskEvaluatorRunner,
    )

    adapter_id = "causalpfn-public-v1"
    spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
    task_sha, instruction_sha = "a" * 64, "b" * 64
    dev_files = [{"path": f"environment/app/data/dev/realization_{i:03d}.npz",
                  "sha256": f"{i:064x}", "size_bytes": 12}
                 for i in range(spec["count"])]
    contract = AREPublicTaskEvaluatorRunner.task_contract_digest(
        adapter_id=adapter_id, task_version="1.1.0", task_sha256=task_sha,
        instruction_sha256=instruction_sha, dev_files=dev_files,
    )
    bundle = AREPublicTaskEvaluatorRunner.build_bundle(
        adapter_id=adapter_id, task_id=spec["task_id"], task_version="1.1.0",
        contract_sha256=contract, dev_image_id=spec["image_id"],
        task_sha256=task_sha, instruction_sha256=instruction_sha, dev_files=dev_files,
    )
    bundle_digest = hashlib.sha256(bundle).hexdigest()
    protocol = _protocol().model_copy(update={
        "evaluator_bundle_sha256": bundle_digest,
        "entrypoint": ("python3", "{evaluator}/public_task_runner.py"),
        "execution_backend_id": ARECausalPFNPublicEvaluatorRunner.backend_id,
        "tiers": (EvaluatorTierManifestV1(
            tier="dev", manifest_sha256="0" * 64, case_count=1,
        ),),
    })
    protocol_digest = _case_protocol_digest(protocol)
    input_bytes = b"{}"
    input_digest = hashlib.sha256(input_bytes).hexdigest()
    manifest = ProtocolManifest(
        protocol_sha256=protocol_digest,
        cases=(ProtocolCase(case_id="public-dev-aggregate", repetition=1,
                            input_sha256=input_digest),),
    )
    manifest_bytes = json.dumps(manifest.model_dump(mode="json"), sort_keys=True,
                                separators=(",", ":")).encode()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    protocol = protocol.model_copy(update={
        "tiers": (EvaluatorTierManifestV1(
            tier="dev", manifest_sha256=manifest_digest, case_count=1,
        ),),
    })
    bundle_digest = hashlib.sha256(bundle).hexdigest()
    (tmp_path / bundle_digest).write_bytes(bundle)
    (tmp_path / input_digest).write_bytes(input_bytes)
    (tmp_path / manifest_digest).write_bytes(manifest_bytes)
    proposal = _proposal().model_copy(update={
        "protocol": protocol,
        "evidence_refs": (f"artifact://sha256/{bundle_digest}",),
    })
    material = _build_protocol_review_material(
        proposal, published_artifact_root=tmp_path,
        allowed_artifact_digests={bundle_digest, input_digest, manifest_digest},
    )
    source_paths = {item["path"] for item in material["evaluator_source_files"]}
    assert {"public_task_evaluator.py", "public_task_runner.py", "public_task_dev.py"} <= source_paths
    serialized = json.dumps(material, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False)
    assert len(serialized) <= _MAX_VERIFIER_CONTEXT_CHARS


def test_carps_image_rebuild_evidence_binds_public_pin_and_rejects_mismatch():
    root = Path(__file__).parents[1] / "benchmarks/autoresearchexam/public-evaluator-attestations"
    comparison_bytes = (root / "carps-public-image-comparison.json").read_bytes()
    build_bytes = (root / "carps-public-image-rebuild-evidence.json").read_bytes()
    import gzip
    audit_bytes = gzip.compress((root / "carps-public-image-layer-content-audit.json").read_bytes(),
                                compresslevel=9, mtime=0)

    def validate(**kwargs):
        return _validate_public_image_rebuild_evidence(
            image_layer_audit_bytes=audit_bytes, **kwargs)
    attestation = json.loads(
        (root / "carps-star-discrepancy-subset-select.json").read_bytes()
    )
    comparison_sha = hashlib.sha256(comparison_bytes).hexdigest()
    build_sha = hashlib.sha256(build_bytes).hexdigest()
    result = validate(
        comparison_bytes=comparison_bytes, comparison_sha256=comparison_sha,
        build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
        public_attestation=attestation,
        expected_task_id="carps-star-discrepancy-subset-select",
        expected_task_version="1.1.0",
        expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
        expected_pinned_image_id=(
            "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
        ),
    )
    assert result["rootfs_layer_count"] == 12
    assert result["public_app_file_count"] is None
    comparison = json.loads(comparison_bytes)
    assert result["rootfs_layers_sha256"] == hashlib.sha256(
        json.dumps(comparison["pinned_image"]["rootfs_diff_ids"], separators=(",", ":")).encode()
    ).hexdigest()
    assert result["review_required_content_difference_count"] == 1
    assert result["unclassified_content_difference_count"] == 0
    assert result["reviewer_decision"] == "NOT_MADE_BY_INTEGRATION_CHECK"
    assert result["claim_authority"] == (
        "operator_asserted_consistency_checked_not_publisher_authenticated"
    )

    with pytest.raises(EvaluatorVerificationError, match="comparison contradicts its pinned inventory"):
        validate(
            comparison_bytes=comparison_bytes, comparison_sha256=comparison_sha,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=attestation,
            expected_task_id="carps-star-discrepancy-subset-select",
            expected_task_version="1.1.0",
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id="sha256:" + "0" * 64,
        )
    with pytest.raises(EvaluatorVerificationError, match="do not match their pinned digests"):
        validate(
            comparison_bytes=comparison_bytes + b" ", comparison_sha256=comparison_sha,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=attestation,
            expected_task_id="carps-star-discrepancy-subset-select",
            expected_task_version="1.1.0",
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id=(
                "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
            ),
        )

    forged_scope = json.loads(json.dumps(attestation))
    forged_scope["scope"]["task_instruction_sha256"] = "0" * 64
    with pytest.raises(EvaluatorVerificationError, match="instruction claim differs from pinned local bytes"):
        validate(
            comparison_bytes=comparison_bytes, comparison_sha256=comparison_sha,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=forged_scope,
            expected_task_id="carps-star-discrepancy-subset-select",
            expected_task_version="1.1.0",
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id=(
                "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
            ),
        )

    forged_revision = json.loads(json.dumps(attestation))
    forged_revision["scope"]["task_source_revision"] = "0" * 40
    with pytest.raises(EvaluatorVerificationError, match="source revision differs from the local task pin"):
        validate(
            comparison_bytes=comparison_bytes, comparison_sha256=comparison_sha,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=forged_revision,
            expected_task_id="carps-star-discrepancy-subset-select",
            expected_task_version="1.1.0",
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id=(
                "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
            ),
        )

    forged_source = json.loads(json.dumps(attestation))
    forged_source["sources"].append({
        "url": "https://github.com/bespokelabsai/AutoResearchExam/blob/"
               "23c0d92e11af1dea821f972b5f0a739060958002/carps-star-discrepancy-subset-select/instruction.md",
        "commit": "23c0d92e11af1dea821f972b5f0a739060958002",
        "sha256": "0" * 64,
    })
    with pytest.raises(EvaluatorVerificationError, match="source SHA differs from pinned local instruction bytes"):
        validate(
            comparison_bytes=comparison_bytes, comparison_sha256=comparison_sha,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=forged_source,
            expected_task_id="carps-star-discrepancy-subset-select",
            expected_task_version="1.1.0",
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id=(
                "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
            ),
        )

    comparison = json.loads(comparison_bytes)
    comparison["pinned_image"]["rootfs_diff_ids"][0] = "sha256:" + "0" * 64
    forged_comparison = json.dumps(comparison, sort_keys=True, separators=(",", ":")).encode()
    forged_digest = hashlib.sha256(forged_comparison).hexdigest()
    forged_scope = json.loads(json.dumps(attestation))
    forged_scope["local_public_image_comparison_sha256"] = forged_digest
    with pytest.raises(EvaluatorVerificationError, match="comparison, build receipt and layer audit disagree"):
        validate(
            comparison_bytes=forged_comparison, comparison_sha256=forged_digest,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=forged_scope,
            expected_task_id="carps-star-discrepancy-subset-select",
            expected_task_version="1.1.0",
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id=(
                "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
            ),
        )


def test_carps_image_rebuild_artifacts_are_bound_into_protocol_review_context(tmp_path):
    import gzip
    artifact_dir = Path(__file__).parents[1] / "benchmarks/autoresearchexam/public-evaluator-attestations"
    attestation_bytes = (artifact_dir / "carps-star-discrepancy-subset-select.json").read_bytes()
    comparison_bytes = (artifact_dir / "carps-public-image-comparison.json").read_bytes()
    build_bytes = (artifact_dir / "carps-public-image-rebuild-evidence.json").read_bytes()
    audit_bytes = gzip.compress(
        (artifact_dir / "carps-public-image-layer-content-audit.json").read_bytes(),
        compresslevel=9, mtime=0)
    attestation_sha = hashlib.sha256(attestation_bytes).hexdigest()
    comparison_sha = hashlib.sha256(comparison_bytes).hexdigest()
    build_sha = hashlib.sha256(build_bytes).hexdigest()
    pinned_image = "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"

    def review(image_id, *, include_local_image_records=True, include_bundle_evidence=False):
        bundle_path = tmp_path / f"bundle-{image_id[-1]}.zip"
        with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("evaluate.py", "# public evaluator entrypoint\n")
            bundle.writestr("public-image-layer-content-audit.json.gz", audit_bytes)
            if include_bundle_evidence:
                bundle.writestr("public-image-comparison.json", comparison_bytes)
                bundle.writestr("public-image-build-evidence.json", build_bytes)
        bundle_bytes = bundle_path.read_bytes()
        bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
        input_bytes = json.dumps({
            "schema": "autoresearchexam-public-carps-aggregate-v1",
            "task_id": "carps-star-discrepancy-subset-select",
            "task_version": "1.1.0", "tier": "dev",
            "public_dev_image_id": image_id,
        }, sort_keys=True, separators=(",", ":")).encode()
        input_sha = hashlib.sha256(input_bytes).hexdigest()
        protocol = _protocol().model_copy(update={
            "protocol_id": "carps-public-dev", "evaluator_bundle_sha256": bundle_sha,
            "entrypoint": ("python", "evaluate.py"),
            "execution_backend_id": "autoresearchexam-carps-public-v1",
            "tiers": (EvaluatorTierManifestV1(
                tier="dev", manifest_sha256="0" * 64, case_count=1,
            ),), "repeatability_runs": 1,
        })
        manifest_bytes = json.dumps(ProtocolManifest(
            protocol_sha256=_case_protocol_digest(protocol),
            cases=(ProtocolCase(case_id="public-carps-dev", repetition=1,
                                input_sha256=input_sha),),
        ).model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        protocol = protocol.model_copy(update={
            "tiers": (EvaluatorTierManifestV1(
                tier="dev", manifest_sha256=manifest_sha, case_count=1,
            ),),
        })
        evidence_digests = [bundle_sha, manifest_sha, input_sha, attestation_sha]
        if include_local_image_records:
            evidence_digests.extend((comparison_sha, build_sha))
        proposal = _proposal().model_copy(update={
            "protocol": protocol,
            "evidence_refs": tuple(f"artifact://sha256/{digest}" for digest in evidence_digests),
        })
        artifact_contents = [
            (bundle_sha, bundle_bytes), (manifest_sha, manifest_bytes),
            (input_sha, input_bytes), (attestation_sha, attestation_bytes),
        ]
        if include_local_image_records:
            artifact_contents.extend(((comparison_sha, comparison_bytes), (build_sha, build_bytes)))
        for digest, content in artifact_contents:
            (tmp_path / digest).write_bytes(content)
        return _build_protocol_review_material(
            proposal, published_artifact_root=tmp_path,
            allowed_artifact_digests={
                bundle_sha, manifest_sha, input_sha, attestation_sha,
                *([comparison_sha, build_sha] if include_local_image_records else []),
            },
            trusted_public_evidence_digests=(attestation_sha,),
        )

    material = review(pinned_image)
    proof = material["public_image_evidence"][0]
    assert proof["pinned_image_id"] == pinned_image
    comparison = json.loads(comparison_bytes)
    assert proof["rootfs_layers_sha256"] == hashlib.sha256(
        json.dumps(comparison["pinned_image"]["rootfs_diff_ids"], separators=(",", ":")).encode()
    ).hexdigest()
    assert proof["review_required_content_difference_count"] == 1
    assert proof["reviewer_decision"] == "NOT_MADE_BY_INTEGRATION_CHECK"
    assert proof["build_evidence_sha256"] == build_sha
    assert proof["claim_authority"] == (
        "operator_asserted_consistency_checked_not_publisher_authenticated"
    )
    assert material["public_attestations"][0]["claim_authority"] == (
        "operator_supplied_unverified_source_authority"
    )
    assert material["public_source_checks"][0]["matches_local_pinned_bytes"] is True
    assert material["public_image_pin_checks"][0]["image_layer_audit_validated"] is True
    assert material["public_image_pin_checks"][0]["image_contents_verified"] is False
    assert "identical rootfs DiffIDs" in material["public_image_pin_checks"][0]["image_contents_verified_criterion"]
    assert material["public_image_pin_checks"][0]["review_required_content_difference_count"] == 1
    assert material["public_image_pin_checks"][0]["operator_comparison_consistency_checked"] is True

    bundled = review(pinned_image, include_local_image_records=False,
                     include_bundle_evidence=True)
    assert bundled["public_image_evidence"][0]["build_evidence_sha256"] == build_sha
    assert bundled["public_image_pin_checks"][0]["image_layer_audit_validated"] is True
    assert bundled["public_image_pin_checks"][0]["image_contents_verified"] is False
    with pytest.raises(EvaluatorVerificationError, match="lacks digest-bound public image evidence"):
        review(pinned_image, include_local_image_records=False)

    with pytest.raises(EvaluatorVerificationError, match="differs from the Core-registered backend pin"):
        review("sha256:" + "0" * 64)


@pytest.mark.parametrize("date", ["20261225", "20261226"])
def test_local_aux_cache_finding_is_bound_separately_and_never_marks_image_verified(tmp_path, date):
    artifact_dir = Path(__file__).parents[1] / "benchmarks/autoresearchexam/public-evaluator-attestations"
    attestation_bytes = (artifact_dir / "carps-star-discrepancy-subset-select.json").read_bytes()
    comparison_bytes = (artifact_dir / "carps-public-image-comparison.json").read_bytes()
    build_bytes = (artifact_dir / "carps-public-image-rebuild-evidence.json").read_bytes()
    audit_bytes = __import__("gzip").compress(
        (artifact_dir / "carps-public-image-layer-content-audit.json").read_bytes(),
        compresslevel=9, mtime=0,
    )
    local_path = (Path(__file__).parents[1] / "docs/reviews/evidence/"
                  f"bl043-aux-cache-local-content-review-{date}.json")
    local_raw = local_path.read_bytes()
    local = json.loads(local_raw)
    local_digest = hashlib.sha256(local_raw).hexdigest()
    pinned_image = local["binding"]["pinned_image_id"]
    bundle_path = tmp_path / "carps-local-review-bundle.zip"
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("evaluate.py", "# public CARPS evaluator\n")
        bundle.writestr("public-image-layer-content-audit.json.gz", audit_bytes)
        bundle.writestr("public-image-comparison.json", comparison_bytes)
        bundle.writestr("public-image-build-evidence.json", build_bytes)
    bundle_bytes = bundle_path.read_bytes()
    bundle_digest = hashlib.sha256(bundle_bytes).hexdigest()
    input_bytes = json.dumps({
        "schema": "autoresearchexam-public-carps-aggregate-v1",
        "task_id": "carps-star-discrepancy-subset-select", "task_version": "1.1.0",
        "tier": "dev", "public_dev_image_id": pinned_image,
    }, sort_keys=True, separators=(",", ":")).encode()
    input_digest = hashlib.sha256(input_bytes).hexdigest()
    protocol = _protocol().model_copy(update={
        "source_snapshot_id": local["source"]["candidate_source_sha"],
        "protocol_id": "carps-public-dev", "evaluator_bundle_sha256": bundle_digest,
        "entrypoint": ("python", "evaluate.py"),
        "execution_backend_id": "autoresearchexam-carps-public-v1",
        "tiers": (EvaluatorTierManifestV1(tier="dev", manifest_sha256="0" * 64, case_count=1),),
        "repeatability_runs": 1,
    })
    manifest_bytes = json.dumps(ProtocolManifest(
        protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(case_id="public-carps-dev", repetition=1,
                            input_sha256=input_digest),),
    ).model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    protocol = protocol.model_copy(update={
        "tiers": (EvaluatorTierManifestV1(
            tier="dev", manifest_sha256=manifest_digest, case_count=1,
        ),),
    })
    evidence_digests = [
        bundle_digest, manifest_digest, input_digest,
        hashlib.sha256(attestation_bytes).hexdigest(),
        hashlib.sha256(comparison_bytes).hexdigest(), hashlib.sha256(build_bytes).hexdigest(),
    ]
    proposal = _proposal().model_copy(update={
        "protocol": protocol,
        "evidence_refs": tuple(f"artifact://sha256/{digest}" for digest in evidence_digests),
    })
    for digest, raw in [
        (bundle_digest, bundle_bytes), (manifest_digest, manifest_bytes),
        (input_digest, input_bytes),
        (hashlib.sha256(attestation_bytes).hexdigest(), attestation_bytes),
        (hashlib.sha256(comparison_bytes).hexdigest(), comparison_bytes),
        (hashlib.sha256(build_bytes).hexdigest(), build_bytes),
    ]:
        (tmp_path / digest).write_bytes(raw)
    (tmp_path / local_digest).write_bytes(local_raw)
    material = _build_protocol_review_material(
        proposal, published_artifact_root=tmp_path,
        allowed_artifact_digests={*evidence_digests, local_digest},
        trusted_local_content_review_digests=(local_digest,),
    )

    assert material["local_content_review_evidence"][0]["artifact_sha256"] == local_digest
    assert material["local_content_review_evidence"][0]["authority"] == (
        "operator_generated_local_content_review_not_publisher_authenticated"
    )
    assert material["local_content_review_evidence"][0]["decision"] == (
        "LOCAL_NON_SEMANTIC_FINDING_FOR_EXACT_BYTES"
    )
    assert material["public_image_pin_checks"][0]["image_contents_verified"] is False
    assert material["public_image_pin_checks"][0]["reviewer_decision"] == "NOT_MADE_BY_INTEGRATION_CHECK"

    failure = material["sandbox_contract"]["evaluator_failure_semantics"]["post_dispatch_trusted_failure"]
    assert failure["exception"] == "TrustedPublicEvaluatorFailure"
    assert failure["failure_detail"] == "PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT"
    assert failure["queue_state"] == failure["usage_state"] == "UNKNOWN"
    assert failure["queue_reason"].startswith("PUBLIC_DEV_PER_CLOUD_WALL_TIMEOUT_AFTER_DISPATCH")
    for key in ("result_committed", "score_eligible", "numeric_penalty", "automatic_retry"):
        assert failure[key] is False
    finding = material["local_content_review_evidence"][0]
    if date == "20261226":
        from benchmarks.autoresearchexam.carps_aux_cache_core_audit import review_packet

        report = local_path.parents[1] / "bl043-aux-cache-core-byte-audit-20261226.json"
        previous = local_path.with_name(local_path.name.replace("20261226", "20261225")).read_bytes()
        assert review_packet(previous, report.read_bytes()) == local_raw
        from bananloop.evaluator_verification import _carps_app_inventory

        review = material["public_image_evidence"][0]["app_layer_review"]
        assert review["pinned_image"] == review["clean_image"] == {"layers_checked": 12, "unique_files": 9}
        assert not review["all_public_files_match_bundle"]  # minimal fixture has no public clouds
        assert len(review["missing_bundle_entries"]) == 9
        audit = json.loads(__import__("gzip").decompress(audit_bytes))
        inventory = [{"path": "examples-manifest.json" if name.endswith("/manifest.json")
                      else name.removeprefix("app/data/"), "sha256": digest}
                     for name, digest in review["public_files_sha256"].items()]
        assert _carps_app_inventory(audit, inventory)["all_public_files_match_bundle"]
        with pytest.raises(ValueError, match="bundle differs"):
            _carps_app_inventory(audit, [{"path": "examples-manifest.json", "sha256": "0" * 64}])
        audit["clean_image"]["layers"][0]["entries"].append({"path": "app/grader", "kind": "file"})
        with pytest.raises(ValueError, match="/app layer"):
            _carps_app_inventory(audit, inventory)
        summary = finding["local_byte_audit"]
        assert summary["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
        assert summary["raw_review_required_content_difference_count"] == 1
        assert summary["status"] == "CORE_BYTES_VERIFIED_LOCAL_ONLY"
        assert not finding["finding"]["formal_verifier_approval"]
        changed = json.loads(report.read_bytes())
        changed["core_bytes"]["clean"]["effective_file_sha256"] = "0" * 64
        with pytest.raises(ValueError, match="effective aux-cache layer"):
            review_packet(previous, json.dumps(changed).encode())
    else:
        assert "local_byte_audit" not in finding
        assert "app_layer_review" not in material["public_image_evidence"][0]

    tampered = json.loads(local_raw)
    tampered["binding"]["audit_sha256"] = "0" * 64
    tampered_raw = json.dumps(tampered, sort_keys=True, indent=2).encode() + b"\n"
    tampered_digest = hashlib.sha256(tampered_raw).hexdigest()
    (tmp_path / tampered_digest).write_bytes(tampered_raw)
    with pytest.raises(EvaluatorVerificationError, match="local image-content review evidence binding is invalid"):
        _build_protocol_review_material(
            proposal, published_artifact_root=tmp_path,
            allowed_artifact_digests={*evidence_digests, tampered_digest},
            trusted_local_content_review_digests=(tampered_digest,),
        )


def test_carps_isolation_description_requires_exact_reviewed_scorer():
    from bananloop.evaluator_verification import _carps_runtime_isolation

    path = Path(__file__).parents[1] / "benchmarks/autoresearchexam/public_carps_dev.py"
    source = path.read_bytes()
    item = {"path": path.name, "sha256": hashlib.sha256(source).hexdigest()}
    evidence = _carps_runtime_isolation([item])["runtime_isolation"]
    assert evidence["source_sha256"] == item["sha256"]
    assert evidence["masked_path"] == "/var/cache/ldconfig"
    assert _carps_runtime_isolation([{**item, "sha256": "0" * 64}]) == {}
