from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from benchmarks.autonomous_v01.runner import (
    ARM_SECONDS,
    CATALOGUE,
    TASK_IDS,
    CandidateArchive,
    CodexDirectBackend,
    BananLoopFullBackend,
    UsageLedger,
    VerifiedCandidate,
    archive_series_results,
    approved_child_deadline,
    build_manifest,
    authorize_benchmark_pivot,
    canonical_sha,
    CARPS_PUBLIC_DEV_PROXY_COMMAND, CARPS_TASK_ID,
    _carps_uses_required_host_proxy,
    _validate_carps_host_proxy_command,
    _exploration_usage_observation,
    _validate_fixture_runtime_sources,
    offline_preflight,
    parse_codex_jsonl_usage,
    run_fake_series,
    shortest_ci_timeout_guidance,
    sketched_newton_timeout_guidance,
    sketched_newton_hypothesis_guidance,
    _read_pinned_tracked_instruction,
)
from benchmarks.autonomous_v01.live_e2e import checkout_pythonpath
import benchmarks.autonomous_v01.runner as autonomous_runner


def test_tracked_continuation_instruction_matches_exact_base_git_blob(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    relative = "public/instruction.md"
    path = repo / relative
    path.parent.mkdir()
    instruction = b"Pinned public DEV instruction\n"
    path.write_bytes(instruction)
    subprocess.run(["git", "-C", str(repo), "add", relative], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "pin instruction"], check=True)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    digest = hashlib.sha256(instruction).hexdigest()
    assert _read_pinned_tracked_instruction(
        repo, base, relative, digest, timeout_seconds=5,
    ) == instruction
    with pytest.raises(ValueError, match="Git blob"):
        _read_pinned_tracked_instruction(repo, base, relative, "0" * 64, timeout_seconds=5)

    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Git blob"):
        _read_pinned_tracked_instruction(repo, base, relative, digest, timeout_seconds=5)


def test_tracked_continuation_instruction_rejects_symlink_and_path_traversal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    (repo / "linked.md").symlink_to(outside)
    with pytest.raises(ValueError, match="unsafe"):
        _read_pinned_tracked_instruction(repo, "a" * 40, "linked.md", "0" * 64,
                                         timeout_seconds=5)
    with pytest.raises(ValueError, match="safe relative"):
        _read_pinned_tracked_instruction(repo, "a" * 40, "../outside", "0" * 64,
                                         timeout_seconds=5)


def test_approved_full_child_deadline_is_clamped_to_original_grant():
    assert approved_child_deadline(
        arm_deadline_epoch=500.0, original_grant_deadline_epoch=450.0, now_epoch=400.0,
    ) == 450.0
    assert approved_child_deadline(
        arm_deadline_epoch=430.0, original_grant_deadline_epoch=450.0, now_epoch=400.0,
    ) == 430.0
    with pytest.raises(ValueError, match="expired"):
        approved_child_deadline(
            arm_deadline_epoch=500.0, original_grant_deadline_epoch=399.0, now_epoch=400.0,
        )


def test_newton_fixture_preflight_rejects_stale_runtime_bundle_sources():
    from benchmarks.autoresearchexam.sketched_newton_runner import _RUNTIME_FILES

    def fixture_bundle(*, stale: bool) -> dict[str, str]:
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            for name, source_path in _RUNTIME_FILES.items():
                content = source_path.read_bytes()
                if stale and name == "public_devkit.py":
                    content += b"\n# stale runtime fixture\n"
                archive.writestr(name, content)
        return {"evaluator_bundle_base64": base64.b64encode(bundle.getvalue()).decode("ascii")}

    _validate_fixture_runtime_sources("sketched-newton-public-v1", fixture_bundle(stale=False))
    with pytest.raises(ValueError, match="runtime sources differ.*rebuild the fixture"):
        _validate_fixture_runtime_sources("sketched-newton-public-v1", fixture_bundle(stale=True))


def test_shortest_ci_fixture_preflight_binds_bundle_and_dev_case_to_catalogue_image():
    task = next(item for item in json.loads(CATALOGUE.read_text())["tasks"]
                if item["task_id"] == "shortest-valid-ci-l2-ece")

    def fixture_for(image_id: str) -> dict[str, object]:
        manifest = {
            "task_id": task["task_id"], "task_version": task["version"],
            "task_sha256": task["task_sha256"],
            "public_dev_image": task["public_dev_image"],
            "public_dev_image_id": image_id,
            "public_dev_panel_count": 24, "replications_per_setting": 32,
        }
        dev_input = {"task_id": task["task_id"], "task_version": task["version"],
                     "public_dev_image_id": image_id}
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("are-public-shortest-ci-backend.json", json.dumps(manifest))
        return {
            "evaluator_bundle_base64": base64.b64encode(bundle.getvalue()).decode("ascii"),
            "tiers": [{"tier": "dev", "cases": [{
                "input_base64": base64.b64encode(json.dumps(dev_input).encode()).decode("ascii"),
            }]}],
        }

    _validate_fixture_runtime_sources(
        "shortest-ci-public-v1", fixture_for(task["public_dev_image_id"]), expected_task=task,
    )
    with pytest.raises(ValueError, match="shortest-CI evaluator fixture task/image pins differ"):
        _validate_fixture_runtime_sources(
            "shortest-ci-public-v1", fixture_for("sha256:" + "9c" * 32), expected_task=task,
        )
    with pytest.raises(ValueError, match="requires frozen catalogue pins"):
        _validate_fixture_runtime_sources(
            "shortest-ci-public-v1", fixture_for(task["public_dev_image_id"]),
        )


def _dispatch_fake_executables_through_python(monkeypatch, *paths):
    """Run generated Python children through the current interpreter on every platform."""
    fake_paths = {str(path) for path in paths}
    original_popen = subprocess.Popen

    def portable_popen(command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and command and str(command[0]) in fake_paths:
            command = [sys.executable, *command]
        return original_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", portable_popen)


def test_exploration_usage_marks_explicit_no_call_as_zero_but_missing_call_usage_unknown():
    assert _exploration_usage_observation({"live_model_called": False}, 0) == (
        {"input_tokens": 0, "output_tokens": 0}, False,
    )
    assert _exploration_usage_observation({"live_model_called": False}, 1) == (None, True)
    assert _exploration_usage_observation({"live_model_called": True}, 0) == (None, True)


def test_manifest_freezes_exact_curated_tasks_and_randomizes_only_arm_order():
    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    manifest = build_manifest(catalogue=catalogue, seed=91, model="pinned-model",
                              reasoning="high", codex_version="0.169.0",
                              full_feature_flags={"mode": "Full", "benchmark_pivot_policy": "v1"})
    replay = build_manifest(catalogue=catalogue, seed=91, model="pinned-model",
                            reasoning="high", codex_version="0.169.0",
                            full_feature_flags={"mode": "Full", "benchmark_pivot_policy": "v1"})
    assert manifest == replay
    assert tuple(item["task"]["task_id"] for item in manifest["tasks"]) == TASK_IDS
    assert len(manifest["tasks"]) == 12
    assert sum(len(pair["arms"]) for pair in manifest["tasks"]) == 24
    assert all(arm["deadline_seconds"] == ARM_SECONDS
               for pair in manifest["tasks"] for arm in pair["arms"])
    assert manifest["call_limit_policy"] == "OBSERVE_ONLY"
    assert "reserved_calls" not in manifest


def test_short_profile_is_explicit_and_batches_whole_pairs():
    from benchmarks.autonomous_v01.runner import BL043_SHORT_PROFILE_ID, manifest_profile
    from benchmarks.autonomous_v01.series_authorization import _valid_ready_preflight, _validate_manifest
    from datetime import datetime, timezone

    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    manifest = build_manifest(
        catalogue=catalogue, seed=91, model="pinned-model", reasoning="high",
        codex_version="0.169.0", full_feature_flags={"mode": "Full"},
        execution_profile_id=BL043_SHORT_PROFILE_ID,
    )
    manifest.update(kind="ARE_PREPARATION_ONLY", launch_authorized=False)
    manifest["manifest_sha256"] = canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )
    _validate_manifest(manifest)
    assert manifest_profile(manifest) == (BL043_SHORT_PROFILE_ID, 600)
    assert manifest["dispatch_plan"]["batch_count"] == 12
    assert all(len(batch["arm_ids"]) == 2 for batch in manifest["dispatch_plan"]["batches"])
    assert all(batch["arm_ids"][0].split("--")[0] == batch["arm_ids"][1].split("--")[0]
               for batch in manifest["dispatch_plan"]["batches"])
    ready = {"schema": "bananloop-autonomous-v01-preflight-v1",
             "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
             "manifest_sha256": manifest["manifest_sha256"],
             "candidate_source_sha": "0" * 40, "eligible_task_ids": sorted(TASK_IDS),
             "planned_distinct_tasks": 12, "arms": 24, "arm_deadline_seconds": 600,
             "execution_profile_id": BL043_SHORT_PROFILE_ID,
             "call_limit_policy": "OBSERVE_ONLY", "generated_at": "2026-12-23T00:00:00Z"}
    assert _valid_ready_preflight(ready, manifest_sha=manifest["manifest_sha256"],
                                  source_sha="0" * 40, now=datetime(2026, 12, 23, tzinfo=timezone.utc),
                                  execution_profile_id=BL043_SHORT_PROFILE_ID)
    ready["execution_profile_id"] = "ARE-12x2-3600s-v1"
    assert not _valid_ready_preflight(ready, manifest_sha=manifest["manifest_sha256"],
                                      source_sha="0" * 40,
                                      now=datetime(2026, 12, 23, tzinfo=timezone.utc),
                                      execution_profile_id=BL043_SHORT_PROFILE_ID)
    no_plan = dict(manifest)
    no_plan.pop("dispatch_plan")
    no_plan["manifest_sha256"] = canonical_sha(
        {key: value for key, value in no_plan.items() if key != "manifest_sha256"}
    )
    with pytest.raises(Exception, match="pair-aligned dispatch plan"):
        _validate_manifest(no_plan)


