import hashlib
import base64
import gzip
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import pair_diagnostic_admission as admission_contract
from benchmarks.autonomous_v01 import pair_diagnostic_runner
from benchmarks.autonomous_v01 import runner
from benchmarks.autonomous_v01.pair_diagnostic_runner import (
    PairLaunchError, run_admitted_pair,
)
from benchmarks.autonomous_v01.runner import HARBOR_BINARY, canonical_sha


def test_live_pair_defaults_to_the_preflight_harbor_binary():
    args = pair_diagnostic_runner._parser().parse_args([
        "run", "--manifest", "/manifest.json", "--preflight", "/preflight.json",
        "--runtime-descriptor", "/runtime.json", "--evaluator-descriptor", "/evaluator.json",
        "--state-root", "/state", "--work-root", "/work", "--output-root", "/output",
        "--archive-root", "/archive",
    ])

    assert args.harbor == HARBOR_BINARY


def test_direct_completion_without_host_evaluator_grade_stops_before_full():
    result = pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
        "status": "COMPLETED", "public_dev_evaluation_status": "NOT_EVALUATED",
        "host_evaluator": {"status": "CLEAN", "evaluation_count": 0},
    })

    assert result["status"] == "POST_DISPATCH_REJECTED"
    assert result["failure_reason"] == "DIRECT_PUBLIC_DEV_GRADED_RECEIPT_MISSING"


def test_rejected_full_exploration_usage_is_recorded_once_and_unknown_is_not_zero(tmp_path):
    ledger = runner.UsageLedger(tmp_path / "usage.sqlite3")
    arm = admission_contract.ARM_IDS[1]
    rejected_record = {"status": "REJECTED", "report": {
        "request_history": [{"usage": {"input_tokens": 61784, "output_tokens": 1994}}],
    }}
    ledger.record(arm, "full-exploration",
                  pair_diagnostic_runner._exploration_usage_event(rejected_record, dispatched=True))
    ledger.record(arm, "full-exploration",
                  pair_diagnostic_runner._exploration_usage_event(None, dispatched=True))

    summary = ledger.summary()
    assert summary["input_tokens"] == 61784
    assert summary["output_tokens"] == 1994
    assert summary["unknown_usage_events"] == 1
    assert summary["by_source"]["full-exploration"]["events"] == 2


def test_direct_completion_with_host_evaluator_grade_can_continue():
    result = {"status": "COMPLETED", "public_dev_evaluation_status": "EVALUATED",
              "host_evaluator": {"status": "CLEAN", "evaluation_count": 1,
                                 "failure_count": 0, "cleanup_status": "CLEAN"}}

    assert pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result) == result


def test_direct_budget_exhaustion_requires_receipt_and_matching_graded_artifact():
    candidate_sha = "a" * 64
    result = {"status": "COMPLETED", "public_dev_evaluation_status": "EVALUATED",
              "host_evaluator": {"status": "CLEAN", "evaluation_count": 1,
                  "failure_count": 0, "cleanup_status": "CLEAN", "budget_exhausted": True,
                  "budget_exhaustion_receipt_sha256": "b" * 64,
                  "last_graded_candidate_sha256": candidate_sha},
              "final_artifact": {"status": "CAPTURED", "entrypoint_sha256": candidate_sha}}
    assert pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result) == result
    result["final_artifact"]["entrypoint_sha256"] = "c" * 64
    rejected = pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result)
    assert rejected["status"] == "POST_DISPATCH_REJECTED"


def test_short_profile_applies_600_second_deadline_to_both_arms_and_daily_ledger(
        prepared_pair, monkeypatch):
    from benchmarks.autonomous_v01 import daily_budget

    pair = prepared_pair
    manifest = pair["manifest"]
    manifest["profile_id"] = admission_contract.PROFILE_600
    manifest["seconds_per_arm"] = 600
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    pair["paths"]["manifest"].write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    daily_path = pair["tmp"] / "daily-budget.sqlite3"
    pair_id = "task_test_pair:ctx_test_pair:" + hashlib.sha256(pair["paths"]["manifest"].read_bytes()).hexdigest()
    daily = daily_budget.DailyBudgetLedger(daily_path)
    reservation = daily.reserve_pair(pair_id, profile_id=admission_contract.PROFILE_600,
                                     scoring_reserve_seconds=720)
    daily.charge(f"{pair_id}:preparation", 1, category="preparation")
    daily.close()
    claim_path = pair["tmp"] / "claim-root" / "daily-claim.json"
    claim_path.parent.mkdir()
    claim_path.write_text("{}\n")
    admission = {"schema": "bananloop-autonomous-v01-carps-pair-claim-v2",
        "status": "PAIR_ADMITTED_ONCE", "claim_path": str(claim_path),
        "ledger_path": str(pair["tmp"] / "daily-claim-ledger"), "profile_id": admission_contract.PROFILE_600,
        "roots": {"state": str(pair["tmp"] / "state"), "output": str(pair["run_root"]),
            "work": str(pair["tmp"] / "work"), "archive": str(pair["archive_root"]),
            "parent": str(pair["protected_roots"][0]),
            "old_supplemental": [str(pair["protected_roots"][1])]},
        "daily_budget": {"profile_id": admission_contract.PROFILE_600, "pair_id": pair_id,
            "ledger_path": str(daily_path), "reservation": reservation}}
    monkeypatch.setattr(pair_diagnostic_runner, "_verify_claim", lambda *_args, **_kwargs: {
        "profile_id": admission_contract.PROFILE_600, "daily_budget": admission["daily_budget"]})
    deadlines = []

    def dispatch(task, system, root, deadline, usage):
        deadlines.append((system, deadline))
        payload = system.encode()
        (root / "final-artifacts").mkdir()
        (root / "final-artifacts" / "select_subset.py").write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        usage.record(f"{task['task_id']}--{system}", "fake-provider",
                     {"model_calls": 1, "usage": {"input_tokens": 1, "output_tokens": 1}})
        return {"status": "COMPLETED", "usage": {"input_tokens": 1, "output_tokens": 1},
            "final_artifact": {"status": "CAPTURED", "entrypoint": "select_subset.py",
                "entrypoint_sha256": digest, "files": [{"path": "select_subset.py",
                    "sha256": digest, "size_bytes": len(payload)}]}}

    outcome = pair_diagnostic_runner.run_admitted_pair(
        admission=admission, claim_path=claim_path, manifest_path=pair["paths"]["manifest"],
        preflight_path=pair["paths"]["preflight"], runtime_descriptor_path=pair["paths"]["runtime"],
        evaluator_descriptor_path=pair["paths"]["evaluator"], state_root=pair["tmp"] / "state",
        work_root=pair["tmp"] / "work", run_root=pair["run_root"], archive_root=pair["archive_root"],
        protected_roots=pair["protected_roots"], dispatch_arm=dispatch, scorer=lambda *_args: 1.0,
        clock=lambda: 100.0, profile_id=admission_contract.PROFILE_600)
    assert outcome["status"] == "ARCHIVED_AND_SCORED"
    assert deadlines == [("codex_direct", 700.0), ("bananloop_full", 700.0)]
    daily = daily_budget.DailyBudgetLedger(daily_path)
    verified = daily.verify_pair_reservation(pair_id, profile_id=admission_contract.PROFILE_600,
                                     scoring_reserve_seconds=720)
    snapshot = daily.snapshot()
    daily.close()
    assert verified["present"] is True
    assert snapshot["used_seconds"] == 1981  # 1200 arms, 60 cleanup, 1 preparation and 720 scoring


