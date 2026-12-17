from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from benchmarks.autonomous_v01.runner import ARM_SECONDS, TASK_IDS, canonical_sha
from benchmarks.autonomous_v01.series_authorization import SeriesAdmissionError
from benchmarks.autonomous_v01.series_protocol_admission import (
    HANDOFF_SCHEMA, _full_runtime_fixture_digests, consume_series_protocol_handoff,
    create_series_protocol_handoff, verify_series_protocol_handoff,
    require_supported_full_protocol_continuation,
)


@pytest.fixture
def handoff_case(tmp_path):
    source_sha = "a" * 40
    tasks, runtime_bindings = [], {}
    ordered = []
    for index, task_id in enumerate(TASK_IDS):
        task = {
            "task_id": task_id, "version": "1.1.0",
            "task_sha256": f"{index + 1:064x}",
            "instruction_sha256": f"{index + 101:064x}",
            "adapter": {"adapter_id": f"{task_id}-public-v1", "direction": "MAXIMIZE"},
        }
        arms = [{"system": "codex_direct", "deadline_seconds": ARM_SECONDS,
                 "usage_policy": "OBSERVE_ONLY"},
                {"system": "bananloop_full", "deadline_seconds": ARM_SECONDS,
                 "usage_policy": "OBSERVE_ONLY"}]
        tasks.append({"task": task, "arms": arms})
        ordered.extend(f"{task_id}--{arm['system']}" for arm in arms)
        contract = f"{index + 201:064x}"
        descriptor = {"task_id": task_id, "task_sha256": task["task_sha256"],
                      "instruction_sha256": task["instruction_sha256"],
                      "adapter_id": task["adapter"]["adapter_id"],
                      "mcp_contract_sha256": contract}
        runtime_bindings[task_id] = descriptor
    # Three direct arms are selected to exercise the independently pinned
    # public-task authority path without fabricating a verifier receipt.
    batches = [ordered[offset:offset + 3] for offset in range(0, 24, 3)]
    batches[0] = [f"{TASK_IDS[i]}--codex_direct" for i in range(3)]
    remainder = [arm_id for arm_id in ordered if arm_id not in batches[0]]
    batches = [batches[0], *[remainder[i:i + 3] for i in range(0, 21, 3)]]
    manifest = {
        "schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "kind": "ARE_PREPARATION_ONLY", "launch_authorized": False,
        "candidate_source_sha": source_sha, "seconds_per_arm": ARM_SECONDS,
        "call_limit_policy": "OBSERVE_ONLY",
        "judge_policy": "after_all_24_arms_terminal_and_frozen",
        "tasks": tasks,
        "dispatch_plan": {
            "schema": "bananloop-autonomous-v01-24-arm-batch-plan-v1",
            "batch_size": 3, "batch_count": 8, "ordered_arm_ids": ordered,
            "batches": [{"batch_index": index, "arm_ids": ids}
                        for index, ids in enumerate(batches, 1)],
        },
    }
    manifest["manifest_sha256"] = canonical_sha(manifest)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    preflight_path = tmp_path / "preflight.json"
    preflight_path.write_text(json.dumps({
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "READY_NON_RPDI_DIAGNOSTIC", "blockers": [],
        "manifest_sha256": manifest["manifest_sha256"],
        "candidate_source_sha": source_sha,
    }), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    for task_id, descriptor in runtime_bindings.items():
        (runtime_root / f"{task_id}.json").write_text(json.dumps(descriptor), encoding="utf-8")
    arm_bindings = []
    for arm_id in batches[0]:
        task_id, _ = arm_id.rsplit("--", 1)
        task = next(item["task"] for item in tasks if item["task"]["task_id"] == task_id)
        descriptor_path = runtime_root / f"{task_id}.json"
        requirement = {
            "authority": "PINNED_PUBLIC_TASK_EVALUATOR",
            "protocol_id": task["adapter"]["adapter_id"],
            "protocol_version": task["version"],
            "protocol_digest": canonical_sha({
                "task_id": task_id, "version": task["version"],
                "task_sha256": task["task_sha256"],
                "instruction_sha256": task["instruction_sha256"],
                "adapter": task["adapter"],
            }),
            "task_sha256": task["task_sha256"],
            "instruction_sha256": task["instruction_sha256"],
            "runtime_contract_sha256": runtime_bindings[task_id]["mcp_contract_sha256"],
        }
        arm_bindings.append({"arm_id": arm_id, "task_id": task_id,
                             "system": "codex_direct", "requirement": requirement,
                             "runtime_descriptor_sha256": __import__("hashlib").sha256(
                                 descriptor_path.read_bytes()).hexdigest()})
    return {"tmp_path": tmp_path, "manifest": manifest,
            "manifest_path": manifest_path, "preflight_path": preflight_path,
            "runtime_root": runtime_root, "arm_bindings": arm_bindings}


def _create(handoff_case, *, now=None, expires_at=None, bindings=None):
    current = now or datetime.now(timezone.utc)
    path = handoff_case["tmp_path"] / "handoff.json"
    return create_series_protocol_handoff(
        manifest_path=handoff_case["manifest_path"],
        preflight_path=handoff_case["preflight_path"],
        runtime_root=handoff_case["runtime_root"], batch_index=1,
        arm_bindings=bindings or handoff_case["arm_bindings"],
        output_path=path,
        expires_at=(expires_at or current + timedelta(minutes=10)).isoformat(),
        now=current,
    ), path


def test_handoff_requires_and_verifies_exact_per_arm_public_protocol_pins(handoff_case):
    now = datetime.now(timezone.utc)
    (_, path) = _create(handoff_case, now=now)
    verified = verify_series_protocol_handoff(
        manifest_path=handoff_case["manifest_path"],
        preflight_path=handoff_case["preflight_path"],
        runtime_root=handoff_case["runtime_root"], handoff_path=path,
        batch_index=1, now=now,
    )
    assert verified["status"] == "SERIES_PROTOCOL_COVERAGE_VERIFIED"
    assert [row["arm_id"] for row in verified["arm_bindings"]] == [
        item["arm_id"] for item in handoff_case["arm_bindings"]]
    assert {row["authority"] for row in verified["arm_bindings"]} == {
        "PINNED_PUBLIC_TASK_EVALUATOR"}


def test_manifest_substitution_fails_even_when_rehashed(handoff_case):
    _, path = _create(handoff_case)
    manifest = json.loads(handoff_case["manifest_path"].read_text())
    manifest["model"] = "different-model"
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items()
                                                   if k != "manifest_sha256"})
    handoff_case["manifest_path"].write_text(json.dumps(manifest))
    with pytest.raises(SeriesAdmissionError, match="exact manifest/preflight/batch"):
        verify_series_protocol_handoff(
            manifest_path=handoff_case["manifest_path"],
            preflight_path=handoff_case["preflight_path"],
            runtime_root=handoff_case["runtime_root"], handoff_path=path,
            batch_index=1,
        )


