from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from benchmarks.autonomous_v01.runner import ARM_SECONDS, TASK_IDS, canonical_sha
from benchmarks.autonomous_v01.series_authorization import (
    AUTHORIZER_ROLE, SeriesAdmissionError, authorization_signing_payload,
    build_authorization_request, consume_launch_id, revalidate_consumed_owner_authorization,
    verify_owner_authorization, create_local_owner_confirmation, create_chat_owner_confirmation,
    build_launch_configuration, validate_chat_authorization_record,
    trusted_runner_binding,
)
from benchmarks.v02_full.evidence import canonical_bytes, sign_evidence


@pytest.fixture
def prepared(tmp_path):
    repo = tmp_path / "candidate"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "source.txt").write_text("frozen candidate\n", encoding="utf-8")
    (repo / "solution.py").write_text("# frozen test candidate\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "source.txt", "solution.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    source_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
    manifest = {
        "schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "kind": "ARE_PREPARATION_ONLY", "launch_authorized": False,
        "candidate_source_sha": source_sha, "seconds_per_arm": ARM_SECONDS,
        "call_limit_policy": "OBSERVE_ONLY",
        "judge_policy": "after_all_24_arms_terminal_and_frozen",
        "model": "gpt-6-luna", "reasoning": "medium",
        "tasks": [{"pair_id": f"are-{index:02d}",
                    "task": {"task_id": task_id,
                             "adapter": {"candidate_path": "solution.py"},
                             "public_dev_image": f"test/{task_id}:v1",
                             "public_dev_image_id": "sha256:" + "a" * 64},
                    "arms": [{"system": system, "deadline_seconds": ARM_SECONDS,
                              "usage_policy": "OBSERVE_ONLY"}
                             for system in ("codex_direct", "bananloop_full")]}
                   for index, task_id in enumerate(TASK_IDS, 1)],
    }
    manifest["manifest_sha256"] = canonical_sha(manifest)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    preflight_path = tmp_path / "preflight.json"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    preflight_path.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "manifest_sha256": manifest["manifest_sha256"],
        "candidate_source_sha": source_sha,
        "eligible_task_ids": sorted(TASK_IDS), "planned_distinct_tasks": 12,
        "arms": 24, "arm_deadline_seconds": ARM_SECONDS,
        "call_limit_policy": "OBSERVE_ONLY",
        "codex_auth_status": "Logged in using ChatGPT",
        "codex_version": "codex-cli 0.174.0",
        "harbor_version": "0.25.0",
        "generated_at": now.isoformat().replace("+00:00", "Z"),
    }), encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    for task_id in TASK_IDS:
        source_root = tmp_path / "tasks" / task_id
        source_root.mkdir(parents=True)
        (source_root / "instruction.md").write_text("public test instruction\n", encoding="utf-8")
        (runtime / f"{task_id}.json").write_text(json.dumps({
            "source_task_root": str(source_root), "dev_command": ["true"],
        }), encoding="utf-8")
    harbor = tmp_path / "harbor"
    harbor.write_text("placeholder", encoding="utf-8")
    harbor.chmod(0o700)
    owner_key = Ed25519PrivateKey.generate()
    public_key = owner_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    trust_dir = tmp_path / "protected"
    trust_dir.mkdir(mode=0o700)
    trust_policy_path = trust_dir / "trust-policy.json"
    trust_policy_path.write_bytes(canonical_bytes({
        "schema_version": 1,
        "independent_principal_exclusions": ["are-operator"],
        "signers": [{"key_id": "are-owner", "principal_id": "are-owner",
                     "public_key_ed25519": public_key.hex(),
                     "permitted_roles": [AUTHORIZER_ROLE], "revoked": False}],
    }))
    trust_policy_path.chmod(0o600)
    request_path = tmp_path / "authorization-request.json"
    request = build_authorization_request(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=repo, runtime_root=runtime, codex_binary="codex",
        harbor_binary=harbor, python_binary="python3", launch_id="are-test-20261208",
        state_root=tmp_path / "used", result_root=tmp_path / "results",
        archive_root=tmp_path / "archive",
        trust_policy_path=trust_policy_path,
        expires_at=(now + timedelta(hours=30)).isoformat().replace("+00:00", "Z"),
    )
    request_path.write_text(json.dumps(request, sort_keys=True), encoding="utf-8")
    return locals()


def _write_receipt(prepared, *, payload=None):
    signed_payload = payload or authorization_signing_payload(prepared["request"])
    receipt_raw = sign_evidence({
        "schema_version": 1, "evidence_type": "SPEND_AUTHORIZATION",
        "subject_sha": canonical_sha(signed_payload), "conclusion": "ACCEPTED",
        "issuer_role": AUTHORIZER_ROLE, "payload": signed_payload,
    }, key_id="are-owner", principal_id="are-owner", private_key=prepared["owner_key"])
    receipt_path = prepared["tmp_path"] / "owner-receipt.json"
    receipt_path.write_bytes(receipt_raw)
    return receipt_path


def _verify(prepared, receipt_path, *, now=None):
    return verify_owner_authorization(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=receipt_path, trust_policy_path=prepared["trust_policy_path"], now=now,
        state_root=prepared["tmp_path"] / "used",
        result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive",
    )


def test_authorization_is_verified_against_protected_trust_and_exact_launch(prepared):
    receipt = _write_receipt(prepared)
    now = datetime.now(timezone.utc)
    admitted = _verify(prepared, receipt, now=now)
    assert admitted["status"] == "ADMITTED"
    assert admitted["manifest_sha256"] == prepared["manifest"]["manifest_sha256"]
    consumed = consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "used")
    assert consumed.is_file()
    with pytest.raises(SeriesAdmissionError, match="already been consumed"):
        consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "used")


def test_missing_or_changed_ready_preflight_fails_before_admission(prepared):
    receipt = _write_receipt(prepared)
    preflight = json.loads(prepared["preflight_path"].read_text())
    preflight["status"] = "PREP_BLOCKED"
    prepared["preflight_path"].write_text(json.dumps(preflight))
    with pytest.raises(SeriesAdmissionError, match="preflight is not READY"):
        _verify(prepared, receipt)


def test_tampered_authorization_signature_fails(prepared):
    receipt = _write_receipt(prepared)
    raw = bytearray(receipt.read_bytes())
    raw[-4] = ord("0") if raw[-4] != ord("0") else ord("1")
    receipt.write_bytes(raw)
    with pytest.raises(SeriesAdmissionError):
        _verify(prepared, receipt)


def test_authorization_is_bound_to_exact_request_bytes(prepared):
    receipt = _write_receipt(prepared)
    request_path = prepared["request_path"]
    request = json.loads(request_path.read_text())
    request["launch_configuration"]["task_ids"] = []
    request_path.write_text(json.dumps(request, sort_keys=True))
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs"):
        _verify(prepared, receipt)


def test_launch_config_separates_trusted_runner_from_immutable_candidate(prepared):
    config = build_launch_configuration(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        trust_policy_path=None, state_root=prepared["tmp_path"] / "trusted-state",
        result_root=prepared["tmp_path"] / "trusted-results",
        archive_root=prepared["tmp_path"] / "trusted-archive",
    )
    binding = trusted_runner_binding()
    command = config["command"]
    assert config["candidate_checkout"] == str(prepared["repo"].resolve())
    assert config["working_directory"] == binding["checkout"]
    assert config["trusted_runner_checkout"] == binding["checkout"]
    assert config["trusted_runner_sha"] == binding["source_sha"]
    assert config["trusted_runner_tree_sha256"] == binding["tree_sha256"]
    assert config["working_directory"] != config["candidate_checkout"]
    assert command[command.index("--trusted-runner-checkout") + 1] == binding["checkout"]
    assert command[command.index("--trusted-runner-sha") + 1] == binding["source_sha"]
    assert command[command.index("--trusted-runner-tree-sha256") + 1] == binding["tree_sha256"]