def test_image_layer_audit_is_bound_and_transferred_from_fixture_before_preflight(tmp_path):
    from bananloop.evaluator_fixture import EvaluatorFixtureV1

    root = Path(__file__).resolve().parents[1]
    evidence_root = root / "benchmarks/autoresearchexam/public-evaluator-attestations"
    audit_raw = (evidence_root / "carps-public-image-layer-content-audit.json").read_bytes()
    comparison_raw = (evidence_root / "carps-public-image-comparison.json").read_bytes()
    build_raw = (evidence_root / "carps-public-image-rebuild-evidence.json").read_bytes()
    comparison = json.loads(comparison_raw)
    backend = {"public_dev_image_id": admission_contract.IMAGE_ID,
               "public_image_layer_audit_sha256": hashlib.sha256(audit_raw).hexdigest(),
               "public_image_layer_audit_status": json.loads(audit_raw)["status"],
               "public_image_layer_audit_review_required_count": json.loads(audit_raw)["summary"]["review_required_content_difference_count"]}
    bundle_stream = io.BytesIO()
    with zipfile.ZipFile(bundle_stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("are-public-carps-backend.json", json.dumps(backend).encode())
        archive.writestr("public-image-comparison.json", comparison_raw)
        archive.writestr("public-image-build-evidence.json", build_raw)
        archive.writestr("public-image-layer-content-audit.json.gz", gzip.compress(audit_raw, mtime=0))
    fixture = EvaluatorFixtureV1.model_validate({
        "evaluator_bundle_base64": base64.b64encode(bundle_stream.getvalue()).decode(),
        "entrypoint": ["python3", "{evaluator}/carps_runner.py"],
        "execution_backend_id": "are-carps-public-dev-v1",
        "tiers": [{"tier": "dev", "cases": [{"case_id": "test", "repetition": 1,
            "input_base64": base64.b64encode(b"{}").decode()}]}],
    })
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    runtime_path = tmp_path / "runtime.json"
    runtime_path.write_text(json.dumps({"fixture_path": str(fixture_path),
        "fixture_sha256": fixture.content_digest()}))

    evidence = pair_diagnostic_runner._read_bound_image_layer_audit(runtime_path)
    assert evidence["authority"] == "operator_generated_local_layer_inventory_not_publisher_authenticated"
    assert evidence["review_required_content_difference_count"] == 1
    assert evidence["audit_sha256"] == json.loads(audit_raw)["audit_sha256"]


@pytest.mark.parametrize("status", [
    "FAILED", "FAILED_TO_START", "FAILED_OUTPUT_LIMIT", "TIMED_OUT",
    "CANCELLED", "NOT_STARTED", "PRE_DISPATCH_REJECTED", "POST_DISPATCH_REJECTED",
    "OPTIMIZATION_FAILED", "CHAMPION_RECOVERY_FAILED", "unexpected-status",
])
def test_every_non_successful_terminal_direct_status_stops_before_full(status):
    result = pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
        "status": status, "public_dev_evaluation_status": "EVALUATED",
        "host_evaluator": {"status": "CLEAN", "evaluation_count": 3,
                           "failure_count": 0, "cleanup_status": "CLEAN"},
    })

    assert result["status"] == "POST_DISPATCH_REJECTED"
    assert result["direct_terminal_status"] == status


@pytest.mark.parametrize("result", [
    {"status": "COMPLETED", "public_dev_evaluation_status": "EVALUATED",
     "host_evaluator": {"status": "UNKNOWN", "evaluation_count": 1,
                        "failure_count": 0, "cleanup_status": "CLEAN"}},
    {"status": "COMPLETED", "public_dev_evaluation_status": "EVALUATED",
     "host_evaluator": {"status": "CLEAN", "evaluation_count": 1,
                        "failure_count": 0, "cleanup_status": "UNKNOWN"}},
    {"status": "COMPLETED", "public_dev_evaluation_status": "EVALUATED",
     "host_evaluator": {"status": "CLEAN", "evaluation_count": 0,
                        "failure_count": 0, "cleanup_status": "CLEAN"}},
])
def test_completed_direct_requires_clean_nonempty_evaluator_receipt(result):
    assert pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result)["status"] == "POST_DISPATCH_REJECTED"