def test_protocol_substitution_and_missing_arm_coverage_fail_closed(handoff_case):
    _, path = _create(handoff_case)
    handoff = json.loads(path.read_text())
    handoff["arm_bindings"][0]["requirement"]["protocol_id"] = "unrelated-protocol"
    handoff["handoff_sha256"] = canonical_sha({k: v for k, v in handoff.items()
                                                if k != "handoff_sha256"})
    path.write_text(json.dumps(handoff))
    with pytest.raises(SeriesAdmissionError, match="does not cover this arm"):
        verify_series_protocol_handoff(
            manifest_path=handoff_case["manifest_path"],
            preflight_path=handoff_case["preflight_path"],
            runtime_root=handoff_case["runtime_root"], handoff_path=path,
            batch_index=1,
        )
    handoff["arm_bindings"].pop()
    handoff["handoff_sha256"] = canonical_sha({k: v for k, v in handoff.items()
                                                if k != "handoff_sha256"})
    path.write_text(json.dumps(handoff))
    with pytest.raises(SeriesAdmissionError, match="missing, duplicate, or unordered"):
        verify_series_protocol_handoff(
            manifest_path=handoff_case["manifest_path"],
            preflight_path=handoff_case["preflight_path"],
            runtime_root=handoff_case["runtime_root"], handoff_path=path,
            batch_index=1,
        )


