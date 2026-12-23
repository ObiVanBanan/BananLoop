"""Fail-closed paired-series execution and post-freeze archive scoring.

This module deliberately keeps live dispatch behind the signed admission gate.
The orchestration accepts injectable arm/scoring callables so the exact same
state machine can be exercised offline without model or Harbor traffic.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import time
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .runner import (
    ARM_SECONDS, BL043_SHORT_PROFILE_ID, DOCKER_ENDPOINT_ENVIRONMENT, EXPECTED_TASK_COUNT,
    TASK_IDS, UsageLedger, manifest_profile,
    _atomic_json, archive_series_results, canonical_sha,
)
from .paired_scoring import score_frozen_pair
from .series_authorization import (
    SeriesAdmissionError, _read_object, _validate_manifest, consume_launch_id, sha256_file,
    revalidate_consumed_owner_authorization, verify_owner_authorization,
)

NONTERMINAL_ARM_STATUSES = frozenset({"RUNNING", "PENDING", "READY", "STARTED", "QUEUED",
                                     "LEASED", "DISPATCHED", "IN_PROGRESS"})
UNKNOWN_ARM_STATUSES = frozenset({"UNKNOWN", "INTERRUPTED_UNKNOWN", "DISPATCH_UNKNOWN",
                                  "STOPPED_UNKNOWN", "INDETERMINATE"})
PROTOCOL_REJECT_ARM_STATUSES = frozenset({"PROTOCOL_REJECTED"})


def _terminal(result: object) -> bool:
    return (isinstance(result, dict) and isinstance(result.get("status"), str)
            and bool(result["status"]) and result["status"] not in NONTERMINAL_ARM_STATUSES)


def _read_manifest(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise SeriesAdmissionError("manifest is missing or unsafe")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise SeriesAdmissionError("manifest must be a JSON object")
    try:
        _validate_manifest(value)
    except SeriesAdmissionError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise SeriesAdmissionError(f"manifest violates the frozen paired protocol: {exc}") from exc
    body = {key: item for key, item in value.items() if key != "manifest_sha256"}
    if value.get("manifest_sha256") != canonical_sha(body):
        raise SeriesAdmissionError("manifest digest changed before dispatch")
    if len(value.get("tasks", [])) != EXPECTED_TASK_COUNT:
        raise SeriesAdmissionError("manifest must contain exactly 12 task pairs")
    if {entry.get("task", {}).get("task_id") for entry in value["tasks"]} != set(TASK_IDS):
        raise SeriesAdmissionError("manifest task set differs from curated protocol")
    return value


def _validate_launcher_infrastructure(*, task: dict[str, Any], preflight: dict[str, Any],
                                      codex_binary: str, harbor_binary: Path) -> None:
    """Recheck the preflight-pinned local tools and task image before dispatch."""
    from .runner import inspect_docker_image, inspect_harbor

    if any(os.environ.get(name) for name in DOCKER_ENDPOINT_ENVIRONMENT):
        raise SeriesAdmissionError(
            "Docker endpoint override appeared after preflight; default local daemon is required"
        )
    if inspect_harbor(harbor_binary) != preflight.get("harbor_version"):
        raise SeriesAdmissionError("Harbor version no longer matches approved preflight")
    image = task.get("public_dev_image")
    expected_image_id = task.get("public_dev_image_id")
    observed_image_id = inspect_docker_image(image) if isinstance(image, str) else None
    if not isinstance(expected_image_id, str) or observed_image_id != expected_image_id:
        raise SeriesAdmissionError("task DEV image ID no longer matches the frozen manifest pin")
    try:
        auth = subprocess.run([codex_binary, "login", "status"], capture_output=True,
                              text=True, timeout=10, check=False)
        messages = [line.strip() for line in (auth.stdout or auth.stderr).splitlines()
                    if line.strip() and not line.startswith("WARNING:")]
        version = subprocess.run([codex_binary, "--version"], capture_output=True,
                                 text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SeriesAdmissionError("Codex CLI preflight pin is unavailable at launcher boundary") from exc
    if (auth.returncode != 0 or messages != [preflight.get("codex_auth_status")]
            or version.returncode != 0
            or version.stdout.strip() != preflight.get("codex_version")):
        raise SeriesAdmissionError("Codex CLI authentication/version no longer matches approved preflight")


def _index_archive(root: Path, manifest_sha256: str) -> dict[str, Any]:
    """Rebuild SHA256SUMS.json from all regular archive files, excluding itself."""
    entries = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"archive contains symlink: {path.relative_to(root)}")
        if not path.is_file() or path.name == "SHA256SUMS.json":
            continue
        relative = path.relative_to(root).as_posix()
        raw = path.read_bytes()
        entries.append({"path": relative, "sha256": hashlib.sha256(raw).hexdigest(),
                        "size_bytes": len(raw)})
    index = {"schema": "bananloop-autonomous-v01-archive-index-v1",
             "manifest_sha256": manifest_sha256, "files": entries}
    _atomic_json(root / "SHA256SUMS.json", index)
    return index


def verify_archive_index(root: Path) -> bool:
    """Verify every indexed byte and reject unindexed regular files."""
    if root.is_symlink() or not root.is_dir():
        return False
    index_path = root / "SHA256SUMS.json"
    if index_path.is_symlink() or not index_path.is_file():
        return False
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
        rows = index["files"]
        if not isinstance(rows, list) or len({row["path"] for row in rows}) != len(rows):
            return False
        seen = set()
        for row in rows:
            name = row["path"]
            path = root / name
            if (not isinstance(name, str) or Path(name).is_absolute() or ".." in Path(name).parts
                    or path.is_symlink() or not path.is_file()):
                return False
            raw = path.read_bytes()
            if len(raw) != row["size_bytes"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
                return False
            seen.add(name)
        actual = {p.relative_to(root).as_posix() for p in root.rglob("*")
                  if p.is_file() and p.name != "SHA256SUMS.json"}
        return seen == actual
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False


def _freeze_file_map(result_root: Path) -> dict[str, dict[str, Any]]:
    frozen: dict[str, dict[str, Any]] = {}
    for arm_root in sorted(path for path in result_root.iterdir()
                           if path.is_dir() and "--" in path.name):
        for path in sorted(arm_root.rglob("*")):
            if path.is_symlink():
                raise ValueError(f"arm contains symlink at freeze: {path.relative_to(result_root)}")
            if not path.is_file():
                continue
            relative = path.relative_to(result_root).as_posix()
            raw = path.read_bytes()
            frozen[relative] = {"sha256": hashlib.sha256(raw).hexdigest(),
                                "size_bytes": len(raw)}
    if len(frozen) < 48:  # each arm has at least started.json and result.json
        raise ValueError("global freeze requires receipts for all 24 arm roots")
    return frozen


def _freeze_arm_file_map(result_root: Path, arm_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Freeze completed files for a partial batch without implying a global freeze."""
    frozen: dict[str, dict[str, Any]] = {}
    for arm_id in arm_ids:
        root = result_root / arm_id
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"batch freeze arm root is missing or unsafe: {arm_id}")
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                raise ValueError(f"arm contains symlink at batch freeze: {path.relative_to(result_root)}")
            if path.is_file():
                relative = path.relative_to(result_root).as_posix()
                raw = path.read_bytes()
                frozen[relative] = {"sha256": hashlib.sha256(raw).hexdigest(),
                                    "size_bytes": len(raw)}
    return frozen


def _archive_matches_freeze(root: Path, frozen: dict[str, dict[str, Any]]) -> bool:
    if not verify_archive_index(root):
        return False
    index = json.loads((root / "SHA256SUMS.json").read_text(encoding="utf-8"))
    actual = {row["path"]: row for row in index["files"]}
    return all(name in actual and all(actual[name].get(key) == value.get(key)
                                      for key in ("sha256", "size_bytes"))
               for name, value in frozen.items())