@pytest.mark.parametrize("status", sorted(pair_diagnostic_runner.UNKNOWN))
def test_direct_unknown_status_remains_unknown(status):
    result = {"status": status, "usage": "UNKNOWN", "usage_unknown": True}

    assert pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result) == result


def test_pair_preflight_binds_full_exploration_python_check(prepared_pair, monkeypatch):
    from datetime import datetime, timezone

    from benchmarks.autonomous_v01 import single_full

    pair = prepared_pair
    audit_evidence = {"status": "COMPLETE_WITH_REVIEWABLE_DIFFERENCES",
                      "authority": "operator_generated_local_layer_inventory_not_publisher_authenticated",
                      "review_required_content_difference_count": 0,
                      "unclassified_content_difference_count": 0}
    monkeypatch.setattr(pair_diagnostic_runner, "_read_bound_image_layer_audit",
                        lambda _path: audit_evidence)
    manifest_path = pair["paths"]["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["full_single_manifest_sha256"] = "d" * 64
    manifest["runtime_descriptor_sha256"] = hashlib.sha256(
        pair["paths"]["runtime"].read_bytes()).hexdigest()
    manifest["evaluator_descriptor_sha256"] = hashlib.sha256(
        pair["paths"]["evaluator"].read_bytes()).hexdigest()
    manifest["manifest_sha256"] = canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"})
    manifest_path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    full_preflight_path = pair["tmp"] / "full-preflight.json"
    full_preflight_path.write_text(json.dumps({
        "status": "READY_SINGLE_FULL_DEV", "blockers": [],
        "manifest_sha256": manifest["full_single_manifest_sha256"],
        "task_id": manifest["task_id"],
        "candidate_source_sha": admission_contract.SOURCE_SHA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }))
    checkout = pair["tmp"] / "checkout"
    checkout.mkdir()
    binary = str(checkout / ".venv/bin/python")
    pinned_cli = str(checkout / "src/bananloop/cli.py")
    pinned_prefix = str(checkout / ".venv")
    calls = []

    def good_python(python_binary, candidate_checkout):
        calls.append((python_binary, candidate_checkout))
        return {"executable": python_binary, "pydantic": "test-version",
                "cli": pinned_cli, "python_prefix": pinned_prefix}

    monkeypatch.setattr(single_full, "_preflight_exploration_python", good_python)
    monkeypatch.setattr(pair_diagnostic_runner, "_require_clean_candidate_checkout", lambda *_args: None)
    output = pair["tmp"] / "ready-pair-preflight.json"
    result = pair_diagnostic_runner.create_pair_preflight(
        manifest_path=manifest_path, full_preflight_path=full_preflight_path,
        candidate_checkout=checkout, python_binary=binary, output_path=output,
        runtime_descriptor_path=pair["paths"]["runtime"])

    assert calls == [(binary, checkout)]
    assert result["exploration_python_preflight"] == {
        "status": "READY_NO_DISPATCH", "python_binary": binary,
        "python_prefix": pinned_prefix, "pydantic_version": "test-version",
        "pinned_cli_path": pinned_cli,
    }
    assert result["image_layer_content_audit"] == audit_evidence
    assert json.loads(output.read_text())["image_layer_content_audit"] == audit_evidence
    assert output.is_file()

    output = pair["tmp"] / "blocked-pair-preflight.json"
    monkeypatch.setattr(single_full, "_preflight_exploration_python",
                        lambda *_args: (_ for _ in ()).throw(
                            single_full.SingleFullAdmissionError("foreign checkout")))
    monkeypatch.setattr(pair_diagnostic_runner, "_require_clean_candidate_checkout", lambda *_args: None)
    with pytest.raises(PairLaunchError, match="Python preflight blocked pair"):
        pair_diagnostic_runner.create_pair_preflight(
            manifest_path=manifest_path, full_preflight_path=full_preflight_path,
            candidate_checkout=checkout, python_binary=binary, output_path=output,
            runtime_descriptor_path=pair["paths"]["runtime"])
    assert not output.exists()


def test_pair_preflight_stops_before_python_when_content_composition_is_unproven(prepared_pair, monkeypatch):
    from datetime import datetime, timezone
    from benchmarks.autonomous_v01 import single_full

    pair = prepared_pair
    manifest_path = pair["paths"]["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["full_single_manifest_sha256"] = "d" * 64
    manifest["runtime_descriptor_sha256"] = hashlib.sha256(pair["paths"]["runtime"].read_bytes()).hexdigest()
    manifest["evaluator_descriptor_sha256"] = hashlib.sha256(pair["paths"]["evaluator"].read_bytes()).hexdigest()
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    manifest_path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    full_path = pair["tmp"] / "full-preflight.json"
    full_path.write_text(json.dumps({"status": "READY_SINGLE_FULL_DEV", "blockers": [],
        "manifest_sha256": manifest["full_single_manifest_sha256"], "task_id": manifest["task_id"],
        "candidate_source_sha": admission_contract.SOURCE_SHA,
        "generated_at": datetime.now(timezone.utc).isoformat()}))
    checkout = pair["tmp"] / "checkout"
    checkout.mkdir()
    output = pair["tmp"] / "unproven-composition.json"
    monkeypatch.setattr(pair_diagnostic_runner, "_read_bound_image_layer_audit",
                        lambda _path: {"review_required_content_difference_count": 3,
                                       "unclassified_content_difference_count": 0})
    monkeypatch.setattr(single_full, "_preflight_exploration_python",
                        lambda *_args: pytest.fail("Python/Direct gate must not run before image composition is proven"))
    with pytest.raises(PairLaunchError, match="3 layer content differences remain review-required"):
        pair_diagnostic_runner.create_pair_preflight(manifest_path=manifest_path,
            full_preflight_path=full_path, candidate_checkout=checkout,
            python_binary="/unused/python", output_path=output,
            runtime_descriptor_path=pair["paths"]["runtime"])
    assert not output.exists()


def test_offline_pair_preflight_records_exact_aux_cache_review(prepared_pair, monkeypatch):
    import base64
    import gzip
    import io
    import zipfile
    from datetime import datetime, timezone

    from bananloop.evaluator_fixture import EvaluatorFixtureV1
    from benchmarks.autonomous_v01 import single_full

    pair = prepared_pair
    evidence_root = Path(__file__).resolve().parents[1] / "benchmarks/autoresearchexam/public-evaluator-attestations"
    audit_raw = (evidence_root / "carps-public-image-layer-content-audit.json").read_bytes()
    comparison_raw = (evidence_root / "carps-public-image-comparison.json").read_bytes()
    build_raw = (evidence_root / "carps-public-image-rebuild-evidence.json").read_bytes()
    audit_value = json.loads(audit_raw)
    compressed_audit = gzip.compress(audit_raw, compresslevel=9, mtime=0)
    backend = {"public_dev_image_id": admission_contract.IMAGE_ID,
        "public_image_layer_audit_sha256": hashlib.sha256(audit_raw).hexdigest(),
        "public_image_layer_audit_status": audit_value["status"],
        "public_image_layer_audit_review_required_count": audit_value["summary"]["review_required_content_difference_count"]}
    bundle_stream = io.BytesIO()
    with zipfile.ZipFile(bundle_stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("public-image-layer-content-audit.json.gz", compressed_audit)
        archive.writestr("public-image-comparison.json", comparison_raw)
        archive.writestr("public-image-build-evidence.json", build_raw)
        archive.writestr("are-public-carps-backend.json", json.dumps(backend, sort_keys=True))
    bundle = bundle_stream.getvalue()
    encode = lambda raw: base64.b64encode(raw).decode("ascii")
    fixture = EvaluatorFixtureV1.model_validate({
        "schema_version": 1,
        "evaluator_bundle_base64": encode(bundle),
        "execution_backend_id": "bananloop-public-are-carps-v1",
        "entrypoint": ["python3", "{evaluator}/carps_runner.py"],
        "tiers": [
            {"tier": "dev", "cases": [{"case_id": "public-dev", "repetition": 1,
                                           "input_base64": encode(b"{}")} ]},
            {"tier": "validation", "cases": [{"case_id": "public-validation", "repetition": 1,
                                                  "input_base64": encode(b"{}")} ]},
        ],
    })
    fixture_path = pair["tmp"] / "real-image-audit-fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    runtime = {"task_id": admission_contract.TASK_ID, "fixture_path": str(fixture_path),
               "fixture_sha256": fixture.content_digest()}
    runtime_path = pair["paths"]["runtime"]
    runtime_path.write_text(json.dumps(runtime, sort_keys=True, separators=(",", ":")) + "\n")
    manifest_path = pair["paths"]["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["runtime_descriptor_sha256"] = hashlib.sha256(runtime_path.read_bytes()).hexdigest()
    manifest["evaluator_descriptor_sha256"] = hashlib.sha256(
        pair["paths"]["evaluator"].read_bytes()).hexdigest()
    manifest["full_single_manifest_sha256"] = "d" * 64
    manifest["manifest_sha256"] = canonical_sha({key: value for key, value in manifest.items()
                                                   if key != "manifest_sha256"})
    manifest_path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    full_path = pair["tmp"] / "full-preflight-real-audit.json"
    full_path.write_text(json.dumps({"status": "READY_SINGLE_FULL_DEV", "blockers": [],
        "manifest_sha256": manifest["full_single_manifest_sha256"], "task_id": manifest["task_id"],
        "candidate_source_sha": admission_contract.SOURCE_SHA,
        "generated_at": datetime.now(timezone.utc).isoformat()}))
    checkout = pair["tmp"] / "checkout-real-audit"
    from bananloop.local_content_review import CARPS_REVIEW_PATH
    review_path = checkout / CARPS_REVIEW_PATH
    review_path.parent.mkdir(parents=True)
    review_path.write_bytes((Path(__file__).parents[1] / CARPS_REVIEW_PATH).read_bytes())
    monkeypatch.setattr(single_full, "_preflight_exploration_python",
        lambda python, _checkout: {"executable": python, "pydantic": "offline-test",
                                   "cli": str(checkout / "src/bananloop/cli.py"),
                                   "python_prefix": str(checkout / ".venv")})
    monkeypatch.setattr(pair_diagnostic_runner, "_require_clean_candidate_checkout", lambda *_args: None)
    output = pair["tmp"] / "reviewed-image-preflight.json"
    result = pair_diagnostic_runner.create_pair_preflight(
        manifest_path=manifest_path, full_preflight_path=full_path, candidate_checkout=checkout,
        python_binary="/offline/python", output_path=output, runtime_descriptor_path=runtime_path)
    assert result["status"] == "READY"
    review = result["image_layer_content_audit"]
    assert review["review_required_content_difference_count"] == 1
    assert review["local_aux_cache_review"] == "REVIEWED_GLIBC_236_AMD64_PADDING"
    material = review["aux_cache_review_material"]
    assert material["authority"] == "operator_generated_local_content_review_not_publisher_authenticated"
    assert material["audit_sha256"] == review["audit_sha256"]
    assert material["path"] == "var/cache/ldconfig/aux-cache"
    assert material["padding_changed_record_count"] == 89
    assert len(material["padding_records"]) == 89
    assert len(material["review_material_sha256"]) == 64
    binding = pair_diagnostic_runner._pair_review_binding(result, output.read_bytes())
    assert binding["review_material_sha256"] == material["review_material_sha256"]
    assert binding["pair_preflight_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    changed = json.loads(output.read_text())
    changed["image_layer_content_audit"]["aux_cache_review_material"]["padding_records"][0]["clean_hex"] = "deadbeef"
    with pytest.raises(PairLaunchError, match="digest or authority"):
        pair_diagnostic_runner._pair_review_binding(
            changed, json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
    assert review["reviewer_decision"] == "NOT_MADE_BY_PAIR_PREFLIGHT"
    changes = audit_value["effective_rootfs_comparison"]["structured_field_differences"]
    aux = next(x["field_diff"] for x in changes if x["path"] == "var/cache/ldconfig/aux-cache")
    aux["implementation_padding_changed_records"][0]["clean_hex"] = "deadbeef"
    assert not pair_diagnostic_runner._reviewed_aux_cache(audit_value)
    audit_value["audit_sha256"] = canonical_sha({k: v for k, v in audit_value.items() if k != "audit_sha256"})
    assert not pair_diagnostic_runner._reviewed_aux_cache(audit_value)


@pytest.mark.parametrize("status", sorted(pair_diagnostic_runner.NONTERMINAL))
def test_direct_nonterminal_status_is_preserved_as_unknown(status):
    result = pair_diagnostic_runner._require_graded_direct_evaluator_receipt({"status": status})

    assert result["status"] == "INTERRUPTED_UNKNOWN"


def test_direct_failed_usage_limit_stops_pair_before_full_dispatch(prepared_pair):
    pair = prepared_pair
    calls = []

    def dispatch(task, system, root, deadline, usage):
        calls.append(system)
        if system == "codex_direct":
            return pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
                "status": "FAILED", "failure_reason": "provider_usage_limit",
                "usage": None, "usage_unknown": True,
            })
        raise AssertionError("Full must not dispatch after Direct FAILED")

    outcome = _call(pair, dispatch, lambda *_args: None)

    assert calls == ["codex_direct"]
    assert outcome["status"] == "STOPPED_AFTER_REJECTION"
    direct = json.loads((pair["run_root"] / admission_contract.ARM_IDS[0] / "result.json").read_text())
    assert direct["result"]["failure_reason"] == "DIRECT_NOT_SUCCESSFULLY_COMPLETED"
    full = json.loads((pair["run_root"] / admission_contract.ARM_IDS[1] / "result.json").read_text())
    assert full["result"]["status"] == "NOT_DISPATCHED_AFTER_PAIR_ABORT"


def test_full_dispatch_receipt_result_is_unwrapped_before_pair_terminal_classification():
    # The real Full path returns a dispatch receipt containing launch_full_arm's
    # report wrapper, whose arm result is nested at report["result"].
    receipt = {
        "schema": "bananloop-single-full-dispatch-receipt-v1",
        "cleanup_status": "CLEANED",
        "result": {
            "schema": "bananloop-full-arm-launch-report-v1",
            "worker": {"status": "COMPLETED"},
            "result": {
                "status": "CHAMPION_RECOVERY_FAILED",
                "usage_unknown": True,
                "final_artifact": {"status": "CAPTURED"},
            },
        },
    }

    arm_result = pair_diagnostic_runner._full_arm_result_from_dispatch_receipt(receipt)
    assert arm_result["status"] == "CHAMPION_RECOVERY_FAILED"
    assert arm_result["usage_unknown"] is True
    assert arm_result["final_artifact"]["status"] == "CAPTURED"


@pytest.mark.parametrize("value", [None, {}, {"result": None}])
def test_full_dispatch_receipt_without_arm_result_is_empty(value):
    assert pair_diagnostic_runner._full_arm_result_from_dispatch_receipt(value) == {}


def test_known_candidate_timeout_is_terminal_rejection_before_full():
    result = pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
        "status": "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT",
        "public_dev_evaluation_status": "FAILED",
        "host_evaluator": {"status": "FAILED",
                           "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                           "worker_cleanup_status": "CLEAN",
                           "cleanup_status": "RETAINED",
                           "failure_receipt_sha256": "a" * 64,
                           "last_candidate_sha256": "b" * 64},
        "final_artifact": {"status": "CAPTURED", "entrypoint_sha256": "b" * 64},
    })

    assert result["status"] == "POST_DISPATCH_REJECTED"
    assert result["failure_reason"] == "DIRECT_PUBLIC_DEV_CANDIDATE_TIMEOUT"


def test_known_candidate_timeout_without_bound_receipt_stays_ungraded():
    result = pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
        "status": "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT",
        "public_dev_evaluation_status": "FAILED",
        "host_evaluator": {"status": "FAILED",
                           "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                           "worker_cleanup_status": "CLEAN", "cleanup_status": "RETAINED",
                           "failure_receipt_sha256": "a" * 64,
                           "last_candidate_sha256": "b" * 64},
        "final_artifact": {"status": "CAPTURED", "entrypoint_sha256": "c" * 64},
    })

    assert result["status"] == "INTERRUPTED_UNKNOWN"
    assert result["failure_reason"] == "DIRECT_CANDIDATE_TIMEOUT_RECEIPT_UNVERIFIED"