def test_manifest_rejects_missing_or_duplicate_catalogue_entries():
    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="content digest"):
        build_manifest(catalogue={**catalogue, "tasks": catalogue["tasks"][:-1]}, seed=1,
                       model="m", reasoning="r", codex_version="v", full_feature_flags={"full": True})
    with pytest.raises(ValueError, match="integer"):
        build_manifest(catalogue=catalogue, seed=True, model="m", reasoning="r",
                       codex_version="v", full_feature_flags={"full": True})


def test_preflight_reports_missing_content_pins_without_launching_anything(tmp_path):
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    report = offline_preflight(codex_auth_status="Logged in using ChatGPT",
                               codex_version="0.169.0", image_inspector=lambda _: None,
                               runtime_root=runtime_root)
    assert report["status"] == "PREP_BLOCKED"
    assert report["planned_distinct_tasks"] == 12
    assert report["arms"] == 24
    assert report["call_limit_policy"] == "OBSERVE_ONLY"
    assert report["live_models_started"] is False
    assert report["harbor_started"] is False
    assert report["ai_judge_started"] is False
    for task_id in ("act-tensor-sparse-panel-imputation-r2",
                    "causalpfn-cate-pehe-ihdp-surfaceb", "hicard-latent-encoder"):
        assert any(task_id in item and "local public DEV image ID could not be verified" in item
                   for item in report["blockers"])
    assert sum("task runtime descriptor is missing" in item
               for item in report["blockers"]) == 12
    assert report["operator_private_source_exposure"]["accepted_for_internal_diagnostic"] is True
    assert report["operator_private_source_exposure"]["disclosure_valid"] is True
    assert set(report["source_access_affected_task_ids"]) == {
        "act-tensor-sparse-panel-imputation-r2",
        "causalpfn-cate-pehe-ihdp-surfaceb",
        "hicard-latent-encoder",
    }
    assert report["implementation_gates"]["codex_direct_backend"] is True
    assert report["implementation_gates"]["codex_final_artifact_export"] is True
    assert report["implementation_gates"]["bananloop_full_backend"] is True
    assert report["implementation_gates"]["benchmark_bound_pivot_authorizer"] is True
    assert report["implementation_gates"]["inherited_deadline_public_grader"] is True
    assert report["implementation_gates"]["24_arm_result_archiver"] is True
    assert report["capacity"]["per_task_requested_cpus"] == 8
    assert report["capacity"]["per_task_requested_memory_mb"] == 14336


def test_carps_proxy_preflight_accepts_dec25_template_and_rejects_dec26_interpreter():
    tail = [
        "--task-id", "carps-star-discrepancy-subset-select",
        "--candidate", "benchmarks/autoresearchexam/solutions/carps/select_subset.py",
        "--source-task", "/public/AutoResearchExam/carps-star-discrepancy-subset-select",
        "--image", "bananloop-are-carps-public-dev:1.1.0",
        "--image-id", "sha256:" + "a" * 64, "--timeout-seconds", "3600",
    ]
    dec25_command = [
        "python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score", *tail,
    ]
    # This is the actual Dec 26 command shape: an absolute candidate venv
    # interpreter bypasses the HostEvaluatorProxy's PATH wrapper.
    dec26_command = [
        str(Path(sys.executable)), "-m",
        "benchmarks.autoresearchexam.public_dev_cli", "score", *tail,
    ]

    assert _carps_uses_required_host_proxy(dec25_command)
    _validate_carps_host_proxy_command("carps-star-discrepancy-subset-select", dec25_command)
    assert not _carps_uses_required_host_proxy(dec26_command)
    with pytest.raises(ValueError, match="HostEvaluatorProxy"):
        _validate_carps_host_proxy_command("carps-star-discrepancy-subset-select", dec26_command)
    # Other adapters keep their existing command contract.
    _validate_carps_host_proxy_command("label-efficient-risk-estimator", dec26_command)


def test_carps_runtime_preflight_blocks_absolute_interpreter_but_accepts_proxy_template(
        monkeypatch, tmp_path):
    from benchmarks.autoresearchexam import prepare_autonomous_task_job, prepare_safe_harbor_task
    from benchmarks.autoresearchexam import public_mcp_contract

    task_id = "carps-star-discrepancy-subset-select"
    source = tmp_path / "source"
    source.mkdir()
    (source / "instruction.md").write_text("Public instruction\n", encoding="utf-8")
    task_raw = b"[task]\nname='carps'\nversion='1.1.0'\n"
    (source / "task.toml").write_bytes(task_raw)
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"evaluator_bundle_base64": ""}) + "\n", encoding="utf-8")
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    overlay_raw = b"[task]\nname='carps'\n"
    (overlay / "task.toml").write_bytes(overlay_raw)
    contract_path = tmp_path / "contract.json"
    contract = {"contract_sha256": "c" * 64}
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    monkeypatch.setattr(autonomous_runner, "_read_protocol_review_attestation", lambda _d: None)
    monkeypatch.setattr(autonomous_runner, "_validate_fixture_runtime_sources", lambda *_a, **_k: None)
    monkeypatch.setattr(prepare_safe_harbor_task, "validate_local_public_dev_overlay", lambda *_a, **_k: None)
    monkeypatch.setattr(prepare_autonomous_task_job, "require_embedded_mcp_contract", lambda *_a, **_k: None)
    monkeypatch.setattr(public_mcp_contract, "validate_public_mcp_contract", lambda value, **_k: value)

    task = {"task_id": task_id, "version": "1.1.0", "task_sha256": hashlib.sha256(task_raw).hexdigest(),
            "instruction_sha256": hashlib.sha256((source / "instruction.md").read_bytes()).hexdigest(),
            "public_dev_image_id": "sha256:" + "a" * 64,
            "adapter": {"adapter_id": "carps-public-v1", "candidate_path": "solutions/select_subset.py",
                        "public_output_path": "/app/output/select_subset.py"}}
    old_command = ["python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score",
                   "--task-id", task_id]
    descriptor = {"schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": task_id,
                  "adapter_id": task["adapter"]["adapter_id"],
                  "candidate_path": task["adapter"]["candidate_path"],
                  "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
                  "public_dev_image_id": task["public_dev_image_id"],
                  "source_task_root": str(source), "fixture_path": str(fixture),
                  "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
                  "overlay_path": str(overlay),
                  "overlay_task_sha256": hashlib.sha256(overlay_raw).hexdigest(),
                  "dev_command": old_command,
                  "mcp_contract_path": str(contract_path),
                  "mcp_contract_file_sha256": hashlib.sha256(contract_path.read_bytes()).hexdigest(),
                  "mcp_contract_sha256": contract["contract_sha256"],
                  "config_builder_command": ["python", "--overlay", "{overlay}"]}
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    descriptor_path = runtime_root / f"{task_id}.json"
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")

    assert autonomous_runner.validate_task_runtime_descriptors(runtime_root, [task]) == []

    descriptor["dev_command"] = [sys.executable, *old_command[1:]]
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    blockers = autonomous_runner.validate_task_runtime_descriptors(runtime_root, [task])
    assert len(blockers) == 1
    assert "HostEvaluatorProxy" in blockers[0]


def test_preflight_requires_observed_image_ids_for_ready(monkeypatch, tmp_path):
    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    exact_ids = {task["public_dev_image"]: task["public_dev_image_id"]
                 for task in catalogue["tasks"]}
    monkeypatch.setattr(autonomous_runner, "validate_task_runtime_descriptors",
                        lambda _root, _tasks: [])
    monkeypatch.setattr(autonomous_runner, "_implementation_gates",
                        lambda: {"all": True})

    def preflight(inspector):
        return offline_preflight(
            codex_auth_status="Logged in using ChatGPT",
            codex_version="0.169.0", harbor_version="harbor-test",
            image_inspector=inspector, runtime_root=tmp_path,
        )

    missing_inspector = preflight(None)
    assert missing_inspector["status"] == "PREP_BLOCKED"
    assert any("local public DEV image ID could not be verified" in item
               for item in missing_inspector["blockers"])

    exact = preflight(lambda image: exact_ids[image])
    assert exact["status"] == "READY_NON_RPDI_DIAGNOSTIC"
    assert exact["blockers"] == []

    wrong = preflight(lambda image: "sha256:" + "0" * 64)
    assert wrong["status"] == "PREP_BLOCKED"
    assert any("local public DEV image ID differs from catalogue pin" in item
               for item in wrong["blockers"])
    assert not any("local public DEV image ID could not be verified" in item
                   for item in wrong["blockers"])


