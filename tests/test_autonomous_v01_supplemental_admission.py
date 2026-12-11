import hashlib
import json
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import supplemental_admission as admission
from benchmarks.autonomous_v01.runner import canonical_sha


@pytest.fixture
def material(tmp_path, monkeypatch):
    task = {
        "task_id": admission.TASK_ID,
        "task_sha256": "a" * 64,
        "public_dev_image": "pinned:image",
        "public_dev_image_id": "sha256:" + "b" * 64,
        "resources": {"cpus": 8, "memory_mb": 14336, "gpus": 0, "storage_mb": 153600},
    }
    manifest = {
        "schema": "test", "kind": "ARE_PREPARATION_ONLY", "candidate_source_sha": "c" * 40,
        "model": "gpt-6-luna", "reasoning": "medium", "seconds_per_arm": 3600,
        "call_limit_policy": "OBSERVE_ONLY",
        "dispatch_plan": {"batches": [{"batch_index": 4, "arm_ids": [admission.ARM_ID]}]},
        "tasks": [{"task": task, "arms": [{"system": "bananloop_full",
          "deadline_seconds": 3600, "usage_policy": "OBSERVE_ONLY"}]}],
    }
    manifest["manifest_sha256"] = canonical_sha(manifest)
    monkeypatch.setattr(admission, "MANIFEST_SHA256", manifest["manifest_sha256"])
    monkeypatch.setattr(admission, "CANDIDATE_SOURCE_SHA", "c" * 40)
    monkeypatch.setattr(admission, "TASK_SHA256", "a" * 64)
    monkeypatch.setattr(admission, "IMAGE", "pinned:image")
    monkeypatch.setattr(admission, "IMAGE_ID", "sha256:" + "b" * 64)
    monkeypatch.setattr(admission, "RESOURCES", task["resources"])
    monkeypatch.setattr(admission, "PRIOR_AUTH_SHA256", "d" * 64)
    monkeypatch.setattr(admission, "CURRENT_RUNNER_SHA", "e" * 40)
    monkeypatch.setattr(admission, "OLD_RUNNER_SHA", "f" * 40)
    monkeypatch.setattr(admission, "PRIOR_AUTH_TASK", "task-auth")
    monkeypatch.setattr(admission, "PRIOR_AUTH_DISPATCH", "dispatch-auth")
    auth = {"provenance": {"original_authorization_task_id": "task-auth",
            "original_dispatch_id": "dispatch-auth"},
            "scope": {"manifest_sha256": manifest["manifest_sha256"],
             "candidate_source_sha": "c" * 40, "model": "gpt-6-luna", "reasoning": "medium",
             "seconds_per_arm": 3600, "capacity": 1, "stop_on_unknown": True,
             "usage_policy": "OBSERVE_ONLY", "approved_arm_ids": [admission.ARM_ID]}}
    auth_path = tmp_path / "authorization.json"
    auth_path.write_text(json.dumps(auth), encoding="utf-8")
    monkeypatch.setattr(admission, "PRIOR_AUTH_SHA256", hashlib.sha256(auth_path.read_bytes()).hexdigest())
    request_path = tmp_path / "authorization-request.json"
    request_path.write_text("{}", encoding="utf-8")
    runtime = tmp_path / "runtime.json"
    fixture_file = tmp_path / "fixture.json"
    contract_file = tmp_path / "contract.json"
    source_contract_file = tmp_path / "source-contract.json"
    source_task = tmp_path / "source-task"
    overlay = tmp_path / "overlay"
    for path in (fixture_file, contract_file, source_contract_file):
        path.write_text(path.name, encoding="utf-8")
    for folder in (source_task, overlay):
        folder.mkdir()
        (folder / "task.toml").write_text(folder.name, encoding="utf-8")
    task_sha = hashlib.sha256((source_task / "task.toml").read_bytes()).hexdigest()
    task["task_sha256"] = task_sha
    monkeypatch.setattr(admission, "TASK_SHA256", task_sha)
    manifest["manifest_sha256"] = canonical_sha(
        {k: v for k, v in manifest.items() if k != "manifest_sha256"})
    monkeypatch.setattr(admission, "MANIFEST_SHA256", manifest["manifest_sha256"])
    auth["scope"]["manifest_sha256"] = manifest["manifest_sha256"]
    auth_path.write_text(json.dumps(auth), encoding="utf-8")
    monkeypatch.setattr(admission, "PRIOR_AUTH_SHA256", hashlib.sha256(auth_path.read_bytes()).hexdigest())
    runtime_payload = {"task_id": admission.TASK_ID, "task_sha256": task_sha,
        "public_dev_image_id": "sha256:" + "b" * 64,
        "fixture_path": str(fixture_file), "fixture_sha256": hashlib.sha256(fixture_file.read_bytes()).hexdigest(),
        "mcp_contract_path": str(contract_file),
        "mcp_contract_file_sha256": hashlib.sha256(contract_file.read_bytes()).hexdigest(),
        "source_mcp_contract_path": str(source_contract_file),
        "source_mcp_contract_file_sha256": hashlib.sha256(source_contract_file.read_bytes()).hexdigest(),
        "source_task_root": str(source_task), "overlay_path": str(overlay),
        "overlay_task_sha256": hashlib.sha256((overlay / "task.toml").read_bytes()).hexdigest()}
    runtime.write_text(json.dumps(runtime_payload), encoding="utf-8")
    catalogue = tmp_path / "catalogue.json"
    catalogue.write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
    preflight = tmp_path / "preflight.json"
    preflight.write_text(json.dumps({"manifest_sha256": manifest["manifest_sha256"],
      "candidate_source_sha": "c" * 40, "status": "READY_FOR_INDEPENDENT_REVIEW", "blockers": [],
      "live_models_started": False, "harbor_started": False,
      "observed_image_id": "sha256:" + "b" * 64, "resources": task["resources"]}), encoding="utf-8")
    original = [tmp_path / "original" / name for name in ("results", "archive", "state")]
    namespace = tmp_path / "supplement" / "labelrisk-full"
    pins = dict(admission.EVALUATOR_FILE_SHA256)
    kwargs = dict(manifest=manifest, namespace=namespace, original_roots=original,
        prior_authorization_path=auth_path, prior_authorization_request_path=request_path,
        runtime_descriptor_path=runtime, task_catalogue_path=catalogue,
        fresh_preflight_path=preflight, trusted_runner_sha="e" * 40,
        evaluator_pins=pins, runtime_tree_sha256="9" * 64,
        created_at_utc="2026-12-11T00:00:00Z")
    return kwargs