def test_candidate_timeout_with_unverified_worker_cleanup_is_not_downgraded():
    result = pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
        "status": "INTERRUPTED_UNKNOWN", "public_dev_evaluation_status": "UNKNOWN",
        "host_evaluator": {"status": "UNKNOWN",
                           "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                           "worker_cleanup_status": "UNKNOWN"},
    })

    assert result["status"] == "INTERRUPTED_UNKNOWN"


def test_ungraded_direct_rejection_stops_before_full_dispatch(prepared_pair):
    pair = prepared_pair
    calls = []

    def dispatch(task, system, root, deadline, usage):
        calls.append(system)
        if system == "codex_direct":
            return pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
                "status": "COMPLETED", "public_dev_evaluation_status": "NOT_EVALUATED",
                "host_evaluator": {"status": "CLEAN", "evaluation_count": 0},
                "usage": {"input_tokens": 1, "output_tokens": 1},
            })
        raise AssertionError("Full must not dispatch after ungraded Direct completion")

    outcome = _call(pair, dispatch, lambda *_args: None)

    assert calls == ["codex_direct"]
    assert outcome["status"] == "STOPPED_AFTER_REJECTION"
    full = json.loads((pair["run_root"] / admission_contract.ARM_IDS[1] / "result.json").read_text())
    assert full["result"]["status"] == "NOT_DISPATCHED_AFTER_PAIR_ABORT"


