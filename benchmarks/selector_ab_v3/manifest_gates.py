#!/usr/bin/env python3
"""Zero-dispatch pin-substitution checks against the frozen manifest."""
from __future__ import annotations

import copy
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from admission import AdmissionError, canonical_manifest_sha, execute_after_admission


HERE = Path(__file__).resolve().parent
SOURCE = HERE / "runtime-source-59056c8"
TASK = SOURCE / "examples/calibration/mini_matcher"
PORTFOLIO = HERE / "frozen_portfolio.json"
PROFILE = SOURCE / "benchmarks/selector_ab_v2/agent-profiles.toml"
READ_PROFILE = HERE / "codex-profiles/read-only.toml"
WRITE_PROFILE = HERE / "codex-profiles/workspace-write.toml"
ARCHIVE = HERE / "source-59056c8.tar"


def sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


STATE_PARENT: Path
STATE_COUNTER = 0


def run(manifest_path: Path, expected_sha: str) -> dict[str, Any]:
    global STATE_COUNTER
    STATE_COUNTER += 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    env = manifest["environment"]
    state = STATE_PARENT / f"state-{STATE_COUNTER}"
    state.mkdir()
    args = {
        "manifest_path": manifest_path,
        "expected_manifest_sha256": expected_sha,
        "source_root": SOURCE,
        "task_root": TASK,
        "portfolio_path": PORTFOLIO,
        "profile_path": PROFILE,
        "actual_image_id": None,
        "actual_python_version": env["python_version"],
        "actual_codex_version": env["codex_cli_version"],
        "requested_model_alias": manifest["model"]["alias"],
        "run_id": "run-01",
        "replicate_label": manifest["design"]["paired_labels"][0],
        "arm": manifest["design"]["arm_order_by_label"]["503"][0],
        "run_state_root": state,
        "actual_runtime_kind": "native_linux",
        "actual_host_fingerprint_sha256": env["host_fingerprint_sha256"],
        "actual_bwrap_sha256": env["bwrap_sha256"],
        "actual_codex_executable_sha256": env["codex_executable_sha256"],
        "actual_wrapper_sha256": env["wrapper_sha256"],
        "readonly_profile_path": READ_PROFILE,
        "workspace_write_profile_path": WRITE_PROFILE,
        "source_archive_path": ARCHIVE,
    }
    return args


def deny(name: str, args: dict[str, Any], dispatch_count: list[int]) -> dict[str, str]:
    try:
        execute_after_admission(
            dispatcher=lambda _proof: dispatch_count.__setitem__(0, dispatch_count[0] + 1),
            admission_args=args,
        )
    except AdmissionError:
        if dispatch_count[0] != 0:
            raise AssertionError(f"{name} dispatched before rejection")
        return {"gate": name, "result": "DENIED", "real_dispatches": 0}
    raise AssertionError(f"{name} was not rejected")