@pytest.mark.skipif(os.name == "nt", reason="local audit receipt requires POSIX ownership semantics")
def test_launch_receipt_rejects_trusted_runner_pin_tampering(prepared):
    receipt_path, _ = _local_receipt(prepared, launch_id="local-trusted-runner-tamper")
    receipt = json.loads(receipt_path.read_text())
    receipt["launch_configuration"]["trusted_runner_sha"] = "0" * 40
    receipt_path.write_text(json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n")
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs"):
        _verify_local(prepared, receipt_path)
    assert not (prepared["tmp_path"] / "local-used" / "local-trusted-runner-tamper.json").exists()


@pytest.mark.parametrize("field,bad_value", [
    ("trusted_runner_checkout", "/tmp/untrusted-runner"),
    ("trusted_runner_tree_sha256", "0" * 64),
])
@pytest.mark.skipif(os.name == "nt", reason="local audit receipt requires POSIX ownership semantics")
def test_launch_receipt_rejects_trusted_runner_path_or_tree_substitution(prepared, field, bad_value):
    receipt_path, _ = _local_receipt(prepared, launch_id=f"local-runner-{field}")
    receipt = json.loads(receipt_path.read_text())
    receipt["launch_configuration"][field] = bad_value
    receipt_path.write_text(json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n")
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs"):
        _verify_local(prepared, receipt_path)
    assert not (prepared["tmp_path"] / "local-used" / f"local-runner-{field}.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="local audit receipt requires POSIX ownership semantics")
def test_launch_receipt_rejects_candidate_checkout_path_substitution(prepared):
    receipt_path, _ = _local_receipt(prepared, launch_id="local-candidate-path-substitution")
    alternate = prepared["tmp_path"] / "alternate-candidate-path"
    subprocess.run(["git", "clone", "--quiet", str(prepared["repo"]), str(alternate)], check=True)
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs"):
        verify_owner_authorization(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=alternate, runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            authorization_path=receipt_path, trust_policy_path=None,
            state_root=prepared["tmp_path"] / "local-used",
            result_root=prepared["tmp_path"] / "local-results",
            archive_root=prepared["tmp_path"] / "local-archive",
        )
    assert not (prepared["tmp_path"] / "local-used" / "local-candidate-path-substitution.json").exists()


def test_authorized_dispatcher_freezes_all_24_before_scoring_and_reindexes(prepared):
    import hashlib

    from benchmarks.autonomous_v01.production_series import run_authorized_series, verify_archive_index

    receipt = _write_receipt(prepared)
    dispatches, scores = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest, preflight):
        assert candidate.is_dir() and manifest.is_file() and preflight.is_file()
        arm_id = f"{task['task_id']}--{system}"
        dispatches.append(arm_id)
        artifact_dir = arm_root / "final-artifacts"
        artifact_dir.mkdir()
        data = (arm_id + "\n").encode()
        (artifact_dir / "result.txt").write_bytes(data)
        return {"status": "COMPLETED", "final_artifact": {
            "status": "CAPTURED", "files": [{"path": "result.txt",
                "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}]}}

    def scorer(task_id, files):
        assert len(dispatches) == 24
        scores.append(task_id)
        return len(files["result.txt"])

    result = run_authorized_series(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive", dispatch_arm=dispatch, scorer=scorer,
    )
    assert result["status"] == "ARCHIVED_AND_SCORED"
    assert len(dispatches) == 24 and len(scores) == 24
    assert len(result["scores"]) == 12
    archive = prepared["tmp_path"] / "archive"
    assert verify_archive_index(archive)
    assert (archive / "global-freeze.json").is_file()
    assert (archive / "admission.json").is_file()
    assert (archive / "observed-usage.sqlite3").is_file()
    # A post-freeze mutation is detected by the rebuilt SHA index.
    (archive / "scores" / f"{scores[0]}.json").write_text("{}\n")
    assert not verify_archive_index(archive)


def test_authorized_dispatcher_stops_on_unknown_without_scoring_or_replay(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_series

    receipt = _write_receipt(prepared)
    calls, score_calls = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest, preflight):
        calls.append((task["task_id"], system))
        return {"status": "INTERRUPTED_UNKNOWN", "usage_unknown": True}

    result = run_authorized_series(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive", dispatch_arm=dispatch,
        scorer=lambda *_: score_calls.append(True) or 1,
    )
    assert result["status"] == "STOPPED_UNKNOWN"
    assert len(calls) == 1 and score_calls == []
    assert result["arm_receipts"] == 24 and result["unlaunched_arms"] == 23
    assert not (prepared["tmp_path"] / "archive").exists()


def test_authorized_dispatcher_invalid_receipt_has_zero_dispatch_side_effects(prepared):
    from benchmarks.autonomous_v01.production_series import real_arm_dispatcher, run_authorized_series

    calls = []
    with pytest.raises(SeriesAdmissionError, match="owner receipt"):
        run_authorized_series(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=prepared["tmp_path"] / "missing-receipt.json",
            trust_policy_path=prepared["trust_policy_path"], codex_binary="codex",
            harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
            archive_root=prepared["tmp_path"] / "archive",
            dispatch_arm=lambda *args: calls.append(args), scorer=lambda *_: 1,
        )
    assert calls == []
    actual_launcher = real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        state_root=prepared["tmp_path"] / "used", jobs_root=prepared["tmp_path"] / "jobs",
        harbor_binary=prepared["harbor"], python_binary="python3", model="gpt-6-luna",
        reasoning="medium", manifest_path=prepared["manifest_path"],
        preflight_path=prepared["preflight_path"],
        authorization_path=prepared["tmp_path"] / "missing-receipt.json",
        trust_policy_path=prepared["trust_policy_path"],
        result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
    )
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        actual_launcher({"task_id": "unused"}, "codex_direct", prepared["tmp_path"] / "direct-arm",
                        9999999999, object(),
                        prepared["repo"], prepared["manifest_path"], prepared["preflight_path"])
    assert not (prepared["tmp_path"] / "direct-arm").exists()


def _local_challenge(prepared, *, now, launch_id, expires_at):
    from benchmarks.autonomous_v01.series_authorization import sha256_file

    config = build_launch_configuration(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        trust_policy_path=None, state_root=prepared["tmp_path"] / "local-used",
        result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive",
        authorization_path=prepared["tmp_path"] / "local-auth" / "owner-receipt.json",
    )
    policy = {"arm_count": 24, "seconds_per_arm": ARM_SECONDS,
              "usage_policy": "OBSERVE_ONLY", "paid_api": False,
              "estimated_spend": "UNKNOWN", "provider_enforced_spend_cap": "NONE_CONFIRMED",
              "provider_fallback": False, "hard_call_or_iteration_cap": False,
              "scoring": "after_all_24_arms_terminal_and_frozen",
              "rpdi14_authorization": "NOT_GRANTED_OR_IMPLIED"}
    subject = {"manifest_sha256": prepared["manifest"]["manifest_sha256"],
               "preflight_sha256": sha256_file(prepared["preflight_path"]),
               "source_commit": prepared["manifest"]["candidate_source_sha"],
               "launch_configuration_sha256": canonical_sha(config),
               "launch_id": launch_id,
               "execution_policy_sha256": canonical_sha(policy),
               "expires_at": expires_at}
    return canonical_sha(subject)


def _local_receipt(prepared, *, now=None, launch_id="local-test-20261208", lifetime=12):
    from benchmarks.autonomous_v01.series_authorization import sha256_file

    now = now or datetime.now(timezone.utc).replace(microsecond=0)
    expiry = (now + timedelta(hours=lifetime)).isoformat().replace("+00:00", "Z")
    reviewed_sha = _local_challenge(prepared, now=now, launch_id=launch_id, expires_at=expiry)
    path = prepared["tmp_path"] / "local-auth" / "owner-receipt.json"
    result = create_local_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        launch_id=launch_id, state_root=prepared["tmp_path"] / "local-used",
        result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive", receipt_path=path,
        expires_at=expiry, confirmation="OK", reviewed_subject_sha256=reviewed_sha, now=now,
    )
    return path, result


def _verify_local(prepared, path, *, now=None, batch_index=None):
    return verify_owner_authorization(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=path, trust_policy_path=None,
        state_root=prepared["tmp_path"] / "local-used",
        result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive", now=now,
        batch_index=batch_index,
    )


def _chat_grant(prepared, *, batch_indices=(1, 2, 3), authorization_task_id="task-chat-test",
                dispatch_id="dispatch-chat-test", authorization_statement=None,
                grant_directory="chat-grant"):
    from benchmarks.autonomous_v01.series_authorization import (
        CHAT_AUTHORIZATION_PROVENANCE, CHAT_AUTHORIZATION_SCHEMA,
    )

    manifest = json.loads(prepared["manifest_path"].read_text())
    ordered = [f"{pair['task']['task_id']}--{arm['system']}"
               for pair in manifest["tasks"] for arm in pair["arms"]]
    short_profile = manifest.get("execution_profile_id") == "BL-043-12x2-600s-v1"
    batch_size = 2 if short_profile else 3
    batches = [ordered[index:index + batch_size] for index in range(0, 24, batch_size)]
    manifest["dispatch_plan"] = {
        "schema": "bananloop-autonomous-v01-24-arm-batch-plan-v1",
        "batch_size": batch_size, "batch_count": len(batches), "ordered_arm_ids": ordered,
        "batches": [{"batch_index": index, "arm_ids": ids}
                    for index, ids in enumerate(batches, start=1)],
        "unlaunched_status": "NOT_LAUNCHED",
        "scoring_barrier": "after_all_24_terminal_results_and_global_freeze",
    }
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items()
                                                  if k != "manifest_sha256"})
    prepared["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    preflight = json.loads(prepared["preflight_path"].read_text())
    preflight["manifest_sha256"] = manifest["manifest_sha256"]
    if short_profile:
        preflight["execution_profile_id"] = "BL-043-12x2-600s-v1"
        preflight["arm_deadline_seconds"] = 600
    prepared["preflight_path"].write_text(json.dumps(preflight), encoding="utf-8")
    approved = [arm for batch_index in batch_indices for arm in batches[batch_index - 1]]
    prior_indices = (list(range(1, max(batch_indices))) if short_profile else
                     [] if tuple(batch_indices) in ((1,), (1, 2, 3)) else [1, 2, 3])
    prior_arms = [arm for index in prior_indices for arm in batches[index - 1]]
    remaining = ordered[max(batch_indices) * batch_size:]
    scope = {"manifest_sha256": manifest["manifest_sha256"],
             "approved_batch_indices": list(batch_indices), "approved_arm_ids": approved,
             "remaining_not_authorized_arm_ids": remaining,
             "sequential_only": True, "stop_on_unknown": True,
             "scoring_barrier": "all_24_terminal_and_globally_frozen"}
    if prior_indices:
        scope["previously_authorized_batch_indices"] = prior_indices
        scope["previously_authorized_arm_ids"] = prior_arms
    grant = {
        "schema": CHAT_AUTHORIZATION_SCHEMA,
        "authorization_provenance": CHAT_AUTHORIZATION_PROVENANCE,
        "authorization_task_id": authorization_task_id,
        "dispatch_id": dispatch_id,
        "manifest_sha256": manifest["manifest_sha256"],
        "candidate_source_sha": manifest["candidate_source_sha"],
        "model": "gpt-6-luna", "seconds_per_arm": 600 if short_profile else ARM_SECONDS,
        "usage_policy": "OBSERVE_ONLY", "estimated_spend": "UNKNOWN",
        "provider_enforced_spend_cap": "NONE_CONFIRMED",
        "approved_batch_indices": list(batch_indices), "approved_arm_ids": approved,
        "only_authorized_batch_indices": list(batch_indices),
        "remaining_not_authorized_arm_ids": remaining,
        "sequential_only": True, "stop_on_unknown": True,
        "scoring_barrier": "all_24_terminal_and_globally_frozen",
        "authorization_statement": (authorization_statement or
                                     "User explicitly authorized batches 1-3 (9 of 24); later batches require a new instruction."),
        "scope_sha256": canonical_sha(scope),
    }
    if short_profile:
        grant["execution_profile_id"] = "BL-043-12x2-600s-v1"
    if prior_indices:
        grant["previously_authorized_batch_indices"] = prior_indices
        grant["previously_authorized_arm_ids"] = prior_arms
    path = prepared["tmp_path"] / grant_directory / "authorization.json"
    path.parent.mkdir(mode=0o700)
    path.write_text(json.dumps(grant, sort_keys=True, separators=(",", ":")) + "\n")
    path.chmod(0o600)
    prepared["manifest"] = manifest
    prepared["chat_grant_path"] = path
    return path


def _offline_protocol_handoff(**kwargs):
    manifest = kwargs["manifest"]
    batch_index = kwargs["batch_index"]
    arm_ids = manifest["dispatch_plan"]["batches"][batch_index - 1]["arm_ids"]
    digest = canonical_sha({"manifest_sha256": manifest["manifest_sha256"],
                            "batch_index": batch_index, "arm_ids": arm_ids})
    return {"status": "SERIES_PROTOCOL_COVERAGE_VERIFIED", "handoff_sha256": digest,
            "manifest_sha256": manifest["manifest_sha256"], "batch_index": batch_index,
            "arm_bindings": [{"arm_id": arm_id, "authority": "OFFLINE_TEST_FIXTURE"}
                             for arm_id in arm_ids]}


def _offline_protocol_handoff_file(prepared):
    manifest = json.loads(prepared["manifest_path"].read_text())
    if "dispatch_plan" not in manifest:
        ordered = [f"{pair['task']['task_id']}--{arm['system']}"
                   for pair in manifest["tasks"] for arm in pair["arms"]]
        batches = [ordered[index:index + 3] for index in range(0, 24, 3)]
        manifest["dispatch_plan"] = {
            "schema": "bananloop-autonomous-v01-24-arm-batch-plan-v1",
            "batch_size": 3, "batch_count": 8, "ordered_arm_ids": ordered,
            "batches": [{"batch_index": index, "arm_ids": ids}
                        for index, ids in enumerate(batches, 1)],
            "unlaunched_status": "NOT_LAUNCHED",
            "scoring_barrier": "after_all_24_terminal_results_and_global_freeze",
        }
        manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items()
                                                       if k != "manifest_sha256"})
        prepared["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
        prepared["manifest"] = manifest
        preflight = json.loads(prepared["preflight_path"].read_text())
        preflight["manifest_sha256"] = manifest["manifest_sha256"]
        prepared["preflight_path"].write_text(json.dumps(preflight), encoding="utf-8")
    path = prepared["tmp_path"] / "offline-protocol-handoff.json"
    path.write_text("offline test evidence\n", encoding="utf-8")
    return path


def _stub_protocol_handoff_verifier(monkeypatch, prepared):
    import benchmarks.autonomous_v01.series_protocol_admission as protocol_admission

    monkeypatch.setattr(protocol_admission, "verify_series_protocol_handoff",
                        lambda **kwargs: _offline_protocol_handoff(
                            manifest=json.loads(prepared["manifest_path"].read_text()),
                            batch_index=kwargs["batch_index"]))


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_chat_authorization_is_manifest_bound_one_use_and_has_no_simulated_confirmation(prepared):
    grant_path = _chat_grant(prepared)
    receipt_path = prepared["tmp_path"] / "chat-auth" / "owner-receipt.json"
    receipt = create_chat_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=prepared["tmp_path"] / "chat-used",
        result_root=prepared["tmp_path"] / "chat-results",
        archive_root=prepared["tmp_path"] / "chat-archive", receipt_path=receipt_path,
        chat_authorization_path=grant_path, batch_index=1, now=prepared["now"],
    )
    assert receipt["authorization_provenance"] == "user authorization via chat, executed by agent"
    assert receipt["authorization_mode"] == "CHAT_USER_AUTHORIZATION_AUDIT_ONLY"
    assert "confirmation" not in receipt and "confirmed_at" not in receipt
    admitted = verify_owner_authorization(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=receipt_path, trust_policy_path=None,
        state_root=prepared["tmp_path"] / "chat-used",
        result_root=prepared["tmp_path"] / "chat-results",
        archive_root=prepared["tmp_path"] / "chat-archive", now=prepared["now"],
        batch_index=1,
    )
    assert admitted["status"] == "ADMITTED_CHAT_AUTHORIZATION_AUDIT_ONLY"
    assert admitted["authorized_batch_indices"] == [1, 2, 3]
    used = consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "chat-used")
    assert used.is_file()
    with pytest.raises(SeriesAdmissionError, match="already been consumed"):
        consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "chat-used")
    with pytest.raises(SeriesAdmissionError, match="does not authorize this batch"):
        verify_owner_authorization(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            authorization_path=receipt_path, trust_policy_path=None,
            state_root=prepared["tmp_path"] / "chat-used",
            result_root=prepared["tmp_path"] / "chat-results",
            archive_root=prepared["tmp_path"] / "chat-archive", now=prepared["now"],
            batch_index=4,
        )


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_chat_authorization_can_be_scoped_to_exactly_one_batch(prepared):
    grant_path = _chat_grant(
        prepared, batch_indices=(1,), authorization_task_id="task-exact-batch-chat",
        dispatch_id="dispatch-exact-batch-chat",
        authorization_statement=(
            "User authorized only batch 1 of this fresh isolated series; no later batch or scoring."
        ),
    )
    grant = json.loads(grant_path.read_text())
    scope = validate_chat_authorization_record(
        grant, manifest=prepared["manifest"], batch_index=1,
    )
    assert scope["approved_batch_indices"] == [1]
    assert scope["approved_arm_ids"] == prepared["manifest"]["dispatch_plan"]["batches"][0]["arm_ids"]
    assert len(scope["approved_arm_ids"]) == 3
    assert len(scope["remaining_not_authorized_arm_ids"]) == 21

    for batch_index in (2, 3, 4):
        with pytest.raises(SeriesAdmissionError, match="does not authorize this batch"):
            validate_chat_authorization_record(
                grant, manifest=prepared["manifest"], batch_index=batch_index,
            )
    for forbidden in ([1, 2], [1, 2, 3, 4], [5], [True]):
        tampered = dict(grant, approved_batch_indices=forbidden,
                        only_authorized_batch_indices=forbidden)
        with pytest.raises(SeriesAdmissionError, match="limited to exact batch 1"):
            validate_chat_authorization_record(tampered, manifest=prepared["manifest"])


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_chat_continuation_authorizes_exactly_batch_four_and_preserves_prior_authorization(prepared):
    grant_path = _chat_grant(
        prepared, batch_indices=(4,), authorization_task_id="task-current-user-chat",
        dispatch_id="dispatch-current-user-chat",
        authorization_statement="User authorized one new batch (batch 4) via chat; agent records and executes it.",
    )
    grant = json.loads(grant_path.read_text())
    scope = validate_chat_authorization_record(grant, manifest=prepared["manifest"], batch_index=4)
    assert grant["approved_arm_ids"] == prepared["manifest"]["dispatch_plan"]["batches"][3]["arm_ids"]
    assert len(grant["remaining_not_authorized_arm_ids"]) == 12
    assert grant["previously_authorized_batch_indices"] == [1, 2, 3]
    assert len(grant["previously_authorized_arm_ids"]) == 9
    assert scope["approved_batch_indices"] == [4]
    for forbidden in ([4, 5], [4, 5, 6], [7], [8], [True]):
        tampered = dict(grant, approved_batch_indices=forbidden,
                        only_authorized_batch_indices=forbidden)
        with pytest.raises(SeriesAdmissionError, match="limited to exact batch 1"):
            validate_chat_authorization_record(tampered, manifest=prepared["manifest"])
    prior_scope_removed = dict(grant)
    prior_scope_removed.pop("previously_authorized_batch_indices")
    prior_scope_removed.pop("previously_authorized_arm_ids")
    with pytest.raises(SeriesAdmissionError, match="arm list differs"):
        validate_chat_authorization_record(prior_scope_removed, manifest=prepared["manifest"])
    bool_expansion = dict(grant, approved_batch_indices=[1, 2, 3],
                          only_authorized_batch_indices=[True, 2, 3])
    with pytest.raises(SeriesAdmissionError, match="limited to exact batch 1"):
        validate_chat_authorization_record(bool_expansion, manifest=prepared["manifest"])


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_chat_authorized_execute_never_reads_or_simulates_interactive_input(prepared, monkeypatch):
    import benchmarks.autonomous_v01.production_series as production_series

    grant_path = _chat_grant(prepared)
    protocol_handoff_path = _offline_protocol_handoff_file(prepared)
    _stub_protocol_handoff_verifier(monkeypatch, prepared)
    auth_path = prepared["tmp_path"] / "chat-cli-auth" / "owner-receipt.json"
    result_root = prepared["tmp_path"] / "chat-cli-results"
    archive_root = prepared["tmp_path"] / "chat-cli-archive"
    state_root = prepared["tmp_path"] / "chat-cli-state"
    observed = {}
    monkeypatch.setattr(production_series, "public_dev_scorer", lambda **_: lambda *_args: 0)

    def run_batch(**kwargs):
        observed.update(kwargs)
        return {"status": "TEST_CHAT_AUTHORIZED_NO_DISPATCH"}

    monkeypatch.setattr(production_series, "run_authorized_batch", run_batch)
    result = production_series.execute_production_cli(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=auth_path, trust_policy_path=None,
        authorization_mode="chat-audit", batch_index=1,
        protocol_handoff_path=protocol_handoff_path,
        chat_authorization_path=grant_path, codex_binary="codex",
        harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        input_fn=lambda _: pytest.fail("chat authorization must not simulate typed input"),
    )
    assert result["status"] == "TEST_CHAT_AUTHORIZED_NO_DISPATCH"
    assert observed["batch_index"] == 1
    receipt = json.loads(auth_path.read_text())
    assert "confirmation" not in receipt
    assert receipt["authorization_provenance"] == "user authorization via chat, executed by agent"