def test_bound_candidate_timeout_stops_pair_before_full_dispatch(prepared_pair):
    pair = prepared_pair
    calls = []

    def dispatch(task, system, root, deadline, usage):
        calls.append(system)
        if system == "codex_direct":
            return pair_diagnostic_runner._require_graded_direct_evaluator_receipt({
                "status": "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT",
                "public_dev_evaluation_status": "FAILED",
                "host_evaluator": {"status": "FAILED",
                                   "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                                   "worker_cleanup_status": "CLEAN",
                                   "cleanup_status": "RETAINED",
                                   "failure_receipt_sha256": "a" * 64,
                                   "last_candidate_sha256": "b" * 64},
                "final_artifact": {"status": "CAPTURED",
                                   "entrypoint_sha256": "b" * 64},
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "usage_unknown": False,
            })
        raise AssertionError("Full must not dispatch after a verified Direct timeout")

    outcome = _call(pair, dispatch, lambda *_args: None)

    assert calls == ["codex_direct"]
    assert outcome["status"] == "STOPPED_AFTER_REJECTION"
    direct = json.loads((pair["run_root"] / admission_contract.ARM_IDS[0] / "result.json").read_text())
    assert direct["result"]["failure_reason"] == "DIRECT_PUBLIC_DEV_CANDIDATE_TIMEOUT"
    full = json.loads((pair["run_root"] / admission_contract.ARM_IDS[1] / "result.json").read_text())
    assert full["result"]["status"] == "NOT_DISPATCHED_AFTER_PAIR_ABORT"