def test_preflight_refuses_ambient_docker_endpoint_overrides(monkeypatch, tmp_path):
    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    observed = []
    monkeypatch.setattr(autonomous_runner, "validate_task_runtime_descriptors",
                        lambda _root, _tasks: [])
    monkeypatch.setattr(autonomous_runner, "_implementation_gates",
                        lambda: {"all": True})
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted.example:2375")
    report = offline_preflight(
        codex_auth_status="Logged in using ChatGPT", codex_version="0.169.0",
        harbor_version="harbor-test",
        image_inspector=lambda image: observed.append(image) or
        next(task["public_dev_image_id"] for task in catalogue["tasks"]
             if task["public_dev_image"] == image),
        runtime_root=tmp_path,
    )
    assert report["status"] == "PREP_BLOCKED"
    assert any("PREP_BLOCKED_DOCKER_ENDPOINT_OVERRIDE" in item for item in report["blockers"])
    assert observed == []


def test_benchmark_pivot_authorizer_binds_exact_frozen_scope_and_deadline():
    binding = {
        "candidate_path": "src/candidate.py",
        "manifest_sha256": "a" * 64,
        "task_id": "frozen-task",
        "evaluator_bundle_sha256": "b" * 64,
    }
    deadline = 5000.0
    pivot = {
        "status": "BENCHMARK_AUTO_CHILD_CREATED",
        "benchmark_binding": binding,
        "benchmark_binding_sha256": canonical_sha(binding),
        "inherited_deadline_epoch": deadline,
        "child_candidate_iteration_cap": None,
        "child_agent_call_ceiling": 1000,
        "child_evaluator_call_ceiling": 1000,
        "changed_paths": ["src/candidate.py"],
        "child_campaign_id": "c-" + "a" * 32,
        "pivot_authorization": "FROZEN_BENCHMARK_FULL_AUTO_SCOPE",
    }
    assert authorize_benchmark_pivot(
        binding=binding, pivot=pivot, arm_deadline_epoch=deadline, now_epoch=4999,
    ) is True
    unlimited = {**pivot, "child_agent_call_ceiling": None,
                 "child_evaluator_call_ceiling": None}
    assert authorize_benchmark_pivot(
        binding=binding, pivot=unlimited, arm_deadline_epoch=deadline, now_epoch=4999,
    ) is True
    changed = {**pivot, "changed_paths": ["src/other.py"]}
    assert authorize_benchmark_pivot(
        binding=binding, pivot=changed, arm_deadline_epoch=deadline, now_epoch=4999,
    ) is False
    assert authorize_benchmark_pivot(
        binding=binding, pivot=pivot, arm_deadline_epoch=deadline, now_epoch=deadline,
    ) is False
    for key, invalid in (("child_agent_call_ceiling", 1001),
                         ("child_evaluator_call_ceiling", -1),
                         ("child_agent_call_ceiling", "unlimited")):
        changed = {**pivot, key: invalid}
        assert authorize_benchmark_pivot(
            binding=binding, pivot=changed, arm_deadline_epoch=deadline, now_epoch=4999,
        ) is False
    for key, replacement in (
        ("task_id", "different-task"),
        ("evaluator_bundle_sha256", "c" * 64),
        ("candidate_path", "src/other.py"),
    ):
        changed_binding = {**binding, key: replacement}
        changed = {**pivot, "benchmark_binding": changed_binding,
                   "benchmark_binding_sha256": canonical_sha(changed_binding)}
        assert authorize_benchmark_pivot(
            binding=binding, pivot=changed, arm_deadline_epoch=deadline, now_epoch=4999,
        ) is False


def test_live_e2e_exports_checked_out_agent_modules_to_harbor():
    from pathlib import Path
    import os

    checkout = Path("/tmp/live-checkout")
    result = checkout_pythonpath(checkout, os.pathsep.join(("/opt/extra", str(checkout))))
    assert result.split(os.pathsep) == [
        str(checkout.resolve() / "src"), str(checkout.resolve()), "/opt/extra",
    ]


def test_shortest_ci_goal_distinguishes_candidate_and_evaluator_timeouts():
    guidance = shortest_ci_timeout_guidance()
    assert "768 isolated candidate subprocess calls" in guidance
    assert "1536 seconds before setup" in guidance
    assert "A 600-second evaluator timeout is therefore infeasible" in guidance
    assert "include independent evidence for a finite full-evaluator work bound" in guidance
    assert "Bind the evaluator bundle, DEV image tag, and image ID" in guidance
    assert "If the bound or pins cannot be verified, the independent protocol review must reject" in guidance


def test_sketched_newton_timeout_guidance_matches_measured_single_instance_contract():
    guidance = sketched_newton_timeout_guidance()
    assert "evaluator timeout_seconds=120" in guidance
    assert "repeatability_runs=1" in guidance
    assert "90-second candidate-run cap" in guidance
    assert "these are distinct limits" in guidance
    assert "completed in 21.734 seconds" in guidance
    assert "shared campaign deadline remains authoritative" in guidance


def test_sketched_newton_hypothesis_context_discloses_prototype_as_non_evidence():
    guidance = sketched_newton_hypothesis_guidance()
    assert "-0.382543549852931" in guidance
    assert "baseline -1.0" in guidance
    assert "keys g and H" in guidance
    assert "not a model-authored candidate" in guidance
    assert "Do not copy the prototype score into campaign evidence" in guidance


