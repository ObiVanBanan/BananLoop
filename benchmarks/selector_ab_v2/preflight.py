"""Fail-closed launch gate for selector A/B campaign containers.

This gate is deliberately separate from the offline report validator: it must
run before campaign initialization can create a model-dispatchable state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


class PreflightError(ValueError):
    """A required execution binding is missing or does not match."""


SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
PIN_FIELDS = ("model", "evaluator", "dataset", "image", "flags", "seeds", "arm_order_by_seed", "codex_cli_version")


def _canonical_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise PreflightError(f"{field} must be pinned to a SHA-256 value")
    return value.removeprefix("sha256:")


def _validate_pins(pins: Any) -> dict[str, Any]:
    if not isinstance(pins, dict) or pins.get("schema_version") != 1:
        raise PreflightError("unsupported or missing runtime pins schema")
    missing = [field for field in PIN_FIELDS if field not in pins]
    if missing:
        raise PreflightError(f"missing runtime pins: {', '.join(missing)}")

    model = pins["model"]
    if (not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"].strip()
            or not isinstance(model.get("provider"), str) or not model["provider"].strip()):
        raise PreflightError("model.provider and model.id must be exact non-empty identifiers")
    _canonical_sha(model.get("revision_sha256"), "model.revision_sha256")
    if not isinstance(model.get("reasoning_effort"), str) or not model["reasoning_effort"]:
        raise PreflightError("model.reasoning_effort must be pinned")

    evaluator = pins["evaluator"]
    if not isinstance(evaluator, dict):
        raise PreflightError("evaluator pin must be an object")
    _canonical_sha(evaluator.get("sha256"), "evaluator.sha256")

    dataset = pins["dataset"]
    if not isinstance(dataset, dict) or not dataset:
        raise PreflightError("dataset file hashes are required")
    for name, digest in dataset.items():
        if not isinstance(name, str) or not name:
            raise PreflightError("dataset pin names must be non-empty strings")
        _canonical_sha(digest, f"dataset.{name}")
    dataset_paths = pins.get("dataset_paths")
    if not isinstance(dataset_paths, dict) or set(dataset_paths) != set(dataset):
        raise PreflightError("dataset_paths must map every pinned dataset file to an observed path")
    if any(not isinstance(path, str) or not path for path in dataset_paths.values()):
        raise PreflightError("dataset_paths values must be non-empty paths")

    image = pins["image"]
    if not isinstance(image, dict):
        raise PreflightError("image pin must be an object")
    _canonical_sha(image.get("id"), "image.id")

    flags = pins["flags"]
    if not isinstance(flags, list) or not flags or any(not isinstance(flag, str) or not flag for flag in flags):
        raise PreflightError("flags must be a non-empty ordered list of exact arguments")
    if not isinstance(pins["codex_cli_version"], str) or not pins["codex_cli_version"].strip():
        raise PreflightError("codex_cli_version must be pinned")

    seeds = pins["seeds"]
    if (not isinstance(seeds, list) or not seeds
            or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds)
            or len(seeds) != len(set(seeds))):
        raise PreflightError("seeds must be a non-empty list of unique integers")
    order = pins.get("arm_order_by_seed")
    if (not isinstance(order, dict) or set(order) != {str(seed) for seed in seeds}
            or any(value not in (["llm", "deterministic"], ["deterministic", "llm"])
                   for value in order.values())):
        raise PreflightError("arm_order_by_seed must pin both arms for every seed")
    if pins.get("status") != "READY":
        raise PreflightError("manifest status is not READY for model dispatch")
    return pins


def validate_runtime(pins: Any, observed: Any, *, seed: int, arm: str, ordinal: int) -> dict[str, Any]:
    """Validate every execution binding before allowing a dispatcher to run."""
    expected = _validate_pins(pins)
    if not isinstance(observed, dict):
        raise PreflightError("observed runtime bindings are missing")
    if seed not in expected["seeds"]:
        raise PreflightError(f"seed {seed} is not pinned")
    if arm not in ("llm", "deterministic"):
        raise PreflightError(f"unsupported arm {arm}")
    if ordinal not in (1, 2):
        raise PreflightError("ordinal must be 1 or 2")
    expected_order = expected["arm_order_by_seed"][str(seed)]
    if expected_order[ordinal - 1] != arm:
        raise PreflightError("arm/ordinal does not match pinned arm order")
    expected_flags = [
        token.replace("{seed}", str(seed)).replace("{arm}", arm)
        for token in expected["flags"]
    ]
    for field in PIN_FIELDS:
        if field not in observed:
            raise PreflightError(f"observed runtime is missing {field}")
        expected_value = expected_flags if field == "flags" else expected[field]
        if observed[field] != expected_value:
            raise PreflightError(f"runtime {field} mismatch")
    return {
        "status": "READY",
        "seed": seed,
        "arm": arm,
        "expected_arm_order": expected["arm_order_by_seed"][str(seed)],
        "execution_ordinal": ordinal,
        "model_dispatch_allowed": True,
        "manifest_sha256": hashlib.sha256(
            json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    }


def dispatch_after_preflight(
    pins: Any, observed: Any, *, seed: int, arm: str,
    ordinal: int,
    dispatch: Callable[[], Any],
) -> Any:
    """Testable integration point: validation must succeed before dispatch."""
    validate_runtime(pins, observed, seed=seed, arm=arm, ordinal=ordinal)
    return dispatch()


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pins", required=True, type=Path)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--arm", required=True, choices=("llm", "deterministic"))
    parser.add_argument("--ordinal", required=True, type=int, choices=(1, 2))
    parser.add_argument("--actual-flags-json", required=True)
    args = parser.parse_args()
    try:
        pins = json.loads(args.pins.read_text(encoding="utf-8"))
        _validate_pins(pins)
        raw_observed = os.environ.get("BANANLOOP_RUNTIME_OBSERVED_JSON")
        if raw_observed is None:
            raise PreflightError("BANANLOOP_RUNTIME_OBSERVED_JSON is required; refusing dispatch")
        observed = json.loads(raw_observed)
        actual_flags = json.loads(args.actual_flags_json)
        if not isinstance(actual_flags, list) or any(not isinstance(flag, str) for flag in actual_flags):
            raise PreflightError("actual launch flags must be a JSON string list")
        observed["flags"] = actual_flags
        actual_dataset: dict[str, str] = {}
        for name, raw_path in pins["dataset_paths"].items():
            actual_dataset[name] = hashlib.sha256(Path(raw_path).read_bytes()).hexdigest()
        observed["dataset"] = actual_dataset
        evaluator_name = next(
            (name for name in pins["dataset_paths"] if Path(name).name == "evaluator.py"), None
        )
        if evaluator_name is None:
            raise PreflightError("dataset must include evaluator.py")
        observed["evaluator"] = {"sha256": actual_dataset[evaluator_name]}
        try:
            cli_version = subprocess.run(
                ["codex", "--version"], check=True, capture_output=True,
                text=True, timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise PreflightError(f"cannot verify Codex CLI version: {exc}") from exc
        observed["codex_cli_version"] = cli_version
        result = validate_runtime(pins, observed, seed=args.seed, arm=args.arm, ordinal=args.ordinal)
    except (OSError, json.JSONDecodeError, PreflightError) as exc:
        print(f"PREFLIGHT_BLOCKED: {exc}", file=sys.stderr)
        return 78
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