@pytest.fixture
def prepared_pair(tmp_path, monkeypatch):
    ledger = tmp_path / "ledger"
    monkeypatch.setattr(admission_contract, "GLOBAL_LEDGER", ledger)
    ledger.mkdir()
    task_id = admission_contract.TASK_ID
    arms = [{"arm_id": f"{task_id}--codex_direct", "system": "codex_direct"},
            {"arm_id": f"{task_id}--bananloop_full", "system": "bananloop_full"}]
    manifest = {"schema": admission_contract.MANIFEST_SCHEMA, "task_id": task_id,
        "candidate_source_sha": admission_contract.SOURCE_SHA, "model": "gpt-6-luna",
        "reasoning": "medium", "seconds_per_arm": 3600, "capacity": 1,
        "stop_on_unknown": True, "arms": arms,
        "arm_ids": [arm["arm_id"] for arm in arms],
        "task_sha256": admission_contract.TASK_SHA256, "image": admission_contract.IMAGE,
        "image_id": admission_contract.IMAGE_ID, "fixture_sha256": "a" * 64,
        "task": {"task_id": task_id, "adapter": {"candidate_path": "select_subset.py"}}}
    manifest["manifest_sha256"] = canonical_sha(manifest)
    paths = {name: tmp_path / f"{name}.json" for name in
             ("manifest", "preflight", "runtime", "evaluator")}
    def write(path, value):
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()
    manifest_file_sha = write(paths["manifest"], manifest)
    preflight_sha = write(paths["preflight"], {"schema": admission_contract.PREFLIGHT_SCHEMA,
        "status": "READY", "manifest_sha256": manifest_file_sha})
    runtime_sha = write(paths["runtime"], {"task_id": task_id, "fixture_sha256": "a" * 64})
    evaluator_sha = write(paths["evaluator"], {"task_id": task_id, "fixture_sha256": "a" * 64})
    claim_path = ledger / "single-carps-pair.json"
    approved_roots = {"state": str(tmp_path / "state"), "output": str(tmp_path / "run"),
        "work": str(tmp_path / "work"), "archive": str(tmp_path / "archive"),
        "parent": str(tmp_path / "historical"), "old_supplemental": [str(tmp_path / "old")]}
    claim = {"schema": "bananloop-autonomous-v01-carps-pair-claim-v1",
        "grant_sha256": "b" * 64, "authorization_task_id": "task_test_pair",
        "dispatch_id": "ctx_test_pair", "manifest_sha256": manifest_file_sha,
        "preflight_sha256": preflight_sha, "runtime_descriptor_sha256": runtime_sha,
        "evaluator_descriptor_sha256": evaluator_sha, "reconciliation_sha256": "c" * 64,
        "roots": approved_roots}
    write(claim_path, claim)
    recovery_claim_path = ledger / "carps-reconciled-pair-claim.json"
    recovery_claim = {"schema": "bananloop-autonomous-v01-carps-reconciled-pair-claim-v1",
        "state": "ONE_USE_RECOVERY_AVAILABLE", "authorization_task_id": "task_test_pair",
        "dispatch_id": "ctx_test_pair", "reconciliation_sha256": "c" * 64,
        "allowed_exploration_attempts": 1}
    write(recovery_claim_path, recovery_claim)
    consumed = {"schema": "bananloop-autonomous-v01-carps-reconciled-pair-claim-consumption-v1",
        "state": "CONSUMED_NO_REPLAY", "pair_claim_sha256": hashlib.sha256(claim_path.read_bytes()).hexdigest(),
        "claim_sha256": hashlib.sha256(recovery_claim_path.read_bytes()).hexdigest(),
        "reconciliation_sha256": "c" * 64}
    write(ledger / "carps-reconciled-pair-claim-consumed.json", consumed)
    pair_admission = {"status": "PAIR_ADMITTED_ONCE", "claim_path": str(claim_path),
        "grant_sha256": "b" * 64, "authorization_task_id": "task_test_pair", "dispatch_id": "ctx_test_pair",
        "roots": approved_roots}
    protected = tmp_path / "historical-unknown.json"
    protected.write_text('{"status":"STOPPED_UNKNOWN"}\n')
    historical_root, old_root = tmp_path / "historical", tmp_path / "old"
    historical_root.mkdir(); old_root.mkdir()
    (historical_root / "parent-state.json").write_text('{"status":"STOPPED_UNKNOWN"}\n')
    return {"tmp": tmp_path, "paths": paths, "manifest": manifest,
        "claim_path": claim_path, "admission": pair_admission,
        "protected": protected, "protected_sha": hashlib.sha256(protected.read_bytes()).hexdigest(),
        "protected_roots": [historical_root, old_root],
        "run_root": tmp_path / "run", "archive_root": tmp_path / "archive"}


