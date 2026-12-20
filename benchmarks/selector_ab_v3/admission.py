"""Fail-closed pre-call admission for the BL-006 replacement series.

This module validates the same manifest and runtime pins before a trial
launcher is called. It performs no model, evaluator, or Docker invocation.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable


class AdmissionError(ValueError):
    """The frozen experiment does not match the observed run environment."""


TASK_INPUTS = {"TASK.md", "README.md", "evaluator.py", "matcher.py"}
RUN_IDS = {"run-01", "run-02"}
ARMS = {"deterministic", "llm"}


def sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise AdmissionError(f"cannot read pinned file: {path.name}") from exc


def source_tree_sha256(root: Path) -> str:
    """Hash the extracted source tree, excluding only its separately pinned venv/marker."""
    digest = hashlib.sha256()
    try:
        entries = sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix())
        for path in entries:
            relative = path.relative_to(root).as_posix()
            if relative == ".source_sha" or relative == ".venv" or relative.startswith(".venv/"):
                continue
            if path.is_dir() and not path.is_symlink():
                continue
            if path.is_symlink():
                kind, content = b"L", os.readlink(path).encode("utf-8")
            elif path.is_file():
                kind, content = b"F", path.read_bytes()
            else:
                raise AdmissionError(f"unexpected source filesystem object: {relative}")
            digest.update(kind + b"\0" + relative.encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(content).digest())
    except OSError as exc:
        raise AdmissionError("source tree could not be hashed") from exc
    return digest.hexdigest()


def canonical_manifest_sha(value: dict[str, Any]) -> str:
    unsigned = {key: item for key, item in value.items() if key != "manifest_sha256"}
    payload = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_manifest(path: Path, expected_sha256: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdmissionError("manifest is unreadable or invalid JSON") from exc
    if not isinstance(value, dict):
        raise AdmissionError("manifest must be a JSON object")
    actual = canonical_manifest_sha(value)
    if (actual != expected_sha256 or value.get("manifest_sha256") != actual):
        raise AdmissionError("manifest digest differs from the external frozen pin")
    return value


def _git_state(root: Path) -> tuple[str, str]:
    marker = root / ".source_sha"
    if marker.is_file() and not marker.is_symlink():
        try:
            return marker.read_text(encoding="ascii").strip(), ""
        except OSError as exc:
            raise AdmissionError("runtime source marker cannot be read") from exc
    try:
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise AdmissionError("source checkout Git verification failed") from exc
    return head, dirty


def _check_file_pins(root: Path, pins: Any, label: str) -> None:
    if not isinstance(pins, dict) or not pins:
        raise AdmissionError(f"{label} file pins are missing")
    for relative, expected in pins.items():
        if (not isinstance(relative, str) or not relative or relative.startswith("/")
                or ".." in Path(relative).parts or not isinstance(expected, str)
                or len(expected) != 64):
            raise AdmissionError(f"{label} file pin is malformed")
        if sha256_file(root / relative) != expected:
            raise AdmissionError(f"{label} file pin mismatch: {Path(relative).name}")


def validate_admission(
    *, manifest_path: Path,
    expected_manifest_sha256: str,
    source_root: Path,
    task_root: Path,
    portfolio_path: Path,
    profile_path: Path,
    actual_image_id: str,
    actual_python_version: str,
    actual_codex_version: str,
    requested_model_alias: str,
    run_id: str,
    replicate_label: int,
    arm: str,
    run_state_root: Path,
    actual_runtime_kind: str | None = None,
    actual_host_fingerprint_sha256: str | None = None,
    actual_bwrap_sha256: str | None = None,
    actual_codex_executable_sha256: str | None = None,
    actual_wrapper_sha256: str | None = None,
    readonly_profile_path: Path | None = None,
    workspace_write_profile_path: Path | None = None,
    source_archive_path: Path | None = None,
) -> dict[str, Any]:
    """Validate all inputs and the reserved slot before dispatch is possible."""
    if Path(source_root).is_symlink() or not Path(source_root).is_dir():
        raise AdmissionError("source root is missing or unsafe")
    manifest = _read_manifest(Path(manifest_path), expected_manifest_sha256)
    if manifest.get("status") != "AUTHORIZED_REPLACEMENT_NOT_HISTORICAL":
        raise AdmissionError("manifest is not an explicitly authorized replacement")
    if manifest.get("historical_replay_claim") is not False:
        raise AdmissionError("replacement cannot claim historical replay")

    source = manifest.get("source")
    if not isinstance(source, dict):
        raise AdmissionError("source pin is missing")
    head, dirty = _git_state(Path(source_root))
    if head != source.get("revision") or head != manifest.get("source_sha"):
        raise AdmissionError("source SHA differs from the frozen candidate pin")
    if dirty:
        raise AdmissionError("source checkout is dirty")
    _check_file_pins(Path(source_root), source.get("selector_implementation_sha256"), "source")
    if source.get("tree_sha256"):
        if source_tree_sha256(Path(source_root)) != source.get("tree_sha256"):
            raise AdmissionError("extracted source tree differs from the frozen source archive")
    if source.get("archive_sha256"):
        if source_archive_path is None or sha256_file(Path(source_archive_path)) != source.get("archive_sha256"):
            raise AdmissionError("source archive is missing or differs from its frozen pin")

    task = manifest.get("task")
    if not isinstance(task, dict) or set(task.get("input_sha256", {})) != TASK_INPUTS:
        raise AdmissionError("task input pins must name exactly the frozen public fixture files")
    _check_file_pins(Path(task_root), task.get("input_sha256"), "task")
    portfolio = manifest.get("portfolio")
    if not isinstance(portfolio, dict) or portfolio.get("status") != "FROZEN_REPLACEMENT_NOT_HISTORICAL":
        raise AdmissionError("replacement portfolio must be frozen and marked non-historical")
    if sha256_file(Path(portfolio_path)) != portfolio.get("sha256"):
        raise AdmissionError("portfolio file pin mismatch")
    try:
        portfolio_value = json.loads(Path(portfolio_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdmissionError("portfolio is unreadable") from exc
    if (portfolio_value.get("source_task_sha256") != task["input_sha256"].get("TASK.md")
            or len(portfolio_value.get("candidates", [])) != portfolio.get("candidate_count")):
        raise AdmissionError("portfolio does not bind to the pinned public task")

    environment = manifest.get("environment")
    if not isinstance(environment, dict):
        raise AdmissionError("runtime environment pins are missing")
    runtime_kind = environment.get("runtime_kind", "container")
    if runtime_kind == "native_linux":
        expected_runtime = {
            "image_id": None,
            "runtime_kind": actual_runtime_kind,
            "host_fingerprint_sha256": actual_host_fingerprint_sha256,
            "bwrap_sha256": actual_bwrap_sha256,
            "codex_executable_sha256": actual_codex_executable_sha256,
            "wrapper_sha256": actual_wrapper_sha256,
            "python_version": actual_python_version,
            "codex_cli_version": actual_codex_version,
        }
        if actual_image_id is not None or actual_runtime_kind != "native_linux":
            raise AdmissionError("native runtime cannot be substituted with a container image")
        if readonly_profile_path is None:
            raise AdmissionError("both native permission profiles are required")
        if workspace_write_profile_path is None:
            raise AdmissionError("workspace-write profile is required for native execution")
        if (sha256_file(Path(readonly_profile_path))
                != environment.get("readonly_agent_profile_sha256")):
            raise AdmissionError("read-only agent profile hash mismatch")
        if (sha256_file(Path(workspace_write_profile_path))
                != environment.get("workspace_write_profile_sha256")):
            raise AdmissionError("workspace-write agent profile hash mismatch")
    elif runtime_kind == "container":
        expected_runtime = {
            "image_id": actual_image_id,
            "python_version": actual_python_version,
            "codex_cli_version": actual_codex_version,
        }
    else:
        raise AdmissionError("unsupported frozen runtime kind")
    for field, actual in expected_runtime.items():
        if environment.get(field) != actual:
            raise AdmissionError(f"runtime pin mismatch: {field}")
    if sha256_file(Path(profile_path)) != environment.get("agent_profile_sha256"):
        raise AdmissionError("agent profile hash mismatch")

    model = manifest.get("model")
    if not isinstance(model, dict) or model.get("alias") != requested_model_alias:
        raise AdmissionError("requested model alias differs from the frozen model pin")
    if model.get("alias") != "gpt-6-luna" or model.get("immutable_revision") is not None:
        raise AdmissionError("model must match the owner-approved alias and disclosed revision limit")
    if model.get("revision_limit_owner_accepted") is not True:
        raise AdmissionError("model revision limitation lacks the owner's explicit acceptance")

    design = manifest.get("design")
    if (not isinstance(design, dict) or run_id not in RUN_IDS or arm not in ARMS
            or replicate_label not in design.get("paired_labels", [])):
        raise AdmissionError("run or trial slot is not in the frozen design")
    arm_order = design.get("arm_order_by_label", {}).get(str(replicate_label))
    if not isinstance(arm_order, list) or arm not in arm_order:
        raise AdmissionError("trial arm is absent from the frozen arm order")
    if Path(run_state_root).is_symlink() or not Path(run_state_root).is_dir():
        raise AdmissionError("fresh run state root is missing or unsafe")
    if any(Path(run_state_root).iterdir()):
        raise AdmissionError("run state root is not empty")

    resources = manifest.get("resource_envelope")
    if not isinstance(resources, dict) or any(resources.get(key) != expected for key, expected in {
        "max_codex_agent_invocations": 30,
        "max_codex_invocations_per_run": 15,
        "max_campaigns_per_run": 10,
        "max_total_campaigns": 20,
        "max_evaluator_calls_per_run": 20,
        "max_total_evaluator_calls": 40,
        "max_wall_clock_seconds_per_run": 3600,
        "max_total_wall_clock_seconds": 7200,
    }.items()):
        raise AdmissionError("aggregate resource envelope is missing or inconsistent")
    if resources.get("separate_api_cost_usd") != 0:
        raise AdmissionError("separate API billing is outside the authorized resource envelope")
    return {
        "admission": "ALLOWED",
        "manifest_sha256": expected_manifest_sha256,
        "source_sha": head,
        "run_id": run_id,
        "replicate_label": replicate_label,
        "arm": arm,
        "runtime_kind": runtime_kind,
        "image_id": actual_image_id,
        "model_alias": requested_model_alias,
    }


def execute_after_admission(
    *, dispatcher: Callable[[dict[str, Any]], Any],
    admission_args: dict[str, Any],
) -> tuple[dict[str, Any], Any | None]:
    """Call the genuine or fake dispatcher only after all pins have passed."""
    proof = validate_admission(**admission_args)
    return proof, dispatcher(proof)