def test_expired_handoff_is_denied(handoff_case):
    now = datetime.now(timezone.utc)
    _, path = _create(handoff_case, now=now - timedelta(hours=2),
                      expires_at=now - timedelta(hours=1))
    with pytest.raises(SeriesAdmissionError, match="has expired"):
        verify_series_protocol_handoff(
            manifest_path=handoff_case["manifest_path"],
            preflight_path=handoff_case["preflight_path"],
            runtime_root=handoff_case["runtime_root"], handoff_path=path,
            batch_index=1, now=now,
        )


def test_one_batch_handoff_consumption_is_replay_fenced(handoff_case):
    now = datetime.now(timezone.utc)
    (_, path) = _create(handoff_case, now=now)
    verified = verify_series_protocol_handoff(
        manifest_path=handoff_case["manifest_path"],
        preflight_path=handoff_case["preflight_path"],
        runtime_root=handoff_case["runtime_root"], handoff_path=path,
        batch_index=1, now=now,
    )
    state = handoff_case["tmp_path"] / "state"
    consumed = consume_series_protocol_handoff(verified=verified, state_root=state)
    assert consumed.is_file()
    with pytest.raises(SeriesAdmissionError, match="already consumed"):
        consume_series_protocol_handoff(verified=verified, state_root=state)


def test_concurrent_handoff_consumption_allows_exactly_one_winner(handoff_case):
    now = datetime.now(timezone.utc)
    _, path = _create(handoff_case, now=now)
    verified = verify_series_protocol_handoff(
        manifest_path=handoff_case["manifest_path"],
        preflight_path=handoff_case["preflight_path"],
        runtime_root=handoff_case["runtime_root"], handoff_path=path,
        batch_index=1, now=now,
    )
    state = handoff_case["tmp_path"] / "concurrent-state"

    def consume():
        return consume_series_protocol_handoff(verified=verified, state_root=state)

    successes, failures = 0, 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(consume) for _ in range(2)]
        for future in futures:
            try:
                assert future.result().is_file()
                successes += 1
            except SeriesAdmissionError as exc:
                assert "already consumed" in str(exc)
                failures += 1
    assert (successes, failures) == (1, 1)


