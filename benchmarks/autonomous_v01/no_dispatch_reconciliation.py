"""Fail-closed reconciliation of one proven pre-dispatch Full Explore failure.

This supplements, and never rewrites, the original UNKNOWN receipt. A successful
reconciliation issues one task-scoped recovery token bound to the exact pair
manifest and fresh preflight. The normal pair admission must consume that token
before it can launch any model arm.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .runner import canonical_sha

TASK_ID = "carps-star-discrepancy-subset-select"
SOURCE_SHA = "543cb3db4151b793487e230006427ce7e1a08378"
TASK_SHA256 = "e149dd3b1c959c445e2d06f25ad2753124837bae6011e540ec9e516fdf5c1482"
FIXTURE_SHA256 = "3328b404a3d772fded69cf8be81094ab43c37b4bf6f7d2bc1b1bb2bdbdf4493f"
IMAGE = "bananloop-are-carps-public-dev:1.1.0"
IMAGE_ID = "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
PAIR_OUTCOME_SHA256 = "d1646cd5e782eb50efbf27e9d17a11695bfdf5a5bfa3b318c7ec7fe1efa51f32"
CLAIM_SHA256 = "21e6665e383f85fab2c860579327a80a3432888d50cfe5a1aabb661788af0709"
UNKNOWN_REPORT_SHA256 = "ee83b347823275b90b6b3946528ae00b691652b04b2950b71e92091b9c76bcbe"
COMMAND_SHA256 = "fe4c89c17eb42543ca7512176f5a4ab04348c7a94fc7c8b74227d3532dff623c"
STDERR_SHA256 = "a9c775d5e754924d9cf0a496d58724877b796fd6ec7badba24be2c69a450c9bb"
PREFLIGHT_SCHEMA = "bananloop-autonomous-v01-carps-pair-preflight-v1"
MANIFEST_SCHEMA = "bananloop-autonomous-v01-carps-pair-manifest-v1"
RECONCILIATION_SCHEMA = "bananloop-autonomous-v01-no-dispatch-reconciliation-v1"
RECOVERY_CLAIM_SCHEMA = "bananloop-autonomous-v01-carps-reconciled-pair-claim-v1"


class ReconciliationError(ValueError):
    """The primary evidence does not justify a no-dispatch reconciliation."""


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _read(path: Path) -> tuple[dict[str, Any], str]:
    path = Path(path)
    if not path.is_absolute() or any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ReconciliationError("evidence path must be absolute and contain no symlinks")
    try:
        raw = path.read_bytes()
        value = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ReconciliationError("required primary evidence is unreadable") from exc
    if not isinstance(value, dict):
        raise ReconciliationError("primary evidence must be a JSON object")
    return value, hashlib.sha256(raw).hexdigest()


def _sha(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise ReconciliationError("required primary evidence is missing") from exc


def _assert_fresh_roots(paths: list[Path], protected: list[Path]) -> None:
    all_paths = [Path(p) for p in paths + protected]
    for path in all_paths:
        if (not path.is_absolute() or ".." in path.parts
                or any(parent.is_symlink() for parent in (path, *path.parents))):
            raise ReconciliationError("recovery path is unsafe")
    for index, left in enumerate(all_paths):
        for right in all_paths[index + 1:]:
            if left == right or left in right.parents or right in left.parents:
                raise ReconciliationError("recovery roots overlap protected evidence or each other")
    if any(path.exists() for path in paths):
        raise ReconciliationError("recovery roots are not fresh")


def _safe_destination(path: Path) -> Path:
    path = Path(path)
    if (not path.is_absolute() or any(parent.is_symlink() for parent in (path, *path.parents))
            or (path.exists() and not path.is_file())):
        raise ReconciliationError("receipt destination is unsafe")
    return path


def _active_processes() -> list[str]:
    try:
        result = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                                text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReconciliationError("cannot verify host process quiescence") from exc
    tokens = ("benchmarks.autonomous_v01.production_series", "benchmarks.autonomous_v01.full_arm_launch",
              "benchmarks.autonomous_v01.live_e2e run", "bananloop.cli v2 explore",
              "bananloop.cli v2 optimize", "public_dev_cli score", "codex exec")
    current = {os.getpid(), os.getppid()}
    active = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(maxsplit=1)
        if len(fields) != 2 or not fields[0].isdigit() or int(fields[0]) in current:
            continue
        if any(token in fields[1] for token in tokens):
            active.append(fields[1][:300])
    return active


def _active_containers() -> list[str]:
    try:
        result = subprocess.run(["docker", "ps", "-a", "--no-trunc", "--format", "{{.Names}} {{.Status}}"],
                                capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReconciliationError("cannot verify Docker quiescence") from exc
    return [line for line in result.stdout.splitlines()
            if any(name in line.lower() for name in ("carps", "bananloop-single-full"))]


def reconcile_no_dispatch(*, evidence_root: Path, pair_outcome_path: Path,
                          manifest_path: Path, preflight_path: Path,
                          next_state_root: Path, next_output_root: Path,
                          next_work_root: Path, recovery_receipt_path: Path,
                          claim_ledger_root: Path, authorization_task_id: str,
                          dispatch_id: str, now: datetime | None = None,
                          process_probe: Callable[[], list[str]] = _active_processes,
                          container_probe: Callable[[], list[str]] = _active_containers) -> dict[str, Any]:
    """Prove this exact import-only failure and issue one pair-bound recovery token.

    This function is offline apart from read-only process/container inventory.
    It never runs a model, evaluator, or launcher. The receipt and claim are
    additional records; existing claims/results are read-only inputs.
    """
    evidence_root = Path(evidence_root)
    outcome, outcome_sha = _read(Path(pair_outcome_path))
    if outcome_sha != PAIR_OUTCOME_SHA256:
        raise ReconciliationError("the immutable parent outcome does not match the reviewed pin")
    if outcome.get("run_root") != str(evidence_root) or outcome.get("source_sha") != SOURCE_SHA:
        raise ReconciliationError("reconciliation evidence belongs to another run or source")
    artifacts = outcome.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ReconciliationError("parent outcome has no primary artifact hash map")
    base = evidence_root / "arms/full-exploration"
    claim_path, report_path = base / "exploration-dispatch-claim.json", base / "exploration-report.json"
    command_path, stderr_path, stdout_path = (base / "exploration-command.json",
                                               base / "arm-worker.stderr", base / "arm-worker.stdout")
    expected_artifacts = {"exploration-dispatch-claim.json": CLAIM_SHA256,
                          "exploration-report.json": UNKNOWN_REPORT_SHA256,
                          "exploration-command.json": COMMAND_SHA256,
                          "arm-worker.stderr": STDERR_SHA256}
    for name, digest in expected_artifacts.items():
        if artifacts.get(name, {}).get("sha256") != digest or _sha(base / name) != digest:
            raise ReconciliationError(f"immutable primary evidence pin mismatch: {name}")
    claim, _ = _read(claim_path)
    report, _ = _read(report_path)
    command, _ = _read(command_path)
    stderr = stderr_path.read_text(encoding="utf-8")
    stdout = stdout_path.read_bytes()
    worker = report.get("worker")
    argv = command.get("command")
    if (claim.get("schema") != "bananloop-single-full-exploration-claim-v1"
            or claim.get("state") != "CONSUMED_BEFORE_PROVIDER_DISPATCH_NO_REPLAY"
            or claim.get("task_id") != TASK_ID
            or report.get("status") != "UNKNOWN" or report.get("usage") != "UNKNOWN"
            or report.get("automatic_replay") is not False
            or report.get("reason") != "exploration result missing after dispatch"
            or not isinstance(worker, dict) or worker.get("status") != "FAILED"
            or worker.get("returncode") != 1 or worker.get("process_group_absent") is not True
            or worker.get("creator_quiescence") != "PROVEN"
            or worker.get("active_compose_mutation_at_termination") is not False
            or stdout or not isinstance(argv, list) or len(argv) < 4
            or argv[1:4] != ["-m", "bananloop.cli", "v2"]
            or "ModuleNotFoundError: No module named 'pydantic'" not in stderr
            or "from pydantic import" not in stderr
            or "bananloop/cli.py" not in stderr or "bananloop/contracts.py" not in stderr):
        raise ReconciliationError("failure is ambiguous or not the exact pre-main import failure")
    if (authorization_task_id != "task_5398dbe04785"
            or dispatch_id != "ctx_82e22fbeeb38"):
        raise ReconciliationError("recovery authorization does not match the current owner-approved task")
    manifest, manifest_file_sha = _read(Path(manifest_path))
    preflight, preflight_file_sha = _read(Path(preflight_path))
    manifest_sha = manifest.get("manifest_sha256")
    expected_arms = [
        {"arm_id": f"{TASK_ID}--codex_direct", "system": "codex_direct"},
        {"arm_id": f"{TASK_ID}--bananloop_full", "system": "bananloop_full"},
    ]
    try:
        generated_at = datetime.fromisoformat(str(preflight.get("generated_at")).replace("Z", "+00:00"))
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        age = current - generated_at.astimezone(timezone.utc)
    except (ValueError, TypeError) as exc:
        raise ReconciliationError("fresh preflight timestamp is invalid") from exc
    if (manifest.get("schema") != MANIFEST_SCHEMA or manifest.get("task_id") != TASK_ID
            or manifest.get("candidate_source_sha") != SOURCE_SHA
            or manifest.get("model") != "gpt-6-luna" or manifest.get("reasoning") != "medium"
            or manifest.get("seconds_per_arm") != 3600 or manifest.get("capacity") != 1
            or manifest.get("stop_on_unknown") is not True
            or manifest.get("task_sha256") != TASK_SHA256
            or manifest.get("image") != IMAGE or manifest.get("image_id") != IMAGE_ID
            or manifest.get("arms") != expected_arms
            or not _is_sha256(manifest.get("runtime_descriptor_sha256"))
            or not _is_sha256(manifest.get("evaluator_descriptor_sha256"))
            or manifest.get("fixture_sha256") != FIXTURE_SHA256
            or manifest_sha != canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
            or preflight.get("schema") != PREFLIGHT_SCHEMA or preflight.get("status") != "READY"
            or preflight.get("blockers") != [] or preflight.get("manifest_sha256") != manifest_file_sha
            or preflight.get("candidate_source_sha") != SOURCE_SHA
            or preflight.get("runtime_descriptor_sha256") != manifest["runtime_descriptor_sha256"]
            or preflight.get("evaluator_descriptor_sha256") != manifest["evaluator_descriptor_sha256"]
            or preflight.get("live_models_started") is not False
            or preflight.get("evaluator_started") is not False
            or generated_at.tzinfo is None or age < timedelta(0) or age > timedelta(hours=1)):
        raise ReconciliationError("fresh pair manifest/preflight is missing or not exactly bound")
    active, containers = process_probe(), container_probe()
    if active or containers:
        raise ReconciliationError("active benchmark processes or containers block reconciliation")
    state_root, output_root, work_root = (Path(next_state_root), Path(next_output_root), Path(next_work_root))
    ledger_root = Path(claim_ledger_root)
    _assert_fresh_roots([state_root, output_root, work_root], [evidence_root, ledger_root])
    if (ledger_root.exists() and (ledger_root.is_symlink()
            or (ledger_root / "carps-reconciled-pair-claim.json").exists())):
        raise ReconciliationError("the single approved pair recovery claim is already consumed")
    state_root_on_disk = evidence_root / "state"
    if state_root_on_disk.exists() and any(path.is_file() or path.is_symlink()
                                            for path in state_root_on_disk.rglob("*")):
        raise ReconciliationError("unexpected durable state exists; no-dispatch is unproven")
    receipt = {
        "schema": RECONCILIATION_SCHEMA, "status": "NO_EXTERNAL_DISPATCH_PROVEN",
        "created_at": current.isoformat().replace("+00:00", "Z"),
        "task_id": TASK_ID, "source_sha": SOURCE_SHA, "manifest_sha256": manifest_sha,
        "manifest_file_sha256": manifest_file_sha, "preflight_file_sha256": preflight_file_sha,
        "parent_outcome_sha256": outcome_sha, "original_claim_sha256": CLAIM_SHA256,
        "original_unknown_report_sha256": UNKNOWN_REPORT_SHA256,
        "command_sha256": COMMAND_SHA256, "stderr_sha256": STDERR_SHA256,
        "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "provider_or_evaluator_ledger_present": False,
        "active_processes": [], "active_containers": [],
        "historical_unknown_mutated": False,
        "authorization_task_id": authorization_task_id, "dispatch_id": dispatch_id,
        "recovery_scope": "ONE_PAIR_ONLY_ONE_RECONCILED_FULL_EXPLORE_ATTEMPT",
        "roots": {"state": str(state_root), "output": str(output_root), "work": str(work_root)},
    }
    receipt["reconciliation_sha256"] = canonical_sha(receipt)
    output = _safe_destination(Path(recovery_receipt_path))
    if not output.is_relative_to(evidence_root):
        raise ReconciliationError("reconciliation receipt must remain beside the immutable source evidence")
    if output.exists() or output.is_symlink():
        raise ReconciliationError("reconciliation receipt destination is not new")
    output.parent.mkdir(parents=True, exist_ok=True)
    _write_exclusive(output, receipt)
    claim_root = ledger_root
    _safe_destination(claim_root)
    claim_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    claim = claim_root / "carps-reconciled-pair-claim.json"
    # Refuse evidence mutation or newly active work immediately before the
    # durable one-use claim is created.
    for path, digest in ((Path(pair_outcome_path), outcome_sha), (claim_path, CLAIM_SHA256),
                         (report_path, UNKNOWN_REPORT_SHA256), (command_path, COMMAND_SHA256),
                         (stderr_path, STDERR_SHA256), (Path(manifest_path), manifest_file_sha),
                         (Path(preflight_path), preflight_file_sha)):
        if _sha(path) != digest:
            raise ReconciliationError("source evidence changed while reconciling")
    if process_probe() or container_probe():
        raise ReconciliationError("benchmark work became active before the recovery claim")
    claim_value = {"schema": RECOVERY_CLAIM_SCHEMA,
                   "reconciliation_sha256": _sha(output),
                   "manifest_sha256": manifest_sha,
                   "authorization_task_id": authorization_task_id,
                   "dispatch_id": dispatch_id,
                   "allowed_exploration_attempts": 1,
                   "state": "ONE_USE_RECOVERY_AVAILABLE"}
    _write_exclusive(claim, claim_value)
    return {**receipt, "status": "RECONCILED_NO_DISPATCH_ONE_USE_AVAILABLE",
            "reconciliation_path": str(output), "claim_path": str(claim)}


def _write_exclusive(path: Path, value: dict[str, Any]) -> None:
    raw = (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