def test_usage_ledger_is_observational_and_does_not_enforce_a_call_cap(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.sqlite3")
    for _ in range(260):
        ledger.record("arm-a", "fake", {"model_turns_observed": 1,
                                           "usage": {"input_tokens": 2, "output_tokens": 3}})
    result = ledger.summary()
    assert result["observed_events"] == result["model_turns_observed"] == 260
    assert result["input_tokens"] == 520
    assert result["output_tokens"] == 780


def test_usage_ledger_preserves_turn_count_when_token_usage_is_unknown(tmp_path):
    ledger = UsageLedger(tmp_path / "usage-unknown.sqlite3")
    ledger.record("arm-a", "codex_direct", {
        "model_turns_observed": 3, "usage": None, "usage_unknown": True,
    })
    result = ledger.summary()
    assert result["model_turns_observed"] == 3
    assert result["unknown_usage_events"] == 1
    assert result["input_tokens"] == result["output_tokens"] == 0
    assert result["by_source"]["codex_direct"]["model_turns_observed"] == 3


def test_archive_selects_best_verified_in_deadline_candidate_and_rejects_forgery(tmp_path):
    archive = CandidateArchive(tmp_path / "archive")
    for source, score in ((b"worse", 0.2), (b"best", 0.8)):
        digest = hashlib.sha256(source).hexdigest()
        archive.save(VerifiedCandidate("arm-a", source, score, 90.0,
                                       {"candidate_sha256": digest, "evaluator": "fake-v1"}),
                     deadline_epoch=100.0)
    assert archive.best("arm-a")["score"] == 0.8
    late = b"late"
    with pytest.raises(ValueError, match="after arm deadline"):
        archive.save(VerifiedCandidate("arm-a", late, 1.0, 101.0,
                                       {"candidate_sha256": hashlib.sha256(late).hexdigest()}),
                     deadline_epoch=100.0)
    with pytest.raises(ValueError, match="does not bind"):
        archive.save(VerifiedCandidate("arm-a", b"forged", 1.0, 90.0, {}), deadline_epoch=100.0)


def test_fake_series_runs_24_isolated_arms_without_external_calls(tmp_path):
    tasks = [{"task_id": task_id, "arm_order": ["bananloop_full", "codex_direct"]}
             for task_id in TASK_IDS]

    class FakeBackend:
        def __init__(self, system):
            self.system = system

        def run(self, arm_id, task, arm_root, deadline_epoch, usage):
            assert self.system in arm_id
            assert task["task_id"] in arm_id
            assert arm_root.is_dir()
            assert deadline_epoch > 0
            return {"status": "FAKE_COMPLETE"}

    report = run_fake_series(tasks, tmp_path / "series", FakeBackend)
    assert report["status"] == "OFFLINE_FAKE_COMPLETE"
    assert len(report["runs"]) == 24
    assert report["usage"]["observed_events"] == 0
    assert report["harbor_evaluations"] == report["ai_judge_calls"] == 0
    roots = [tmp_path / "series" / run["arm_id"] for run in report["runs"]]
    assert len(set(roots)) == 24
    assert all(root.is_dir() and (root / "result.json").is_file() for root in roots)
    assert (tmp_path / "series" / "summary.json").is_file()
    archive = tmp_path / "series" / "final-archive"
    assert (archive / "experiment-manifest.json").is_file()
    assert (archive / "summary.json").is_file()
    index = json.loads((archive / "SHA256SUMS.json").read_text(encoding="utf-8"))
    assert len(index["files"]) == 26  # 24 arm records plus manifest and summary
    assert all(len(item["sha256"]) == 64 for item in index["files"])


@pytest.mark.parametrize("arm_status", ["FAILED", "INTERRUPTED_UNKNOWN"])
def test_fake_series_marks_non_success_arm_outcomes_and_archives_them(tmp_path, arm_status):
    tasks = [{"task_id": task_id, "arm_order": ["bananloop_full", "codex_direct"]}
             for task_id in TASK_IDS]

    class FakeBackend:
        def run(self, arm_id, task, arm_root, deadline_epoch, usage):
            (arm_root / "outcome.txt").write_text(arm_id, encoding="utf-8")
            status = arm_status if arm_id.endswith("--codex_direct") else "FAKE_COMPLETE"
            return {"status": status}

    report = run_fake_series(tasks, tmp_path / "series", lambda _: FakeBackend())
    assert report["status"] == "OFFLINE_FAKE_COMPLETED_WITH_NON_SUCCESS_ARMS"
    assert len(report["runs"]) == 24
    failing = [run for run in report["runs"] if run["arm_id"].endswith("--codex_direct")]
    assert len(failing) == len(TASK_IDS)
    assert all(run["result"]["status"] == arm_status for run in failing)

    archive = tmp_path / "series" / "final-archive"
    index = json.loads((archive / "SHA256SUMS.json").read_text(encoding="utf-8"))
    archived_paths = {item["path"] for item in index["files"]}
    for run in report["runs"]:
        assert f"{run['arm_id']}/result.json" in archived_paths
        archived_record = json.loads((archive / run["arm_id"] / "result.json").read_text())
        assert archived_record == run


@pytest.mark.parametrize("scenario", ["success", "exploration_failure", "prepare_timeout", "prepare_corrupt", "child_deadline"])
def test_fake_24_arm_series_uses_real_backend_wiring_and_archives_all_outputs(
        tmp_path, monkeypatch, scenario, offline_lease_supervision,
        offline_artifact_inventory):
    """Exercise both production backend classes with subprocess-only fakes."""
    from bananloop.evaluator_fixture import EvaluatorFixtureV1

    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    tasks = [json.loads(json.dumps(item)) for item in catalogue["tasks"]]
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    subprocess.run(["git", "init", "-q", str(baseline)], check=True)
    subprocess.run(["git", "-C", str(baseline), "config", "user.email", "fake@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(baseline), "config", "user.name", "Offline Fake"], check=True)
    for task in tasks:
        candidate = baseline / task["adapter"]["candidate_path"]
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("# original candidate\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(baseline), "add", "."], check=True)
    subprocess.run(["git", "-C", str(baseline), "commit", "-qm", "fake baseline"], check=True)
    base_sha = subprocess.run(["git", "-C", str(baseline), "rev-parse", "HEAD"],
                             check=True, capture_output=True, text=True).stdout.strip()

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    source_root = tmp_path / "source"
    overlay_root = tmp_path / "overlays"
    fixtures_root = tmp_path / "fixtures"
    source_root.mkdir(); overlay_root.mkdir(); fixtures_root.mkdir()
    fixture = EvaluatorFixtureV1.model_validate({
        "schema_version": 1,
        "evaluator_bundle_base64": "eyJmYWtlIjoxfQ==",
        "execution_backend_id": "autoresearchexam-public-v1",
        "entrypoint": ["python3", "{evaluator}/evaluate.py"],
        "tiers": [
            {"tier": "dev", "cases": [{"case_id": "dev", "input_base64": "ZGV2"}]},
            {"tier": "validation", "cases": [{"case_id": "validation", "input_base64": "dmFs"}]},
        ],
    })
    fixture_bytes = fixture.canonical_bytes()
    fixture_path = fixtures_root / "fixture.json"
    fixture_path.write_bytes(fixture_bytes)
    fixture_sha = hashlib.sha256(fixture_bytes).hexdigest()
    for task in tasks:
        task_id = task["task_id"]
        source = source_root / task_id
        source.mkdir()
        instruction = f"Solve fake task {task_id}.\n".encode()
        task_toml = f"[task]\nid = '{task_id}'\n".encode()
        (source / "instruction.md").write_bytes(instruction)
        (source / "task.toml").write_bytes(task_toml)
        task["instruction_sha256"] = hashlib.sha256(instruction).hexdigest()
        task["task_sha256"] = hashlib.sha256(task_toml).hexdigest()
        overlay = overlay_root / task_id
        overlay.mkdir()
        (overlay / "task.toml").write_text("[task]\n", encoding="utf-8")
        config_builder = tmp_path / f"builder-{task_id}.py"
        config_builder.write_text(
            "import json, pathlib, sys\n"
            "out, jobs, task, candidate, repo, state, deadline, overlay = sys.argv[1:]\n"
            "out=pathlib.Path(out); jobs=pathlib.Path(jobs); out.mkdir(parents=True, exist_ok=True)\n"
            "bl=out/'bananloop.json'; harbor=out/'harbor.json'\n"
            "bl.write_text(json.dumps({'repo':repo,'state_dir':state,'candidate_path':candidate,'deadline_epoch':float(deadline)}))\n"
            "job='job-'+task\n"
            "harbor.write_text(json.dumps({'jobs_dir':str(jobs),'job_name':job,'task_id':task,'overlay_path':sys.argv[8],'tasks':[{'path':sys.argv[8]}],'candidate_path':candidate,'repo':repo,'bananloop_config':str(bl),'agents':[{}]}))\n"
            "print(json.dumps({'bananloop_config':str(bl),'harbor_config':str(harbor)}))\n",
            encoding="utf-8",
        )
        # Pass each path through the production template substitution path.
        task["runtime_descriptor"] = {
            "source_task_root": str(source), "overlay_path": str(overlay),
            "config_builder_command": [sys.executable, str(config_builder), "{output_dir}",
                                       "{jobs_dir}", task_id, "{candidate_path}", "{repo}",
                                           "{state_dir}", "{deadline_epoch}", "{overlay}"],
        }
        adapter = task["adapter"]
        descriptor = {
            "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": task_id,
            "adapter_id": adapter["adapter_id"], "candidate_path": adapter["candidate_path"],
            "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
            "public_dev_image_id": task["public_dev_image_id"],
            "fixture_sha256": fixture_sha,
            "overlay_task_sha256": hashlib.sha256((overlay / "task.toml").read_bytes()).hexdigest(),
            "source_task_root": str(source), "fixture_path": str(fixture_path),
            "overlay_path": str(overlay),
            "mcp_contract_path": str(tmp_path / f"{task_id}-contract.json"),
            "dev_command": ([*CARPS_PUBLIC_DEV_PROXY_COMMAND, "--task-id", task_id]
                            if task_id == CARPS_TASK_ID else ["fake-dev", "--task", task_id]),
            "config_builder_command": task["runtime_descriptor"]["config_builder_command"],
        }
        if adapter["adapter_id"] in {"carps-public-v1", "sopcc-public-v1"}:
            evidence = tmp_path / "carps-attestation.json"
            evidence.write_text('{"schema":"public-evaluator-attestation-v1"}', encoding="utf-8")
            descriptor["protocol_review_attestation_path"] = str(evidence)
            descriptor["protocol_review_attestation_sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        (runtime_root / f"{task_id}.json").write_text(json.dumps(descriptor), encoding="utf-8")

    fake_python = tmp_path / "fake-python"
    fake_python.write_text(
        "#!/usr/bin/env python3\nimport json, pathlib, sys\n"
        "args=sys.argv[1:]\n"
        "if args[:2]==['-m','benchmarks.autoresearchexam.prepare_public_task_job']:\n"
        " opts=dict(zip(args[2::2],args[3::2])); task=pathlib.Path(opts['--source-task']).name\n"
        " assert opts['--adapter-id'].endswith('-public-v1')\n"
        " import runpy\n"
            " builder=pathlib.Path(__file__).parent/('builder-'+task+'.py')\n"
        " sys.argv=[str(builder),opts['--output-dir'],opts['--jobs-dir'],task,"
        + repr({task["task_id"]: task["adapter"]["candidate_path"] for task in tasks})
        + "[task],opts['--repo'],opts['--state-dir'],opts['--deadline-epoch'],opts['--overlay']]\n"
        " runpy.run_path(str(builder),run_name='__main__'); sys.exit(0)\n"
        "goal=args[args.index('--goal')+1]\n"
        "assert 'does not report a comparative outcome' in goal\n"
        "assert 'same approved DEV evaluator' in goal\n"
        "assert 'requires matching digest-bound DEV receipts and metric evidence' in goal\n"
        "binding=json.loads(goal.split('BANANLOOP_BENCHMARK_BINDING_V1:',1)[1].split('\\n',1)[0])\n"
        "if binding['adapter_id'] in ('carps-public-v1','sopcc-public-v1'):\n"
        " attestation=args[args.index('--protocol-review-attestation')+1]\n"
        " assert (pathlib.Path(args[args.index('--repo')+1])/attestation).is_file()\n"
        "state=pathlib.Path(args[args.index('--state-dir')+1]); state.mkdir(parents=True, exist_ok=True)\n"
        "registry=state/'roles.json'; registry.write_text('{}')\n"
        "deadline=float(args[args.index('--task-deadline-epoch')+1]); child='c-'+'a'*32\n"
        "pivot={'status':'BENCHMARK_AUTO_CHILD_CREATED','benchmark_binding':binding,"
        "'benchmark_binding_sha256':__import__('hashlib').sha256(json.dumps(binding,sort_keys=True,separators=(',',':')).encode()).hexdigest(),"
        "'inherited_deadline_epoch':deadline,'child_candidate_iteration_cap':None,"
        "'child_agent_call_ceiling':1000,'child_evaluator_call_ceiling':1000,"
        "'changed_paths':[binding['candidate_path']],'child_campaign_id':child,"
        "'pivot_authorization':'FROZEN_BENCHMARK_FULL_AUTO_SCOPE','role_registry_path':str(registry)}\n"
        "print(json.dumps({'status':'BENCHMARK_AUTO_CHILD_CREATED','usage':{'input_tokens':0,'output_tokens':0},'request_history':[],'optimization_pivot':[pivot]}))\n",
        encoding="utf-8",
    ); fake_python.chmod(0o755)
    if scenario == "exploration_failure":
        fake_python.write_text(
            "#!/usr/bin/env python3\nimport json,sys\n"
            "print(json.dumps({'status':'RUN_FAILED','failure_type':'V2CampaignCLIError',"
            "'request_history':[{'dispatched':True},{'dispatched':True}],"
            "'usage':{'input_tokens':123,'output_tokens':45}}))\nsys.exit(2)\n"
        )
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/usr/bin/env python3\nimport json, pathlib, sys\n"
        "repo=pathlib.Path(sys.argv[sys.argv.index('-C')+1]); inst=pathlib.Path(repo/'TASK-INSTRUCTION.md').read_text()\n"
        "path=repo/'benchmarks/autoresearchexam/solutions'; path.mkdir(parents=True, exist_ok=True)\n"
        "# The task-specific entry point is already present in the pinned baseline.\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}))\n",
        encoding="utf-8",
    ); fake_codex.chmod(0o755)
    fake_harbor = tmp_path / "fake-harbor"
    fake_harbor.write_text(
        "#!/usr/bin/env python3\nimport json, pathlib, sys, time\n"
        "cfg=json.loads(pathlib.Path(sys.argv[sys.argv.index('--config')+1]).read_text())\n"
        "job=pathlib.Path(cfg['jobs_dir'])/cfg['job_name']; trial=job/'trial-001'; trial.mkdir(parents=True)\n"
        "now=time.time(); (job/'result.json').write_text(json.dumps({'id':cfg['job_name'],'finished_at':now,'n_total_trials':1,'stats':{'n_completed_trials':1,'n_errored_trials':0,'n_running_trials':0,'n_pending_trials':0,'n_cancelled_trials':0,'n_retries':0}}))\n"
        "(trial/'result.json').write_text(json.dumps({'id':'trial-001','finished_at':now,'task_id':{'path':cfg['overlay_path']},'agent_result':{'metadata':{'bananloop_are':{'task_id':cfg['task_id'],'status':'COMPLETED','provider_call_attempts':7,'usage':{'input_tokens':11,'output_tokens':13,'total_tokens':24}}}}}))\n",
        encoding="utf-8",
    ); fake_harbor.chmod(0o755)
    _dispatch_fake_executables_through_python(monkeypatch, fake_python, fake_codex, fake_harbor)

    instruction = tmp_path / "codex-instruction.md"
    instruction.write_text("Write any candidate.\n", encoding="utf-8")
    manifest_sha = "f" * 64
    root = tmp_path / "real-backend-fakes"

    def backend_factory(system):
        if system == "bananloop_full":
            return BananLoopFullBackend(
                initial_repo=baseline, base_sha=base_sha, runtime_root=runtime_root,
                state_root=tmp_path / "states", jobs_root=tmp_path / "jobs",
                manifest_sha256=manifest_sha, python_binary=str(fake_python),
                harbor_binary=fake_harbor,
            )
        return CodexDirectBackend(codex_binary=str(fake_codex), model="fake", reasoning="low",
                                  task_instruction=instruction, dev_command=list(CARPS_PUBLIC_DEV_PROXY_COMMAND),
                                  host_evaluator_scorer=lambda *_: pytest.fail("unexpected scoring request"),
                                  initial_repo=baseline, base_sha=base_sha,
                                  runtime_root=runtime_root)

    stage_deadlines = {}
    if scenario == "child_deadline":
        from benchmarks.autoresearchexam import series_runner

        inspect_receipt = series_runner.inspect_harbor_result

        def report_child_deadline(*args, **kwargs):
            receipt = inspect_receipt(*args, **kwargs)
            if kwargs["task_id"] == "act-tensor-sparse-panel-imputation-r2":
                receipt["bananloop_status"] = "DEADLINE_EXCEEDED"
                receipt["token_usage"]["output_tokens"] = "UNKNOWN"
            return receipt

        monkeypatch.setattr(series_runner, "inspect_harbor_result", report_child_deadline)

    original_supervisor = BananLoopFullBackend._run_until_deadline

    def record_shared_deadline(self, command, **kwargs):
        arm_id = kwargs["stdout_path"].parent.name
        stage_deadlines.setdefault(arm_id, []).append(kwargs["deadline_monotonic"])
        if (scenario == "prepare_timeout" and arm_id.startswith("act-tensor-")
                and kwargs["stdout_path"].name == "harbor-preparation.stdout"):
            kwargs["stdout_path"].write_text('{"partial":', encoding="utf-8")
            return "TIMED_OUT", None
        status = original_supervisor(self, command, **kwargs)
        if (scenario == "prepare_corrupt" and arm_id.startswith("act-tensor-")
                and kwargs["stdout_path"].name == "harbor-preparation.stdout"):
            prepared = json.loads(kwargs["stdout_path"].read_text())
            Path(prepared["harbor_config"]).write_text('{"agents":', encoding="utf-8")
        return status

    monkeypatch.setattr(BananLoopFullBackend, "_run_until_deadline", record_shared_deadline)
    report = run_fake_series(tasks, root, backend_factory)
    assert len(report["runs"]) == 24
    assert report["model_calls"] == report["harbor_evaluations"] == report["ai_judge_calls"] == 0
    if scenario == "exploration_failure":
        full = [item for item in report["runs"] if item["system"] == "bananloop_full"]
        assert len(full) == 12
        assert all(item["result"]["status"] == "EXPLORATION_FAILED" for item in full)
        assert all(item["result"]["model_turns_observed"] == 2 for item in full)
        assert all(item["result"]["failure_type"] == "V2CampaignCLIError" for item in full)
        assert report["usage"]["by_source"]["bananloop_full_exploration"]["input_tokens"] == 12 * 123
        assert report["usage"]["unknown_usage_events"] == 0
        return
    if scenario in {"prepare_timeout", "prepare_corrupt"}:
        expected = ("TIMED_OUT_DURING_HARBOR_PREPARATION" if scenario == "prepare_timeout"
                    else "CHILD_CONFIGURATION_FAILED")
        failed, = [item for item in report["runs"] if item["result"]["status"] == expected]
        arm_id = failed["arm_id"]
        assert failed["task_id"] == "act-tensor-sparse-panel-imputation-r2"
        assert len(stage_deadlines[arm_id]) == 2
        assert len(set(stage_deadlines[arm_id])) == 1
        archived = root / "final-archive" / arm_id
        if scenario == "prepare_timeout":
            assert (archived / "harbor-preparation.stdout").read_text() == '{"partial":'
        else:
            assert failed["result"]["error_type"] == "JSONDecodeError"
        assert failed["result"]["final_artifact"]["status"] == "CAPTURED"
        assert not (archived / "bananloop-optimization.stdout").exists()
        return
    if scenario == "child_deadline":
        failed, = [item for item in report["runs"] if item["task_id"] == "act-tensor-sparse-panel-imputation-r2"
                   and item["system"] == "bananloop_full"]
        result = failed["result"]
        assert result["status"] == "CHAMPION_RECOVERY_FAILED"
        assert result["harbor_bridge_receipt"]["bananloop_status"] == "DEADLINE_EXCEEDED"
        assert result["usage_unknown"] is True
        assert report["usage"]["unknown_usage_events"] == 1
        assert result["final_artifact"]["status"] == "CAPTURED"
        assert result["champion_recovery"]["lookup"] == "RECOVERY_FAILED"
        assert result["champion_recovery"]["error"] == "campaign database is missing or unsafe"
        assert (root / "final-archive" / failed["arm_id"] / "bananloop-optimization.stdout").is_file()
        return
    assert report["usage"]["model_turns_observed"] == 96
    assert report["usage"]["by_source"]["bananloop_full_optimization"]["model_turns_observed"] == 84
    assert all(item["result"]["status"] == "COMPLETED" for item in report["runs"]), [(item["arm_id"], item["result"]) for item in report["runs"] if item["result"]["status"] != "COMPLETED"]
    full = [item for item in report["runs"] if item["system"] == "bananloop_full"]
    direct = [item for item in report["runs"] if item["system"] == "codex_direct"]
    assert len(full) == len(direct) == 12
    carps, = [item["result"] for item in direct if item["task_id"] == CARPS_TASK_ID]
    assert carps["host_evaluator"]["status"] == "CLEAN"
    assert carps["public_dev_evaluation_status"] == "NOT_EVALUATED"
    # Every Full arm supervises Exploration, config preparation, and Harbor.
    assert all(len(stage_deadlines[item["arm_id"]]) == 3 for item in full)
    assert all(len(set(stage_deadlines[item["arm_id"]])) == 1 for item in full)
    assert all(item["result"].get("child_campaign_id") == "c-" + "a" * 32 for item in full)
    assert all(item["result"]["evaluator_scope"]["policy"] == "PUBLIC_DEV_ONLY_DURING_ARM"
               and item["result"]["evaluator_scope"]["included_tiers"] == ["dev"]
               and item["result"]["evaluator_scope"]["excluded_tiers"] == ["validation"]
               for item in full)
    assert all(item["result"]["source_overlay"]["base_commit"] == base_sha
               and item["result"]["source_overlay"]["instruction_sha256"] == next(
                   task["instruction_sha256"] for task in tasks if task["task_id"] == item["task_id"]
               ) for item in full)
    assert all(item["result"]["source_overlay"]["candidate_sha256"]
               == item["result"]["final_artifact"]["entrypoint_sha256"] for item in full)
    for item in full:
        repo = root / ".workspaces" / item["arm_id"]
        overlay = item["result"]["source_overlay"]
        frozen_instruction = subprocess.check_output(
            ["git", "-C", str(repo), "show", f"{overlay['overlay_commit']}:{overlay['instruction_path']}"],
        )
        assert hashlib.sha256(frozen_instruction).hexdigest() == overlay["instruction_sha256"]
    assert all(item["result"]["final_artifact"]["status"] == "CAPTURED" for item in direct)
    archive = root / "final-archive"
    index = json.loads((archive / "SHA256SUMS.json").read_text(encoding="utf-8"))
    assert index["manifest_sha256"] == canonical_sha({
        key: value for key, value in json.loads((archive / "experiment-manifest.json").read_text()).items()
        if key != "manifest_sha256"
    })


def test_series_archiver_refuses_credential_paths_and_content(tmp_path):
    tasks = [{"task_id": task_id, "arm_order": ["bananloop_full", "codex_direct"]}
             for task_id in TASK_IDS]

    class FakeBackend:
        def run(self, arm_id, task, arm_root, deadline_epoch, usage):
            (arm_root / ".env.local").write_text("OPENAI_API_KEY=redacted", encoding="utf-8")
            return {"status": "FAKE_COMPLETE"}

    with pytest.raises(ValueError, match="sensitive artifact path"):
        run_fake_series(tasks, tmp_path / "series", lambda _: FakeBackend())

    class LeakingBackend:
        def run(self, arm_id, task, arm_root, deadline_epoch, usage):
            (arm_root / "events.log").write_text("Authorization: Bearer fake-secret-token", encoding="utf-8")
            return {"status": "FAKE_COMPLETE"}

    with pytest.raises(ValueError, match="credential-like content"):
        run_fake_series(tasks, tmp_path / "series-content", lambda _: LeakingBackend())


def test_series_archiver_rejects_missing_duplicate_or_modified_manifest(tmp_path):
    tasks = [{"task_id": task_id, "arm_order": ["bananloop_full", "codex_direct"]}
             for task_id in TASK_IDS]

    class FakeBackend:
        def run(self, arm_id, task, arm_root, deadline_epoch, usage):
            return {"status": "FAKE_COMPLETE"}

    report = run_fake_series(tasks, tmp_path / "source", lambda _: FakeBackend())
    manifest = json.loads((tmp_path / "source" / "final-archive" / "experiment-manifest.json")
                          .read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="exactly the 24"):
        archive_series_results(manifest=manifest, run_records=report["runs"][:-1],
                               result_root=tmp_path / "source", archive_root=tmp_path / "partial")
    unpaired = [dict(record) for record in report["runs"]]
    unpaired[0]["system"] = "codex_direct"
    with pytest.raises(ValueError, match="exactly the 24"):
        archive_series_results(manifest=manifest, run_records=unpaired,
                               result_root=tmp_path / "source", archive_root=tmp_path / "unpaired")
    manifest["seconds_per_arm"] = 1
    with pytest.raises(ValueError, match="manifest digest"):
        archive_series_results(manifest=manifest, run_records=report["runs"],
                               result_root=tmp_path / "source", archive_root=tmp_path / "tampered")


def test_fake_series_requires_new_state_root_and_exactly_12_distinct_tasks(tmp_path):
    root = tmp_path / "existing"
    root.mkdir()
    with pytest.raises(ValueError, match="must be new"):
        run_fake_series([{"task_id": key} for key in TASK_IDS], root, lambda _: None)
    with pytest.raises(ValueError, match="exactly 12"):
        run_fake_series([{"task_id": key} for key in TASK_IDS[:-1]], tmp_path / "new", lambda _: None)


def test_codex_jsonl_counts_turns_as_observed_not_provider_calls(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}),
    ]) + "\n", encoding="utf-8")
    usage = parse_codex_jsonl_usage(path)
    assert usage == {"model_turns_observed": 2,
                     "usage": {"input_tokens": 13, "output_tokens": 6},
                     "usage_unknown": False}


