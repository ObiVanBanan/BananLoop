from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from benchmarks.autonomous_v01 import runner
from benchmarks.autonomous_v01.isolated_arm_continuation import (
    AUTHORIZED_ARM_ID, ContinuationError, _atomic_new, bind_fresh_preflight,
    _cleanup_workspace, _consume_global_once, _validate_authorization, verify_stopped_batch,
    _verify_carps_cleanup,
)


UNKNOWN_ARM = "budgeted-imputation-mcar50--codex_direct"
FULL_ARM = "budgeted-imputation-mcar50--bananloop_full"


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _archive_index(archive, manifest_sha):
    files = []
    for path in sorted(p for p in archive.rglob("*") if p.is_file()
                       and p.name != "SHA256SUMS.json"):
        raw = path.read_bytes()
        files.append({"path": path.relative_to(archive).as_posix(),
                      "sha256": hashlib.sha256(raw).hexdigest(),
                      "size_bytes": len(raw)})
    _write(archive / "SHA256SUMS.json", {
        "schema": "bananloop-autonomous-v01-archive-index-v1",
        "manifest_sha256": manifest_sha, "files": files,
    })


@pytest.fixture
def stopped_campaign(tmp_path):
    parent = tmp_path / "old-campaign"
    archive, results = parent / "archive", parent / "results"
    state_root = parent / "series-state"
    batch = [FULL_ARM, UNKNOWN_ARM, AUTHORIZED_ARM_ID]
    manifest = {
        "schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "candidate_source_sha": "1" * 40,
        "catalogue_sha256": "2" * 64,
        "model": "gpt-6-luna", "reasoning": "medium",
        "dispatch_plan": {
            "schema": "bananloop-autonomous-v01-24-arm-batch-plan-v1",
            "batch_count": 8, "batch_size": 3,
            "batches": [{"batch_index": 1, "arm_ids": batch}],
            "ordered_arm_ids": batch + ["x" + str(i) for i in range(21)],
        },
    }
    manifest["manifest_sha256"] = runner.canonical_sha(manifest)
    _write(parent / "manifest.json", manifest)
    _write(archive / "experiment-manifest.json", manifest)
    _write(results / "experiment-manifest.json", manifest)
    unknown_result = {"arm_id": UNKNOWN_ARM, "result": {
        "status": "INTERRUPTED_UNKNOWN", "usage_unknown": True}}
    unknown_hash = hashlib.sha256((json.dumps(unknown_result, sort_keys=True) + "\n").encode()).hexdigest()
    states = {FULL_ARM: {"status": "FAILED_CONTINUATION_INSTRUCTION_PIN",
                         "result_sha256": "a" * 64},
              UNKNOWN_ARM: {"status": "INTERRUPTED_UNKNOWN", "result_sha256": unknown_hash,
                            "usage_unknown": True},
              AUTHORIZED_ARM_ID: {"status": "NOT_LAUNCHED", "reason": "INTERRUPTED_UNKNOWN"}}
    for arm, payload in ((FULL_ARM, {"status": "FAILED_CONTINUATION_INSTRUCTION_PIN"}),
                         (UNKNOWN_ARM, unknown_result)):
        _write(results / arm / "result.json", payload)
        _write(archive / arm / "result.json", payload)
    state = {"schema": "bananloop-autonomous-v01-batched-series-state-v1",
             "manifest_sha256": manifest["manifest_sha256"], "arms": states}
    _write(results / "series-state.json", state)
    _write(archive / "series-state.json", state)
    handoff_hash = "3" * 64
    _write(state_root / "series-protocol-handoffs" / f"{handoff_hash}.json", {
        "schema": "bananloop-autonomous-v01-series-protocol-handoff-consumed-v1",
        "handoff_sha256": handoff_hash, "batch_index": 1,
    })
    dispatch = {
        "schema": "bananloop-autonomous-v01-batch-dispatch-v1",
        "batch_index": 1, "planned_arms": batch, "dispatched_arms": 2,
        "batch_freeze": {
            FULL_ARM: {"status": "FAILED_CONTINUATION_INSTRUCTION_PIN", "result_sha256": "a" * 64},
            UNKNOWN_ARM: {"status": "INTERRUPTED_UNKNOWN", "result_sha256": unknown_hash},
            AUTHORIZED_ARM_ID: {"status": "NOT_LAUNCHED", "result_sha256": None},
        },
        "status": "STOPPED_UNKNOWN", "scoring_started": False,
        "protocol_handoff_sha256": handoff_hash,
    }
    _write(archive / "dispatch-receipt.json", dispatch)
    _write(state_root / f"batch-{manifest['manifest_sha256']}-01.json", {
        "status": "RESERVED", "launch_id": "old-launch-id"})
    _archive_index(archive, manifest["manifest_sha256"])
    return parent, parent / "manifest.json", manifest


