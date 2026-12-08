from __future__ import annotations

import hashlib
import json
from datetime import timedelta

import pytest

from benchmarks.autonomous_v01.runner import ARM_SECONDS, TASK_IDS, canonical_sha
from benchmarks.autonomous_v01.series_authorization import (
    SeriesAdmissionError,
    _validate_manifest,
    batch_execution_policy,
)
from benchmarks.autonomous_v01.production_series import _freeze_arm_file_map, _reserve_batch_slot


def manifest_with_batch_plan():
    tasks = []
    ordered = []
    for task_id in TASK_IDS:
        arms = [{"system": system, "deadline_seconds": 3600,
                 "usage_policy": "OBSERVE_ONLY"}
                for system in ("codex_direct", "bananloop_full")]
        tasks.append({"task": {"task_id": task_id}, "arms": arms})
        ordered.extend(f"{task_id}--{arm['system']}" for arm in arms)
    batches = [ordered[index:index + 3] for index in range(0, 24, 3)]
    manifest = {"schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "kind": "ARE_PREPARATION_ONLY", "launch_authorized": False,
        "candidate_source_sha": "0" * 40, "seconds_per_arm": ARM_SECONDS,
        "call_limit_policy": "OBSERVE_ONLY",
        "judge_policy": "after_all_24_arms_terminal_and_frozen", "tasks": tasks,
        "dispatch_plan": {
        "schema": "bananloop-autonomous-v01-24-arm-batch-plan-v1",
        "batch_size": 3, "batch_count": 8, "ordered_arm_ids": ordered,
        "batches": [{"batch_index": index, "arm_ids": ids}
                    for index, ids in enumerate(batches, start=1)],
        "unlaunched_status": "NOT_LAUNCHED",
        "scoring_barrier": "after_all_24_terminal_results_and_global_freeze",
    }}
    manifest["manifest_sha256"] = canonical_sha(manifest)
    return manifest


def test_batch_plan_is_exact_ordered_partition_and_scoring_stays_global():
    manifest = manifest_with_batch_plan()
    _validate_manifest(manifest)
    first = batch_execution_policy(manifest, 1)
    assert first["arm_count"] == 3
    assert first["arm_ids"] == manifest["dispatch_plan"]["ordered_arm_ids"][:3]
    assert first["scoring"] == "after_all_24_arms_terminal_and_frozen"
    assert batch_execution_policy(manifest, 8)["arm_ids"] == manifest["dispatch_plan"]["ordered_arm_ids"][-3:]

    altered = manifest_with_batch_plan()
    altered["dispatch_plan"]["batches"][0]["arm_ids"][0] = "other-arm"
    altered["manifest_sha256"] = canonical_sha({k: v for k, v in altered.items()
                                                 if k != "manifest_sha256"})
    with pytest.raises(SeriesAdmissionError, match="fixed ordered 8x3"):
        _validate_manifest(altered)
    with pytest.raises(SeriesAdmissionError, match="batch index"):
        batch_execution_policy(manifest, 9)


def test_partial_freeze_hashes_only_selected_arms_and_rejects_symlink(tmp_path):
    selected = "task-a--codex_direct"
    untouched = "task-b--bananloop_full"
    (tmp_path / selected).mkdir()
    (tmp_path / untouched).mkdir()
    payload = tmp_path / selected / "result.json"
    payload.write_bytes(b"terminal\n")
    (tmp_path / untouched / "result.json").write_bytes(b"not selected\n")
    frozen = _freeze_arm_file_map(tmp_path, [selected])
    relative = f"{selected}/result.json"
    assert set(frozen) == {relative}
    assert frozen[relative] == {"sha256": hashlib.sha256(b"terminal\n").hexdigest(),
                                "size_bytes": 9}
    (tmp_path / selected / "escape").symlink_to(tmp_path / untouched / "result.json")
    with pytest.raises(ValueError, match="symlink at batch freeze"):
        _freeze_arm_file_map(tmp_path, [selected])


def test_batch_slot_reservation_is_atomic_and_one_use(tmp_path):
    state = tmp_path / "state"
    reservation = _reserve_batch_slot(state_root=state, manifest_sha256="a" * 64,
                                      batch_index=1, launch_id="first-batch-launch")
    assert reservation.is_file()
    with pytest.raises(SeriesAdmissionError, match="already been consumed"):
        _reserve_batch_slot(state_root=state, manifest_sha256="a" * 64,
                            batch_index=1, launch_id="different-launch")