def test_codex_jsonl_marks_malformed_tail_as_unknown(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":1}}\n{bad',
                    encoding="utf-8")
    usage = parse_codex_jsonl_usage(path)
    assert usage["model_turns_observed"] == 1
    assert usage["usage_unknown"] is True
    assert usage["usage"] is None


def test_codex_jsonl_keeps_completed_usage_after_reconnect_notice(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "error", "message": "Reconnecting... 2/5"}),
        json.dumps({"type": "error", "message": "stream disconnected before completion"}),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 370278,
            "cached_input_tokens": 346283,
            "cache_write_input_tokens": 0,
            "output_tokens": 5226,
            "reasoning_output_tokens": 2625,
        }}),
    ]) + "\n", encoding="utf-8")
    usage = parse_codex_jsonl_usage(path)
    assert usage == {"model_turns_observed": 1,
                     "usage": {"input_tokens": 370278, "output_tokens": 5226},
                     "usage_unknown": False}


def test_codex_jsonl_marks_failed_or_unclosed_turn_usage_unknown(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "item.completed", "item": {"type": "tool_call"}}),
        json.dumps({"type": "error", "message": "provider usage limit reached"}),
        json.dumps({"type": "turn.failed", "error": {"message": "provider usage limit reached"}}),
    ]) + "\n", encoding="utf-8")
    usage = parse_codex_jsonl_usage(path)
    assert usage == {"model_turns_observed": 0, "usage": None, "usage_unknown": True}