def test_creates_isolated_non_executable_single_arm_plan(material):
    plan = admission.create_review_plan(**material)
    assert plan["status"] == "PREPARED_FOR_INDEPENDENT_REVIEW_NOT_EXECUTABLE"
    assert plan["scope"]["arm_ids"] == [admission.ARM_ID]
    assert plan["scope"]["pair_comparability"] == "NOT_ESTABLISHED"
    assert plan["scope"]["scoring"] == "PROHIBITED"
    assert plan["guardrails"]["launch_enabled"] is False
    assert plan["guardrails"]["candidate_has_docker_socket"] is False
    assert not material["namespace"].exists()


@pytest.mark.parametrize("mutate,match", [
    (lambda x: x["manifest"].update(manifest_sha256="0" * 64), "manifest"),
    (lambda x: x["manifest"]["dispatch_plan"]["batches"][0]["arm_ids"].append("other--bananloop_full"), "manifest digest"),
    (lambda x: x.update(trusted_runner_sha="0" * 40), "trusted runner"),
    (lambda x: x["evaluator_pins"].pop("host_evaluator_worker.py"), "evaluator"),
    (lambda x: x["evaluator_pins"].update({"host_evaluator_worker.py": "0" * 64}), "evaluator"),
])
def test_rejects_manifest_arm_and_exact_pin_drift(material, mutate, match):
    mutate(material)
    with pytest.raises(admission.SupplementalAdmissionError, match=match):
        admission.create_review_plan(**material)