def _call(pair, dispatch, scorer, **overrides):
    args = {"admission": pair["admission"], "claim_path": pair["claim_path"],
        "manifest_path": pair["paths"]["manifest"], "preflight_path": pair["paths"]["preflight"],
        "runtime_descriptor_path": pair["paths"]["runtime"],
        "evaluator_descriptor_path": pair["paths"]["evaluator"],
        "state_root": pair["tmp"] / "state", "work_root": pair["tmp"] / "work",
        "protected_roots": pair["protected_roots"],
        "run_root": pair["run_root"], "archive_root": pair["archive_root"],
        "dispatch_arm": dispatch, "scorer": scorer, "clock": lambda: 100.0,
        "protected_receipts": {pair["protected"]: pair["protected_sha"]}}
    args.update(overrides)
    return run_admitted_pair(**args)


def test_offline_dispatch_pair_is_serial_and_freezes_both_before_scoring(prepared_pair):
    pair = prepared_pair
    calls = []
    def dispatch(task, system, root, deadline, usage):
        calls.append(system)
        assert deadline == 3700.0
        (root / "final-artifacts").mkdir()
        payload = f"{system}-candidate".encode()
        (root / "final-artifacts" / "select_subset.py").write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        usage.record(f"{task['task_id']}--{system}", "fake-provider",
                     {"model_calls": 1, "usage": {"input_tokens": 11, "output_tokens": 7}})
        return {"status": "COMPLETED", "usage": {"input_tokens": 11, "output_tokens": 7},
            "final_artifact": {"status": "CAPTURED", "entrypoint": "select_subset.py",
                "entrypoint_sha256": digest, "files": [{"path": "select_subset.py",
                    "sha256": digest, "size_bytes": len(payload)}]}}
    scored = []
    def scorer(task_id, files):
        assert (pair["archive_root"] / "SHA256SUMS.json").is_file()
        for system in ("codex_direct", "bananloop_full"):
            path = pair["archive_root"] / f"{task_id}--{system}" / "final-artifacts" / "select_subset.py"
            assert path.is_file() and path.stat().st_mode & 0o222 == 0
        scored.append((task_id, dict(files)))
        return 0.75
    outcome = _call(pair, dispatch, scorer)
    assert calls == ["codex_direct", "bananloop_full"]
    assert outcome["status"] == "ARCHIVED_AND_SCORED"
    assert len(scored) == 2
    assert (pair["archive_root"] / admission_contract.ARM_IDS[0] / "result.json").is_file()
    assert (pair["archive_root"] / admission_contract.ARM_IDS[1] / "usage-summary.json").is_file()
    assert hashlib.sha256(pair["protected"].read_bytes()).hexdigest() == pair["protected_sha"]
    with pytest.raises(PairLaunchError, match="roots|claim|consumed"):
        _call(pair, dispatch, scorer, run_root=pair["tmp"] / "replay-run",
              archive_root=pair["tmp"] / "replay-archive")


def test_first_arm_unknown_stops_before_full_approval_or_dispatch(prepared_pair):
    pair = prepared_pair
    calls, scores = [], []
    def dispatch(task, system, root, deadline, usage):
        calls.append(system)
        return {"status": "INTERRUPTED_UNKNOWN", "usage": "UNKNOWN", "usage_unknown": True}
    outcome = _call(pair, dispatch, lambda *args: scores.append(args))
    assert calls == ["codex_direct"]
    assert scores == []
    assert outcome["status"] == "STOPPED_UNKNOWN"
    second = json.loads((pair["run_root"] / admission_contract.ARM_IDS[1] / "result.json").read_text())
    assert second["result"]["status"] == "NOT_DISPATCHED_AFTER_UNKNOWN"
    assert not pair["archive_root"].exists()


def test_full_unknown_has_no_comparative_scoring(prepared_pair):
    pair = prepared_pair
    calls, scores = [], []
    def dispatch(task, system, root, deadline, usage):
        calls.append(system)
        if system == "bananloop_full":
            return {"status": "UNKNOWN", "usage": "UNKNOWN", "usage_unknown": True}
        (root / "final-artifacts").mkdir()
        data = b"candidate"
        (root / "final-artifacts" / "select_subset.py").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        usage.record("direct", "fake", {"usage": {"input_tokens": 1, "output_tokens": 2}})
        return {"status": "COMPLETED", "usage": {"input_tokens": 1, "output_tokens": 2},
            "final_artifact": {"status": "CAPTURED", "entrypoint": "select_subset.py",
                "entrypoint_sha256": digest, "files": [{"path": "select_subset.py",
                    "sha256": digest, "size_bytes": len(data)}]}}
    outcome = _call(pair, dispatch, lambda *args: scores.append(args))
    assert calls == ["codex_direct", "bananloop_full"]
    assert scores == [] and outcome["status"] == "STOPPED_UNKNOWN"


