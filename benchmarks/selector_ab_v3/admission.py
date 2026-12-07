"""Fail-closed pre-call admission for the BL-006 replacement series.

This module validates the same manifest and runtime pins before a trial
launcher is called. It performs no model, evaluator, or Docker invocation.
"""
from __future__ import annotations

import hashlib
import json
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
    expected_runtime = {
        "image_id": actual_image_id,
        "python_version": actual_python_version,
        "codex_cli_version": actual_codex_version,
    }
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
    if not isinstance(resources, dict) or resources.get("max_codex_agent_invocations") != 30:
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
