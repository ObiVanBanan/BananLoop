from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from benchmarks.autonomous_v01.runner import ARM_SECONDS, TASK_IDS, canonical_sha
from benchmarks.autonomous_v01.series_authorization import (
    AUTHORIZER_ROLE, SeriesAdmissionError, authorization_signing_payload,
    build_authorization_request, consume_launch_id, verify_owner_authorization,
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
    subprocess.run(["git", "-C", str(repo), "add", "source.txt"], check=True)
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
                    "task": {"task_id": task_id},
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
        "generated_at": now.isoformat().replace("+00:00", "Z"),
    }), encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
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
        expires_at=(now + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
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
    assert not (prepared["tmp_path"] / "used").exists()
    assert not (prepared["tmp_path"] / "results").exists()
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
    with pytest.raises(SeriesAdmissionError, match="owner receipt"):
        actual_launcher({"task_id": "unused"}, "codex_direct", prepared["tmp_path"] / "direct-arm",
                        9999999999, object(),
                        prepared["repo"], prepared["manifest_path"], prepared["preflight_path"])
    assert not (prepared["tmp_path"] / "direct-arm").exists()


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
    arm_results = list((prepared["tmp_path"] / "results").glob("*/result.json"))
    assert len(arm_results) == 24
    assert any("APPROVED_INPUT_MUTATED" in path.read_text() for path in arm_results)
    assert sum("NOT_DISPATCHED_AFTER_UNKNOWN" in path.read_text() for path in arm_results) == 22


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