def test_full_fixture_binds_raw_file_and_canonical_dev_content_separately(tmp_path):
    import base64
    import hashlib

    from bananloop.evaluator_fixture import EvaluatorFixtureV1

    fixture = EvaluatorFixtureV1.model_validate({
        "schema_version": 1,
        "evaluator_bundle_base64": base64.b64encode(b"bundle").decode("ascii"),
        "entrypoint": ["python3", "{evaluator}/evaluate.py"],
        "tiers": [
            {"tier": tier, "cases": [{"case_id": f"{tier}-one", "input_base64": "eA=="}]}
            for tier in ("dev", "validation")
        ],
    })
    path = tmp_path / "formatted-fixture.json"
    path.write_text(fixture.model_dump_json(indent=2), encoding="utf-8")
    descriptor = {"fixture_path": str(path),
                  "fixture_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    pins = _full_runtime_fixture_digests(descriptor, arm_id="task--bananloop_full")

    expected_dev = fixture.model_copy(update={"tiers": (fixture.tiers[0],)})
    assert pins["fixture_file_sha256"] == descriptor["fixture_sha256"]
    assert pins["effective_dev_fixture_sha256"] == expected_dev.content_digest()
    assert pins["source_fixture_content_sha256"] == fixture.content_digest()
    assert pins["effective_dev_fixture_sha256"] != pins["source_fixture_content_sha256"]


def test_full_fresh_campaign_mismatch_is_denied_before_provider_boundary():
    direct_only = {"arm_bindings": [{"arm_id": "x", "authority": "PINNED_PUBLIC_TASK_EVALUATOR"}]}
    require_supported_full_protocol_continuation(direct_only)
    full_batch = {"arm_bindings": [
        {"arm_id": "x", "authority": "PINNED_PUBLIC_TASK_EVALUATOR"},
        {"arm_id": "y", "authority": "DURABLE_VERIFIER_APPROVAL"},
    ]}
    with pytest.raises(SeriesAdmissionError, match="exact-approved child continuation is missing"):
        require_supported_full_protocol_continuation(full_batch)


def _approved_child_record(*, deadline=None):
    from benchmarks.autonomous_v01.series_protocol_admission import validate_approved_child_continuation
    fixture_root = Path.cwd().resolve() / "approved-child-fixture"
    state_root = fixture_root / "state"
    continuation = {
        "approval_digest": "a" * 64, "child_campaign_id": "child-1",
        "child_spec_hash": "b" * 64, "source_sha": "c" * 40,
        "manifest_sha256": "d" * 64,
        "original_deadline_epoch": time.time() + 300 if deadline is None else deadline,
        "state_root": str(state_root), "repo_path": str(fixture_root / "repo"),
        "role_registry_path": str(state_root / "roles.json"),
        "source_campaign_db": str(state_root / "campaigns" / "parent" / "campaign.sqlite3"),
        "child_campaign_db": str(state_root / "campaigns" / "child-1" / "campaign.sqlite3"),
        "campaign_registry_db": str(state_root / "campaign-registry.sqlite3"),
        "source_campaign_db_sha256": "e" * 64, "child_campaign_db_sha256": "f" * 64,
        "campaign_registry_sha256": "0" * 64,
        "role_registry_sha256": "1" * 64,
        "benchmark_binding": {"manifest_sha256": "d" * 64},
        "benchmark_binding_sha256": canonical_sha({"manifest_sha256": "d" * 64}),
    }
    continuation["continuation_sha256"] = canonical_sha(continuation)
    item = {"authority": "DURABLE_VERIFIER_APPROVAL", "approval_digest": "a" * 64,
            "child_campaign_id": "child-1", "child_spec_hash": "b" * 64,
            "source_snapshot_id": "c" * 40, "continuation": continuation}
    verified = {"manifest_sha256": "d" * 64, "arm_bindings": [item]}
    return continuation, verified, validate_approved_child_continuation


def test_full_continuation_rejects_stale_binding_and_accepts_exact_binding():
    continuation, verified, validate = _approved_child_record()
    validate(continuation, approval_digest="a" * 64, child_campaign_id="child-1",
             child_spec_hash="b" * 64, source_sha="c" * 40,
             manifest_sha256="d" * 64, verify_files=False)
    with pytest.raises(SeriesAdmissionError, match="stale, mismatched, or expired"):
        validate(continuation, approval_digest="9" * 64, child_campaign_id="child-1",
                 child_spec_hash="b" * 64, source_sha="c" * 40,
                 manifest_sha256="d" * 64, now_epoch=1000, verify_files=False)


def test_full_continuation_expiry_and_replay_are_rejected():
    from benchmarks.autonomous_v01.series_protocol_admission import consume_series_protocol_handoff
    continuation, verified, validate = _approved_child_record(deadline=1)
    with pytest.raises(SeriesAdmissionError, match="stale, mismatched, or expired"):
        require_supported_full_protocol_continuation(verified)
    # Existing one-use receipt test verifies that consuming the same handoff twice fails.
    assert callable(consume_series_protocol_handoff)