def test_stopped_batch_proves_third_arm_unlaunched_and_keeps_unknown(stopped_campaign):
    parent, manifest_path, manifest = stopped_campaign

    result = verify_stopped_batch(parent_root=parent, manifest_path=manifest_path)

    assert result["target_arm_id"] == AUTHORIZED_ARM_ID
    assert result["target_status"] == "NOT_LAUNCHED"
    assert result["parent_batch_status"] == "STOPPED_UNKNOWN"
    assert result["preserved_unknown_status"] == "INTERRUPTED_UNKNOWN"
    assert result["preserved_unknown_usage_unknown"] is True
    assert result["manifest_sha256"] == manifest["manifest_sha256"]
    assert not (parent / "results" / AUTHORIZED_ARM_ID).exists()


def test_continuation_refuses_unknown_target_or_changed_unknown_receipt(stopped_campaign):
    parent, manifest_path, _ = stopped_campaign
    target_result = parent / "results" / AUTHORIZED_ARM_ID / "result.json"
    _write(target_result, {"status": "UNKNOWN"})
    with pytest.raises(ContinuationError, match="prior launch/result path"):
        verify_stopped_batch(parent_root=parent, manifest_path=manifest_path)

    target_result.unlink()
    target_result.parent.rmdir()
    unknown_result = parent / "results" / UNKNOWN_ARM / "result.json"
    unknown_result.write_text('{"result":{"status":"FAILED"}}\n', encoding="utf-8")
    with pytest.raises(ContinuationError, match="archive index|UNKNOWN evidence"):
        verify_stopped_batch(parent_root=parent, manifest_path=manifest_path)