def test_codex_direct_backend_uses_fake_cli_and_enforces_deadline(
        tmp_path, monkeypatch, offline_artifact_inventory):
    initial = tmp_path / "initial"
    initial.mkdir()
    subprocess.run(["git", "init", "-q", str(initial)], check=True)
    subprocess.run(["git", "-C", str(initial), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(initial), "config", "user.name", "Offline Test"], check=True)
    (initial / "README.md").write_text("initial tree\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(initial), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(initial), "commit", "-qm", "initial"], check=True)
    base_sha = subprocess.run(["git", "-C", str(initial), "rev-parse", "HEAD"],
                             check=True, capture_output=True, text=True).stdout.strip()
    instruction = tmp_path / "instruction.md"
    instruction.write_text("fake task", encoding="utf-8")
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,sys,time\n"
        "prompt=sys.stdin.read()\n"
        "if os.environ.get('ARE_TEST_CODEX_ARGS'): open(os.environ['ARE_TEST_CODEX_ARGS'],'w').write(json.dumps(sys.argv[1:]))\n"
        "os.makedirs('benchmarks/fake',exist_ok=True)\n"
        "open('benchmarks/fake/solution.py','w').write('final candidate')\n"
        "if 'sleep past deadline' in prompt: time.sleep(30)\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':7,'output_tokens':3}}),flush=True)\n",
        encoding="utf-8")
    fake_codex.chmod(0o755)
    _dispatch_fake_executables_through_python(monkeypatch, fake_codex)
    args_log = tmp_path / "codex-args.json"
    monkeypatch.setenv("ARE_TEST_CODEX_ARGS", str(args_log))
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="high",
        task_instruction=instruction, dev_command=["python", "fake_dev.py"],
        initial_repo=initial, base_sha=base_sha,
    )
    usage = UsageLedger(tmp_path / "usage.sqlite3")
    task = {"task_id": "task-fake", "adapter": {"candidate_path": "benchmarks/fake/solution.py"}}
    expired_root = tmp_path / "expired"
    expired_root.mkdir()
    expired = backend.run("arm-expired", task, expired_root,
                          time.time() - 1, usage)
    assert expired["status"] == "TIMED_OUT_BEFORE_CLONE"
    assert expired["final_artifact"]["status"] == "MISSING_OUTPUT"
    assert (expired_root / "final-artifacts").is_dir()

    complete_root = tmp_path / "complete"
    complete_root.mkdir()
    completed = backend.run("arm-fake", task, complete_root,
                            time.time() + 10, usage)
    assert completed["status"] == "COMPLETED"
    codex_args = json.loads(args_log.read_text(encoding="utf-8"))
    assert "--approve-for-me" in codex_args
    assert "--sandbox" not in codex_args
    assert completed["model_turns_observed"] == 1
    assert completed["usage"] == {"input_tokens": 7, "output_tokens": 3}
    assert completed["codex_log_limits"]["output_truncated"] is False
    assert completed["codex_log_limits"]["stdout_bytes_written"] <= completed["codex_log_limits"]["stdout_limit_bytes"]
    assert completed["codex_log_limits"]["stderr_bytes_written"] <= completed["codex_log_limits"]["stderr_limit_bytes"]
    assert (complete_root.parent / ".workspaces" / "arm-fake" / "README.md").read_text(encoding="utf-8") == "initial tree\n"
    assert completed["final_artifact"]["status"] == "CAPTURED"
    assert (complete_root / "final-artifacts" / "solution.py").read_text(encoding="utf-8") == "final candidate"

    (instruction).write_text("sleep past deadline", encoding="utf-8")
    timeout_root = tmp_path / "timeout"
    timeout_root.mkdir()
    # Leave time for Git and Python startup on Windows CI before testing the worker timeout.
    timed_out = backend.run("arm-timeout", task, timeout_root,
                            time.time() + 5, usage)
    assert timed_out["status"] == "TIMED_OUT"
    assert timed_out["model_turns_observed"] == 0
    assert timed_out["final_artifact"]["status"] == "CAPTURED"
    (timeout_root / "missing-snapshot").mkdir()
    missing = CodexDirectBackend.snapshot_final_artifacts(
        task=task, repo=timeout_root / "missing-repo", arm_root=timeout_root / "missing-snapshot",
    )
    assert missing["status"] == "MISSING_OUTPUT"
    assert missing["files"] == []
    assert missing["violations"] == []