def test_full_protocol_handoff_holds_execute_before_owner_authorization_or_provider(prepared, monkeypatch):
    import benchmarks.autonomous_v01.production_series as production_series
    import benchmarks.autonomous_v01.series_authorization as series_authorization
    import benchmarks.autonomous_v01.series_protocol_admission as protocol_admission

    fake_trusted_runner = {"checkout": str(prepared["repo"]), "source_sha": "a" * 40,
                           "tree_sha256": "b" * 64}
    monkeypatch.setattr(series_authorization, "trusted_runner_binding", lambda: fake_trusted_runner)
    monkeypatch.setattr(series_authorization, "validate_trusted_runner_context", lambda **_: None)
    monkeypatch.setattr(protocol_admission, "verify_series_protocol_handoff", lambda **_: {
        "status": "SERIES_PROTOCOL_COVERAGE_VERIFIED", "handoff_sha256": "c" * 64,
        "manifest_sha256": prepared["manifest"]["manifest_sha256"], "batch_index": 1,
        "arm_bindings": [{"arm_id": "some-task--bananloop_full",
                          "authority": "DURABLE_VERIFIER_APPROVAL"}],
    })
    auth_path = prepared["tmp_path"] / "full-held" / "owner-receipt.json"
    roots = [prepared["tmp_path"] / "full-held-state",
             prepared["tmp_path"] / "full-held-results",
             prepared["tmp_path"] / "full-held-archive"]

    with pytest.raises(SeriesAdmissionError, match="batch denied before provider calls"):
        production_series.execute_production_cli(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=auth_path, trust_policy_path=None,
            authorization_mode="local-interactive", batch_index=1,
            protocol_handoff_path=prepared["tmp_path"] / "unused-handoff.json",
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=roots[0], result_root=roots[1], archive_root=roots[2],
            input_fn=lambda _: pytest.fail("owner prompt must not run for unsupported Full handoff"),
        )

    assert not auth_path.exists()
    assert all(not path.exists() for path in roots)


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_pre_dispatch_smoke_verifies_grant_without_provider_evaluator_or_reservation(
        prepared, monkeypatch, capsys):
    import benchmarks.autonomous_v01.production_series as production_series
    import benchmarks.autonomous_v01.runner as runner

    grant_path = _chat_grant(prepared)
    protocol_handoff_path = _offline_protocol_handoff_file(prepared)
    _stub_protocol_handoff_verifier(monkeypatch, prepared)
    auth_path = prepared["tmp_path"] / "pre-dispatch-auth" / "owner-receipt.json"
    roots = {name: prepared["tmp_path"] / f"pre-dispatch-{name}"
             for name in ("used", "results", "archive")}
    monkeypatch.setattr(production_series, "run_authorized_batch",
                        lambda **_: pytest.fail("pre-dispatch smoke must not enter the arm runner"))
    monkeypatch.setattr(production_series, "real_arm_dispatcher",
                        lambda **_: pytest.fail("pre-dispatch smoke must not construct a provider dispatcher"))
    monkeypatch.setattr(production_series, "public_dev_scorer",
                        lambda **_: pytest.fail("pre-dispatch smoke must not construct an evaluator"))
    config = build_launch_configuration(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=auth_path, authorization_mode="chat-audit", batch_index=1,
        chat_authorization_path=grant_path, trust_policy_path=None,
        series_protocol_handoff_path=protocol_handoff_path,
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=roots["used"], result_root=roots["results"], archive_root=roots["archive"],
    )
    monkeypatch.setattr(runner.sys, "argv",
                        [config["command"][2], *config["command"][3:], "--pre-dispatch-check"])
    assert runner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "PREDISPATCH_READY_NO_DISPATCH"
    assert result["provider_call_started"] is False and result["evaluator_started"] is False
    assert result["trusted_runner_checkout"] != result["candidate_checkout"]
    assert auth_path.is_file()  # Auditable admission record only; no consumption.
    assert not roots["used"].exists() and not roots["results"].exists() and not roots["archive"].exists()


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_pre_dispatch_smoke_rejects_runner_context_substitution_before_receipt(prepared):
    import benchmarks.autonomous_v01.production_series as production_series

    grant_path = _chat_grant(prepared)
    auth_path = prepared["tmp_path"] / "bad-runner-context" / "owner-receipt.json"
    binding = trusted_runner_binding()
    with pytest.raises(SeriesAdmissionError, match="trusted runner checkout, SHA, tree, or working directory"):
        production_series.execute_production_cli(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=auth_path, trust_policy_path=None,
            authorization_mode="chat-audit", batch_index=1,
            chat_authorization_path=grant_path, codex_binary="codex",
            harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "bad-runner-used",
            result_root=prepared["tmp_path"] / "bad-runner-results",
            archive_root=prepared["tmp_path"] / "bad-runner-archive",
            trusted_runner_checkout=prepared["repo"],
            trusted_runner_sha=binding["source_sha"],
            trusted_runner_tree_sha256=binding["tree_sha256"], pre_dispatch_only=True,
        )
    assert not auth_path.exists()
    assert not (prepared["tmp_path"] / "bad-runner-used").exists()


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_chat_grant_tamper_and_scope_expansion_are_rejected(prepared):
    grant_path = _chat_grant(prepared)
    grant = json.loads(grant_path.read_text())
    grant["approved_batch_indices"] = [1, 2, 3, 4]
    grant["only_authorized_batch_indices"] = [1, 2, 3, 4]
    grant["approved_arm_ids"] = grant["approved_arm_ids"] + [
        prepared["manifest"]["dispatch_plan"]["batches"][3]["arm_ids"][0]]
    grant["scope_sha256"] = canonical_sha({
        "manifest_sha256": grant["manifest_sha256"],
        "approved_batch_indices": grant["approved_batch_indices"],
        "approved_arm_ids": grant["approved_arm_ids"],
        "remaining_not_authorized_arm_ids": grant["remaining_not_authorized_arm_ids"],
        "sequential_only": True, "stop_on_unknown": True,
        "scoring_barrier": "all_24_terminal_and_globally_frozen",
    })
    grant_path.write_text(json.dumps(grant, sort_keys=True, separators=(",", ":")) + "\n")
    with pytest.raises(SeriesAdmissionError, match="limited to exact batch 1"):
        create_chat_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "chat-tamper-state",
            result_root=prepared["tmp_path"] / "chat-tamper-results",
            archive_root=prepared["tmp_path"] / "chat-tamper-archive",
            receipt_path=prepared["tmp_path"] / "chat-tamper-auth" / "owner-receipt.json",
            chat_authorization_path=grant_path, batch_index=4, now=prepared["now"],
        )