def test_bound_preflight_is_fresh_manifest_scoped_and_offline_only(stopped_campaign, tmp_path):
    _, manifest_path, manifest = stopped_campaign
    source = tmp_path / "preflight-offline.json"
    _write(source, {
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "catalogue_sha256": manifest["catalogue_sha256"],
        "live_models_started": False, "harbor_started": False,
        "ai_judge_started": False,
    })
    output = tmp_path / "bound-preflight.json"

    result = bind_fresh_preflight(report_path=source, manifest_path=manifest_path,
                                  output_path=output)

    assert result["manifest_sha256"] == manifest["manifest_sha256"]
    assert result["candidate_source_sha"] == manifest["candidate_source_sha"]
    assert result["preflight_input_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result["scope"] == "ONE_ISOLATED_UNLAUNCHED_ARM_NO_SERIES_SCORING"


def test_one_use_evidence_claim_cannot_be_replayed(tmp_path):
    path = tmp_path / "new-run" / "consumed.json"
    _atomic_new(path, {"one_use": True, "target_arm_id": AUTHORIZED_ARM_ID})

    with pytest.raises(ContinuationError, match="already exists"):
        _atomic_new(path, {"one_use": True, "target_arm_id": AUTHORIZED_ARM_ID})


def test_campaign_target_has_one_global_claim_across_distinct_run_roots(tmp_path):
    parent = tmp_path / "old-campaign"
    parent.mkdir()
    claim = {"authorization_sha256": "a" * 64,
             "admission_sha256": "b" * 64,
             "output_root": str(tmp_path / "run-a"),
             "one_use": True}

    ledger_path, digest = _consume_global_once(
        parent_root=parent, manifest_sha256="c" * 64,
        arm_id=AUTHORIZED_ARM_ID, claim=claim)

    assert ledger_path.is_file()
    assert digest == hashlib.sha256(ledger_path.read_bytes()).hexdigest()
    assert list(parent.iterdir()) == []
    renamed_parent = tmp_path / "different-copy-of-old-campaign"
    renamed_parent.mkdir()
    with pytest.raises(ContinuationError, match="already exists"):
        _consume_global_once(parent_root=renamed_parent, manifest_sha256="c" * 64,
                             arm_id=AUTHORIZED_ARM_ID,
                             claim={**claim, "output_root": str(tmp_path / "run-b")})


def test_authorization_is_exactly_one_arm_and_pinned_to_parent_and_preflight(
        stopped_campaign, tmp_path):
    parent, manifest_path, manifest = stopped_campaign
    evidence = verify_stopped_batch(parent_root=parent, manifest_path=manifest_path)
    preflight = tmp_path / "preflight.json"
    preflight.write_text("exact preflight bytes\n", encoding="utf-8")
    now = datetime.now(timezone.utc)
    authorization = {
        "schema": "bananloop-autonomous-v01-isolated-arm-authorization-v1",
        "authorization_provenance": "user authorization via current task instruction; audit only",
        "authorization_task_id": "task_3f854eb94861",
        "dispatch_id": "ctx_6e7b076306ac",
        "authorized_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        "manifest_sha256": manifest["manifest_sha256"],
        "parent_root": str(parent.resolve()),
        "parent_archive_index_sha256": evidence["parent_archive_index_sha256"],
        "parent_dispatch_receipt_sha256": evidence["parent_archive_dispatch_receipt_sha256"],
        "parent_results_state_sha256": evidence["parent_results_state_sha256"],
        "preserved_unknown_result_sha256": evidence["preserved_unknown_result_sha256"],
        "target_arm_id": AUTHORIZED_ARM_ID, "arm_count": 1,
        "deadline_seconds": 3600, "model": "gpt-6-luna", "reasoning": "medium",
        "usage_policy": "OBSERVE_ONLY", "estimated_spend": "UNKNOWN",
        "provider_enforced_spend_cap": "NONE_CONFIRMED",
        "series_scoring": "NOT_AUTHORIZED_BEFORE_GLOBAL_FREEZE",
        "repeat_unknown": False, "parent_history_mutation": False,
        "harness_commit": "4" * 40,
        "preflight_sha256": hashlib.sha256(preflight.read_bytes()).hexdigest(),
        "authorization_statement": "Only the untouched third arm may run once; stop on UNKNOWN.",
    }

    _validate_authorization(authorization, parent_evidence=evidence,
                            preflight_path=preflight, harness_commit="4" * 40,
                            parent_root=parent, now=now)

    with pytest.raises(ContinuationError, match="exact current scope"):
        _validate_authorization({**authorization, "approved_arm_ids": [AUTHORIZED_ARM_ID]},
                                parent_evidence=evidence, preflight_path=preflight,
                                harness_commit="4" * 40, parent_root=parent, now=now)
    with pytest.raises(ContinuationError, match="expired or has an invalid validity window"):
        _validate_authorization({**authorization,
                                 "expires_at": (now + timedelta(hours=2)).isoformat()},
                                parent_evidence=evidence, preflight_path=preflight,
                                harness_commit="4" * 40, parent_root=parent, now=now)


def test_cleanup_waits_for_evaluator_auto_rm_without_deleting_foreign_containers(monkeypatch):
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        if command[1:3] == ["ps", "-a"]:
            count = len([call for call in calls if call[1:3] == ["ps", "-a"]])
            stdout = "abc123|/bananloop-carps-dev-123|pinned:image|Exited (137)\n" if count == 1 else ""
            return SimpleNamespace(returncode=0, stdout=stdout)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr("benchmarks.autonomous_v01.isolated_arm_continuation.subprocess.run",
                        fake_run)

    result = _verify_carps_cleanup(wait_seconds=1)

    assert result["status"] == "CLEANED"
    assert len([call for call in calls if call[1:3] == ["ps", "-a"]]) == 2
    assert not any(call[1:3] == ["rm", "-f"] for call in calls)


def test_cleanup_timeout_is_unknown_and_does_not_remove_unowned_container(monkeypatch):
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0,
            stdout="abc123|/bananloop-carps-dev-123|pinned:image|Up 10 seconds\n")

    monkeypatch.setattr("benchmarks.autonomous_v01.isolated_arm_continuation.subprocess.run",
                        fake_run)

    result = _verify_carps_cleanup(wait_seconds=0)

    assert result["status"] == "UNKNOWN"
    assert result["error"] == "TASK_CONTAINER_CLEANUP_UNPROVEN"
    assert not any(call[1:3] == ["rm", "-f"] for call in calls)


def test_workspace_cleanup_targets_backend_workspace_sibling_of_arm(tmp_path):
    output_root = tmp_path / "isolated-run"
    arm_root = output_root / "arm"
    workspaces = output_root / ".workspaces"
    workspaces.mkdir(parents=True)
    arm_root.mkdir()
    (workspaces / AUTHORIZED_ARM_ID).mkdir()
    # This similarly named arm-local path is not where CodexDirectBackend writes.
    (arm_root / ".workspaces").mkdir()

    assert _cleanup_workspace(output_root) == "CLEANED"
    assert not workspaces.exists()
    assert (arm_root / ".workspaces").is_dir()


def test_workspace_cleanup_fails_closed_on_symlink(tmp_path):
    output_root = tmp_path / "isolated-run"
    output_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (output_root / ".workspaces").symlink_to(outside, target_is_directory=True)

    assert _cleanup_workspace(output_root) == "UNKNOWN"
    assert outside.is_dir()