def test_codex_direct_backend_caps_stdout_and_stderr_logs(tmp_path, monkeypatch,
                                                         offline_artifact_inventory):
    import benchmarks.autonomous_v01.runner as runner

    monkeypatch.setattr(runner, "CODEX_STDOUT_LOG_MAX_BYTES", 1024)
    monkeypatch.setattr(runner, "CODEX_STDERR_LOG_MAX_BYTES", 512)
    initial = tmp_path / "initial"
    initial.mkdir()
    subprocess.run(["git", "init", "-q", str(initial)], check=True)
    subprocess.run(["git", "-C", str(initial), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(initial), "config", "user.name", "Offline Test"], check=True)
    (initial / "README.md").write_text("initial tree\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(initial), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(initial), "commit", "-qm", "initial"], check=True)
    base_sha = subprocess.run(["git", "-C", str(initial), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
    instruction = tmp_path / "instruction.md"
    instruction.write_text("fake bounded-output task", encoding="utf-8")
    fake_codex = tmp_path / "fake-codex-output-flood"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "import os,sys\n"
        "os.makedirs('benchmarks/fake',exist_ok=True)\n"
        "open('benchmarks/fake/solution.py','w').write('final')\n"
        "sys.stdout.buffer.write(b'x'*200000); sys.stdout.flush()\n"
        "sys.stderr.buffer.write(b'y'*100000); sys.stderr.flush()\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    _dispatch_fake_executables_through_python(monkeypatch, fake_codex)
    backend = CodexDirectBackend(
        codex_binary=str(fake_codex), model="fake-model", reasoning="high",
        task_instruction=instruction, dev_command=["python", "fake_dev.py"],
        initial_repo=initial, base_sha=base_sha,
    )
    arm_root = tmp_path / "arm-capped-output"
    arm_root.mkdir()
    result = backend.run(
        "arm-capped-output", {"task_id": "task-fake",
                              "adapter": {"candidate_path": "benchmarks/fake/solution.py"}},
        arm_root, time.time() + 10, UsageLedger(tmp_path / "usage.sqlite3"),
    )
    assert result["status"] in {"FAILED_OUTPUT_LIMIT", "INTERRUPTED_UNKNOWN"}
    limits = result["codex_log_limits"]
    assert limits["stdout_truncated"] is True
    assert limits["stderr_truncated"] is True
    assert limits["output_truncated"] is True
    assert limits["stdout_bytes_written"] == 1024
    assert limits["stderr_bytes_written"] == 512
    assert (arm_root / "codex-events.jsonl").stat().st_size <= 1024
    assert (arm_root / "codex-stderr.log").stat().st_size <= 512
    assert result["usage_unknown"] is True


def test_snapshot_missing_output_root_is_missing_but_symlink_root_is_invalid(tmp_path):
    from benchmarks.autonomous_v01.runner import CodexDirectBackend, inventory_output_files

    repo = tmp_path / "repo"
    repo.mkdir()
    arm = tmp_path / "arm"
    arm.mkdir()
    task = {"adapter": {"candidate_path": "generated/answer.py"}}

    absent = CodexDirectBackend.snapshot_final_artifacts(task=task, repo=repo, arm_root=arm)
    assert absent["status"] == "MISSING_OUTPUT"
    assert absent["violations"] == []

    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "generated").symlink_to(outside, target_is_directory=True)
    files, violations = inventory_output_files(repo / "generated")
    assert files == []
    assert violations == ["output_root_missing_or_unsafe"]


def test_regular_file_guard_rejects_multiple_hard_links():
    import stat
    from types import SimpleNamespace

    from benchmarks.autonomous_v01.runner import _is_regular_single_link_file

    mode = stat.S_IFREG | 0o600
    assert _is_regular_single_link_file(SimpleNamespace(st_mode=mode, st_nlink=1))
    assert not _is_regular_single_link_file(SimpleNamespace(st_mode=mode, st_nlink=2))


def test_windows_reparse_point_metadata_is_classified_as_link():
    from types import SimpleNamespace

    from benchmarks.autonomous_v01.runner import _is_windows_reparse_point

    assert _is_windows_reparse_point(SimpleNamespace(st_file_attributes=0x400))
    assert not _is_windows_reparse_point(SimpleNamespace(st_file_attributes=0))


def test_full_backend_deadline_polling_uses_inherited_monotonic_deadline(tmp_path, monkeypatch):
    backend = object.__new__(BananLoopFullBackend)
    stdout, stderr = tmp_path / "out", tmp_path / "err"
    deadline = time.monotonic() + 0.15
    # Once the outer supervisor has translated the epoch, a wall-clock jump
    # must not affect the child stop decision.
    monkeypatch.setattr(autonomous_runner.time, "time", lambda: 0.0)
    status, _ = backend._run_until_deadline(
        [sys.executable, "-c", "import time; time.sleep(5)"], cwd=tmp_path,
        deadline_epoch=9999999999, deadline_monotonic=deadline,
        stdout_path=stdout, stderr_path=stderr,
    )
    assert status == "TIMED_OUT"


def test_full_backend_expired_approved_child_fails_closed_before_harbor(tmp_path):
    """Exercise the real Full dispatch path through its no-Harbor expiry gate."""
    import subprocess

    repo = tmp_path / "approved-child-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "baseline.txt").write_text("pinned\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "baseline.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "baseline"], check=True)
    source_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                capture_output=True, text=True).stdout.strip()

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    state = tmp_path / "state"
    child_db = state / "campaigns" / "child-expired" / "campaign.sqlite3"
    child_db.parent.mkdir(parents=True)
    child_db.write_bytes(b"approved child state")
    task = {
        "task_id": "budgeted-imputation-mcar50", "task_sha256": "a" * 64,
        "instruction_sha256": "b" * 64, "public_dev_image_id": "sha256:" + "c" * 64,
        "adapter": {"adapter_id": "budgeted-imputation-mcar50-public-v1",
                    "candidate_path": "solution.py"},
    }
    (runtime / f"{task['task_id']}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-task-runtime-v1",
        "task_id": task["task_id"],
        "adapter_id": task["adapter"]["adapter_id"],
        "candidate_path": task["adapter"]["candidate_path"],
        "task_sha256": task["task_sha256"],
        "instruction_sha256": task["instruction_sha256"],
        "public_dev_image_id": task["public_dev_image_id"],
    }), encoding="utf-8")
    harbor_marker = tmp_path / "harbor-was-called"
    fake_harbor = tmp_path / "fake-harbor"
    fake_harbor.write_text(f"#!/bin/sh\ntouch {harbor_marker}\n", encoding="utf-8")
    fake_harbor.chmod(0o755)
    backend = BananLoopFullBackend(
        initial_repo=repo, base_sha=source_sha, runtime_root=runtime, state_root=state,
        jobs_root=tmp_path / "jobs", manifest_sha256="d" * 64, harbor_binary=fake_harbor,
    )
    backend.series_protocol_continuation = {
        "repo_path": str(repo.resolve()), "state_root": str(state.absolute()),
        "child_campaign_id": "child-expired", "original_deadline_epoch": time.time() - 1,
    }
    arm_root = tmp_path / "arm"
    arm_root.mkdir()
    usage = UsageLedger(tmp_path / "usage.sqlite3")

    result = backend.run(
        "budgeted-imputation-mcar50--bananloop_full", task, arm_root,
        time.time() + 3600, usage,
    )

    assert result["status"] == "PROTOCOL_REJECTED"
    assert result["failure_reason"] == "approved Optimization child deadline is expired"
    assert result["final_artifact"]["status"] == "PARTIAL_INVALID"
    assert not harbor_marker.exists()


def test_full_backend_subprocess_can_import_repository_packages_outside_repo(tmp_path, monkeypatch):
    backend = object.__new__(BananLoopFullBackend)
    inherited_pythonpath = str(tmp_path / "existing-pythonpath")
    monkeypatch.setenv("PYTHONPATH", inherited_pythonpath)
    stdout, stderr = tmp_path / "import.out", tmp_path / "import.err"
    package_root = autonomous_runner.ROOT
    source_root = package_root / "src"
    expected_module = (autonomous_runner.ROOT / "benchmarks" / "autoresearchexam"
                       / "harbor_agent.py").resolve()
    status, code = backend._run_until_deadline(
        [sys.executable, "-c", (
            "import importlib.util, os; from pathlib import Path; import bananloop; "
            "spec=importlib.util.find_spec('benchmarks.autoresearchexam.harbor_agent'); "
            f"assert Path(spec.origin).resolve() == Path({str(expected_module)!r}); "
            f"assert Path(bananloop.__file__).resolve().is_relative_to(Path({str(source_root)!r})); "
            f"assert os.environ['PYTHONPATH'].split(os.pathsep)[:3] == "
            f"[{str(package_root)!r}, {str(source_root)!r}, {inherited_pythonpath!r}]"
        )],
        cwd=tmp_path, deadline_epoch=time.time() + 10,
        stdout_path=stdout, stderr_path=stderr,
    )
    assert (status, code) == ("COMPLETED", 0), stderr.read_text(encoding="utf-8")