def test_local_owner_confirmation_records_noncryptographic_explicit_audit_and_is_single_use(prepared):
    path, receipt = _local_receipt(prepared)
    assert receipt["assurance"] == "LOCAL_INTERACTIVE_AUDIT_ONLY_NOT_CRYPTOGRAPHIC_IDENTITY"
    assert "does not prove who confirmed" in receipt["notice"]
    admitted = _verify_local(prepared, path, now=datetime.now(timezone.utc))
    assert admitted["status"] == "ADMITTED_LOCAL_AUDIT_ONLY"
    assert admitted["launch_id"] == "local-test-20261208"
    assert admitted["assurance"] == "LOCAL_INTERACTIVE_AUDIT_ONLY_NOT_CRYPTOGRAPHIC_IDENTITY"
    assert receipt["execution_policy"]["rpdi14_authorization"] == "NOT_GRANTED_OR_IMPLIED"
    from benchmarks.autonomous_v01.series_authorization import consume_launch_id
    used = consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "local-used")
    assert used.is_file()
    late = prepared["now"] + timedelta(hours=2)
    assert revalidate_consumed_owner_authorization(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=path, trust_policy_path=None,
        state_root=prepared["tmp_path"] / "local-used",
        result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive", now=late,
    ) == admitted
    with pytest.raises(SeriesAdmissionError, match="already been consumed"):
        consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "local-used")


def test_local_launch_id_is_consumed_atomically_under_concurrency(prepared):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from benchmarks.autonomous_v01.series_authorization import consume_launch_id

    _, receipt = _local_receipt(prepared, launch_id="local-concurrent-launch")
    admitted = _verify_local(prepared, prepared["tmp_path"] / "local-auth" / "owner-receipt.json")
    barrier = Barrier(2)

    def consume_once():
        barrier.wait()
        try:
            return consume_launch_id(admitted=admitted,
                                    state_root=prepared["tmp_path"] / "local-used")
        except SeriesAdmissionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: consume_once(), range(2)))
    assert sum(outcome is not None for outcome in outcomes) == 1
    assert list((prepared["tmp_path"] / "local-used").glob("*.json")) == [
        prepared["tmp_path"] / "local-used" / f"{receipt['subject']['launch_id']}.json"]


def test_local_owner_confirmation_runs_synthetic_series_without_external_trust_policy(prepared):
    import hashlib
    from benchmarks.autonomous_v01.production_series import run_authorized_series, verify_archive_index

    receipt, _ = _local_receipt(prepared, now=prepared["now"],
                                launch_id="local-series-test", lifetime=36)
    dispatches, scores = [], []
    clock_value = [prepared["now"].timestamp()]

    def clock():
        return clock_value[0]

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest, preflight):
        arm_id = f"{task['task_id']}--{system}"
        dispatches.append(arm_id)
        artifact = arm_root / "final-artifacts" / "payload.txt"
        artifact.parent.mkdir()
        data = (arm_id + "\n").encode()
        artifact.write_bytes(data)
        clock_value[0] += 3601
        return {"status": "COMPLETED", "final_artifact": {
            "status": "CAPTURED", "files": [{"path": "payload.txt",
                "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}]}}

    result = run_authorized_series(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt, trust_policy_path=None,
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=prepared["tmp_path"] / "local-used",
        result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive", dispatch_arm=dispatch,
        scorer=lambda task, files: scores.append(task) or len(files["payload.txt"]),
        clock=clock,
    )
    assert result["status"] == "ARCHIVED_AND_SCORED"
    assert len(dispatches) == 24 and len(scores) == 24
    assert clock_value[0] - prepared["now"].timestamp() >= 24 * 3600
    assert verify_archive_index(prepared["tmp_path"] / "local-archive")
    assert (prepared["tmp_path"] / "local-archive" / "authorization-request.json").is_file()
    assert (prepared["tmp_path"] / "local-archive" / "owner-receipt.json").is_file()


def test_local_owner_confirmation_rejects_wrong_confirmation_and_tampered_manifest(prepared):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    path = prepared["tmp_path"] / "local-auth" / "owner-receipt.json"
    reviewed_sha = _local_challenge(prepared, now=now, launch_id="local-wrong-challenge",
                                    expires_at=expiry)
    with pytest.raises(SeriesAdmissionError, match="did not confirm"):
        create_local_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            launch_id="local-wrong-challenge", state_root=prepared["tmp_path"] / "local-used",
            result_root=prepared["tmp_path"] / "local-results",
            archive_root=prepared["tmp_path"] / "local-archive", receipt_path=path,
            expires_at=expiry, confirmation="CANCEL", reviewed_subject_sha256=reviewed_sha, now=now,
        )
    assert not path.exists()
    path, _ = _local_receipt(prepared, launch_id="local-tamper-test")
    manifest = json.loads(prepared["manifest_path"].read_text())
    manifest["model"] = "tampered-model"
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items()
                                                 if k != "manifest_sha256"})
    prepared["manifest_path"].write_text(json.dumps(manifest))
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs|frozen ARE|preflight"):
        _verify_local(prepared, path)


def test_local_owner_confirmation_rejects_changed_review_request(prepared):
    path, _ = _local_receipt(prepared, launch_id="local-request-tamper")
    review_path = path.with_name("authorization-request.json")
    request = json.loads(review_path.read_text())
    request["reviewed_subject_sha256"] = "0" * 64
    review_path.write_text(json.dumps(request, sort_keys=True, separators=(",", ":")) + "\n")
    with pytest.raises(SeriesAdmissionError, match="review request was changed"):
        _verify_local(prepared, path)


def test_execute_cli_creates_reviewable_local_receipt_only_after_matching_interactive_confirmation(
        prepared, monkeypatch):
    import benchmarks.autonomous_v01.production_series as production_series

    out = prepared["tmp_path"] / "cli-auth" / "owner-receipt.json"
    protocol_handoff_path = _offline_protocol_handoff_file(prepared)
    _stub_protocol_handoff_verifier(monkeypatch, prepared)
    result_root = prepared["tmp_path"] / "cli-results"
    archive_root = prepared["tmp_path"] / "cli-archive"
    state_root = prepared["tmp_path"] / "cli-used"
    output = []

    def accept(prompt):
        preview = json.loads(output[-1])
        assert preview["manifest"]["manifest_sha256"] == prepared["manifest"]["manifest_sha256"]
        assert preview["execution_policy"]["arm_count"] == 3
        config = preview["launch_configuration"]
        assert config["authorization_mode"] == "LOCAL_INTERACTIVE_AUDIT_ONLY"
        assert "--trust-policy" not in config["command"]
        assert str(out.resolve()) in config["command"]
        assert str(protocol_handoff_path.resolve()) in config["command"]
        assert config["working_directory"] == config["trusted_runner_checkout"]
        assert config["working_directory"] != config["candidate_checkout"]
        assert len(preview["reviewed_subject_sha256"]) == 64
        return "OK"

    monkeypatch.setattr(production_series, "run_authorized_batch",
                        lambda **kwargs: {"status": "TEST_STUB_NO_DISPATCH"})
    monkeypatch.setattr(production_series, "public_dev_scorer",
                        lambda **kwargs: (lambda *_: 0))
    result = production_series.execute_production_cli(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=out, trust_policy_path=None,
        authorization_mode="local-interactive",
        batch_index=1, protocol_handoff_path=protocol_handoff_path,
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        input_fn=accept, output_fn=output.append,
    )
    assert result["status"] == "TEST_STUB_NO_DISPATCH"
    assert json.loads(out.read_text())["status"] == "LOCAL_OWNER_CONFIRMED"
    assert out.with_name("authorization-request.json").is_file()
    assert not result_root.exists() and not archive_root.exists()


def test_execute_cli_wrong_interactive_confirmation_creates_no_receipt(prepared, monkeypatch):
    import benchmarks.autonomous_v01.production_series as production_series

    out = prepared["tmp_path"] / "cli-auth" / "owner-receipt.json"
    protocol_handoff_path = _offline_protocol_handoff_file(prepared)
    _stub_protocol_handoff_verifier(monkeypatch, prepared)
    with pytest.raises(SeriesAdmissionError, match="did not confirm"):
        production_series.execute_production_cli(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=out, trust_policy_path=None,
            authorization_mode="local-interactive",
            batch_index=1, protocol_handoff_path=protocol_handoff_path,
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "cli-used",
            result_root=prepared["tmp_path"] / "cli-results",
            archive_root=prepared["tmp_path"] / "cli-archive",
            input_fn=lambda _: "CANCEL", output_fn=lambda _: None,
        )
    assert not out.exists()
    assert not out.with_name("authorization-request.json").exists()


def test_local_owner_confirmation_requires_tty_and_private_receipt_modes(prepared, monkeypatch):
    import benchmarks.autonomous_v01.production_series as production_series

    out = prepared["tmp_path"] / "non-tty-auth" / "owner-receipt.json"
    protocol_handoff_path = _offline_protocol_handoff_file(prepared)
    _stub_protocol_handoff_verifier(monkeypatch, prepared)
    monkeypatch.setattr(production_series.sys, "stdin", type("NonTTY", (), {"isatty": lambda self: False})())
    with pytest.raises(SeriesAdmissionError, match="interactive terminal"):
        production_series.execute_production_cli(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=out, trust_policy_path=None,
            authorization_mode="local-interactive",
            batch_index=1, protocol_handoff_path=protocol_handoff_path,
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "non-tty-used",
            result_root=prepared["tmp_path"] / "non-tty-results",
            archive_root=prepared["tmp_path"] / "non-tty-archive",
        )
    path, _ = _local_receipt(prepared, launch_id="local-mode-test")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    path.chmod(0o644)
    with pytest.raises(SeriesAdmissionError, match="mode 0600"):
        _verify_local(prepared, path)


def test_local_owner_confirmation_refuses_insecure_parent_directory(prepared):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    parent = prepared["tmp_path"] / "public-auth"
    parent.mkdir(mode=0o755)
    parent.chmod(0o755)
    with pytest.raises(SeriesAdmissionError, match="mode 0700"):
        create_local_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            launch_id="local-insecure-dir", state_root=prepared["tmp_path"] / "public-used",
            result_root=prepared["tmp_path"] / "public-results",
            archive_root=prepared["tmp_path"] / "public-archive",
            receipt_path=parent / "owner-receipt.json", expires_at=expiry,
            confirmation="does-not-matter", reviewed_subject_sha256="0" * 64, now=now,
        )
    assert list(parent.iterdir()) == []


def test_local_owner_confirmation_rejects_receipt_symlink_and_hardlink(prepared):
    import os

    path, _ = _local_receipt(prepared, launch_id="local-filesystem-substitution")
    alias = path.with_name("owner-receipt-alias.json")
    os.link(path, alias)
    with pytest.raises(SeriesAdmissionError, match="single-link"):
        _verify_local(prepared, path)
    alias.unlink()
    displaced = path.with_name("owner-receipt-saved.json")
    path.rename(displaced)
    path.symlink_to(displaced)
    with pytest.raises(SeriesAdmissionError, match="owner receipt"):
        _verify_local(prepared, path)


