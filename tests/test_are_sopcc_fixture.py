from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bananloop.evaluator_fixture import EvaluatorFixtureV1
from bananloop.evaluator_verification import (
    EvaluatorProtocolIntentV1, EvaluatorVerificationError,
    _build_protocol_review_material, _validate_public_image_rebuild_evidence,
)
from bananloop.roles import RoleContextV1
from benchmarks.autoresearchexam.build_sopcc_fixture import TASK_ID, TASK_VERSION, build_fixture
from benchmarks.autoresearchexam.sopcc_runner import AREPublicSOPCCEvaluatorRunner
from benchmarks.autoresearchexam.public_mcp_contract import make_public_mcp_contract


ROOT = Path(__file__).parents[1]


def test_sopcc_fixture_binds_public_task_and_backend_without_private_assets(tmp_path):
    selection = json.loads((ROOT / "benchmarks/autoresearchexam/task-selection.json").read_text())
    task = next(item for item in selection["tasks"] if item["task_id"] == TASK_ID)
    contract = make_public_mcp_contract(
        task_id=TASK_ID, task_version=TASK_VERSION,
        task_sha256=task["task_sha256"],
        task_instruction_sha256=task["instruction_sha256"],
        endpoint="http://grader:8000/mcp", protocol_version="2024-11-05",
        server_info={"name": "are", "version": "2.14.7"},
        discovered_tools=[
            {"name": "submit", "description": "submit", "inputSchema": {}, "outputSchema": {}},
            {"name": "result", "description": "result", "inputSchema": {}, "outputSchema": {}},
        ],
    )
    contract_path = tmp_path / "public-mcp-contract.json"
    contract_path.write_text(json.dumps(contract))
    source_task = tmp_path / "public-source-task"
    (source_task / "environment/app/harness").mkdir(parents=True)
    instruction = ROOT / "benchmarks/autoresearchexam/public-task-material/sopcc-instruction-v1.1.0.md"
    (source_task / "instruction.md").write_bytes(instruction.read_bytes())
    from benchmarks.autoresearchexam.build_sopcc_fixture import _TASK_FILES
    for index, relative in enumerate(_TASK_FILES.values()):
        target = source_task / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            ("# public evaluator source padding\n" * 1000)
            if relative.endswith("/runner.py")
            else f"public fixture source {index}\n"
        )
    out = tmp_path / "fixture.json"
    result = build_fixture(
        repo=ROOT, source_task=source_task,
        mcp_contract=contract_path, out=out,
    )
    fixture = EvaluatorFixtureV1.load(out)
    assert result["private_grader_accessed"] is False
    assert result["backend_id"] == AREPublicSOPCCEvaluatorRunner.backend_id
    assert [tier.tier for tier in fixture.tiers] == ["dev", "validation"]
    bundle = base64.b64decode(fixture.evaluator_bundle_base64)
    runner = AREPublicSOPCCEvaluatorRunner(
        grader=SimpleNamespace(
            deadline_epoch=100_000, contract_sha256=contract["contract_sha256"],
            repeatability_runs=4,
        ),
        publish_candidate=lambda _: None, task_id=TASK_ID,
        task_version=TASK_VERSION, contract_sha256=contract["contract_sha256"],
        candidate_path="benchmarks/autoresearchexam/solutions/sopcc/policy.py",
        evaluate_dev=lambda *_: {"status": "GRADED", "dev_score": 0.0, "dev_cells": 4},
    )
    protocol = SimpleNamespace(
        evaluator_bundle_sha256=result["evaluator_bundle_sha256"],
        metric_id="sopcc_score", metric_field="sopcc_score",
        direction="MAXIMIZE", aggregation="MEAN",
        repeatability_runs=4, timeout_seconds=3600,
    )
    runner._verify_backend_bundle(protocol, bundle)

    # The real SOPCC adapter's complete public source is larger than the old
    # 88k independent-verifier limit. Prove the full bounded source still fits.
    intent = EvaluatorProtocolIntentV1(
        protocol_id="sopcc-public-dev-score", version=1,
        metric_id="sopcc_score", metric_field="sopcc_score",
        direction="MAXIMIZE", aggregation="MEAN", repeatability_runs=4,
        timeout_seconds=3600,
    )
    draft, artifacts = fixture.bind(intent, source_snapshot_id="a" * 40)
    published = tmp_path / "published"
    published.mkdir()
    allowed = set()
    for content in artifacts.values():
        digest = hashlib.sha256(content).hexdigest()
        (published / digest).write_bytes(content)
        allowed.add(digest)
    proposal = SimpleNamespace(
        protocol=draft.protocol, researcher_intent=intent,
        evidence_refs=draft.evidence_refs, proposal_digest="b" * 64,
        source_job_id="job-sopcc", source_output_digest="c" * 64,
    )
    # Source projection remains bounded for generic bundles. The registered
    # image pin is required and checked against Core's adapter; an unpublished
    # rebuild comparison is optional, so image contents remain unconfirmed.
    from bananloop.contracts import ProtocolManifest
    from bananloop.trusted_evaluator import _case_protocol_digest
    generic_protocol = draft.protocol.model_copy(update={"execution_backend_id": None})
    generic_protocol_digest = _case_protocol_digest(generic_protocol)
    manifest_replacements = {}
    generic_tiers = []
    for tier in generic_protocol.tiers:
        old_raw = (published / tier.manifest_sha256).read_bytes()
        manifest = ProtocolManifest.model_validate_json(old_raw).model_copy(update={
            "protocol_sha256": generic_protocol_digest,
        })
        new_raw = json.dumps(
            manifest.model_dump(mode="json"), sort_keys=True,
            separators=(",", ":"),
        ).encode()
        new_digest = hashlib.sha256(new_raw).hexdigest()
        (published / new_digest).write_bytes(new_raw)
        allowed.add(new_digest)
        manifest_replacements[tier.manifest_sha256] = new_digest
        generic_tiers.append(tier.model_copy(update={"manifest_sha256": new_digest}))
    generic_protocol = generic_protocol.model_copy(update={"tiers": tuple(generic_tiers)})
    generic_refs = []
    for ref in proposal.evidence_refs:
        digest = ref.removeprefix("artifact://sha256/")
        generic_refs.append(
            f"artifact://sha256/{manifest_replacements.get(digest, digest)}"
        )
    generic_source_proposal = SimpleNamespace(
        protocol=generic_protocol, researcher_intent=intent,
        evidence_refs=tuple(generic_refs), proposal_digest=proposal.proposal_digest,
        source_job_id=proposal.source_job_id,
        source_output_digest=proposal.source_output_digest,
    )
    review = _build_protocol_review_material(
        generic_source_proposal, published_artifact_root=published,
        allowed_artifact_digests=allowed,
    )
    reviewed_sources = review["evaluator_source_files"]
    assert any(item["path"] == "task-runner.py" for item in reviewed_sources)
    sopcc_source = next(item["content"] for item in reviewed_sources
                        if item["path"] == "sopcc_runner.py")
    assert "def evaluate_sopcc_public_dev" in sopcc_source
    assert "kwargs[\"evaluate_dev\"] = lambda candidate, timeout: evaluate_sopcc_public_dev(" in sopcc_source
    assert "def normalize_sopcc_dev_result" in sopcc_source
    assert '"dev_score": float(score), "dev_cells": episodes' in sopcc_source
    assert sum(len(item["content"]) for item in reviewed_sources) > 88_000
    context = json.dumps(review, separators=(",", ":"))
    assert len(context) <= 180_000
    RoleContextV1(
        role_id="independent_verifier", campaign_goal="Review public evaluator",
        public_task=context,
    )
    with pytest.raises(EvaluatorVerificationError, match="requires one task-scoped operator attestation"):
        _build_protocol_review_material(
            proposal, published_artifact_root=published,
            allowed_artifact_digests=allowed,
        )

    # Existing public SOPCC attestation has a digest-pinned instruction source
    # but no image comparison; the protocol remains rejected at the missing
    # comparison gate, with the three-layer mismatch unresolved.
    attestation_path = ROOT / "benchmarks/autoresearchexam/public-evaluator-attestations/sopcc-online-chance-constrained-policy.json"
    attestation_bytes = attestation_path.read_bytes()
    attestation_digest = hashlib.sha256(attestation_bytes).hexdigest()
    (published / attestation_digest).write_bytes(attestation_bytes)
    allowed.add(attestation_digest)
    attested_proposal = SimpleNamespace(
        protocol=proposal.protocol, researcher_intent=proposal.researcher_intent,
        evidence_refs=tuple(proposal.evidence_refs) + (f"artifact://sha256/{attestation_digest}",),
        proposal_digest=proposal.proposal_digest, source_job_id=proposal.source_job_id,
        source_output_digest=proposal.source_output_digest,
    )
    with pytest.raises(EvaluatorVerificationError, match="requires one pinned rebuild comparison"):
        _build_protocol_review_material(
            attested_proposal, published_artifact_root=published,
            allowed_artifact_digests=allowed,
            trusted_public_evidence_digests=(attestation_digest,),
        )