def test_full_backend_harbor_interpreter_imports_pinned_agent_and_src_package(tmp_path, monkeypatch):
    harbor_python = autonomous_runner.HARBOR_BINARY.parent / "python"
    if not harbor_python.is_file():
        pytest.skip("the isolated Harbor Python environment is not installed")

    backend = object.__new__(BananLoopFullBackend)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "inherited-pythonpath"))
    stdout, stderr = tmp_path / "harbor-import.out", tmp_path / "harbor-import.err"
    source_root = autonomous_runner.ROOT / "src"
    status, code = backend._run_until_deadline(
        [str(harbor_python), "-c", (
            "import os; from pathlib import Path; import bananloop; "
            "from benchmarks.autoresearchexam.harbor_agent import AREBananLoopOptimizationAgent; "
            f"assert Path(bananloop.__file__).resolve().is_relative_to(Path({str(source_root)!r})); "
            "assert AREBananLoopOptimizationAgent.__module__ == "
            "'benchmarks.autoresearchexam.harbor_agent'; "
            f"assert os.environ['PYTHONPATH'].split(os.pathsep)[:2] == "
            f"[{str(autonomous_runner.ROOT)!r}, {str(source_root)!r}]"
        )],
        cwd=tmp_path, deadline_epoch=time.time() + 30,
        stdout_path=stdout, stderr_path=stderr,
    )
    assert (status, code) == ("COMPLETED", 0), stderr.read_text(encoding="utf-8")


def test_docker_image_inspection_fails_closed_on_socket_permission_denial(monkeypatch):
    from types import SimpleNamespace

    def denied(*args, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr=(
            "permission denied while trying to connect to the Docker API "
            "at unix:///var/run/docker.sock"))

    monkeypatch.setattr(autonomous_runner.subprocess, "run", denied)
    assert autonomous_runner.inspect_docker_image("pinned/image:tag") is None


def test_full_backend_preserves_partial_stage_logs_and_does_not_reset_deadline(tmp_path):
    backend = object.__new__(BananLoopFullBackend)
    deadline = time.monotonic() + 0.35
    prepare_out, prepare_err = tmp_path / "prepare.out", tmp_path / "prepare.err"
    status, code = backend._run_until_deadline(
        [sys.executable, "-c", "import sys,time; print('prepared-prefix',flush=True); time.sleep(.10)"],
        cwd=tmp_path, deadline_epoch=time.time() + 10, deadline_monotonic=deadline,
        stdout_path=prepare_out, stderr_path=prepare_err,
    )
    assert (status, code) == ("COMPLETED", 0)
    assert prepare_out.read_text().strip() == "prepared-prefix"

    harbor_out, harbor_err = tmp_path / "harbor.out", tmp_path / "harbor.err"
    status, _ = backend._run_until_deadline(
        [sys.executable, "-c", "import sys,time; print('partial-output',flush=True); print('partial-error',file=sys.stderr,flush=True); time.sleep(5)"],
        cwd=tmp_path, deadline_epoch=time.time() + 10, deadline_monotonic=deadline,
        stdout_path=harbor_out, stderr_path=harbor_err,
    )
    assert status == "TIMED_OUT"
    assert harbor_out.read_text().strip() == "partial-output"
    assert harbor_err.read_text().strip() == "partial-error"
    assert time.monotonic() >= deadline


def test_all_catalogue_candidates_exist_in_repository():
    from benchmarks.autonomous_v01.runner import ROOT
    tasks = json.loads(CATALOGUE.read_text())["tasks"]
    assert len(tasks) == 12
    for task in tasks:
        candidate = ROOT / task["adapter"]["candidate_path"]
        assert candidate.is_file() and not candidate.is_symlink(), task["task_id"]
        compile(candidate.read_bytes(), str(candidate), "exec")


def test_full_backend_explicit_explorer_approval_is_bounded_and_default_safe(tmp_path):
    kwargs = {
        "initial_repo": tmp_path,
        "base_sha": "0" * 40,
        "runtime_root": tmp_path,
        "state_root": tmp_path / "state",
        "jobs_root": tmp_path / "jobs",
        "manifest_sha256": "0" * 64,
    }
    default = BananLoopFullBackend(**kwargs)
    assert default._exploration_approval_args() == ["--approve-up-to-calls", "0"]
    approved = BananLoopFullBackend(**kwargs, approve_up_to_calls=1)
    assert approved._exploration_approval_args() == ["--approve-up-to-calls", "1"]
    with pytest.raises(ValueError, match="approve_up_to_calls"):
        BananLoopFullBackend(**kwargs, approve_up_to_calls=True)


def test_full_series_requires_the_exact_approved_protocol_output():
    from types import SimpleNamespace

    from benchmarks.autonomous_v01.runner import _series_protocol_approval_matches

    requirement = {
        "protocol_id": "pinned-protocol", "protocol_version": 3,
        "protocol_digest": "a" * 64, "source_snapshot_id": "b" * 40,
        "evaluator_bundle_sha256": "c" * 64, "proposal_digest": "e" * 64,
        "receipt_digest": "f" * 64, "approval_digest": "d" * 64,
    }
    protocol = SimpleNamespace(
        protocol_id="pinned-protocol", version=3,
        content_digest=lambda: "a" * 64, source_snapshot_id="b" * 40,
        evaluator_bundle_sha256="c" * 64,
    )
    receipt = SimpleNamespace(decision="APPROVE", approval_digest="d" * 64,
                              receipt_digest="f" * 64)

    class Authority:
        def approved_protocol(self, digest):
            assert digest == "d" * 64
            return SimpleNamespace(protocol=protocol, proposal_digest="e" * 64), receipt

    assert _series_protocol_approval_matches(Authority(), "d" * 64, requirement)
    assert not _series_protocol_approval_matches(
        Authority(), "d" * 64, {**requirement, "protocol_digest": "e" * 64})
    receipt.decision = "REJECT"
    assert not _series_protocol_approval_matches(Authority(), "d" * 64, requirement)


def test_full_backend_t2_handoff_requires_separate_explicit_opt_in(tmp_path, monkeypatch):
    kwargs = {
        "initial_repo": tmp_path,
        "base_sha": "0" * 40,
        "runtime_root": tmp_path,
        "state_root": tmp_path / "state",
        "jobs_root": tmp_path / "jobs",
        "manifest_sha256": "0" * 64,
    }
    monkeypatch.delenv("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="explicit public subscription opt-in"):
        BananLoopFullBackend(**kwargs, t2_transport_interruption=True)
    monkeypatch.setenv("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", "I_APPROVE_ONE_REAL_REQUEST")
    enabled = BananLoopFullBackend(**kwargs, t2_transport_interruption=True)
    assert enabled.t2_transport_interruption is True


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX-specific")
def test_full_backend_kills_process_group_after_term_leader_exits(monkeypatch):
    """A terminated group leader can exit while its grandchild keeps running."""
    import signal

    class ExitedLeader:
        pid = 4242

        def poll(self):
            return None

        def wait(self, timeout=None):
            # SIGTERM was enough for the leader; this says nothing about its
            # descendants, which are still members of the process group.
            return 0

    sent_signals = []
    def fake_killpg(pid, sig):
        sent_signals.append((pid, sig))
        if sig == 0:
            raise ProcessLookupError
    monkeypatch.setattr(autonomous_runner.os, "killpg", fake_killpg)

    BananLoopFullBackend._kill_process(ExitedLeader())

    assert sent_signals == [(4242, signal.SIGTERM), (4242, signal.SIGSTOP),
                            (4242, signal.SIGKILL), (4242, 0)]


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX-specific")
def test_full_backend_closes_inherited_pipe_when_term_ignoring_child_remains():
    """The child keeps the leader's stdout pipe open until the group is killed."""
    import select
    import signal

    child_code = (
        "import signal,time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('CHILD_READY', flush=True); "
        "time.sleep(60)"
    )
    leader_code = (
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable, '-c', " + repr(child_code) + "]); "
        "time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", leader_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=False,
        start_new_session=True,
    )
    try:
        ready, _, _ = select.select([process.stdout], [], [], 5)
        assert ready, "child did not become ready within five seconds"
        assert process.stdout.readline() == b"CHILD_READY\n"

        BananLoopFullBackend._kill_process(process)

        # EOF means both the leader and its inherited-pipe child have closed
        # the only pipe descriptor; checking the stream itself avoids relying
        # on platform-specific process table state for an orphaned child.
        readable, _, _ = select.select([process.stdout], [], [], 5)
        assert readable, "stdout remained open after process-group cleanup"
        assert os.read(process.stdout.fileno(), 1) == b""
        assert process.poll() is not None
    finally:
        # The group ID is this Popen's PID because it started a new session.
        # Restrict emergency cleanup to that group, and always reap the leader.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()



def test_usage_ledger_preserves_known_partial_totals_and_unknown_event(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.sqlite3")
    ledger.record("arm", "optimization", {
        "model_turns_observed": 3, "usage": {"input_tokens": 30, "output_tokens": 5},
        "usage_unknown": True,
    })
    report = ledger.summary()
    assert report["input_tokens"] == 30
    assert report["output_tokens"] == 5
    assert report["model_turns_observed"] == 3
    assert report["unknown_usage_events"] == 1