def test_local_confirmation_parent_symlink_is_rejected(prepared):
    link = prepared["tmp_path"] / "local-auth-link"
    link.symlink_to(prepared["tmp_path"] / "private-real", target_is_directory=True)
    with pytest.raises(SeriesAdmissionError, match="directory is unsafe"):
        create_local_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            launch_id="local-parent-symlink", state_root=prepared["tmp_path"] / "local-used",
            result_root=prepared["tmp_path"] / "local-results",
            archive_root=prepared["tmp_path"] / "local-archive",
            receipt_path=link / "owner-receipt.json",
            expires_at=(prepared["now"] + timedelta(hours=12)).isoformat().replace("+00:00", "Z"),
            confirmation="OK", reviewed_subject_sha256="0" * 64, now=prepared["now"],
        )


def test_local_receipt_cannot_fallback_into_signed_mode(prepared):
    path, _ = _local_receipt(prepared, launch_id="local-no-signed-fallback")
    with pytest.raises(SeriesAdmissionError, match="cannot satisfy signed"):
        verify_owner_authorization(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            authorization_path=path, trust_policy_path=prepared["trust_policy_path"],
            state_root=prepared["tmp_path"] / "local-used",
            result_root=prepared["tmp_path"] / "local-results",
            archive_root=prepared["tmp_path"] / "local-archive",
        )


def test_execute_cli_requires_explicit_mode_and_never_downgrades_signed_mode(prepared):
    import benchmarks.autonomous_v01.production_series as production_series

    common = dict(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=prepared["tmp_path"] / "mode-auth" / "owner-receipt.json",
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=prepared["tmp_path"] / "mode-used",
        result_root=prepared["tmp_path"] / "mode-results",
        archive_root=prepared["tmp_path"] / "mode-archive",
    )
    with pytest.raises(SeriesAdmissionError, match="requires --trust-policy"):
        production_series.execute_production_cli(**common, trust_policy_path=None)
    with pytest.raises(SeriesAdmissionError, match="does not accept a signed trust policy"):
        production_series.execute_production_cli(
            **common, trust_policy_path=prepared["trust_policy_path"],
            authorization_mode="local-interactive",
        )
    assert not common["authorization_path"].exists()


def test_real_launcher_boundary_rejects_runtime_mutation_after_local_admission(prepared):
    from benchmarks.autonomous_v01.production_series import real_arm_dispatcher

    from benchmarks.autonomous_v01.series_authorization import consume_launch_id
    path, _ = _local_receipt(prepared, launch_id="local-runtime-mutation")
    admitted = _verify_local(prepared, path)
    consume_launch_id(admitted=admitted, state_root=prepared["tmp_path"] / "local-used")
    descriptor = prepared["runtime"] / f"{TASK_IDS[0]}.json"
    descriptor.write_text(descriptor.read_text() + " ")
    launcher = real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        state_root=prepared["tmp_path"] / "local-used", jobs_root=prepared["tmp_path"] / "local-jobs",
        harbor_binary=prepared["harbor"], python_binary="python3", model="gpt-6-luna",
        reasoning="medium", manifest_path=prepared["manifest_path"],
        preflight_path=prepared["preflight_path"], authorization_path=path,
        trust_policy_path=None, result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive",
    )
    arm_root = prepared["tmp_path"] / "forbidden-arm"
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        launcher({"task_id": TASK_IDS[0]}, "codex_direct", arm_root,
                 9999999999, object(), prepared["repo"],
                 prepared["manifest_path"], prepared["preflight_path"])
    assert not arm_root.exists()


def test_real_launcher_rejects_local_receipt_without_durable_admission(prepared):
    from benchmarks.autonomous_v01.production_series import real_arm_dispatcher

    path, _ = _local_receipt(prepared, launch_id="local-direct-bypass")
    launcher = real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        state_root=prepared["tmp_path"] / "local-used", jobs_root=prepared["tmp_path"] / "local-jobs",
        harbor_binary=prepared["harbor"], python_binary="python3", model="gpt-6-luna",
        reasoning="medium", manifest_path=prepared["manifest_path"],
        preflight_path=prepared["preflight_path"], authorization_path=path,
        trust_policy_path=None, result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive",
    )
    arm_root = prepared["tmp_path"] / "local-forbidden-direct-arm"
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        launcher({"task_id": TASK_IDS[0]}, "codex_direct", arm_root,
                 9999999999, object(), prepared["repo"],
                 prepared["manifest_path"], prepared["preflight_path"])
    assert not arm_root.exists()


def test_real_launcher_rejects_forged_consumed_local_admission(prepared):
    from benchmarks.autonomous_v01.production_series import real_arm_dispatcher
    from benchmarks.autonomous_v01.series_authorization import consume_launch_id

    path, _ = _local_receipt(prepared, launch_id="local-forged-admission")
    admitted = _verify_local(prepared, path)
    state_root = prepared["tmp_path"] / "local-used"
    used = consume_launch_id(admitted=admitted, state_root=state_root)
    forged = json.loads(used.read_text())
    forged["manifest_sha256"] = "0" * 64
    used.write_text(json.dumps(forged, sort_keys=True) + "\n")
    launcher = real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        state_root=state_root, jobs_root=prepared["tmp_path"] / "local-jobs",
        harbor_binary=prepared["harbor"], python_binary="python3", model="gpt-6-luna",
        reasoning="medium", manifest_path=prepared["manifest_path"],
        preflight_path=prepared["preflight_path"], authorization_path=path,
        trust_policy_path=None, result_root=prepared["tmp_path"] / "local-results",
        archive_root=prepared["tmp_path"] / "local-archive",
    )
    arm_root = prepared["tmp_path"] / "local-forged-admission-arm"
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        launcher({"task_id": TASK_IDS[0]}, "codex_direct", arm_root,
                 9999999999, object(), prepared["repo"],
                 prepared["manifest_path"], prepared["preflight_path"])
    assert not arm_root.exists()


def test_local_owner_confirmation_expiry_blocks_admission(prepared):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    path, _ = _local_receipt(prepared, now=now, launch_id="local-expiry-test", lifetime=0.001)
    with pytest.raises(SeriesAdmissionError, match="expired"):
        _verify_local(prepared, path, now=now + timedelta(seconds=5))


def test_authorized_dispatcher_stops_when_approved_inputs_change_midseries(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_series

    receipt = _write_receipt(prepared)
    calls, score_calls = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest, preflight):
        calls.append((task["task_id"], system))
        preflight = json.loads(prepared["preflight_path"].read_text())
        preflight["status"] = "PREP_BLOCKED"
        prepared["preflight_path"].write_text(json.dumps(preflight))
        return {"status": "COMPLETED", "final_artifact": {"status": "MISSING_OUTPUT", "files": []}}

    with pytest.raises(SeriesAdmissionError, match="preflight is not READY"):
        run_authorized_series(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
            archive_root=prepared["tmp_path"] / "archive", dispatch_arm=dispatch,
            scorer=lambda *_: score_calls.append(True) or 1,
        )
    assert len(calls) == 1 and score_calls == []
    arm_results = list((prepared["tmp_path"] / "results").glob("*/result.json"))
    assert len(arm_results) == 24
    assert any("SeriesAdmissionError" in path.read_text() for path in arm_results)
    assert json.loads((prepared["tmp_path"] / "results" / "dispatch-receipt.json").read_text())["status"] == "STOPPED_UNKNOWN"


def test_initial_admission_still_rejects_stale_preflight(prepared):
    receipt = _write_receipt(prepared)
    with pytest.raises(SeriesAdmissionError, match="preflight is not READY"):
        _verify(prepared, receipt, now=prepared["now"] + timedelta(seconds=3601))


@pytest.mark.parametrize("age_seconds,admitted", [(-1, False), (3599, True), (3600, True), (3601, False)])
def test_initial_preflight_freshness_boundaries(prepared, age_seconds, admitted):
    receipt = _write_receipt(prepared)
    now = prepared["now"] + timedelta(seconds=age_seconds)
    if admitted:
        assert _verify(prepared, receipt, now=now)["status"] == "ADMITTED"
    else:
        with pytest.raises(SeriesAdmissionError, match="preflight is not READY"):
            _verify(prepared, receipt, now=now)


def test_consumed_authorization_revalidates_after_freshness_window_but_before_expiry(prepared):
    receipt = _write_receipt(prepared)
    admitted = _verify(prepared, receipt, now=prepared["now"])
    state_root = prepared["tmp_path"] / "used"
    consume_launch_id(admitted=admitted, state_root=state_root)
    late = prepared["now"] + timedelta(hours=24)
    result = revalidate_consumed_owner_authorization(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        state_root=state_root, result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive", now=late,
    )
    assert result == admitted


def test_non_fresh_revalidation_requires_durable_consumed_admission(prepared):
    receipt = _write_receipt(prepared)
    with pytest.raises(SeriesAdmissionError, match="consumed launch receipt"):
        revalidate_consumed_owner_authorization(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
            state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
            archive_root=prepared["tmp_path"] / "archive", now=prepared["now"] + timedelta(hours=2),
        )


@pytest.mark.parametrize("expiry_offset,admitted", [(30 * 3600 - 1, True), (30 * 3600, False)])
def test_consumed_authorization_expiry_boundary_is_inclusive(prepared, expiry_offset, admitted):
    receipt = _write_receipt(prepared)
    initial = _verify(prepared, receipt, now=prepared["now"])
    state_root = prepared["tmp_path"] / "used"
    consume_launch_id(admitted=initial, state_root=state_root)
    args = dict(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        state_root=state_root, result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive",
        now=prepared["now"] + timedelta(seconds=expiry_offset),
    )
    if admitted:
        assert revalidate_consumed_owner_authorization(**args) == initial
    else:
        with pytest.raises(SeriesAdmissionError, match="expired"):
            revalidate_consumed_owner_authorization(**args)


def test_consumed_authorization_still_rejects_expiry_and_runtime_pin_changes(prepared):
    receipt = _write_receipt(prepared)
    admitted = _verify(prepared, receipt, now=prepared["now"])
    state_root = prepared["tmp_path"] / "used"
    consume_launch_id(admitted=admitted, state_root=state_root)
    common = dict(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        state_root=state_root, result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive",
    )
    with pytest.raises(SeriesAdmissionError, match="expired"):
        revalidate_consumed_owner_authorization(
            **common, now=prepared["now"] + timedelta(hours=31))
    descriptor = prepared["runtime"] / f"{TASK_IDS[0]}.json"
    descriptor.write_text(descriptor.read_text() + " ", encoding="utf-8")
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs"):
        revalidate_consumed_owner_authorization(**common, now=prepared["now"] + timedelta(hours=1))


