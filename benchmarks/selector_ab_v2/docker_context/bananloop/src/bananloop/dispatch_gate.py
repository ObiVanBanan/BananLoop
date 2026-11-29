"""Trusted dispatch gate shared by the campaign launcher and CLI entrypoints.

The Codex CLI currently exposes a model alias, not an immutable provider model
revision. This module therefore fails closed for every model-dispatching path.
Image identity is accepted only from a read-only host launch attestation created
after `docker image inspect` and followed by execution by that exact image ID.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

PINS_PATH = Path("/run/selector/runtime-pins.json")
ATTESTATION_PATH = Path("/run/selector/launch-attestation.json")
SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
STATIC_FIELDS = ("evaluator", "dataset", "seeds", "arm_order_by_seed", "codex_cli_version")
DISPATCH_COMMANDS = {"init", "run"}


class PreflightError(ValueError):
    """A required dispatch binding is missing, untrusted, or mismatched."""


def _sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise PreflightError(f"{field} must be pinned to a SHA-256 value")
    return value.removeprefix("sha256:")


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PreflightError(f"cannot read fixed {label} at {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PreflightError(f"fixed {label} must be a JSON object")
    return value


def validate_pins(pins: Any) -> dict[str, Any]:
    if not isinstance(pins, dict) or pins.get("schema_version") != 1:
        raise PreflightError("unsupported or missing runtime pins schema")
    status = pins.get("status")
    if status not in {"READY", "BLOCKED"}:
        raise PreflightError("manifest status must be READY or BLOCKED")
    model = pins.get("model")
    if not isinstance(model, dict):
        raise PreflightError("model pin is missing")
    if not isinstance(model.get("provider"), str) or not model["provider"].strip():
        raise PreflightError("model.provider must be pinned")
    if not isinstance(model.get("id"), str) or not model["id"].strip():
        raise PreflightError("model.id must be pinned")
    if "revision_sha256" not in model:
        raise PreflightError("model.revision_sha256 is required")
    revision = model["revision_sha256"]
    if status == "READY" or revision is not None:
        _sha(revision, "model.revision_sha256")
    if not isinstance(model.get("reasoning_effort"), str) or not model["reasoning_effort"]:
        raise PreflightError("model.reasoning_effort must be pinned")

    evaluator = pins.get("evaluator")
    if not isinstance(evaluator, dict):
        raise PreflightError("evaluator pin is missing")
    _sha(evaluator.get("sha256"), "evaluator.sha256")

    dataset = pins.get("dataset")
    paths = pins.get("dataset_paths")
    if not isinstance(dataset, dict) or not dataset:
        raise PreflightError("dataset file hashes are required")
    if not isinstance(paths, dict) or set(paths) != set(dataset):
        raise PreflightError("dataset_paths must map every pinned dataset file to an observed path")
    for name, digest in dataset.items():
        if not isinstance(name, str) or not name:
            raise PreflightError("dataset names must be non-empty strings")
        _sha(digest, f"dataset.{name}")
        if not isinstance(paths[name], str) or not paths[name]:
            raise PreflightError(f"dataset_paths.{name} must be a non-empty path")

    image = pins.get("image")
    if not isinstance(image, dict):
        raise PreflightError("image pin is missing")
    _sha(image.get("id"), "image.id")

    flags = pins.get("flags")
    if (not isinstance(flags, dict) or set(flags) != DISPATCH_COMMANDS
            or any(not isinstance(argv, list) or not argv
                   or any(not isinstance(x, str) or not x for x in argv)
                   for argv in flags.values())):
        raise PreflightError("flags must pin separate non-empty init and run argv lists")
    cli_version = pins.get("codex_cli_version")
    if not isinstance(cli_version, str) or not cli_version:
        raise PreflightError("codex_cli_version must be pinned")

    seeds = pins.get("seeds")
    if (not isinstance(seeds, list) or not seeds
            or any(isinstance(x, bool) or not isinstance(x, int) for x in seeds)
            or len(set(seeds)) != len(seeds)):
        raise PreflightError("seeds must be unique integers")
    order = pins.get("arm_order_by_seed")
    if (not isinstance(order, dict) or set(order) != {str(x) for x in seeds}
            or any(x not in (["llm", "deterministic"], ["deterministic", "llm"])
                   for x in order.values())):
        raise PreflightError("arm_order_by_seed must pin both arms for each seed")
    return pins


def manifest_digest(pins: dict[str, Any]) -> str:
    canonical = json.dumps(pins, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _read_only_bind(path: Path) -> bool:
    """Return true only when the exact fixed file is on a read-only mount."""
    try:
        target = str(path.resolve())
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    mounts: list[tuple[int, set[str]]] = []
    for line in lines:
        fields = line.split()
        if len(fields) < 6:
            continue
        mountpoint = fields[4].replace("\\040", " ")
        if target == mountpoint or target.startswith(mountpoint.rstrip("/") + "/"):
            mounts.append((len(mountpoint), set(fields[5].split(","))))
    return bool(mounts and "ro" in max(mounts, key=lambda row: row[0])[1])


def validate_attestation(pins: dict[str, Any], attestation: Any, *, seed: int, arm: str, ordinal: int) -> dict[str, Any]:
    if not isinstance(attestation, dict):
        raise PreflightError("trusted host launch attestation is missing")
    if attestation.get("source") != "docker-image-inspect":
        raise PreflightError("image identity must come from host docker image inspect")
    if attestation.get("image_id") != pins["image"]["id"]:
        raise PreflightError("host-observed image ID differs from pinned image")
    if attestation.get("manifest_sha256") != manifest_digest(pins):
        raise PreflightError("host attestation is for a different runtime manifest")
    if (attestation.get("seed"), attestation.get("arm"), attestation.get("ordinal")) != (seed, arm, ordinal):
        raise PreflightError("host attestation is for a different trial slot")
    return attestation


def _observe_provider_model_revision() -> str:
    """Return provider-origin model revision evidence, or fail closed if unavailable."""
    raise PreflightError(
        "provider model revision is not independently observable from Codex CLI; refusing model dispatch"
    )


def validate_runtime(
    pins: Any,
    observed: Any,
    *,
    seed: int,
    arm: str,
    ordinal: int,
    attestation: Any = None,
) -> dict[str, Any]:
    """Validate static inputs, trusted image provenance, then fail on opaque model identity."""
    expected = validate_pins(pins)
    if expected["status"] != "READY":
        raise PreflightError("manifest status is BLOCKED; model dispatch is not allowed")
    if not isinstance(observed, dict):
        raise PreflightError("runtime observations are missing")
    if "model" in observed or "image" in observed:
        raise PreflightError("caller-supplied model/image identity is not trusted")
    if seed not in expected["seeds"]:
        raise PreflightError(f"seed {seed} is not pinned")
    if arm not in {"llm", "deterministic"}:
        raise PreflightError(f"unsupported arm {arm}")
    if ordinal not in {1, 2}:
        raise PreflightError("ordinal must be 1 or 2")
    order = expected["arm_order_by_seed"][str(seed)]
    if order[ordinal - 1] != arm:
        raise PreflightError("arm/ordinal does not match pinned arm order")

    command = observed.get("command")
    if command not in DISPATCH_COMMANDS:
        raise PreflightError("runtime command must be init or run")
    expected_flags = [token.replace("{seed}", str(seed)).replace("{arm}", arm)
                      for token in expected["flags"][command]]
    if observed.get("flags") != expected_flags:
        raise PreflightError(f"runtime {command} argv mismatch")
    for field in STATIC_FIELDS:
        if field not in observed:
            raise PreflightError(f"runtime is missing {field}")
        if observed[field] != expected[field]:
            raise PreflightError(f"runtime {field} mismatch")

    validate_attestation(expected, attestation, seed=seed, arm=arm, ordinal=ordinal)
    # Only the provider observer can supply this value; caller observations are rejected above.
    # Codex CLI currently has no such observer, so production remains fail-closed.
    model_revision = _sha(_observe_provider_model_revision(), "observed provider model revision")
    if model_revision != _sha(expected["model"]["revision_sha256"], "model.revision_sha256"):
        raise PreflightError("provider-observed model revision differs from pinned manifest")
    return expected


def dispatch_after_preflight(
    pins: Any,
    observed: Any,
    *,
    seed: int,
    arm: str,
    ordinal: int,
    attestation: Any = None,
    dispatch: Any,
) -> Any:
    validate_runtime(pins, observed, seed=seed, arm=arm, ordinal=ordinal, attestation=attestation)
    return dispatch()


def _runtime_observations(pins: dict[str, Any], command: str, flags: list[str]) -> dict[str, Any]:
    dataset: dict[str, str] = {}
    for name, raw_path in pins["dataset_paths"].items():
        try:
            dataset[name] = hashlib.sha256(Path(raw_path).read_bytes()).hexdigest()
        except OSError as exc:
            raise PreflightError(f"cannot read pinned dataset file {name}: {exc}") from exc
    evaluator_name = next((name for name in dataset if Path(name).name == "evaluator.py"), None)
    if evaluator_name is None:
        raise PreflightError("dataset must include evaluator.py")
    try:
        codex_cli_version = subprocess.run(
            ["codex", "--version"], check=True, capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise PreflightError(f"cannot verify Codex CLI version: {exc}") from exc
    return {
        "command": command,
        "evaluator": {"sha256": dataset[evaluator_name]},
        "dataset": dataset,
        "flags": flags,
        "seeds": pins["seeds"],
        "arm_order_by_seed": pins["arm_order_by_seed"],
        "codex_cli_version": codex_cli_version,
    }


def _load_fixed_inputs() -> tuple[dict[str, Any], dict[str, Any]]:
    pins = validate_pins(_read_json(PINS_PATH, "runtime manifest"))
    if not _read_only_bind(PINS_PATH):
        raise PreflightError("runtime manifest must be mounted read-only by the host launcher")
    if not _read_only_bind(ATTESTATION_PATH):
        raise PreflightError("launch attestation must be a read-only host mount")
    attestation = _read_json(ATTESTATION_PATH, "host launch attestation")
    return pins, attestation


def enforce_cli_dispatch(args: argparse.Namespace) -> None:
    """Guard init/run before handlers and reject unsupported dispatch commands."""
    command = getattr(args, "command", None)
    if command not in DISPATCH_COMMANDS:
        if command in {"goal", "start", "prepare", "resume"}:
            raise PreflightError(f"command {command} is not pinned for this campaign")
        return
    pins, attestation = _load_fixed_inputs()
    seed = getattr(args, "replicate_label", None)
    arm = getattr(args, "selector_mode", None)
    ordinal = None
    if seed is None:
        seed = attestation.get("seed")
        arm = attestation.get("arm")
        ordinal = attestation.get("ordinal")
    try:
        seed = int(seed)
        ordinal = int(ordinal if ordinal is not None else attestation.get("ordinal"))
    except (TypeError, ValueError) as exc:
        raise PreflightError("CLI dispatch has no attested seed/ordinal") from exc
    flags = list(sys.argv[1:])
    observed = _runtime_observations(pins, command, flags)
    validate_runtime(pins, observed, seed=seed, arm=arm, ordinal=ordinal, attestation=attestation)


def campaign_preflight_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--arm", required=True, choices=("llm", "deterministic"))
    parser.add_argument("--ordinal", required=True, type=int, choices=(1, 2))
    parser.add_argument("--command", required=True, choices=tuple(sorted(DISPATCH_COMMANDS)))
    parser.add_argument("--actual-flags-json", required=True)
    args = parser.parse_args(argv)
    try:
        pins, attestation = _load_fixed_inputs()
        flags = json.loads(args.actual_flags_json)
        if not isinstance(flags, list) or any(not isinstance(x, str) for x in flags):
            raise PreflightError("actual launch flags must be a JSON string list")
        observed = _runtime_observations(pins, args.command, flags)
        validate_runtime(pins, observed, seed=args.seed, arm=args.arm, ordinal=args.ordinal,
                         attestation=attestation)
    except (OSError, json.JSONDecodeError, PreflightError) as exc:
        print(f"PREFLIGHT_BLOCKED: {exc}", file=sys.stderr)
        return 78
    print(json.dumps({"status": "READY", "model_dispatch_allowed": True}))
    return 0


def launch_container(manifest_path: Path, image_ref: str, *, seed: int, arm: str, ordinal: int) -> int:
    """Inspect the selected image on the host and execute only by its immutable ID."""
    pins = validate_pins(_read_json(manifest_path, "runtime manifest"))
    if pins["status"] != "READY":
        raise PreflightError("manifest status is BLOCKED; container launch is not allowed")
    if seed not in pins["seeds"] or arm not in {"llm", "deterministic"} or ordinal not in {1, 2}:
        raise PreflightError("requested trial slot is not pinned")
    if pins["arm_order_by_seed"][str(seed)][ordinal - 1] != arm:
        raise PreflightError("requested arm/ordinal differs from pinned order")
    try:
        image_id = subprocess.run(
            ["docker", "image", "inspect", image_ref, "--format", "{{.Id}}"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise PreflightError(f"cannot observe requested Docker image: {exc}") from exc
    if image_id != pins["image"]["id"]:
        raise PreflightError("docker-inspected image ID differs from pinned manifest")
    # There is no Codex provider revision endpoint in the current CLI contract.
    raise PreflightError(
        "provider model revision is not independently observable from Codex CLI; refusing model dispatch"
    )