def real_arm_dispatcher(*, codex_binary: str, candidate_checkout: Path,
                        runtime_root: Path, state_root: Path, jobs_root: Path,
                        harbor_binary: Path, python_binary: str,
                        model: str, reasoning: str, manifest_path: Path,
                        preflight_path: Path, authorization_path: Path,
                        trust_policy_path: Path | None, result_root: Path,
                        archive_root: Path, clock: Callable[[], float] = time.time,
                        batch_index: int | None = None,
                        series_protocol_handoff_path: Path | None = None):
    """Build the production callback around the existing supervised launchers."""
    from .arm_watchdog import ArmDeadline
    from .full_arm_launch import launch_full_arm
    from .runner import (
        BananLoopFullBackend, CodexDirectBackend, read_json,
        validate_task_runtime_descriptors,
    )
    from .series_protocol_admission import (
        require_supported_full_protocol_continuation, verify_series_protocol_handoff,
    )
    verified_batch_handoff: dict[str, Any] | None = None

    def dispatch(task: dict[str, Any], system: str, arm_root: Path, deadline_epoch: float,
                 usage: UsageLedger, checkout: Path, manifest_file: Path,
                 preflight_file: Path) -> dict[str, Any]:
        nonlocal verified_batch_handoff
        if batch_index is None or series_protocol_handoff_path is None:
            raise SeriesAdmissionError("launcher boundary requires a consumed batch protocol handoff")
        first_handoff_verification = verified_batch_handoff is None
        if verified_batch_handoff is None:
            verified_batch_handoff = verify_series_protocol_handoff(
                manifest_path=manifest_path, preflight_path=preflight_path,
                runtime_root=runtime_root, handoff_path=series_protocol_handoff_path,
                batch_index=batch_index, now=datetime.fromtimestamp(clock(), timezone.utc),
            )
        else:
            # The exact Full child is allowed to mutate its durable campaign
            # after the first Full launch. Recheck all immutable admission
            # bytes at every later arm boundary while retaining the original
            # verified proof for that one-use batch.
            manifest = _read_manifest(manifest_path)
            consumed = (Path(state_root) / "series-protocol-handoffs"
                        / f"{verified_batch_handoff['handoff_sha256']}.json")
            receipt = _read_object(consumed, "consumed protocol handoff")
            if (manifest.get("manifest_sha256") != verified_batch_handoff.get("manifest_sha256")
                    or sha256_file(preflight_path) != verified_batch_handoff.get("preflight_sha256")
                    or sha256_file(series_protocol_handoff_path) != verified_batch_handoff.get("handoff_sha256")
                    or receipt.get("handoff_sha256") != verified_batch_handoff.get("handoff_sha256")
                    or receipt.get("batch_index") != batch_index):
                raise SeriesAdmissionError("cached protocol handoff bytes changed during the consumed batch")
        protocol_coverage = verified_batch_handoff
        require_supported_full_protocol_continuation(
            protocol_coverage, verify_files=first_handoff_verification,
        )
        handoff_use_path = (Path(state_root) / "series-protocol-handoffs"
                            / f"{protocol_coverage['handoff_sha256']}.json")
        if handoff_use_path.is_symlink() or not handoff_use_path.is_file():
            raise SeriesAdmissionError("launcher boundary has no consumed protocol handoff")
        handoff_use = _read_object(handoff_use_path, "consumed protocol handoff")
        if (handoff_use.get("schema") != "bananloop-autonomous-v01-series-protocol-handoff-consumed-v1"
                or handoff_use.get("handoff_sha256") != protocol_coverage["handoff_sha256"]
                or handoff_use.get("manifest_sha256") != protocol_coverage["manifest_sha256"]
                or handoff_use.get("batch_index") != batch_index):
            raise SeriesAdmissionError("consumed protocol handoff differs from verified coverage")
        arm_id = f"{task.get('task_id')}--{system}"
        protocol_arm = next((item for item in protocol_coverage["arm_bindings"]
                             if item.get("arm_id") == arm_id), None)
        if protocol_arm is None:
            raise SeriesAdmissionError("launcher arm is not covered by the consumed protocol handoff")
        # Re-verify signed authorization at the actual launcher boundary; the
        # helper factory is not a bypass for direct callers.
        admitted = revalidate_consumed_owner_authorization(
            manifest_path=manifest_path, preflight_path=preflight_path,
            candidate_checkout=candidate_checkout, runtime_root=runtime_root,
            codex_binary=codex_binary, harbor_binary=harbor_binary,
            python_binary=python_binary, authorization_path=authorization_path,
            trust_policy_path=trust_policy_path, state_root=state_root,
            result_root=result_root, archive_root=archive_root,
            now=datetime.fromtimestamp(clock(), timezone.utc),
            batch_index=batch_index,
            series_protocol_handoff_path=series_protocol_handoff_path,
        )
        consumed_path = Path(state_root) / f"{admitted['launch_id']}.json"
        if consumed_path.is_symlink() or not consumed_path.is_file():
            raise SeriesAdmissionError("launcher boundary has no consumed admission receipt")
        consumed = _read_object(consumed_path, "consumed admission")
        if consumed != admitted:
            raise SeriesAdmissionError("consumed admission receipt differs from the verified owner receipt")
        if (sha256_file(manifest_file) != sha256_file(manifest_path)
                or sha256_file(preflight_file) != sha256_file(preflight_path)):
            raise SeriesAdmissionError("frozen launcher inputs differ from owner-approved files")
        _validate_launcher_infrastructure(
            task=task, preflight=_read_object(preflight_path, "preflight"),
            codex_binary=codex_binary, harbor_binary=harbor_binary,
        )
        descriptor_blockers = validate_task_runtime_descriptors(runtime_root, [task])
        if descriptor_blockers:
            raise SeriesAdmissionError(
                "runtime descriptor or external pinned inputs changed before dispatch: "
                + "; ".join(descriptor_blockers)
            )
        checkout_head = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        if checkout_head != admitted["source_commit"]:
            raise SeriesAdmissionError("launcher candidate snapshot differs from owner-approved source")
        task_id = task["task_id"]
        descriptor = read_json(runtime_root / f"{task_id}.json")
        if system == "codex_direct":
            host_evaluator_binding = {
                "manifest_sha256": admitted["manifest_sha256"],
                "preflight_sha256": admitted["preflight_sha256"],
                "candidate_source_sha": admitted["source_commit"],
                "runtime_descriptor_sha256": sha256_file(runtime_root / f"{task_id}.json"),
            }
            backend = CodexDirectBackend(
                codex_binary=codex_binary, model=model, reasoning=reasoning,
                task_instruction=Path(descriptor["source_task_root"]) / "instruction.md",
                dev_command=descriptor["dev_command"], initial_repo=checkout,
                base_sha=task.get("candidate_source_sha") or _read_manifest(manifest_file)["candidate_source_sha"],
                runtime_root=runtime_root, host_evaluator_binding=host_evaluator_binding,
            )
            return backend.run(arm_id, task, arm_root, deadline_epoch, usage)
        if system != "bananloop_full":
            raise ValueError(f"unsupported system in frozen pair: {system}")
        continuation = protocol_arm.get("continuation")
        if not isinstance(continuation, dict):
            raise SeriesAdmissionError("Full arm is missing its verified approved-child continuation")
        launch_root = arm_root / "full-launch"
        deadline = ArmDeadline(time.time() + max(0.0, deadline_epoch - time.time()),
                               time.monotonic() + max(0.0, deadline_epoch - time.time()))
        kwargs = {
            "initial_repo": continuation["repo_path"],
            "base_sha": _read_manifest(manifest_file)["candidate_source_sha"],
            "runtime_root": str(runtime_root), "state_root": continuation["state_root"],
            "jobs_root": str(jobs_root / arm_id), "manifest_sha256": _read_manifest(manifest_file)["manifest_sha256"],
            "model": model, "python_binary": python_binary, "harbor_binary": str(harbor_binary),
            "series_protocol_continuation": continuation,
            # Series continuations bind the instruction to the immutable
            # candidate commit. The Full worker's default is the legacy
            # materialized overlay, which is not valid for this binding.
            "continuation_instruction_mode": "TRACKED_COMMIT",
        }
        kwargs["series_protocol_requirement"] = {
            key: protocol_arm[key] for key in (
                "authority", "arm_id", "task_id", "protocol_id", "protocol_version", "protocol_digest",
                "proposal_digest", "receipt_digest", "approval_digest",
                "evaluator_bundle_sha256", "evaluator_fixture_sha256", "source_snapshot_id",
            ) if key in protocol_arm
        }
        launch_receipt = launch_full_arm(
            manifest_path=manifest_file, preflight_path=preflight_file,
            candidate_checkout=Path(continuation["repo_path"]),
            expected_manifest_sha256=_read_manifest(manifest_file)["manifest_sha256"],
            task_id=task_id,
            candidate_source_sha=_read_manifest(manifest_file)["candidate_source_sha"],
            # The supervised Full worker/gate identify the arm by the frozen
            # pair ID (for example ``are-01-bananloop_full``). The series
            # dispatcher and result ledger use task IDs. Keep those namespaces
            # separate instead of passing a task-ID arm ID into the Full gate.
            arm_id=_manifest_full_arm_id(manifest_file, task_id),
            backend_config={"backend_kwargs": kwargs}, arm_root=launch_root,
            candidate_path=checkout / task["adapter"]["candidate_path"], deadline=deadline,
        )
        result = dict(launch_receipt.get("result", {}))
        if launch_receipt.get("cleanup_status") != "CLEANED":
            result.update(status="INTERRUPTED_UNKNOWN", cleanup_status="UNKNOWN")
        else:
            result["cleanup_status"] = "CLEANED"
        if result.get("final_artifact", {}).get("status") == "CAPTURED":
            source_artifacts = launch_root / "final-artifacts"
            target_artifacts = arm_root / "final-artifacts"
            if source_artifacts.is_dir() and not target_artifacts.exists():
                os.replace(source_artifacts, target_artifacts)
        result["cleanup_status"] = result.get("cleanup_status", "UNKNOWN")
        return result

    return dispatch


def _manifest_full_arm_id(manifest_path: Path, task_id: str) -> str:
    """Return the Full arm's frozen pair-ID identity for the gated launcher."""
    manifest = _read_manifest(Path(manifest_path))
    matches = [entry for entry in manifest.get("tasks", [])
               if entry.get("task", {}).get("task_id") == task_id]
    if len(matches) != 1:
        raise SeriesAdmissionError("Full launcher task is not uniquely present in the manifest")
    pair_id = matches[0].get("pair_id")
    full_arms = [arm for arm in matches[0].get("arms", [])
                 if arm.get("system") == "bananloop_full"]
    if not isinstance(pair_id, str) or len(full_arms) != 1:
        raise SeriesAdmissionError("Full launcher pair identity is malformed")
    return f"{pair_id}-bananloop_full"


def public_dev_scorer(*, manifest: dict[str, Any], runtime_root: Path,
                      timeout_seconds: int = 3600):
    """Use the task-catalogue public DEV adapters on captured immutable bytes."""
    import tempfile as _tempfile
    from benchmarks.autoresearchexam.public_dev_cli import score
    from .runner import read_json

    tasks = {entry["task"]["task_id"]: entry["task"] for entry in manifest["tasks"]}

    def score_files(task_id: str, files: Mapping[str, bytes]) -> float:
        task = tasks[task_id]
        adapter = task["adapter"]
        candidate_path = Path(adapter["candidate_path"])
        source_root = Path(read_json(runtime_root / f"{task_id}.json")["source_task_root"])
        with _tempfile.TemporaryDirectory(prefix="are-frozen-score-") as temporary:
            root = Path(temporary)
            for name, content in files.items():
                relative = Path(name)
                if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != name:
                    raise ValueError("frozen artifact path is unsafe")
                target = root / candidate_path.parent / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            previous = Path.cwd()
            try:
                os.chdir(root)
                result = score(
                    task_id=task_id, candidate_path=candidate_path, source_task=source_root,
                    image=task["public_dev_image"], image_id=task["public_dev_image_id"],
                    timeout_seconds=timeout_seconds,
                )
            finally:
                os.chdir(previous)
        if result.get("status") != "GRADED" or not isinstance(result.get("dev_score"), (int, float)):
            raise ValueError("public DEV scorer did not produce a valid terminal score")
        return float(result["dev_score"])

    return score_files