def test_consumed_authorization_rejects_manifest_and_trust_policy_pin_changes(prepared):
    receipt = _write_receipt(prepared)
    admitted = _verify(prepared, receipt, now=prepared["now"])
    state_root = prepared["tmp_path"] / "used"
    consume_launch_id(admitted=admitted, state_root=state_root)
    common = dict(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        state_root=state_root, result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive", now=prepared["now"] + timedelta(hours=1),
    )
    manifest = json.loads(prepared["manifest_path"].read_text())
    manifest["model"] = "changed-after-approval"
    prepared["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(SeriesAdmissionError, match="frozen ARE preparation manifest"):
        revalidate_consumed_owner_authorization(**common)
    # Restore the approved manifest, then change only the protected policy bytes.
    prepared["manifest_path"].write_text(json.dumps(prepared["manifest"]), encoding="utf-8")
    policy = json.loads(prepared["trust_policy_path"].read_text())
    policy["signers"][0]["revoked"] = True
    prepared["trust_policy_path"].write_bytes(canonical_bytes(policy))
    with pytest.raises(SeriesAdmissionError, match="exact launch inputs"):
        revalidate_consumed_owner_authorization(**common)


def test_authorization_request_rejects_runtime_tree_symlinks(prepared):
    (prepared["runtime"] / "alias.json").symlink_to(prepared["runtime"] / f"{TASK_IDS[0]}.json")
    with pytest.raises(SeriesAdmissionError, match="runtime tree contains symlink"):
        build_authorization_request(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            launch_id="are-symlink-runtime-20261208", state_root=prepared["tmp_path"] / "used",
            result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
            trust_policy_path=prepared["trust_policy_path"],
            expires_at=(prepared["now"] + timedelta(hours=30)).isoformat().replace("+00:00", "Z"),
        )


def test_launcher_rechecks_preflight_pinned_tool_and_image_versions(prepared, monkeypatch):
    from benchmarks.autonomous_v01 import production_series, runner

    task = prepared["manifest"]["tasks"][0]["task"]
    preflight = json.loads(prepared["preflight_path"].read_text())
    monkeypatch.setattr(runner, "inspect_harbor", lambda _path: "0.25.0")
    monkeypatch.setattr(runner, "inspect_docker_image", lambda _image: task["public_dev_image_id"])
    calls = []
    original = production_series.subprocess.run

    def fake_run(command, **kwargs):
        if command[0] == "codex" and command[1:] == ["login", "status"]:
            calls.append("auth")
            return subprocess.CompletedProcess(command, 0, stdout="Logged in using ChatGPT\n", stderr="")
        if command[0] == "codex" and command[1:] == ["--version"]:
            calls.append("version")
            return subprocess.CompletedProcess(command, 0, stdout="codex-cli 0.174.0\n", stderr="")
        return original(command, **kwargs)

    monkeypatch.setattr(production_series.subprocess, "run", fake_run)
    production_series._validate_launcher_infrastructure(
        task=task, preflight=preflight, codex_binary="codex", harbor_binary=prepared["harbor"])
    assert calls == ["auth", "version"]
    monkeypatch.setattr(runner, "inspect_docker_image", lambda _image: "sha256:" + "b" * 64)
    with pytest.raises(SeriesAdmissionError, match="DEV image ID"):
        production_series._validate_launcher_infrastructure(
            task=task, preflight=preflight, codex_binary="codex", harbor_binary=prepared["harbor"])


def test_series_dispatches_all_24_real_launcher_boundaries_past_preflight_age(prepared, monkeypatch):
    from benchmarks.autonomous_v01 import full_arm_launch, production_series, runner

    receipt = _write_receipt(prepared)
    virtual_time = [prepared["now"].timestamp() + 5]
    launches = []

    def captured(arm_root: Path, arm_id: str):
        artifact_dir = arm_root / "final-artifacts"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        data = (arm_id + "\n").encode()
        (artifact_dir / "output.txt").write_bytes(data)
        return {"status": "CAPTURED", "files": [{
            "path": "output.txt", "sha256": __import__("hashlib").sha256(data).hexdigest(),
            "size_bytes": len(data),
        }]}

    class FakeCodexBackend:
        def __init__(self, **_kwargs):
            pass

        def run(self, arm_id, _task, arm_root, _deadline, _usage):
            artifact = captured(arm_root, arm_id)
            launches.append(arm_id)
            virtual_time[0] += ARM_SECONDS
            return {"status": "COMPLETED", "final_artifact": artifact}

    def fake_launch_full_arm(**kwargs):
        arm_id = kwargs["arm_id"]
        artifact = captured(kwargs["arm_root"], arm_id)
        launches.append(arm_id)
        virtual_time[0] += ARM_SECONDS
        return {"result": {"status": "COMPLETED", "final_artifact": artifact},
                "cleanup_status": "CLEANED"}

    monkeypatch.setattr(runner, "CodexDirectBackend", FakeCodexBackend)
    monkeypatch.setattr(full_arm_launch, "launch_full_arm", fake_launch_full_arm)
    monkeypatch.setattr(production_series, "_validate_launcher_infrastructure", lambda **_kwargs: None)
    descriptor_checks = []
    monkeypatch.setattr(runner, "validate_task_runtime_descriptors",
                        lambda _root, tasks: descriptor_checks.append(tasks[0]["task_id"]) or [])
    dispatch = production_series.real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"],
        runtime_root=prepared["runtime"], state_root=prepared["tmp_path"] / "used",
        jobs_root=prepared["tmp_path"] / "jobs", harbor_binary=prepared["harbor"],
        python_binary="python3", model="gpt-6-luna", reasoning="medium",
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
        clock=lambda: virtual_time[0],
    )
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        production_series.run_authorized_series(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
            archive_root=prepared["tmp_path"] / "archive", dispatch_arm=dispatch,
            scorer=lambda *_args: 0, clock=lambda: virtual_time[0],
        )
    assert launches == [] and descriptor_checks == []


def test_full_dispatcher_uses_manifest_pair_id_at_supervised_gate(prepared, monkeypatch):
    """Task-ID result keys must not leak into the Full launcher's pair-ID gate."""
    from benchmarks.autonomous_v01 import full_arm_launch, production_series, runner
    from benchmarks.autonomous_v01.single_arm_gate import validate_single_arm_gate

    receipt = _write_receipt(prepared)
    state_root = prepared["tmp_path"] / "used"
    admitted = _verify(prepared, receipt)
    consume_launch_id(admitted=admitted, state_root=state_root)
    monkeypatch.setattr(production_series, "_validate_launcher_infrastructure", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "validate_task_runtime_descriptors", lambda *_args: [])
    calls = []

    def fake_launch_full_arm(**kwargs):
        gate = validate_single_arm_gate(
            manifest_path=kwargs["manifest_path"], preflight_path=kwargs["preflight_path"],
            candidate_checkout=kwargs["candidate_checkout"],
            expected_manifest_sha256=kwargs["expected_manifest_sha256"],
            task_id=kwargs["task_id"], candidate_source_sha=kwargs["candidate_source_sha"],
            arm_id=kwargs["arm_id"],
        )
        calls.append((kwargs["arm_id"], gate["status"]))
        return {"result": {"status": "COMPLETED", "final_artifact": {"status": "MISSING_OUTPUT"}},
                "cleanup_status": "CLEANED"}

    monkeypatch.setattr(full_arm_launch, "launch_full_arm", fake_launch_full_arm)
    dispatcher = production_series.real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"],
        runtime_root=prepared["runtime"], state_root=state_root,
        jobs_root=prepared["tmp_path"] / "jobs", harbor_binary=prepared["harbor"],
        python_binary="python3", model="gpt-6-luna", reasoning="medium",
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
    )
    task = prepared["manifest"]["tasks"][0]["task"]
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        dispatcher(task, "bananloop_full", prepared["tmp_path"] / "arm",
                   __import__("time").time() + 60, None, prepared["repo"],
                   prepared["manifest_path"], prepared["preflight_path"])
    assert calls == []


def test_full_series_dispatch_uses_tracked_commit_instruction_mode(prepared, monkeypatch):
    """The series child binds its instruction to the candidate commit."""
    import hashlib
    from benchmarks.autonomous_v01 import full_arm_launch, production_series, runner, series_protocol_admission

    receipt = _write_receipt(prepared)
    state_root = prepared["tmp_path"] / "used"
    continuation = {
        "repo_path": str(prepared["repo"]),
        "state_root": str(state_root / "child-state"),
        "child_campaign_id": "approved-child",
    }
    handoff_sha = "a" * 64
    protocol_arm = {
        "arm_id": f"{prepared['manifest']['tasks'][0]['task']['task_id']}--bananloop_full",
        "task_id": prepared["manifest"]["tasks"][0]["task"]["task_id"],
        "authority": "DURABLE_VERIFIER_APPROVAL",
        "continuation": continuation,
        "protocol_id": "public-dev-v1", "protocol_version": 1,
        "protocol_digest": "b" * 64, "proposal_digest": "c" * 64,
        "receipt_digest": "d" * 64, "approval_digest": "e" * 64,
        "evaluator_bundle_sha256": "f" * 64,
        "evaluator_fixture_sha256": "1" * 64,
        "source_snapshot_id": prepared["manifest"]["candidate_source_sha"],
    }
    handoff = {
        "handoff_sha256": handoff_sha,
        "manifest_sha256": prepared["manifest"]["manifest_sha256"],
        "preflight_sha256": hashlib.sha256(prepared["preflight_path"].read_bytes()).hexdigest(),
        "arm_bindings": [protocol_arm],
    }
    monkeypatch.setattr(series_protocol_admission, "verify_series_protocol_handoff", lambda **_kwargs: handoff)
    monkeypatch.setattr(series_protocol_admission, "require_supported_full_protocol_continuation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(production_series, "_validate_launcher_infrastructure", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "validate_task_runtime_descriptors", lambda *_args: [])
    task = prepared["manifest"]["tasks"][0]["task"]
    admitted = {
        "launch_id": "launch-test", "source_commit": prepared["manifest"]["candidate_source_sha"],
        "manifest_sha256": prepared["manifest"]["manifest_sha256"],
        "preflight_sha256": handoff["preflight_sha256"],
    }
    monkeypatch.setattr(production_series, "revalidate_consumed_owner_authorization",
                        lambda **_kwargs: admitted)
    state_root.mkdir()
    (state_root / "launch-test.json").write_text(json.dumps(admitted), encoding="utf-8")
    handoff_dir = state_root / "series-protocol-handoffs"
    handoff_dir.mkdir()
    (handoff_dir / f"{handoff_sha}.json").write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-series-protocol-handoff-consumed-v1",
        "handoff_sha256": handoff_sha,
        "manifest_sha256": handoff["manifest_sha256"],
        "batch_index": 1,
    }), encoding="utf-8")
    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs["backend_config"]["backend_kwargs"])
        return {"result": {"status": "COMPLETED"}, "cleanup_status": "CLEANED"}

    monkeypatch.setattr(full_arm_launch, "launch_full_arm", fake_launch)
    dispatcher = production_series.real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"],
        runtime_root=prepared["runtime"], state_root=state_root,
        jobs_root=prepared["tmp_path"] / "jobs", harbor_binary=prepared["harbor"],
        python_binary="python3", model="gpt-6-luna", reasoning="medium",
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
        batch_index=1, series_protocol_handoff_path=prepared["tmp_path"] / "handoff.json",
    )
    dispatcher(task, "bananloop_full", prepared["tmp_path"] / "arm", runner.time.time() + 60,
               None, prepared["repo"], prepared["manifest_path"], prepared["preflight_path"])
    assert captured["continuation_instruction_mode"] == "TRACKED_COMMIT"


def test_real_dispatcher_rejects_external_descriptor_pin_drift_before_launcher(prepared, monkeypatch):
    from benchmarks.autonomous_v01 import production_series, runner

    receipt = _write_receipt(prepared)
    state_root = prepared["tmp_path"] / "used"
    admitted = _verify(prepared, receipt)
    consume_launch_id(admitted=admitted, state_root=state_root)
    monkeypatch.setattr(production_series, "_validate_launcher_infrastructure", lambda **_kwargs: None)
    monkeypatch.setattr(
        runner, "validate_task_runtime_descriptors",
        lambda *_args: ["pinned task instruction changed outside runtime root"],
    )
    launches = []
    class FakeCodexBackend:
        def __init__(self, **_kwargs):
            pass

        def run(self, *_args):
            launches.append("codex")
            return {"status": "COMPLETED"}

    monkeypatch.setattr(runner, "CodexDirectBackend", FakeCodexBackend)
    dispatcher = production_series.real_arm_dispatcher(
        codex_binary="codex", candidate_checkout=prepared["repo"],
        runtime_root=prepared["runtime"], state_root=state_root,
        jobs_root=prepared["tmp_path"] / "jobs", harbor_binary=prepared["harbor"],
        python_binary="python3", model="gpt-6-luna", reasoning="medium",
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
        result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
    )
    task = prepared["manifest"]["tasks"][0]["task"]
    with pytest.raises(SeriesAdmissionError, match="consumed batch protocol handoff"):
        dispatcher(task, "codex_direct", prepared["tmp_path"] / "arm", 0, None,
                   prepared["repo"], prepared["manifest_path"], prepared["preflight_path"])
    assert launches == []