def test_sopcc_public_validation_attestation_pins_task_and_official_sources():
    attestation_path = ROOT / "benchmarks/autoresearchexam/public-evaluator-attestation-sopcc-v1.json"
    attestation = json.loads(attestation_path.read_text())
    assert attestation["scope"]["task_id"] == TASK_ID
    assert attestation["scope"]["task_version"] == TASK_VERSION
    assert attestation["scope"]["not_claimed"] == (
        "cryptographic_proof_of_server_implementation_or_split_enforcement"
    )
    assert len(attestation_path.read_bytes()) <= 4096
    assert attestation["sources"][0]["commit"] == "23c0d92e11af1dea821f972b5f0a739060958002"


def test_sopcc_exact_three_layer_rebuild_mismatch_is_rejected():
    # These layer IDs were read from local Docker inspect of the frozen SOPCC
    # DEV image and the clean public-source rebuild; this is a negative test
    # input, not an attestation or a claim that the rebuild is authoritative.
    pinned_layers = [
        "sha256:6143ee9e3de07e6ca35edaf392cf93dea566a5bcd0d3696607ae6c324193d099",
        "sha256:707f05f9c84b69f54cf66e9ea2fc9a4e703fe023e727f517e590e97907bf36a8",
        "sha256:017c8400b647e014fa8f6e90501a0741f5b8a3e9b4f268868e8cc7941f59a8ec",
        "sha256:7ee20433ac93391e8d93cf192a4b5552f84308a7c4ca4b53dcf8a79ba9aa3738",
        "sha256:39851eb7d2117f54ecabf95b1e7181bee76e54b59f375e88081761149e7ba684",
        "sha256:70b7b6abf769a6968b09488182619600c9bdd1f0f65bc4397b97e438211b81b6",
        "sha256:04639d68d3937f0313abc458ef33eb5457c7cead0cc294567e030c6be30e5def",
        "sha256:7b09fd5e003e157acc08590cbca5fbce89c0764c3b8bd5a1a106c5dd3ab5b6a7",
        "sha256:70754a4d918b1926fe1e0449c611758ccf58c48cdafa779f77bd42e8fe72ce4f",
        "sha256:d14cae5c5908f2480699f913bfc09016acd2c9fe1c3b7b1d80fb2666eb613e9d",
        "sha256:83fafd3f8f2aa917ba26c8d5712bb1fca028aa51fd2495372c7da1df3bedd15a",
        "sha256:b9b7a182ddcaa4edec530090e25ad468e082fec2b33d41e81a7d4a36026780e4",
        "sha256:bcb51f7300f321bad6c1756ea0610926eedb5ec055eed6e23d637e98aca21523",
    ]
    rebuild_layers = pinned_layers[:10] + [
        "sha256:475f14fd08ee1982c0fc36a777d1d5c45f5d8d38a68c23d031b353a858f1ed04",
        "sha256:e2bd3a7d319d5e83bb5c9b1f5fed08a703dbe585879f093ab4b6489fb1535236",
        "sha256:93e9630f4bdfe35497a410b09c2aff8d26c1486404d79b7dfd24f8dd05e1fd53",
    ]
    assert len(pinned_layers) == len(rebuild_layers) == 13
    assert sum(left != right for left, right in zip(pinned_layers, rebuild_layers)) == 3
    build_bytes = b"{}"
    build_sha = hashlib.sha256(build_bytes).hexdigest()
    arbitrary_config = "a" * 64

    def image(image_id, layers):
        return {
            "id": image_id,
            "rootfs_layers": layers,
            "rootfs_layers_sha256": hashlib.sha256(
                json.dumps(layers, separators=(",", ":")).encode()
            ).hexdigest(),
            "config_sha256": arbitrary_config,
        }

    comparison = {
        "schema": "bananloop-public-image-rebuild-comparison-v1",
        "source": {
            "task_id": TASK_ID, "task_version": TASK_VERSION,
            "revision": "23c0d92e11af1dea821f972b5f0a739060958002",
            "dockerfile_sha256": "b" * 64, "dockerignore_sha256": "c" * 64,
        },
        "pinned_image": image(AREPublicSOPCCEvaluatorRunner.default_dev_image_id, pinned_layers),
        "rebuild_image": image(
            "sha256:617aadad21a09fc42acba6dea442a7fea1f1246f8b462410b626b53348be729c",
            rebuild_layers,
        ),
        "comparison": {"rootfs_layers_equal": False, "config_equal": True},
        "public_app_inventory": {},
        "build_evidence_sha256": build_sha,
    }
    comparison_bytes = json.dumps(comparison, sort_keys=True, separators=(",", ":")).encode()
    comparison_sha = hashlib.sha256(comparison_bytes).hexdigest()
    with pytest.raises(EvaluatorVerificationError, match="differs from the clean public rebuild"):
        _validate_public_image_rebuild_evidence(
            comparison_bytes=comparison_bytes, comparison_sha256=comparison_sha,
            build_evidence_bytes=build_bytes, build_evidence_sha256=build_sha,
            public_attestation=None, expected_task_id=TASK_ID,
            expected_task_version=TASK_VERSION,
            expected_source_revision="23c0d92e11af1dea821f972b5f0a739060958002",
            expected_pinned_image_id=AREPublicSOPCCEvaluatorRunner.default_dev_image_id,
        )