def _resume_short_profile_scoring_locked(*, manifest_path: Path, result_root: Path,
                                         archive_root: Path,
                                         scorer: Callable[[str, Mapping[str, bytes]], int | float],
                                         clock: Callable[[], float] = time.time,
                                         ledger_path: Path | None = None) -> dict[str, Any]:
    """Resume post-freeze short-profile scoring without replaying arm work.

    Each public DEV scorer call is prepaid for its existing 3600-second
    timeout plus 60 seconds of cleanup before invoking the unchanged scoring
    protocol. Per-arm results are durable. A restarted STARTED call becomes
    UNKNOWN and is never retried; later unstarted scorer arms may continue.
    """
    from .daily_budget import (
        DEFAULT_SCORE_OVERHEAD_RESERVE_SECONDS, SCORE_TIMEOUT_SECONDS,
        DailyBudgetError, DailyBudgetLedger, resolve_daily_ledger_path,
    )

    stage_start = clock()
    manifest_path = Path(manifest_path)
    result_root, archive_root = Path(result_root), Path(archive_root)
    manifest = _read_manifest(manifest_path)
    profile_id, _ = manifest_profile(manifest)
    if profile_id != BL043_SHORT_PROFILE_ID:
        raise SeriesAdmissionError("scoring resume requires the pinned BL-043 short profile")
    freeze_path = archive_root / "global-freeze.json"
    if freeze_path.is_symlink() or not freeze_path.is_file() or not verify_archive_index(archive_root):
        raise SeriesAdmissionError("short scoring resume requires an indexed global freeze")
    freeze = _read_object(freeze_path, "global freeze")
    result_freeze_path = result_root / "global-freeze.json"
    if result_freeze_path.is_symlink() or not result_freeze_path.is_file():
        raise SeriesAdmissionError("result root is missing the durable global freeze")
    result_freeze = _read_object(result_freeze_path, "result global freeze")
    archived_manifest = _read_object(archive_root / "experiment-manifest.json", "archived manifest")
    result_manifest = _read_object(result_root / "experiment-manifest.json", "result manifest")
    if (freeze.get("schema") != "bananloop-autonomous-v01-global-freeze-v1"
            or freeze.get("manifest_sha256") != manifest["manifest_sha256"]
            or archived_manifest != manifest or result_manifest != manifest
            or result_freeze != freeze
            or freeze.get("arm_count") != EXPECTED_TASK_COUNT * 2
            or not isinstance(freeze.get("frozen_arm_files"), dict)
            or not _archive_matches_freeze(archive_root, freeze["frozen_arm_files"])):
        raise SeriesAdmissionError("global freeze does not match the short manifest/archive")
    frozen_files = freeze["frozen_arm_files"]
    freeze_sha = sha256_file(freeze_path)
    state_path = result_root / "scoring-state.json"
    archive_state_path = archive_root / "scoring-state.json"
    if state_path.exists() or archive_state_path.exists():
        state = _read_object(state_path if state_path.exists() else archive_state_path,
                             "scoring state")
        if (state.get("schema") != "bananloop-autonomous-v01-short-scoring-state-v1"
                or state.get("execution_profile_id") != BL043_SHORT_PROFILE_ID
                or state.get("manifest_sha256") != manifest["manifest_sha256"]
                or state.get("global_freeze_sha256") != freeze_sha
                or not isinstance(state.get("arms"), dict)
                or set(state.get("arms", {})) != {
                    f"{task_id}--{system}" for task_id in TASK_IDS
                    for system in ("codex_direct", "bananloop_full")
                }):
            raise SeriesAdmissionError("scoring state is bound to another manifest/freeze")
    else:
        state = {"schema": "bananloop-autonomous-v01-short-scoring-state-v1",
                 "execution_profile_id": BL043_SHORT_PROFILE_ID,
                 "manifest_sha256": manifest["manifest_sha256"],
                 "global_freeze_sha256": freeze_sha,
                 "arms": {f"{task_id}--{system}": {"status": "PENDING"}
                          for task_id in TASK_IDS
                          for system in ("codex_direct", "bananloop_full")}}

    def persist() -> None:
        _atomic_json(state_path, state)
        _atomic_json(archive_state_path, state)
        _index_archive(archive_root, manifest["manifest_sha256"])

    def unknown_score_row(task_id: str, system: str) -> dict[str, Any]:
        arm_id = f"{task_id}--{system}"
        record = _read_object(archive_root / arm_id / "result.json", "frozen arm result")
        result = record.get("result")
        if not isinstance(result, dict):
            raise SeriesAdmissionError("frozen arm result is malformed during scoring recovery")
        usage = result.get("usage")
        return {"status": "SCORER_UNKNOWN", "raw_score": None,
                "arm_status": result.get("status"),
                "usage": usage if isinstance(usage, dict) and usage else "UNKNOWN",
                "failure_type": "PROCESS_INTERRUPTED_AFTER_SCORE_PREPAY"}

    # A previous process may have died after prepayment/STARTED. That arm is
    # consumed and uncertain, so turn it into UNKNOWN without calling scorer.
    recovered = False
    for arm_id, item in state["arms"].items():
        if isinstance(item, dict) and item.get("status") == "STARTED":
            task_id, system = arm_id.rsplit("--", 1)
            item["status"] = "SCORER_UNKNOWN"
            item["score_row"] = unknown_score_row(task_id, system)
            item["reason"] = "PROCESS_INTERRUPTED_AFTER_SCORE_PREPAY"
            recovered = True
    if recovered:
        persist()

    ledger = DailyBudgetLedger(ledger_path or resolve_daily_ledger_path(), clock=clock)
    try:
        for task_id in TASK_IDS:
            cached: dict[str, dict[str, Any]] = {}
            for system in ("codex_direct", "bananloop_full"):
                arm_id = f"{task_id}--{system}"
                arm_state = state["arms"].get(arm_id)
                if not isinstance(arm_state, dict):
                    raise SeriesAdmissionError("short scoring state lacks an arm entry")
                status = arm_state.get("status")
                if status in {"SCORED", "SCORER_FAILED", "MISSING_OUTPUT", "UNKNOWN_OUTPUT",
                              "INVALID_OUTPUT", "CORRUPT_OUTPUT", "UNKNOWN", "SCORER_UNKNOWN"}:
                    row = arm_state.get("score_row")
                    if isinstance(row, dict):
                        cached[system] = row
                    continue
                if status != "PENDING":
                    raise SeriesAdmissionError(f"unsupported short score arm state: {status}")
                try:
                    reserved = ledger.reserve_score(
                        manifest_sha256=manifest["manifest_sha256"], task_id=task_id,
                        system=system, profile_id=profile_id,
                    )
                except DailyBudgetError as exc:
                    persist()
                    summary_path = archive_root / "summary.json"
                    summary = (_read_object(summary_path, "series summary")
                               if summary_path.is_file() else {})
                    summary.update(status="SCORING_PAUSED_BUDGET",
                                   execution_profile_id=BL043_SHORT_PROFILE_ID,
                                   next_score_task=task_id,
                                   next_score_system=system,
                                   scoring_state="scoring-state.json")
                    _atomic_json(summary_path, summary)
                    _index_archive(archive_root, manifest["manifest_sha256"])
                    return {"status": "SCORING_PAUSED_BUDGET", "task_id": task_id,
                            "system": system, "reason": str(exc),
                            "completed_score_arms": sum(
                                item.get("status") not in {"PENDING", "STARTED"}
                                for item in state["arms"].values()
                            ), "scores": None}
                if reserved.get("created") is not True:
                    arm_state.update(status="SCORER_UNKNOWN",
                                     score_row=unknown_score_row(task_id, system),
                                     reason="PREPAID_SCORE_HAS_NO_TERMINAL_RECEIPT")
                    persist()
                    summary_path = archive_root / "summary.json"
                    summary = (_read_object(summary_path, "series summary")
                               if summary_path.is_file() else {})
                    summary.update(status="SCORING_UNKNOWN",
                                   execution_profile_id=BL043_SHORT_PROFILE_ID,
                                   scoring_state="scoring-state.json")
                    _atomic_json(summary_path, summary)
                    _index_archive(archive_root, manifest["manifest_sha256"])
                    return {"status": "SCORING_UNKNOWN", "task_id": task_id,
                            "system": system, "scores": None}
                arm_state.update(status="STARTED", score_day=reserved["day"],
                                 prepaid_seconds=SCORE_TIMEOUT_SECONDS +
                                 DEFAULT_SCORE_OVERHEAD_RESERVE_SECONDS)
                persist()
                # score_frozen_pair visits Direct then Full. Skip the other
                # pending arm; it receives its own reservation on this or a
                # later day. Existing terminal rows are supplied from state.
                call_number = int("codex_direct" in cached)
                target_result: dict[str, Any] | None = None

                class _SkipUnreservedArm(RuntimeError):
                    pass

                def one_arm_score(current_task: str, files: Mapping[str, bytes]) -> float:
                    nonlocal call_number
                    current_system = ("codex_direct", "bananloop_full")[call_number]
                    call_number += 1
                    if current_system != system:
                        raise _SkipUnreservedArm(current_system)
                    if not _archive_matches_freeze(archive_root, frozen_files):
                        raise SeriesAdmissionError("archive changed before prepaid scorer invocation")
                    return scorer(current_task, files)

                def save_one(current_system: str, row: dict[str, Any]) -> None:
                    nonlocal target_result
                    if current_system != system or (
                            row.get("status") == "SCORER_FAILED"
                            and row.get("failure_type") == "_SkipUnreservedArm"):
                        return
                    target_result = dict(row)
                    arm_state.update(status=row["status"], score_row=dict(row))
                    persist()

                score_frozen_pair(
                    archive_root, task_id, one_arm_score,
                    cached_arm_scores=cached, on_arm_score=save_one,
                )
                if target_result is None:
                    arm_state.update(status="UNKNOWN", reason="SCORER_RETURNED_WITHOUT_ARM_RECEIPT")
                    persist()
                    return {"status": "SCORING_UNKNOWN", "task_id": task_id,
                            "system": system, "scores": None}
                cached[system] = target_result
                if not _archive_matches_freeze(archive_root, frozen_files):
                    raise SeriesAdmissionError("scorer mutated globally frozen arm artifacts")
                if target_result["status"] == "SCORED":
                    ledger.settle_completed_score(
                        manifest_sha256=manifest["manifest_sha256"], task_id=task_id,
                        system=system, elapsed_seconds=max(1, math.ceil(clock() - stage_start)),
                    )
                stage_start = clock()
            if all(system in cached for system in ("codex_direct", "bananloop_full")):
                pair_score = {"task_id": task_id, "manifest_sha256": manifest["manifest_sha256"],
                              "arms": {system: cached[system]
                                       for system in ("codex_direct", "bananloop_full")}}
                score_path = archive_root / "scores" / f"{task_id}.json"
                if score_path.exists():
                    if _read_object(score_path, "existing pair score") != pair_score:
                        raise SeriesAdmissionError("existing pair score differs from durable arm score state")
                else:
                    _atomic_json(score_path, pair_score, replace=False)
                persist()
        partial_unknown = any(item.get("status") == "SCORER_UNKNOWN"
                              for item in state["arms"].values())
        completed_scores = [_read_object(archive_root / "scores" / f"{task_id}.json", "pair score")
                            for task_id in TASK_IDS
                            if (archive_root / "scores" / f"{task_id}.json").is_file()]
        summary = {"status": "ARCHIVED_WITH_SCORING_UNKNOWN" if partial_unknown
                   else "ARCHIVED_AND_SCORED", "arm_count": EXPECTED_TASK_COUNT * 2,
                   "execution_profile_id": BL043_SHORT_PROFILE_ID,
                   "task_count": EXPECTED_TASK_COUNT, "scores": completed_scores,
                   "unknown_score_arms": [arm_id for arm_id, item in state["arms"].items()
                                           if item.get("status") == "SCORER_UNKNOWN"]}
        _atomic_json(archive_root / "summary.json", summary)
        _index_archive(archive_root, manifest["manifest_sha256"])
        if not verify_archive_index(archive_root):
            raise SeriesAdmissionError("short scoring archive index failed final verification")
        return {"status": summary["status"], "terminal_arms": EXPECTED_TASK_COUNT * 2,
                "unlaunched_arms": 0, "archive": str(archive_root),
                "scores": completed_scores,
                "archive_index_sha256": hashlib.sha256(
                    (archive_root / "SHA256SUMS.json").read_bytes()).hexdigest()}
    finally:
        ledger.close()