def test_expired_owner_authorization_stops_series_before_next_launcher(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_series

    request = build_authorization_request(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        launch_id="are-expiry-mid-series-20261208", state_root=prepared["tmp_path"] / "used",
        result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
        trust_policy_path=prepared["trust_policy_path"],
        expires_at=(prepared["now"] + timedelta(hours=1, minutes=30)).isoformat().replace("+00:00", "Z"),
    )
    prepared["request_path"].write_bytes(canonical_bytes(request))
    prepared["request"] = request
    receipt = _write_receipt(prepared)
    virtual_time = [prepared["now"].timestamp() + 5]
    calls = []

    def dispatch(*args):
        calls.append(args[1])
        virtual_time[0] += ARM_SECONDS
        return {"status": "COMPLETED", "final_artifact": {"status": "MISSING_OUTPUT", "files": []}}

    with pytest.raises(SeriesAdmissionError, match="expired"):
        run_authorized_series(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
            archive_root=prepared["tmp_path"] / "archive", dispatch_arm=dispatch,
            scorer=lambda *_: pytest.fail("scoring must not start after expiry"),
            clock=lambda: virtual_time[0],
        )
    assert len(calls) == 2
    receipt_status = json.loads((prepared["tmp_path"] / "results" / "dispatch-receipt.json").read_text())
    assert receipt_status["status"] == "STOPPED_UNKNOWN"
    assert receipt_status["arm_receipts"] == 24


def test_blocked_preflight_can_only_produce_review_request_not_signable_approval(prepared):
    preflight = json.loads(prepared["preflight_path"].read_text())
    preflight["status"] = "PREP_BLOCKED"
    preflight["blockers"] = ["docker image ID unavailable"]
    prepared["preflight_path"].write_text(json.dumps(preflight))
    request = build_authorization_request(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"],
        python_binary="python3", launch_id="are-blocked-20261208",
        state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive",
        trust_policy_path=prepared["trust_policy_path"],
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
    )
    assert request["status"] == "REVIEW_ONLY_BLOCKED_PREFLIGHT"
    assert "receipt_payload" not in request
    with pytest.raises(SeriesAdmissionError, match="review-only"):
        authorization_signing_payload(request)


def test_blocked_preflight_stops_operational_series_before_any_launch(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_series

    # Model the negative preflight at the operational boundary: an approval
    # captured for READY bytes must not start a batch after preflight turns
    # blocked, and no output/claim roots may be created as a side effect.
    receipt = _write_receipt(prepared)
    preflight = json.loads(prepared["preflight_path"].read_text())
    preflight["status"] = "PREP_BLOCKED"
    preflight["blockers"] = ["negative-preflight-test"]
    prepared["preflight_path"].write_text(json.dumps(preflight))
    dispatches = []

    with pytest.raises(SeriesAdmissionError, match="preflight is not READY"):
        run_authorized_series(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=receipt, trust_policy_path=prepared["trust_policy_path"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=prepared["tmp_path"] / "used",
            result_root=prepared["tmp_path"] / "results",
            archive_root=prepared["tmp_path"] / "archive",
            dispatch_arm=lambda *args: dispatches.append(args),
            scorer=lambda *_args: pytest.fail("scoring must not start after blocked preflight"),
        )

    assert dispatches == []
    assert not (prepared["tmp_path"] / "used" / "are-test-20261208.json").exists()
    assert not (prepared["tmp_path"] / "results").exists()
    assert not (prepared["tmp_path"] / "archive").exists()


def test_missing_external_trust_anchor_cannot_make_signable_request(prepared):
    request = build_authorization_request(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"],
        python_binary="python3", launch_id="are-no-trust-20261208",
        state_root=prepared["tmp_path"] / "used", result_root=prepared["tmp_path"] / "results",
        archive_root=prepared["tmp_path"] / "archive",
        trust_policy_path=prepared["tmp_path"] / "missing-policy.json",
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
    )
    assert request["status"] == "REVIEW_ONLY_TRUST_ANCHOR_UNAVAILABLE"
    assert request["ready_to_authorize"] is False
    assert "receipt_payload" not in request


def test_non_posix_local_confirmation_fails_closed(prepared):
    if os.name != "nt" and hasattr(os, "geteuid"):
        pytest.skip("POSIX ownership semantics are available")
    with pytest.raises(SeriesAdmissionError, match="requires POSIX owner"):
        create_local_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            launch_id="local-windows-unsupported", state_root=prepared["tmp_path"] / "used",
            result_root=prepared["tmp_path"] / "results", archive_root=prepared["tmp_path"] / "archive",
            receipt_path=prepared["tmp_path"] / "auth" / "owner-receipt.json",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(),
            confirmation="OK", reviewed_subject_sha256="0" * 64,
        )


# Local audit storage depends on POSIX owner UID and mode-bit semantics; on
# Windows exercise the explicit fail-closed check above instead.
if os.name == "nt" or not hasattr(os, "geteuid"):
    for _name, _test in tuple(globals().items()):
        if _name.startswith(("test_local_", "test_execute_cli_")) or _name in {
            "test_real_launcher_boundary_rejects_runtime_mutation_after_local_admission",
            "test_real_launcher_rejects_local_receipt_without_durable_admission",
            "test_real_launcher_rejects_forged_consumed_local_admission",
        }:
            globals()[_name] = pytest.mark.skip(reason="POSIX local receipt storage is not supported on Windows")(_test)

@pytest.mark.skipif(os.name == "nt", reason="local interactive audit requires POSIX ownership semantics")
def test_authorized_batch_dispatches_three_and_keeps_remaining_unlaunched(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_batch, verify_archive_index
    grant_path = _chat_grant(prepared)

    result_root = prepared["tmp_path"] / "batched-results"
    archive_root = prepared["tmp_path"] / "batched-archive"
    state_root = prepared["tmp_path"] / "batched-used"
    receipt_path = prepared["tmp_path"] / "batch-auth" / "owner-receipt.json"
    now = prepared["now"]
    result = create_chat_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        receipt_path=receipt_path, chat_authorization_path=grant_path,
        batch_index=1, now=now,
    )
    assert result["assurance"] == "CHAT_PROVENANCE_AUDIT_ONLY_NOT_CRYPTOGRAPHIC_IDENTITY"

    launches, scores = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest_path, preflight_path):
        arm_id = f"{task['task_id']}--{system}"
        launches.append(arm_id)
        target = arm_root / "final-artifacts" / "payload.txt"
        target.parent.mkdir()
        target.write_text(arm_id, encoding="utf-8")
        return {"status": "COMPLETED", "usage": None}

    outcome = run_authorized_batch(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt_path, trust_policy_path=None, codex_binary="codex",
        harbor_binary=prepared["harbor"], python_binary="python3", state_root=state_root,
        result_root=result_root, archive_root=archive_root, dispatch_arm=dispatch,
        scorer=lambda *args: scores.append(args) or 1, batch_index=1,
        clock=lambda: now.timestamp() + 1,
        protocol_handoff_verifier=_offline_protocol_handoff,
    )
    assert outcome["status"] == "BATCH_COMPLETE_PENDING_SERIES"
    assert len(launches) == 3
    assert outcome["terminal_arms"] == 3
    assert outcome["unlaunched_arms"] == 21
    assert outcome["scores"] is None and scores == []
    assert len(outcome["archive_index_sha256"]) == 64
    assert verify_archive_index(archive_root)
    assert (result_root / "batches" / "batch-01" / "chat-authorization.json").is_file()
    assert (archive_root / "batches" / "batch-01" / "chat-authorization.json").is_file()
    state = json.loads((result_root / "series-state.json").read_text())
    assert sum(entry["status"] == "NOT_LAUNCHED" for entry in state["arms"].values()) == 21


@pytest.mark.skipif(os.name == "nt", reason="local interactive audit requires POSIX ownership semantics")
@pytest.mark.parametrize("preused_seconds,expected", [(0, "success"), (0, "unknown"), (4200, "blocked")])
def test_short_profile_dispatch_reserves_whole_pair_and_fails_closed_on_daily_budget(
        prepared, monkeypatch, preused_seconds, expected):
    from benchmarks.autonomous_v01 import daily_budget
    from benchmarks.autonomous_v01.production_series import run_authorized_batch

    manifest = json.loads(prepared["manifest_path"].read_text())
    manifest["execution_profile_id"] = "BL-043-12x2-600s-v1"
    manifest["seconds_per_arm"] = 600
    for pair in manifest["tasks"]:
        for arm in pair["arms"]:
            arm["deadline_seconds"] = 600
    manifest["manifest_sha256"] = canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )
    prepared["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    preflight = json.loads(prepared["preflight_path"].read_text())
    preflight.update(manifest_sha256=manifest["manifest_sha256"],
                     execution_profile_id="BL-043-12x2-600s-v1", arm_deadline_seconds=600)
    prepared["preflight_path"].write_text(json.dumps(preflight), encoding="utf-8")
    grant_path = _chat_grant(prepared, batch_indices=(1,), grant_directory="short-chat-grant")

    result_root = prepared["tmp_path"] / f"short-results-{preused_seconds}"
    archive_root = prepared["tmp_path"] / f"short-archive-{preused_seconds}"
    state_root = prepared["tmp_path"] / f"short-state-{preused_seconds}"
    receipt_path = prepared["tmp_path"] / f"short-auth-{preused_seconds}" / "owner-receipt.json"
    now = prepared["now"].timestamp() + 1
    ledger_path = prepared["tmp_path"] / "shared-daily.sqlite3"
    monkeypatch.setattr(daily_budget, "resolve_daily_ledger_path", lambda: ledger_path)
    if preused_seconds:
        ledger = daily_budget.DailyBudgetLedger(ledger_path, clock=lambda: now)
        ledger.charge("previous-work", preused_seconds, category="preparation")
        ledger.close()
    create_chat_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        receipt_path=receipt_path, chat_authorization_path=grant_path,
        batch_index=1, now=prepared["now"],
    )
    deadlines, launches = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest_path, preflight_path):
        deadlines.append(deadline)
        launches.append(task["task_id"])
        status = "INTERRUPTED_UNKNOWN" if expected == "unknown" and len(launches) == 1 else "COMPLETED"
        return {"status": status, "usage": None}

    args = dict(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt_path, trust_policy_path=None, codex_binary="codex",
        harbor_binary=prepared["harbor"], python_binary="python3", state_root=state_root,
        result_root=result_root, archive_root=archive_root, dispatch_arm=dispatch,
        scorer=lambda *args: 1, batch_index=1, clock=lambda: now,
        protocol_handoff_verifier=_offline_protocol_handoff,
    )
    if expected in {"success", "unknown"}:
        outcome = run_authorized_batch(**args)
        if expected == "success":
            assert outcome["status"] == "BATCH_COMPLETE_PENDING_SERIES"
            assert len(launches) == 2 and launches[0] == launches[1]
            assert deadlines == [now + 600, now + 600]
        else:
            assert outcome["status"] == "STOPPED_UNKNOWN"
            assert len(launches) == 1
            manifest_ids = json.loads(prepared["manifest_path"].read_text())["dispatch_plan"]["batches"][0]["arm_ids"]
            state = json.loads((result_root / "series-state.json").read_text())
            assert state["arms"][manifest_ids[0]]["status"] == "INTERRUPTED_UNKNOWN"
            assert state["arms"][manifest_ids[1]]["status"] == "PAIR_CONSUMED_NOT_LAUNCHED"
        ledger = daily_budget.DailyBudgetLedger(ledger_path, clock=lambda: now)
        assert ledger.snapshot()["used_seconds"] == 1560
        ledger.close()
        # Resume on a later Yekaterinburg day advances to batch 2 and reserves
        # a new pair without replaying either arm from batch 1.
        next_grant = _chat_grant(
            prepared, batch_indices=(2,), grant_directory="short-chat-grant-2"
        )
        next_receipt = prepared["tmp_path"] / "short-auth-next" / "owner-receipt.json"
        next_now = now + 86400
        next_preflight = json.loads(prepared["preflight_path"].read_text())
        next_preflight["generated_at"] = datetime.fromtimestamp(
            next_now, timezone.utc
        ).isoformat().replace("+00:00", "Z")
        prepared["preflight_path"].write_text(json.dumps(next_preflight), encoding="utf-8")
        create_chat_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=state_root, result_root=result_root, archive_root=archive_root,
            receipt_path=next_receipt, chat_authorization_path=next_grant,
            batch_index=2, now=datetime.fromtimestamp(next_now, timezone.utc),
        )
        args.update(authorization_path=next_receipt, batch_index=2,
                    clock=lambda: next_now)
        next_outcome = run_authorized_batch(**args)
        assert next_outcome["status"] == "BATCH_COMPLETE_PENDING_SERIES"
        if expected == "success":
            assert len(launches) == 4
            assert launches[:2] == [launches[0], launches[0]]
            assert launches[2:] == [launches[2], launches[2]]
            assert launches[0] != launches[2]
        else:
            assert len(launches) == 3
            assert launches == [launches[0], launches[1], launches[1]]
            assert launches[0] != launches[1]
        ledger = daily_budget.DailyBudgetLedger(ledger_path, clock=lambda: next_now)
        assert ledger.snapshot()["used_seconds"] == 1560
        ledger.close()
    else:
        with pytest.raises(Exception, match="insufficient daily budget"):
            run_authorized_batch(**args)
        assert launches == []
        assert not result_root.exists()
    assert not (archive_root / "global-freeze.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="chat audit uses POSIX owner UID and permission semantics")
def test_crash_after_batch_handoff_consumption_cannot_replay_dispatch(prepared, monkeypatch):
    import benchmarks.autonomous_v01.production_series as production_series
    from benchmarks.autonomous_v01.production_series import run_authorized_batch

    grant_path = _chat_grant(
        prepared, batch_indices=(1,), authorization_task_id="task-crash-window",
        dispatch_id="dispatch-crash-window",
        authorization_statement="One batch only; if the process stops after consumption, do not replay.",
    )
    result_root = prepared["tmp_path"] / "crash-window-results"
    archive_root = prepared["tmp_path"] / "crash-window-archive"
    state_root = prepared["tmp_path"] / "crash-window-state"
    receipt_path = prepared["tmp_path"] / "crash-window-auth" / "owner-receipt.json"
    create_chat_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        receipt_path=receipt_path, chat_authorization_path=grant_path,
        batch_index=1, now=prepared["now"],
    )
    dispatches = []
    original_reservation = production_series._reserve_batch_slot

    def simulated_process_crash(**kwargs):
        raise RuntimeError("simulated crash after handoff and launch-id consumption")

    monkeypatch.setattr(production_series, "_reserve_batch_slot", simulated_process_crash)
    call = dict(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt_path, trust_policy_path=None, codex_binary="codex",
        harbor_binary=prepared["harbor"], python_binary="python3", state_root=state_root,
        result_root=result_root, archive_root=archive_root,
        dispatch_arm=lambda *args: dispatches.append(args) or {"status": "COMPLETED"},
        scorer=lambda *args: pytest.fail("batch crash must not score"), batch_index=1,
        clock=lambda: prepared["now"].timestamp() + 1,
        protocol_handoff_verifier=_offline_protocol_handoff,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        run_authorized_batch(**call)
    consumed = list((state_root / "series-protocol-handoffs").glob("*.json"))
    assert len(consumed) == 1
    launch_id = json.loads(receipt_path.read_text())["subject"]["launch_id"]
    assert (state_root / f"{launch_id}.json").is_file()
    assert not dispatches and not result_root.exists()

    monkeypatch.setattr(production_series, "_reserve_batch_slot", original_reservation)
    with pytest.raises(SeriesAdmissionError, match="already consumed"):
        run_authorized_batch(**call)
    assert not dispatches and not result_root.exists()


@pytest.mark.skipif(os.name == "nt", reason="local interactive audit requires POSIX ownership semantics")
def test_authorized_batch_stops_after_protocol_rejection(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_batch, verify_archive_index

    grant_path = _chat_grant(prepared)
    result_root = prepared["tmp_path"] / "rejected-batch-results"
    archive_root = prepared["tmp_path"] / "rejected-batch-archive"
    state_root = prepared["tmp_path"] / "rejected-batch-state"
    receipt_path = prepared["tmp_path"] / "rejected-batch-auth" / "owner-receipt.json"
    now = prepared["now"]
    create_chat_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        receipt_path=receipt_path, chat_authorization_path=grant_path,
        batch_index=1, now=now,
    )

    launches, scores = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest_path, preflight_path):
        arm_id = f"{task['task_id']}--{system}"
        launches.append(arm_id)
        return {"status": "PROTOCOL_REJECTED", "usage": {"model_turns": 2, "usage_unknown": False}}

    outcome = run_authorized_batch(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=receipt_path, trust_policy_path=None, codex_binary="codex",
        harbor_binary=prepared["harbor"], python_binary="python3", state_root=state_root,
        result_root=result_root, archive_root=archive_root, dispatch_arm=dispatch,
        scorer=lambda *args: scores.append(args) or 1, batch_index=1,
        clock=lambda: now.timestamp() + 1,
        protocol_handoff_verifier=_offline_protocol_handoff,
    )

    assert outcome["status"] == "STOPPED_REJECTED"
    selected = json.loads(prepared["manifest_path"].read_text())["dispatch_plan"]["batches"][0]["arm_ids"]
    assert launches == [selected[0]]
    assert outcome["terminal_arms"] == 1
    assert outcome["unlaunched_arms"] == 23
    assert outcome["scores"] is None and scores == []
    assert verify_archive_index(archive_root)
    receipt = json.loads((result_root / "batches" / "batch-01" / "dispatch-receipt.json").read_text())
    assert receipt["status"] == "STOPPED_REJECTED"
    assert receipt["dispatched_arms"] == 1
    state = json.loads((result_root / "series-state.json").read_text())
    assert state["arms"][launches[0]]["status"] == "PROTOCOL_REJECTED"
    assert sum(entry["status"] == "NOT_LAUNCHED" for entry in state["arms"].values()) == 23
    assert not (archive_root / "global-freeze.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="local interactive audit requires POSIX ownership semantics")
def test_authorized_batch_missing_protocol_handoff_has_zero_dispatch_side_effects(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_batch

    _chat_grant(prepared)
    launches = []
    result_root = prepared["tmp_path"] / "missing-handoff-results"
    archive_root = prepared["tmp_path"] / "missing-handoff-archive"
    state_root = prepared["tmp_path"] / "missing-handoff-state"
    with pytest.raises(SeriesAdmissionError, match="exact per-arm series protocol handoff"):
        run_authorized_batch(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=prepared["tmp_path"] / "no-owner-receipt.json",
            trust_policy_path=None, codex_binary="codex", harbor_binary=prepared["harbor"],
            python_binary="python3", state_root=state_root, result_root=result_root,
            archive_root=archive_root,
            dispatch_arm=lambda *args: launches.append(args) or {"status": "COMPLETED"},
            scorer=lambda *_: 0, batch_index=1,
        )
    assert launches == []
    assert not result_root.exists() and not archive_root.exists() and not state_root.exists()


@pytest.mark.skipif(os.name == "nt", reason="chat authorization audit requires POSIX ownership semantics")
def test_chat_grant_runs_only_three_sequential_batches_and_never_scores(prepared):
    from benchmarks.autonomous_v01.production_series import run_authorized_batch, verify_archive_index

    grant_path = _chat_grant(prepared)
    result_root = prepared["tmp_path"] / "three-batch-results"
    archive_root = prepared["tmp_path"] / "three-batch-archive"
    state_root = prepared["tmp_path"] / "three-batch-state"
    launches, scores = [], []

    def dispatch(task, system, arm_root, deadline, usage, candidate, manifest_path, preflight_path):
        arm_id = f"{task['task_id']}--{system}"
        launches.append(arm_id)
        artifact = arm_root / "final-artifacts" / "payload.txt"
        artifact.parent.mkdir()
        artifact.write_text(arm_id, encoding="utf-8")
        return {"status": "COMPLETED", "usage": {"model_turns": 1}}

    outcomes = []
    for batch_index in (1, 2, 3):
        batch_now = prepared["now"] + timedelta(seconds=batch_index)
        receipt_path = prepared["tmp_path"] / f"three-batch-auth-{batch_index}" / "owner-receipt.json"
        create_chat_owner_confirmation(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=state_root, result_root=result_root, archive_root=archive_root,
            receipt_path=receipt_path, chat_authorization_path=grant_path,
            batch_index=batch_index, now=batch_now,
        )
        outcome = run_authorized_batch(
            manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
            candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
            authorization_path=receipt_path, trust_policy_path=None,
            codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
            state_root=state_root, result_root=result_root, archive_root=archive_root,
            dispatch_arm=dispatch, scorer=lambda *args: scores.append(args) or 1,
            batch_index=batch_index, clock=lambda: batch_now.timestamp() + 1,
            protocol_handoff_verifier=_offline_protocol_handoff,
        )
        outcomes.append(outcome)

    assert [row["status"] for row in outcomes] == ["BATCH_COMPLETE_PENDING_SERIES"] * 3
    assert len(launches) == 9
    assert len(set(launches)) == 9
    assert all(row["scores"] is None for row in outcomes) and scores == []
    assert all(row["unlaunched_arms"] == 24 - 3 * index for index, row in enumerate(outcomes, 1))
    state = json.loads((result_root / "series-state.json").read_text())
    assert state["completed_batches"] == [1, 2, 3]
    assert sum(entry["status"] == "NOT_LAUNCHED" for entry in state["arms"].values()) == 15
    assert all(not (result_root / "batches" / f"batch-{index:02d}").exists()
               for index in range(4, 9))

    continuation_grant = _chat_grant(
        prepared, batch_indices=(4,), authorization_task_id="task-current-user-chat",
        dispatch_id="dispatch-current-user-chat",
        authorization_statement="User authorized one new batch (batch 4) via chat; agent records and executes it.",
        grant_directory="batch-four-chat-grant",
    )
    continuation_auth = prepared["tmp_path"] / "batch-four-owner" / "owner-receipt.json"
    continuation_now = prepared["now"] + timedelta(seconds=4)
    continuation_receipt = create_chat_owner_confirmation(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        receipt_path=continuation_auth, chat_authorization_path=continuation_grant,
        batch_index=4, now=continuation_now,
    )
    assert continuation_receipt["authorization_provenance"] == "user authorization via chat, executed by agent"
    continuation = run_authorized_batch(
        manifest_path=prepared["manifest_path"], preflight_path=prepared["preflight_path"],
        candidate_checkout=prepared["repo"], runtime_root=prepared["runtime"],
        authorization_path=continuation_auth, trust_policy_path=None,
        codex_binary="codex", harbor_binary=prepared["harbor"], python_binary="python3",
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        dispatch_arm=dispatch, scorer=lambda *args: scores.append(args) or 1,
        batch_index=4, clock=lambda: continuation_now.timestamp() + 1,
        protocol_handoff_verifier=_offline_protocol_handoff,
    )
    assert continuation["status"] == "BATCH_COMPLETE_PENDING_SERIES"
    assert continuation["terminal_arms"] == 3 and continuation["unlaunched_arms"] == 12
    assert continuation["scores"] is None and scores == []
    assert len(launches) == 12 and len(set(launches)) == 12
    final_state = json.loads((result_root / "series-state.json").read_text())
    assert final_state["completed_batches"] == [1, 2, 3, 4]
    assert sum(entry["status"] == "NOT_LAUNCHED" for entry in final_state["arms"].values()) == 12
    assert all(not (result_root / "batches" / f"batch-{index:02d}").exists()
               for index in range(5, 9))
    with pytest.raises(SeriesAdmissionError, match="does not authorize this batch"):
        validate_chat_authorization_record(json.loads(continuation_grant.read_text()),
                                           manifest=prepared["manifest"], batch_index=5)
    assert not (archive_root / "global-freeze.json").exists()
    assert verify_archive_index(archive_root)


def test_production_public_scorer_resolves_registered_public_cli(prepared):
    from benchmarks.autonomous_v01.production_series import public_dev_scorer

    scorer = public_dev_scorer(manifest=prepared["manifest"], runtime_root=prepared["runtime"])
    assert callable(scorer)