def test_manifest_pin_mutation_and_unknown_usage_do_not_score(prepared_pair):
    pair = prepared_pair
    manifest = pair["manifest"]
    manifest["fixture_sha256"] = "c" * 64
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    pair["paths"]["manifest"].write_text(json.dumps(manifest))
    calls, scores = [], []
    with pytest.raises(PairLaunchError, match="claim|changed"):
        _call(pair, lambda *args: calls.append(args), lambda *args: scores.append(args))
    assert calls == scores == []


def test_offline_cli_dispatch_uses_pair_launcher_and_fake_provider(prepared_pair):
    pair = prepared_pair
    admission_path = pair["tmp"] / "offline-admission.json"
    admission_path.write_text(json.dumps(pair["admission"], sort_keys=True))
    paths = pair["paths"]
    command = [sys.executable, "-m", "benchmarks.autonomous_v01.pair_diagnostic_runner", "run",
        "--manifest", str(paths["manifest"]), "--preflight", str(paths["preflight"]),
        "--runtime-descriptor", str(paths["runtime"]), "--evaluator-descriptor", str(paths["evaluator"]),
        "--state-root", str(pair["tmp"] / "state"), "--work-root", str(pair["tmp"] / "work"),
        "--output-root", str(pair["run_root"]), "--archive-root", str(pair["archive_root"]),
        "--offline-fake", "--offline-test-ledger", str(pair["claim_path"].parent),
        "--offline-admission", str(admission_path)]
    env = dict(os.environ)
    env["PYTHONPATH"] = "src:." + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], env=env,
                          capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["status"] == "ARCHIVED_AND_SCORED"
    assert result["scores"]["arms"]["codex_direct"]["status"] == "SCORED"
    assert result["scores"]["arms"]["bananloop_full"]["status"] == "SCORED"


def test_offline_cli_unknown_consumes_pair_and_stops_before_full(prepared_pair):
    pair = prepared_pair
    admission_path = pair["tmp"] / "offline-admission.json"
    admission_path.write_text(json.dumps(pair["admission"], sort_keys=True))
    paths = pair["paths"]
    command = [sys.executable, "-m", "benchmarks.autonomous_v01.pair_diagnostic_runner", "run",
        "--manifest", str(paths["manifest"]), "--preflight", str(paths["preflight"]),
        "--runtime-descriptor", str(paths["runtime"]), "--evaluator-descriptor", str(paths["evaluator"]),
        "--state-root", str(pair["tmp"] / "state"), "--work-root", str(pair["tmp"] / "work"),
        "--output-root", str(pair["run_root"]), "--archive-root", str(pair["archive_root"]),
        "--offline-fake", "--offline-unknown-on", "codex_direct",
        "--offline-test-ledger", str(pair["claim_path"].parent),
        "--offline-admission", str(admission_path)]
    env = dict(os.environ)
    env["PYTHONPATH"] = "src:." + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], env=env,
                          capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 2, proc.stderr
    result = json.loads(proc.stdout)
    assert result["status"] == "STOPPED_UNKNOWN"
    assert not pair["archive_root"].exists()
    second = json.loads((pair["run_root"] / admission_contract.ARM_IDS[1] / "result.json").read_text())
    assert second["result"]["status"] == "NOT_DISPATCHED_AFTER_UNKNOWN"
    assert not any((pair["run_root"] / "codex_direct").glob("**/*"))


def test_carps_review_checkout_requires_exact_clean_manifest_pin(tmp_path):
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "reviewed checkout")
    head = git("rev-parse", "HEAD")
    pair_diagnostic_runner._require_clean_candidate_checkout(tmp_path, head)
    admission_contract._source_exact(tmp_path, head)
    for pin in ("0" * 40, head):
        if pin == head:
            (tmp_path / "untracked").write_text("unexpected")
        with pytest.raises(PairLaunchError):
            pair_diagnostic_runner._require_clean_candidate_checkout(tmp_path, pin)
        with pytest.raises(admission_contract.PairAdmissionError):
            admission_contract._source_exact(tmp_path, pin)


def test_saved_exploration_usage_cannot_turn_a_launcher_crash_into_a_rejection():
    from benchmarks.autonomous_v01 import single_full
    classify = pair_diagnostic_runner._full_failure_is_unknown
    rejection = single_full.SingleFullAdmissionError("protocol rejected")
    record = {"report": {"status": "PROTOCOL_REJECTED",
                         "usage": {"input_tokens": 61784, "output_tokens": 1994}}}
    assert not classify(rejection, record, dispatched=True)
    assert classify(RuntimeError("launcher crashed"), record, dispatched=True)
    assert classify(rejection, {"report": {"status": "UNKNOWN"}}, dispatched=True)
    assert classify(rejection, None, dispatched=True)
    assert not classify(rejection, None, dispatched=False)


def test_completed_clean_direct_with_frozen_unevaluated_candidate_can_be_scored_later():
    result = {
        'status': 'COMPLETED', 'public_dev_evaluation_status': 'NOT_EVALUATED',
        'host_evaluator': {'status': 'CLEAN', 'cleanup_status': 'CLEAN',
                           'evaluation_count': 0, 'failure_count': 0},
        'final_artifact': {'status': 'CAPTURED', 'entrypoint_sha256': 'a' * 64},
    }
    assert pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result) == result
    result['host_evaluator']['cleanup_status'] = 'UNKNOWN'
    assert pair_diagnostic_runner._require_graded_direct_evaluator_receipt(result)['status'] == 'POST_DISPATCH_REJECTED'