def resume_short_profile_scoring(*, manifest_path: Path, result_root: Path,
                                 archive_root: Path,
                                 scorer: Callable[[str, Mapping[str, bytes]], int | float],
                                 clock: Callable[[], float] = time.time,
                                 ledger_path: Path | None = None) -> dict[str, Any]:
    """Serialize concurrent resume processes for one archive scoring queue."""
    archive_root = Path(archive_root)
    lock_path = archive_root.parent / f".{archive_root.name}.scoring.lock"
    if lock_path.is_symlink():
        raise SeriesAdmissionError("scoring lock path must not be a symlink")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        with os.fdopen(fd, "a+b") as lock_file:
            if os.name == "nt":
                import msvcrt
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    return _resume_short_profile_scoring_locked(
                        manifest_path=manifest_path, result_root=result_root,
                        archive_root=archive_root, scorer=scorer, clock=clock,
                        ledger_path=ledger_path,
                    )
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    return _resume_short_profile_scoring_locked(
                        manifest_path=manifest_path, result_root=result_root,
                        archive_root=archive_root, scorer=scorer, clock=clock,
                        ledger_path=ledger_path,
                    )
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    finally:
        # fd ownership transfers to fdopen after entering the context.
        try:
            os.close(fd)
        except OSError:
            pass


def execute_production_cli(*, manifest_path: Path, preflight_path: Path,
                           candidate_checkout: Path, runtime_root: Path,
                           authorization_path: Path, trust_policy_path: Path | None,
                           codex_binary: str, harbor_binary: Path, python_binary: str,
                           state_root: Path, result_root: Path, archive_root: Path,
                           authorization_mode: str = "signed-ed25519",
                           batch_index: int | None = None,
                           chat_authorization_path: Path | None = None,
                           trusted_runner_checkout: Path | None = None,
                           trusted_runner_sha: str | None = None,
                           trusted_runner_tree_sha256: str | None = None,
                           pre_dispatch_only: bool = False,
                           protocol_handoff_path: Path | None = None,
                           input_fn: Callable[[str], str] = input,
                           output_fn: Callable[[str], None] = print) -> dict[str, Any]:
    from .series_authorization import trusted_runner_binding, validate_trusted_runner_context
    binding = trusted_runner_binding()
    validate_trusted_runner_context(
        checkout=trusted_runner_checkout or Path(binding["checkout"]),
        source_sha=trusted_runner_sha or binding["source_sha"],
        tree_sha256=trusted_runner_tree_sha256 or binding["tree_sha256"],
    )
    manifest = _read_manifest(manifest_path)
    if authorization_mode not in {"signed-ed25519", "local-interactive", "chat-audit"}:
        raise SeriesAdmissionError("authorization mode must be explicitly signed-ed25519 or local-interactive")
    if authorization_mode == "signed-ed25519" and trust_policy_path is None:
        raise SeriesAdmissionError("signed-ed25519 mode requires --trust-policy; no local fallback is allowed")
    if authorization_mode == "local-interactive" and trust_policy_path is not None:
        raise SeriesAdmissionError("local-interactive mode does not accept a signed trust policy")
    if authorization_mode == "chat-audit" and trust_policy_path is not None:
        raise SeriesAdmissionError("chat-audit mode does not accept a signed trust policy")
    if batch_index is not None and authorization_mode not in {"local-interactive", "chat-audit"}:
        raise SeriesAdmissionError("batch dispatch requires a batch-specific owner authorization")
    if batch_index is None:
        raise SeriesAdmissionError("production series protocol handoff is batch-specific; choose one batch")
    if protocol_handoff_path is None:
        raise SeriesAdmissionError("production execution requires --protocol-handoff coverage for every arm")
    from .series_protocol_admission import (
        require_supported_full_protocol_continuation, verify_series_protocol_handoff,
    )
    protocol_handoff = verify_series_protocol_handoff(
        manifest_path=manifest_path, preflight_path=preflight_path,
        runtime_root=runtime_root, handoff_path=protocol_handoff_path,
        batch_index=batch_index,
    )
    require_supported_full_protocol_continuation(protocol_handoff)
    if authorization_mode == "chat-audit":
        if trust_policy_path is not None or batch_index is None or chat_authorization_path is None:
            raise SeriesAdmissionError("chat audit mode requires one approved batch and its chat grant file")
        authorization_path = Path(authorization_path)
        if authorization_path.is_symlink():
            raise SeriesAdmissionError("chat authorization receipt is unsafe")
        if authorization_path.exists():
            from .series_authorization import verify_owner_authorization
            verify_owner_authorization(
                manifest_path=manifest_path, preflight_path=preflight_path,
                candidate_checkout=candidate_checkout, runtime_root=runtime_root,
                codex_binary=codex_binary, harbor_binary=harbor_binary,
                python_binary=python_binary, authorization_path=authorization_path,
                trust_policy_path=None, state_root=state_root,
                result_root=result_root, archive_root=archive_root,
                batch_index=batch_index,
                series_protocol_handoff_path=protocol_handoff_path,
            )
        else:
            from .series_authorization import create_chat_owner_confirmation
            create_chat_owner_confirmation(
                manifest_path=manifest_path, preflight_path=preflight_path,
                candidate_checkout=candidate_checkout, runtime_root=runtime_root,
                codex_binary=codex_binary, harbor_binary=harbor_binary,
                python_binary=python_binary, state_root=state_root,
                result_root=result_root, archive_root=archive_root,
                receipt_path=authorization_path, chat_authorization_path=chat_authorization_path,
                batch_index=batch_index,
                series_protocol_handoff_path=protocol_handoff_path)
    elif chat_authorization_path is not None:
        raise SeriesAdmissionError("chat authorization file is only valid in chat-audit mode")
    if authorization_mode == "local-interactive":
        if trust_policy_path is not None:
            raise SeriesAdmissionError("local-interactive mode does not accept a signed trust policy")
        # Explicit local prompt; this audit receipt does not authenticate identity.
        if not sys.stdin.isatty() and input_fn is input:
            raise SeriesAdmissionError("local owner approval requires an interactive terminal")
        from datetime import timedelta
        from .series_authorization import (
            _valid_ready_preflight, batch_execution_policy, build_launch_configuration,
            create_local_owner_confirmation, sha256_file,
        )
        from .runner import canonical_sha
        now = datetime.now(timezone.utc)
        preflight = _read_object(preflight_path, "preflight")
        if not _valid_ready_preflight(preflight, manifest_sha=manifest["manifest_sha256"],
                                      source_sha=manifest["candidate_source_sha"], now=now):
            raise SeriesAdmissionError("preflight is not READY, fresh, and bound to manifest/source")
        launch_id = f"are-{uuid.uuid4()}"
        expires_at = (now + timedelta(hours=36)).isoformat().replace("+00:00", "Z")
        configuration = build_launch_configuration(
            manifest_path=manifest_path, preflight_path=preflight_path,
            candidate_checkout=candidate_checkout, runtime_root=runtime_root,
            codex_binary=codex_binary, harbor_binary=harbor_binary,
            python_binary=python_binary, trust_policy_path=None,
            state_root=state_root, result_root=result_root, archive_root=archive_root,
            authorization_path=authorization_path,
            batch_index=batch_index,
            series_protocol_handoff_path=protocol_handoff_path,
        )
        policy = batch_execution_policy(manifest, batch_index)
        subject = {"manifest_sha256": manifest["manifest_sha256"],
                   "preflight_sha256": sha256_file(Path(preflight_path)),
                   "source_commit": manifest["candidate_source_sha"],
                   "launch_configuration_sha256": canonical_sha(configuration),
                   "launch_id": launch_id,
                   "execution_policy_sha256": canonical_sha(policy),
                   "expires_at": expires_at}
        reviewed_subject_sha256 = canonical_sha(subject)
        output_fn("LOCAL INTERACTIVE APPROVAL (not cryptographic identity):")
        output_fn(json.dumps({"manifest": manifest, "launch_configuration": configuration,
                              "execution_policy": policy, "expires_at": expires_at,
                              "launch_id": launch_id,
                              "reviewed_subject_sha256": reviewed_subject_sha256},
                             indent=2, sort_keys=True))
        typed = input_fn("Type OK (or YES) to create a one-use local audit receipt: ")
        create_local_owner_confirmation(
            manifest_path=manifest_path, preflight_path=preflight_path,
            candidate_checkout=candidate_checkout, runtime_root=runtime_root,
            codex_binary=codex_binary, harbor_binary=harbor_binary,
            python_binary=python_binary, launch_id=launch_id,
            state_root=state_root, result_root=result_root, archive_root=archive_root,
            receipt_path=authorization_path, expires_at=expires_at, confirmation=typed,
            reviewed_subject_sha256=reviewed_subject_sha256, batch_index=batch_index,
            series_protocol_handoff_path=protocol_handoff_path,
        )
    if pre_dispatch_only:
        from .series_authorization import verify_owner_authorization
        admitted = verify_owner_authorization(
            manifest_path=manifest_path, preflight_path=preflight_path,
            candidate_checkout=candidate_checkout, runtime_root=runtime_root,
            codex_binary=codex_binary, harbor_binary=harbor_binary,
            python_binary=python_binary, authorization_path=authorization_path,
            trust_policy_path=trust_policy_path, state_root=state_root,
            result_root=result_root, archive_root=archive_root,
            batch_index=batch_index,
            series_protocol_handoff_path=protocol_handoff_path,
        )
        return {"status": "PREDISPATCH_READY_NO_DISPATCH", "admission": admitted,
                "provider_call_started": False, "evaluator_started": False,
                "trusted_runner_checkout": str(binding["checkout"]),
                "trusted_runner_sha": binding["source_sha"],
                "trusted_runner_tree_sha256": binding["tree_sha256"],
                "candidate_checkout": str(Path(candidate_checkout).resolve())}
    dispatch = real_arm_dispatcher(
        codex_binary=codex_binary, candidate_checkout=candidate_checkout,
        runtime_root=runtime_root, state_root=state_root,
        jobs_root=Path(result_root) / "jobs", harbor_binary=harbor_binary,
        python_binary=python_binary, model=manifest["model"],
        reasoning=manifest["reasoning"], manifest_path=manifest_path,
        preflight_path=preflight_path, authorization_path=authorization_path,
        trust_policy_path=trust_policy_path, result_root=result_root,
        archive_root=archive_root, batch_index=batch_index,
        series_protocol_handoff_path=protocol_handoff_path,
    )
    scorer = public_dev_scorer(manifest=manifest, runtime_root=runtime_root)
    series_runner = run_authorized_batch
    run_kwargs = {"batch_index": batch_index, "protocol_handoff_path": protocol_handoff_path}
    return series_runner(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        authorization_path=authorization_path, trust_policy_path=trust_policy_path,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, state_root=state_root,
        result_root=result_root, archive_root=archive_root,
        dispatch_arm=dispatch, scorer=scorer, **run_kwargs,
    )