def test_rejects_underprovisioned_resource_contract(material, monkeypatch):
    material["manifest"]["tasks"][0]["task"]["resources"]["cpus"] = 1
    material["manifest"]["manifest_sha256"] = canonical_sha(
        {k: v for k, v in material["manifest"].items() if k != "manifest_sha256"})
    monkeypatch.setattr(admission, "MANIFEST_SHA256", material["manifest"]["manifest_sha256"])
    auth_path = material["prior_authorization_path"]
    auth = json.loads(auth_path.read_text())
    auth["scope"]["manifest_sha256"] = material["manifest"]["manifest_sha256"]
    auth_path.write_text(json.dumps(auth), encoding="utf-8")
    monkeypatch.setattr(admission, "PRIOR_AUTH_SHA256", hashlib.sha256(auth_path.read_bytes()).hexdigest())
    with pytest.raises(admission.SupplementalAdmissionError, match="resource"):
        admission.create_review_plan(**material)


def test_rejects_supplement_namespace_nested_in_original_state(material):
    material["namespace"] = material["original_roots"][0] / "nested" / "supplement"
    with pytest.raises(admission.SupplementalAdmissionError, match="overlaps"):
        admission.create_review_plan(**material)


def test_rejects_preflight_that_started_any_backend(material):
    path = material["fresh_preflight_path"]
    value = json.loads(path.read_text())
    value["harbor_started"] = True
    path.write_text(json.dumps(value))
    with pytest.raises(admission.SupplementalAdmissionError, match="preflight"):
        admission.create_review_plan(**material)


def test_pinned_labelrisk_container_has_no_docker_socket_or_network():
    source = Path(admission.__file__).resolve().parents[1] / "autoresearchexam/public_labelrisk_dev.py"
    text = source.read_text(encoding="utf-8")
    assert '"--network", "none"' in text
    assert '"--memory", "2g", "--cpus", "1"' in text
    assert '"--read-only"' in text
    assert '"/var/run/docker.sock"' not in text
    assert "docker.sock" not in text
    assert "--privileged" not in text


def test_comparability_remains_unestablished_for_historical_unknown_and_runtime_change():
    result = admission.assess_pair_comparability(
        original_arm_statuses={"labelrisk-direct": "INTERRUPTED_UNKNOWN"},
        batch_status="STOPPED_UNKNOWN", batch_frozen=False, global_frozen=False,
        original_runner_sha=admission.OLD_RUNNER_SHA,
        supplemental_runner_sha=admission.CURRENT_RUNNER_SHA,
        scorer_sha256="same-scorer", supplemental_scorer_sha256="same-scorer",
        image_id=admission.IMAGE_ID, supplemental_image_id=admission.IMAGE_ID,
        resources=admission.RESOURCES, supplemental_resources=admission.RESOURCES)
    assert result["status"] == "NOT_ESTABLISHED"
    assert "an original paired arm is UNKNOWN" in result["reasons"]
    assert "trusted runner versions differ" in result["reasons"]
    assert "global series freeze is absent" in result["reasons"]
    assert result["scoring_performed"] is False
    assert result["result_claim"] == "NONE"


def test_exact_terminal_frozen_identity_is_review_eligible_never_a_pass():
    result = admission.assess_pair_comparability(
        original_arm_statuses={"labelrisk-direct": "COMPLETED"},
        batch_status="TERMINAL", batch_frozen=True, global_frozen=True,
        original_runner_sha=admission.CURRENT_RUNNER_SHA,
        supplemental_runner_sha=admission.CURRENT_RUNNER_SHA,
        scorer_sha256="same-scorer", supplemental_scorer_sha256="same-scorer",
        image_id=admission.IMAGE_ID, supplemental_image_id=admission.IMAGE_ID,
        resources=admission.RESOURCES, supplemental_resources=admission.RESOURCES)
    assert result["status"] == "ELIGIBLE_FOR_INDEPENDENT_REVIEW"
    assert result["status"] != "PASS"
    assert result["independent_review_required"] is True


def test_evaluator_pin_is_stable_across_lf_and_crlf_checkouts(tmp_path):
    lf = tmp_path / "lf.py"
    crlf = tmp_path / "crlf.py"
    lf.write_bytes(b"first line\nsecond line\n")
    crlf.write_bytes(b"first line\r\nsecond line\r\n")
    assert admission.sha256_source_text(lf) == admission.sha256_source_text(crlf)