def main() -> int:
    global STATE_PARENT
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected-manifest-sha256", required=True)
    parsed = parser.parse_args()
    manifest_path = HERE / "manifest.json"
    if len(parsed.expected_manifest_sha256) != 64:
        raise SystemExit("external manifest digest must be SHA-256")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if canonical_manifest_sha(manifest) != parsed.expected_manifest_sha256:
        raise SystemExit("manifest does not match the operator-supplied digest")
    result: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="bl006-manifest-gates-") as temp:
        tmp = Path(temp)
        STATE_PARENT = tmp
        positive = run(manifest_path, parsed.expected_manifest_sha256)
        calls = [0]
        proof, _ = execute_after_admission(
            dispatcher=lambda _proof: calls.__setitem__(0, calls[0] + 1),
            admission_args=positive,
        )
        if proof.get("admission") != "ALLOWED" or calls[0] != 1:
            raise AssertionError("positive fake-dispatch gate did not pass exactly once")
        result.append({"gate": "positive_fake_dispatch_sentinel", "result": "ALLOWED", "real_dispatches": 0})

        def case(name: str, mutate: Callable[[dict[str, Any]], None]) -> None:
            args = run(manifest_path, parsed.expected_manifest_sha256)
            mutate(args)
            result.append(deny(name, args, [0]))

        case("codex_version", lambda a: a.__setitem__("actual_codex_version", "codex-cli 0.175.0"))
        case("python_version", lambda a: a.__setitem__("actual_python_version", "3.12.0"))
        case("codex_executable", lambda a: a.__setitem__("actual_codex_executable_sha256", "0" * 64))
        case("bubblewrap", lambda a: a.__setitem__("actual_bwrap_sha256", "0" * 64))
        case("wrapper", lambda a: a.__setitem__("actual_wrapper_sha256", "0" * 64))
        case("host", lambda a: a.__setitem__("actual_host_fingerprint_sha256", "0" * 64))
        case("container_substitution", lambda a: a.__setitem__("actual_image_id", "sha256:" + "a" * 64))
        case("runtime_kind", lambda a: a.__setitem__("actual_runtime_kind", "container"))
        case("model", lambda a: a.__setitem__("requested_model_alias", "different-model"))
        case("slot", lambda a: a.__setitem__("replicate_label", 999))
        case("unauthorized_run", lambda a: a.__setitem__("run_id", "run-03"))

        def manifest_tamper(args: dict[str, Any]) -> None:
            path = tmp / "tampered-manifest.json"
            changed = json.loads(args["manifest_path"].read_text(encoding="utf-8"))
            changed["resource_envelope"]["max_total_evaluator_calls"] = 400
            path.write_text(json.dumps(changed), encoding="utf-8")
            args["manifest_path"] = path
        case("manifest_or_resource_pin", manifest_tamper)

        args = run(manifest_path, parsed.expected_manifest_sha256)
        tightened_digest_manifest = copy.deepcopy(manifest)
        tightened_digest_manifest["resource_envelope"]["max_total_evaluator_calls"] = 400
        tightened_digest_manifest["manifest_sha256"] = canonical_manifest_sha(tightened_digest_manifest)
        tightened_digest_path = tmp / "rehashed-invalid-resource-manifest.json"
        tightened_digest_path.write_text(json.dumps(tightened_digest_manifest), encoding="utf-8")
        args["manifest_path"] = tightened_digest_path
        args["expected_manifest_sha256"] = tightened_digest_manifest["manifest_sha256"]
        result.append(deny("invalid_resource_envelope", args, [0]))

        def source_tamper(args: dict[str, Any]) -> None:
            dst = tmp / "tampered-source"
            shutil.copytree(args["source_root"], dst, symlinks=True)
            (dst / "src/bananloop/cli.py").write_text("# tampered\n", encoding="utf-8")
            args["source_root"] = dst
        case("source", source_tamper)

        def source_revision_tamper(args: dict[str, Any]) -> None:
            dst = tmp / "changed-source-marker"
            shutil.copytree(args["source_root"], dst, symlinks=True)
            (dst / ".source_sha").write_text("0" * 40 + "\n", encoding="ascii")
            args["source_root"] = dst
        case("source_revision", source_revision_tamper)

        def task_change(args: dict[str, Any], name: str) -> None:
            dst = tmp / f"task-{name}"
            shutil.copytree(args["task_root"], dst)
            (dst / name).write_text("tampered\n", encoding="utf-8")
            args["task_root"] = dst
        for task_name in ("TASK.md", "README.md", "evaluator.py", "matcher.py"):
            case(f"task_input:{task_name}", lambda a, n=task_name: task_change(a, n))

        def portfolio_change(args: dict[str, Any]) -> None:
            path = tmp / "tampered-portfolio.json"
            path.write_text("{}\n", encoding="utf-8")
            args["portfolio_path"] = path
        case("portfolio", portfolio_change)

        def profile_change(args: dict[str, Any]) -> None:
            path = tmp / "tampered-agent-profile.toml"
            path.write_text("[roles.select]\nreasoning_effort='high'\n", encoding="utf-8")
            args["profile_path"] = path
        case("agent_profile", profile_change)

        for key in ("readonly_profile_path", "workspace_write_profile_path"):
            def codex_profile_change(args: dict[str, Any], k: str = key) -> None:
                path = tmp / f"tampered-{k}.toml"
                path.write_text("tampered\n", encoding="utf-8")
                args[k] = path
            case(key, codex_profile_change)

        def dirty_state(args: dict[str, Any]) -> None:
            (args["run_state_root"] / "previous-receipt.json").write_text("{}", encoding="utf-8")
        case("nonempty_campaign_state", dirty_state)

        def wrong_archive(args: dict[str, Any]) -> None:
            path = tmp / "wrong-source.tar"
            path.write_bytes(b"not the pinned archive")
            args["source_archive_path"] = path
        case("source_archive", wrong_archive)

    report = {
        "schema": "bl006-zero-dispatch-admission-gates-v1",
        "manifest_sha256": parsed.expected_manifest_sha256,
        "result": "PASS",
        "positive_fake_dispatch": "allowed exactly one injected sentinel; no real dispatch",
        "negative_gate_count": len(result) - 1,
        "negative_gates": result[1:],
        "real_codex_exec_calls": 0,
        "evaluator_calls": 0,
    }
    out = HERE / "admission-gates.json"
    out.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"manifest_sha256": report["manifest_sha256"], "result": "PASS",
                      "negative_gate_count": report["negative_gate_count"], "real_dispatches": 0}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