def run_authorized_series(*, manifest_path: Path, preflight_path: Path,
                          candidate_checkout: Path, runtime_root: Path,
                          authorization_path: Path, trust_policy_path: Path | None,
                          codex_binary: str, harbor_binary: Path, python_binary: str,
                          state_root: Path, result_root: Path, archive_root: Path,
                          dispatch_arm: Callable[[dict[str, Any], str, Path, float, UsageLedger,
                                                  Path, Path, Path], dict[str, Any]],
                          scorer: Callable[[str, Mapping[str, bytes]], int | float],
                          clock: Callable[[], float] = time.time) -> dict[str, Any]:
    """Admit once, dispatch 24 sequential arms, freeze globally, then score/archive.

    A started arm without a terminal receipt is persisted UNKNOWN and halts the
    series; resume is intentionally unsupported so it cannot double-dispatch.
    """
    manifest_path, preflight_path = Path(manifest_path), Path(preflight_path)
    manifest = _read_manifest(manifest_path)
    if manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID:
        raise SeriesAdmissionError(
            "BL-043 short profile requires pair-aligned batch execution and daily budget admission"
        )
    # This gate is intentionally in the operational function, immediately
    # before any result directory, ledger, or backend side effect is created.
    admitted = verify_owner_authorization(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, authorization_path=authorization_path,
        trust_policy_path=trust_policy_path, state_root=state_root,
        result_root=result_root, archive_root=archive_root,
        now=datetime.fromtimestamp(clock(), timezone.utc),
    )
    manifest_sha = admitted["manifest_sha256"]
    # Re-open and recheck all byte-bound files after signature verification.
    if _read_manifest(manifest_path) != manifest or sha256_file(preflight_path) != admitted["preflight_sha256"]:
        raise SeriesAdmissionError("approved launch inputs changed before dispatch")
    if any(path.exists() or path.is_symlink() for path in (result_root, archive_root)):
        raise SeriesAdmissionError("series output roots must be new; automatic replay is forbidden")
    # O_EXCL reservation makes concurrent use of an approval fail closed.
    consume_launch_id(admitted=admitted, state_root=state_root)
    result_root.mkdir(parents=True, mode=0o700)
    approved_root = result_root / "approved-inputs"
    approved_root.mkdir(mode=0o700)
    approved_manifest = approved_root / "experiment-manifest.json"
    approved_preflight = approved_root / "preflight.json"
    approved_manifest.write_bytes(manifest_path.read_bytes())
    approved_preflight.write_bytes(preflight_path.read_bytes())
    os.chmod(approved_manifest, 0o400)
    os.chmod(approved_preflight, 0o400)
    # Freeze an exact clean Git checkout for all real launcher calls. A later
    # edit to the operator's source checkout cannot change an approved run.
    candidate_snapshot = result_root / "candidate-checkout"
    source_sha = manifest["candidate_source_sha"]
    clone = subprocess.run(
        ["git", "clone", "--no-hardlinks", "--no-checkout", "--quiet",
         str(Path(candidate_checkout).resolve(strict=True)), str(candidate_snapshot)],
        capture_output=True, check=False,
    )
    if clone.returncode != 0:
        raise SeriesAdmissionError("could not create isolated candidate checkout snapshot")
    checkout = subprocess.run(
        ["git", "-C", str(candidate_snapshot), "checkout", "--detach", "--quiet", source_sha],
        capture_output=True, check=False,
    )
    if checkout.returncode != 0:
        raise SeriesAdmissionError("isolated candidate snapshot does not contain approved source SHA")
    snapshot_head = subprocess.run(
        ["git", "-C", str(candidate_snapshot), "rev-parse", "--verify", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    snapshot_dirty = subprocess.run(
        ["git", "-C", str(candidate_snapshot), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if snapshot_head != source_sha or snapshot_dirty:
        raise SeriesAdmissionError("candidate snapshot does not match the clean approved source")
    _atomic_json(result_root / "experiment-manifest.json", manifest, replace=False)
    _atomic_json(result_root / "admission.json", admitted, replace=False)
    usage = UsageLedger(result_root / "observed-usage.sqlite3")
    records: list[dict[str, Any]] = []
    freeze_path = result_root / "global-freeze.json"
    arm_plan = [(pair["task"], arm) for pair in manifest["tasks"] for arm in pair["arms"]]

    def persist_unlaunched(start_at: int, reason: str) -> int:
        count = 0
        for task, arm in arm_plan[start_at:]:
            task_id, system = task["task_id"], arm["system"]
            arm_id = f"{task_id}--{system}"
            arm_root = result_root / arm_id
            if not arm_root.exists():
                arm_root.mkdir(mode=0o700)
            receipt_path = arm_root / "result.json"
            if not receipt_path.exists():
                _atomic_json(receipt_path, {"arm_id": arm_id, "task_id": task_id,
                    "system": system, "result": {"status": "NOT_DISPATCHED_AFTER_UNKNOWN",
                                                     "failure_reason": reason}})
                count += 1
        return count

    for position, (task, arm) in enumerate(arm_plan):
        task_id = task["task_id"]
        system = arm["system"]
        arm_id = f"{task_id}--{system}"
        arm_root = result_root / arm_id
        arm_root.mkdir(mode=0o700)
        record = {"arm_id": arm_id, "task_id": task_id, "system": system}
        _atomic_json(arm_root / "started.json", {**record, "status": "STARTED",
                                                    "manifest_sha256": manifest_sha,
                                                    "deadline_seconds": manifest_profile(manifest)[1]}, replace=False)
        try:
            current_admission = revalidate_consumed_owner_authorization(
                manifest_path=manifest_path, preflight_path=preflight_path,
                candidate_checkout=candidate_checkout, runtime_root=runtime_root,
                codex_binary=codex_binary, harbor_binary=harbor_binary,
                python_binary=python_binary, authorization_path=authorization_path,
                trust_policy_path=trust_policy_path, state_root=state_root,
                result_root=result_root, archive_root=archive_root,
                now=datetime.fromtimestamp(clock(), timezone.utc),
            )
            if current_admission != admitted:
                raise SeriesAdmissionError("current launcher admission differs from initial consumed authorization")
            # Check signed inputs before each launcher invocation. The
            # in-memory manifest is the exact validated value dispatched.
            if _read_manifest(manifest_path) != manifest or sha256_file(preflight_path) != admitted["preflight_sha256"]:
                result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": "APPROVED_INPUT_MUTATED"}
            else:
                result = dispatch_arm(task, system, arm_root, clock() + manifest_profile(manifest)[1], usage,
                                      candidate_snapshot, approved_manifest,
                                      approved_preflight)
            if not _terminal(result):
                result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": "NONTERMINAL_OR_MALFORMED_RESULT"}
        except BaseException as exc:
            result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": type(exc).__name__}
            _atomic_json(arm_root / "result.json", {**record, "result": result})
            records.append({**record, "result": result})
            unlaunched = persist_unlaunched(position + 1, type(exc).__name__)
            _atomic_json(result_root / "dispatch-receipt.json", {
                "schema": "bananloop-autonomous-v01-series-dispatch-v1",
                "status": "STOPPED_UNKNOWN", "manifest_sha256": manifest_sha,
                "dispatched_arms": len(records), "unlaunched_arms": unlaunched,
                "arm_receipts": len(records) + unlaunched, "expected_arms": 24,
                "reason": type(exc).__name__,
            })
            raise
        _atomic_json(arm_root / "result.json", {**record, "result": result})
        records.append({**record, "result": result})
        if result["status"] in UNKNOWN_ARM_STATUSES:
            unlaunched = persist_unlaunched(position + 1, result["status"])
            _atomic_json(result_root / "dispatch-receipt.json", {
                "schema": "bananloop-autonomous-v01-series-dispatch-v1",
                "status": "STOPPED_UNKNOWN", "manifest_sha256": manifest_sha,
                "dispatched_arms": len(records), "unlaunched_arms": unlaunched,
                "arm_receipts": len(records) + unlaunched, "expected_arms": 24,
            })
            return {"status": "STOPPED_UNKNOWN", "terminal_arms": len(records),
                    "arm_receipts": len(records) + unlaunched,
                    "unlaunched_arms": unlaunched, "archive": None, "scores": None}
    if len(records) != 24 or any(not _terminal(r["result"]) for r in records):
        raise ValueError("global freeze requires all 24 terminal arm results")
    # Freeze binds every terminal result and its final artifact receipts before
    # any scorer can be called.
    result_hashes = {r["arm_id"]: sha256_file(result_root / r["arm_id"] / "result.json")
                     for r in records}
    frozen_files = _freeze_file_map(result_root)
    _atomic_json(freeze_path, {"schema": "bananloop-autonomous-v01-global-freeze-v1",
                               "manifest_sha256": manifest_sha, "arm_count": 24,
                               "result_sha256": result_hashes,
                               "frozen_arm_files": frozen_files,
                               "scoring_started": False}, replace=False)
    dispatch_receipt = {"schema": "bananloop-autonomous-v01-series-dispatch-v1",
                        "status": "GLOBAL_FREEZE_COMPLETE", "manifest_sha256": manifest_sha,
                        "terminal_arms": 24}
    _atomic_json(result_root / "dispatch-receipt.json", dispatch_receipt, replace=False)
    archive_series_results(manifest=manifest, run_records=records, result_root=result_root,
                           archive_root=archive_root, usage_summary=usage.summary())
    # Preserve the admission, series barrier, runner ledger and run-level
    # receipts in addition to per-arm files and the archive summary.
    for name in ("admission.json", "global-freeze.json", "dispatch-receipt.json",
                 "observed-usage.sqlite3", "observed-usage.sqlite3-wal",
                 "observed-usage.sqlite3-shm"):
        source = result_root / name
        if not source.exists():
            continue
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"unsafe run-level archive input: {name}")
        target = archive_root / name
        with target.open("xb") as stream:
            stream.write(source.read_bytes())
        os.chmod(target, 0o600)
    audit_inputs = (
        (approved_preflight, archive_root / "preflight.json"),
        (Path(authorization_path), archive_root / "owner-receipt.json"),
        (Path(authorization_path).with_name("authorization-request.json"),
         archive_root / "authorization-request.json"),
    )
    for source, target in audit_inputs:
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"required admission evidence is missing or unsafe: {source.name}")
        with target.open("xb") as stream:
            stream.write(source.read_bytes())
        os.chmod(target, 0o600)
    _index_archive(archive_root, manifest_sha)
    # Scoring only reads the immutable archive; verify the seal before and
    # after each task. Failure records remain archived even when no score exists.
    scores = []
    for task_id in TASK_IDS:
        if not _archive_matches_freeze(archive_root, frozen_files):
            raise ValueError("archive bytes differ from the global artifact freeze")
        score = score_frozen_pair(archive_root, task_id, scorer)
        if not _archive_matches_freeze(archive_root, frozen_files):
            raise ValueError("scorer mutated globally frozen arm artifacts")
        _atomic_json(archive_root / "scores" / f"{task_id}.json", score, replace=False)
        scores.append(score)
        _index_archive(archive_root, manifest_sha)
    _index_archive(archive_root, manifest_sha)
    if not verify_archive_index(archive_root):
        raise ValueError("archive integrity failed after scoring reindex")
    return {"status": "ARCHIVED_AND_SCORED", "terminal_arms": 24,
            "archive": str(archive_root), "scores": scores,
            "archive_index_sha256": hashlib.sha256((archive_root / "SHA256SUMS.json").read_bytes()).hexdigest()}


def _copy_batch_arm_to_archive(source: Path, target: Path) -> None:
    secret_pattern = __import__("re").compile(
        rb"(?:sk-[A-Za-z0-9]{32,}|gh[pousr]_[A-Za-z0-9]{30,}|"
        rb"(?i:OPENAI_API_KEY|AZURE_OPENAI_API_KEY|ANTHROPIC_API_KEY)\s*[:=]\s*\S+|"
        rb"(?i:authorization\s*:\s*bearer\s+)\S+)"
    )
    if source.is_symlink() or not source.is_dir() or target.exists() or target.is_symlink():
        raise SeriesAdmissionError("batch archive arm source/destination is unsafe or already exists")
    target.mkdir(mode=0o700)
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if path.is_symlink():
            raise SeriesAdmissionError(f"batch arm contains a symlink: {relative}")
        if not path.is_file():
            continue
        if any(part == ".git" or part.lower().startswith((".env", "secret", "credential"))
               for part in relative.parts):
            raise SeriesAdmissionError(f"sensitive batch artifact path refused: {relative}")
        content = path.read_bytes()
        if secret_pattern.search(content):
            raise SeriesAdmissionError(f"credential-like content refused from batch archive: {relative}")
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with destination.open("xb") as stream:
            stream.write(content)
        os.chmod(destination, 0o600)


def _reserve_batch_slot(*, state_root: Path, manifest_sha256: str,
                        batch_index: int, launch_id: str) -> Path:
    """Atomically prevent a second authorization from dispatching the same batch."""
    state_root = Path(state_root)
    if state_root.is_symlink():
        raise SeriesAdmissionError("batch reservation state root is unsafe")
    state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_root / f"batch-{manifest_sha256}-{batch_index:02d}.json"
    payload = json.dumps({"schema": "bananloop-autonomous-v01-batch-reservation-v1",
                          "manifest_sha256": manifest_sha256,
                          "batch_index": batch_index, "launch_id": launch_id,
                          "status": "RESERVED"}, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode() + b"\n"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise SeriesAdmissionError("approved batch launch slot has already been consumed") from exc
    return path


def run_authorized_batch(*, manifest_path: Path, preflight_path: Path,
                         candidate_checkout: Path, runtime_root: Path,
                         authorization_path: Path, trust_policy_path: Path | None,
                         codex_binary: str, harbor_binary: Path, python_binary: str,
                         state_root: Path, result_root: Path, archive_root: Path,
                         dispatch_arm: Callable[[dict[str, Any], str, Path, float, UsageLedger,
                                                 Path, Path, Path], dict[str, Any]],
                         scorer: Callable[[str, Mapping[str, bytes]], int | float],
                         batch_index: int,
                         clock: Callable[[], float] = time.time,
                         protocol_handoff_path: Path | None = None,
                         protocol_handoff_verifier: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Run one approved 3-arm slice, archive it, and defer all scoring to the 24-arm freeze."""
    from .series_authorization import _validate_batch_resume_roots

    batch_work_started = clock()
    manifest_path, preflight_path = Path(manifest_path), Path(preflight_path)
    manifest = _read_manifest(manifest_path)
    plan = manifest.get("dispatch_plan")
    profile_id, arm_seconds = manifest_profile(manifest)
    if (not isinstance(plan, dict) or type(batch_index) is not int
            or not 1 <= batch_index <= plan.get("batch_count", 0)):
        raise SeriesAdmissionError("batch execution requires a valid manifest batch index")
    selected_ids = list(plan["batches"][batch_index - 1]["arm_ids"])
    arm_lookup = {
        f"{pair['task']['task_id']}--{arm['system']}": (pair["task"], arm)
        for pair in manifest["tasks"] for arm in pair["arms"]
    }
    expected_size = plan["batch_size"]
    if len(selected_ids) != expected_size or any(arm_id not in arm_lookup for arm_id in selected_ids):
        raise SeriesAdmissionError("approved batch does not match the pinned manifest partition")
    if profile_id == BL043_SHORT_PROFILE_ID and (
            len(selected_ids) != 2 or selected_ids[0].split("--")[0] != selected_ids[1].split("--")[0]):
        raise SeriesAdmissionError("short profile admits complete pairs only")
    from .series_protocol_admission import (
        consume_series_protocol_handoff, require_supported_full_protocol_continuation,
        verify_series_protocol_handoff,
    )
    if protocol_handoff_path is not None:
        protocol_handoff = verify_series_protocol_handoff(
            manifest_path=manifest_path, preflight_path=preflight_path,
            runtime_root=runtime_root, handoff_path=protocol_handoff_path,
            batch_index=batch_index, now=datetime.fromtimestamp(clock(), timezone.utc),
        )
        require_supported_full_protocol_continuation(protocol_handoff)
    elif protocol_handoff_verifier is not None:
        # Test seam for the offline state-machine tests; the production CLI
        # never accepts or constructs an injected verifier.
        protocol_handoff = protocol_handoff_verifier(
            manifest=manifest, preflight_path=preflight_path, runtime_root=runtime_root,
            batch_index=batch_index, now=datetime.fromtimestamp(clock(), timezone.utc),
        )
        require_supported_full_protocol_continuation(protocol_handoff)
    else:
        raise SeriesAdmissionError("exact per-arm series protocol handoff is required before dispatch")
    admitted = verify_owner_authorization(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, authorization_path=authorization_path,
        trust_policy_path=trust_policy_path, state_root=state_root,
        result_root=result_root, archive_root=archive_root,
        now=datetime.fromtimestamp(clock(), timezone.utc), batch_index=batch_index,
        series_protocol_handoff_path=protocol_handoff_path,
    )
    if _read_manifest(manifest_path) != manifest or sha256_file(preflight_path) != admitted["preflight_sha256"]:
        raise SeriesAdmissionError("approved batch manifest or fresh preflight changed before dispatch")
    _validate_batch_resume_roots(manifest=manifest, batch_index=batch_index,
                                 result_root=result_root, archive_root=archive_root)
    if batch_index > 1:
        if not verify_archive_index(archive_root):
            raise SeriesAdmissionError("previous batch archive index failed verification")
        archived_manifest = _read_object(archive_root / "experiment-manifest.json", "archived manifest")
        if archived_manifest != manifest:
            raise SeriesAdmissionError("previous batch archive is bound to another manifest")
        for arm_id in plan["ordered_arm_ids"][:(batch_index - 1) * plan["batch_size"]]:
            archived = archive_root / arm_id
            original = result_root / arm_id
            if (archived.is_symlink() or not archived.is_dir()
                    or original.is_symlink() or not original.is_dir()):
                raise SeriesAdmissionError("previous batch archive is missing a frozen arm")
            archived_files = {p.relative_to(archived).as_posix(): sha256_file(p)
                              for p in archived.rglob("*") if p.is_file() and not p.is_symlink()}
            original_files = {p.relative_to(original).as_posix(): sha256_file(p)
                              for p in original.rglob("*") if p.is_file() and not p.is_symlink()}
            if archived_files != original_files:
                raise SeriesAdmissionError("previous batch archived arm differs from frozen result bytes")
    if profile_id == BL043_SHORT_PROFILE_ID:
        from .daily_budget import DailyBudgetLedger, resolve_daily_ledger_path
        pair_id = f"{manifest['manifest_sha256']}:{arm_lookup[selected_ids[0]][0].get('task_id')}"
        ledger = DailyBudgetLedger(resolve_daily_ledger_path(), clock=clock)
        try:
            elapsed_preparation = int(math.ceil(max(0.0, clock() - batch_work_started)))
            if elapsed_preparation:
                ledger.charge(
                    f"prep:{manifest['manifest_sha256']}:{batch_index}",
                    elapsed_preparation, category="preparation",
                )
            reservation = ledger.reserve_pair(
                str(pair_id), profile_id=profile_id, cleanup_reserve_seconds=360,
            )
            if reservation.get("created") is not True:
                raise SeriesAdmissionError(
                    "short-profile pair was already reserved or consumed; replay is forbidden"
                )
        finally:
            ledger.close()
    consumed_handoff = consume_series_protocol_handoff(verified=protocol_handoff,
                                                       state_root=state_root)
    consume_launch_id(admitted=admitted, state_root=state_root)
    _reserve_batch_slot(state_root=state_root,
                        manifest_sha256=manifest["manifest_sha256"],
                        batch_index=batch_index, launch_id=admitted["launch_id"])
    if batch_index == 1:
        result_root.mkdir(parents=True, mode=0o700)
        archive_root.mkdir(parents=True, mode=0o700)
        _atomic_json(result_root / "experiment-manifest.json", manifest, replace=False)
        arms_state = {arm_id: {"status": "NOT_LAUNCHED", "reason": "BATCH_NOT_REQUESTED"}
                      for arm_id in plan["ordered_arm_ids"]}
        state = {"schema": "bananloop-autonomous-v01-batched-series-state-v1",
                 "manifest_sha256": manifest["manifest_sha256"], "batch_size": plan["batch_size"],
                 "batch_count": plan["batch_count"], "arms": arms_state,
                 "completed_batches": [], "processed_batches": []}
        _atomic_json(result_root / "series-state.json", state, replace=False)
        clone_root = result_root / "candidate-checkout"
        clone = subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", "--quiet",
                                str(Path(candidate_checkout).resolve(strict=True)), str(clone_root)],
                               capture_output=True, check=False)
        if clone.returncode != 0:
            raise SeriesAdmissionError("could not create isolated candidate checkout snapshot")
        checkout = subprocess.run(["git", "-C", str(clone_root), "checkout", "--detach", "--quiet",
                                   manifest["candidate_source_sha"]], capture_output=True, check=False)
        if checkout.returncode != 0:
            raise SeriesAdmissionError("candidate snapshot does not contain approved commit")
        head = subprocess.run(["git", "-C", str(clone_root), "rev-parse", "--verify", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(clone_root), "status", "--porcelain",
                                "--untracked-files=all"], capture_output=True, text=True,
                               check=True).stdout.strip()
        if head != manifest["candidate_source_sha"] or dirty:
            raise SeriesAdmissionError("candidate snapshot is not the exact clean approved source")
        approved_inputs = result_root / "approved-inputs"
        approved_inputs.mkdir(mode=0o700)
        (approved_inputs / "experiment-manifest.json").write_bytes(manifest_path.read_bytes())
        os.chmod(approved_inputs / "experiment-manifest.json", 0o400)
    else:
        state = _read_object(result_root / "series-state.json", "series state")
        clone_root = result_root / "candidate-checkout"
        head = subprocess.run(["git", "-C", str(clone_root), "rev-parse", "--verify", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(clone_root), "status", "--porcelain",
                                "--untracked-files=all"], capture_output=True, text=True,
                               check=True).stdout.strip()
        if head != manifest["candidate_source_sha"] or dirty:
            raise SeriesAdmissionError("saved candidate snapshot changed between batches")
    usage = UsageLedger(result_root / "observed-usage.sqlite3")
    batch_name = f"batch-{batch_index:02d}"
    batch_root = result_root / "batches" / batch_name
    if batch_root.exists() or batch_root.is_symlink():
        raise SeriesAdmissionError("batch attempt already exists; replay is forbidden")
    batch_root.mkdir(parents=True, mode=0o700)
    (batch_root / "approved-inputs").mkdir(mode=0o700)
    (batch_root / "approved-inputs" / "preflight.json").write_bytes(preflight_path.read_bytes())
    os.chmod(batch_root / "approved-inputs" / "preflight.json", 0o400)
    if protocol_handoff_path is not None:
        handoff_copy = batch_root / "approved-inputs" / "series-protocol-handoff.json"
        handoff_copy.write_bytes(Path(protocol_handoff_path).read_bytes())
        os.chmod(handoff_copy, 0o400)
    batch_admission = {**admitted, "batch_index": batch_index,
                       "arm_ids": selected_ids,
                       "execution_profile_id": profile_id,
                       "seconds_per_arm": arm_seconds,
                       "preflight_sha256": sha256_file(preflight_path),
                       "protocol_handoff_sha256": protocol_handoff["handoff_sha256"],
                       "protocol_coverage": protocol_handoff["arm_bindings"]}
    _atomic_json(batch_root / "admission.json", batch_admission, replace=False)
    _atomic_json(batch_root / "authorization-request.json",
                 _read_object(Path(authorization_path).with_name("authorization-request.json"),
                              "batch authorization request"), replace=False)
    _atomic_json(batch_root / "owner-receipt.json", _read_object(Path(authorization_path),
                                                                   "batch owner receipt"), replace=False)
    _atomic_json(batch_root / "manifest.json", manifest, replace=False)
    if admitted.get("authorization_mode") == "CHAT_USER_AUTHORIZATION_AUDIT_ONLY":
        receipt = _read_object(Path(authorization_path), "chat owner receipt")
        config = receipt.get("launch_configuration")
        grant_path = Path(config["chat_authorization_path"])
        grant_bytes = grant_path.read_bytes()
        if hashlib.sha256(grant_bytes).hexdigest() != config.get("chat_authorization_sha256"):
            raise SeriesAdmissionError("chat grant changed after admission")
        grant_copy = batch_root / "chat-authorization.json"
        with grant_copy.open("xb") as stream:
            stream.write(grant_bytes)
        os.chmod(grant_copy, 0o600)
    (archive_root / "authorizations").mkdir(mode=0o700, exist_ok=True)
    (archive_root / "batches").mkdir(mode=0o700, exist_ok=True)
    records: list[dict[str, Any]] = []
    stop_reason: str | None = None
    for arm_id in selected_ids:
        task, arm = arm_lookup[arm_id]
        system = arm["system"]
        arm_root = result_root / arm_id
        if state["arms"][arm_id]["status"] != "NOT_LAUNCHED" or arm_root.exists():
            raise SeriesAdmissionError("approved batch arm already has a launch state; replay is forbidden")
        arm_root.mkdir(mode=0o700)
        state["arms"][arm_id] = {"status": "STARTED", "batch_index": batch_index,
                                  "started_at": datetime.fromtimestamp(clock(), timezone.utc).isoformat()}
        _atomic_json(arm_root / "started.json", {"arm_id": arm_id, "task_id": task["task_id"],
                    "system": system, "status": "STARTED", "manifest_sha256": manifest["manifest_sha256"],
                    "batch_index": batch_index, "deadline_seconds": arm_seconds,
                    "execution_profile_id": profile_id}, replace=False)
        _atomic_json(result_root / "series-state.json", state)
        try:
            current = revalidate_consumed_owner_authorization(
                manifest_path=manifest_path, preflight_path=preflight_path,
                candidate_checkout=candidate_checkout, runtime_root=runtime_root,
                codex_binary=codex_binary, harbor_binary=harbor_binary,
                python_binary=python_binary, authorization_path=authorization_path,
                trust_policy_path=trust_policy_path, state_root=state_root,
                result_root=result_root, archive_root=archive_root,
                now=datetime.fromtimestamp(clock(), timezone.utc), batch_index=batch_index,
                series_protocol_handoff_path=protocol_handoff_path,
            )
            if current != admitted:
                raise SeriesAdmissionError("batch launcher admission changed after initial verification")
            result = dispatch_arm(task, system, arm_root, clock() + arm_seconds, usage,
                                  clone_root, manifest_path, preflight_path)
            if not _terminal(result):
                result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": "NONTERMINAL_OR_MALFORMED_RESULT"}
        except BaseException as exc:
            result = {"status": "INTERRUPTED_UNKNOWN", "failure_reason": type(exc).__name__,
                      "usage_unknown": True}
            stop_reason = type(exc).__name__
        result_record = {"arm_id": arm_id, "task_id": task["task_id"], "system": system,
                         "result": result}
        _atomic_json(arm_root / "result.json", result_record)
        digest = sha256_file(arm_root / "result.json")
        state["arms"][arm_id] = {"status": result["status"], "batch_index": batch_index,
                                  "result_sha256": digest,
                                  "usage": result.get("usage"),
                                  "usage_unknown": result.get("usage_unknown", "UNKNOWN"),
                                  **({"failure_reason": result.get("failure_reason")}
                                     if result.get("failure_reason") else {})}
        _atomic_json(result_root / "series-state.json", state)
        records.append(result_record)
        if result["status"] in UNKNOWN_ARM_STATUSES | PROTOCOL_REJECT_ARM_STATUSES:
            stop_reason = result["status"]
        if stop_reason:
            break
    for arm_id in selected_ids:
        if state["arms"][arm_id]["status"] == "NOT_LAUNCHED":
            state["arms"][arm_id]["reason"] = stop_reason or "STOPPED_BEFORE_LAUNCH"
            if profile_id == BL043_SHORT_PROFILE_ID:
                arm_root = result_root / arm_id
                arm_root.mkdir(mode=0o700, exist_ok=True)
                result_file = arm_root / "result.json"
                _atomic_json(result_file, {
                    "arm_id": arm_id, "result": {
                        "status": "NOT_LAUNCHED_AFTER_PAIR_STOP",
                        "failure_reason": stop_reason or "PAIR_STOPPED_BEFORE_ARM",
                    },
                }, replace=False)
                state["arms"][arm_id]["status"] = "PAIR_CONSUMED_NOT_LAUNCHED"
                state["arms"][arm_id]["result_sha256"] = sha256_file(result_file)
                state["arms"][arm_id]["usage_unknown"] = True
    all_terminal = all(state["arms"][arm_id]["status"] not in {"NOT_LAUNCHED", "STARTED"}
                       for arm_id in plan["ordered_arm_ids"])
    batch_receipt = {"schema": "bananloop-autonomous-v01-batch-dispatch-v1",
                     "manifest_sha256": manifest["manifest_sha256"],
                     "protocol_handoff_sha256": protocol_handoff["handoff_sha256"],
                     "protocol_handoff_consumed_sha256": sha256_file(consumed_handoff),
                     "batch_index": batch_index, "batch_count": plan["batch_count"],
                     "planned_arms": selected_ids,
                     "dispatched_arms": len(records),
                     "batch_terminal": len(records) == expected_size and not stop_reason,
                     "status": ("BATCH_COMPLETE_PENDING_SERIES" if len(records) == expected_size and not stop_reason
                                else "STOPPED_REJECTED" if stop_reason in PROTOCOL_REJECT_ARM_STATUSES
                                else "STOPPED_UNKNOWN"),
                     "scoring_started": False,
                     "usage": usage.summary(),
                     "remaining_not_launched": [arm for arm in plan["ordered_arm_ids"]
                                                 if state["arms"][arm]["status"] == "NOT_LAUNCHED"]}
    if profile_id == BL043_SHORT_PROFILE_ID:
        batch_receipt["execution_profile_id"] = profile_id
        batch_receipt["seconds_per_arm"] = arm_seconds
    state["completed_batches"].append(batch_index) if batch_receipt["batch_terminal"] else None
    processed = state.setdefault("processed_batches", [])
    if batch_index not in processed:
        processed.append(batch_index)
    _atomic_json(result_root / "series-state.json", state)
    batch_receipt["batch_freeze"] = {
        arm: {"result_sha256": state["arms"][arm].get("result_sha256"),
              "status": state["arms"][arm]["status"]}
        for arm in selected_ids
    }
    _atomic_json(batch_root / "dispatch-receipt.json", batch_receipt, replace=False)
    frozen_ids = selected_ids if profile_id == BL043_SHORT_PROFILE_ID else [record["arm_id"] for record in records]
    frozen_batch_files = _freeze_arm_file_map(result_root, frozen_ids)
    _atomic_json(batch_root / "freeze.json", {"schema": "bananloop-autonomous-v01-batch-freeze-v1",
                 "manifest_sha256": manifest["manifest_sha256"], "batch_index": batch_index,
                 "arm_count": len(frozen_ids), "frozen_files": frozen_batch_files,
                 "scoring_started": False}, replace=False)
    for arm_id in frozen_ids:
        _copy_batch_arm_to_archive(result_root / arm_id, archive_root / arm_id)
    archive_batch = archive_root / "batches" / batch_name
    archive_batch.mkdir(mode=0o700)
    for source in sorted(batch_root.iterdir()):
        if source.is_dir():
            continue
        destination = archive_batch / source.name
        with destination.open("xb") as stream:
            stream.write(source.read_bytes())
        os.chmod(destination, 0o600)
    auth_archive = archive_root / "authorizations" / batch_name
    auth_archive.mkdir(mode=0o700)
    for name in ("owner-receipt.json", "authorization-request.json"):
        source = batch_root / name
        with (auth_archive / name).open("xb") as stream:
            stream.write(source.read_bytes())
        os.chmod(auth_archive / name, 0o600)
    _atomic_json(archive_root / "experiment-manifest.json", manifest)
    _atomic_json(archive_root / "series-state.json", state)
    _atomic_json(archive_root / "dispatch-receipt.json", batch_receipt)
    if len(state.get("processed_batches", [])) == plan["batch_count"] and all_terminal:
        result_hashes = {arm: sha256_file(result_root / arm / "result.json")
                         for arm in plan["ordered_arm_ids"]}
        frozen_files = _freeze_file_map(result_root)
        global_freeze = {"schema": "bananloop-autonomous-v01-global-freeze-v1",
                         "manifest_sha256": manifest["manifest_sha256"], "arm_count": 24,
                         "result_sha256": result_hashes, "frozen_arm_files": frozen_files,
                         "scoring_started": False}
        _atomic_json(result_root / "global-freeze.json", global_freeze, replace=False)
        _atomic_json(archive_root / "global-freeze.json", global_freeze)
        summary = {"status": "ARCHIVED_24_ARMS", "arm_count": 24,
                   "task_count": EXPECTED_TASK_COUNT, "results": [
                       json.loads((result_root / arm / "result.json").read_text())
                       for arm in plan["ordered_arm_ids"]],
                   "usage": usage.summary(), "ai_judge_calls": 0}
        _atomic_json(archive_root / "summary.json", summary)
        _index_archive(archive_root, manifest["manifest_sha256"])
        if any(state["arms"][arm]["status"] != "COMPLETED" for arm in plan["ordered_arm_ids"]):
            summary["status"] = "ARCHIVED_PARTIAL_UNKNOWN"
            summary["partial_or_unknown_arms"] = [
                arm for arm in plan["ordered_arm_ids"]
                if state["arms"][arm]["status"] != "COMPLETED"
            ]
            _atomic_json(archive_root / "summary.json", summary)
            _index_archive(archive_root, manifest["manifest_sha256"])
            return {"status": "ARCHIVED_PARTIAL_UNKNOWN", "terminal_arms": 24,
                    "unlaunched_arms": 0, "archive": str(archive_root), "scores": None,
                    "archive_index_sha256": hashlib.sha256(
                        (archive_root / "SHA256SUMS.json").read_bytes()).hexdigest()}
        if profile_id == BL043_SHORT_PROFILE_ID:
            return resume_short_profile_scoring(
                manifest_path=manifest_path, result_root=result_root,
                archive_root=archive_root, scorer=scorer, clock=clock,
            )
        scores = []
        for task_id in TASK_IDS:
            if not _archive_matches_freeze(archive_root, frozen_files):
                raise SeriesAdmissionError("archive differs from global batch freeze before scoring")
            score = score_frozen_pair(archive_root, task_id, scorer)
            if not _archive_matches_freeze(archive_root, frozen_files):
                raise SeriesAdmissionError("scorer mutated globally frozen batch artifacts")
            _atomic_json(archive_root / "scores" / f"{task_id}.json", score, replace=False)
            scores.append(score)
            _index_archive(archive_root, manifest["manifest_sha256"])
        if not verify_archive_index(archive_root):
            raise SeriesAdmissionError("global batch archive index failed final verification")
        return {"status": "ARCHIVED_AND_SCORED", "terminal_arms": 24,
                "unlaunched_arms": 0, "archive": str(archive_root), "scores": scores,
                "archive_index_sha256": hashlib.sha256((archive_root / "SHA256SUMS.json").read_bytes()).hexdigest()}
    _index_archive(archive_root, manifest["manifest_sha256"])
    if not verify_archive_index(archive_root):
        raise SeriesAdmissionError("partial batch archive index failed verification")
    return {"status": batch_receipt["status"], "batch_index": batch_index,
            "terminal_arms": len(records), "unlaunched_arms": len(batch_receipt["remaining_not_launched"]),
            "archive": str(archive_root), "scores": None,
            "archive_index_sha256": hashlib.sha256((archive_root / "SHA256SUMS.json").read_bytes()).hexdigest()}
