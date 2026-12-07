from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from benchmarks.selector_ab_v3.admission import (
    AdmissionError,
    canonical_manifest_sha,
    execute_after_admission,
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def admission_case(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
    (source / "src").mkdir()
    (source / "src" / "selector.py").write_text("selector = 1\n")
    (source / "pyproject.toml").write_text("[project]\nname='fixture'\n")
    subprocess.run(["git", "-C", str(source), "add", "src", "pyproject.toml"], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-qm", "source fixture"], check=True)
    revision = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True,
    ).strip()

    task_root = tmp_path / "task"
    task_root.mkdir()
    for name in ("TASK.md", "README.md", "evaluator.py", "matcher.py"):
        (task_root / name).write_text(f"fixture:{name}\n")
    portfolio_path = tmp_path / "portfolio.json"
    portfolio = {
        "source_task_sha256": _sha(task_root / "TASK.md"),
        "candidates": [{"candidate_id": "candidate-a"}],
    }
    portfolio_path.write_text(json.dumps(portfolio))
    profile_path = tmp_path / "profile.toml"
    profile_path.write_text("[roles.select]\nreasoning_effort='medium'\n")
    state_root = tmp_path / "empty-state"
    state_root.mkdir()

    manifest = {
        "status": "AUTHORIZED_REPLACEMENT_NOT_HISTORICAL",
        "historical_replay_claim": False,
        "source_sha": revision,
        "source": {
            "revision": revision,
            "selector_implementation_sha256": {
                "src/selector.py": _sha(source / "src" / "selector.py"),
                "pyproject.toml": _sha(source / "pyproject.toml"),
            },
        },
        "task": {
            "input_sha256": {name: _sha(task_root / name)
                              for name in ("TASK.md", "README.md", "evaluator.py", "matcher.py")},
        },
        "portfolio": {
            "status": "FROZEN_REPLACEMENT_NOT_HISTORICAL",
            "sha256": _sha(portfolio_path),
            "candidate_count": 1,
        },
        "environment": {
            "image_id": "sha256:" + "a" * 64,
            "python_version": "3.11.2",
            "codex_cli_version": "codex-cli 0.174.0",
            "agent_profile_sha256": _sha(profile_path),
        },
        "model": {
            "alias": "gpt-6-luna",
            "immutable_revision": None,
            "revision_limit_owner_accepted": True,
        },
        "design": {
            "paired_labels": [11],
            "arm_order_by_label": {"11": ["deterministic", "llm"]},
        },
        "resource_envelope": {
            "max_codex_agent_invocations": 30,
            "max_codex_invocations_per_run": 15,
            "max_campaigns_per_run": 10,
            "max_total_campaigns": 20,
            "max_evaluator_calls_per_run": 20,
            "max_total_evaluator_calls": 40,
            "max_wall_clock_seconds_per_run": 3600,
            "max_total_wall_clock_seconds": 7200,
            "separate_api_cost_usd": 0,
        },
    }
    manifest["manifest_sha256"] = canonical_manifest_sha(manifest)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, sort_keys=True))
    args = {
        "manifest_path": manifest_path,
        "expected_manifest_sha256": manifest["manifest_sha256"],
        "source_root": source,
        "task_root": task_root,
        "portfolio_path": portfolio_path,
        "profile_path": profile_path,
        "actual_image_id": "sha256:" + "a" * 64,
        "actual_python_version": "3.11.2",
        "actual_codex_version": "codex-cli 0.174.0",
        "requested_model_alias": "gpt-6-luna",
        "run_id": "run-01",
        "replicate_label": 11,
        "arm": "llm",
        "run_state_root": state_root,
    }
    return args


def test_valid_admission_calls_dispatcher_once_after_pin_checks(admission_case):
    calls = []
    proof, result = execute_after_admission(
        dispatcher=lambda admitted: calls.append(admitted) or "started",
        admission_args=admission_case,
    )
    assert proof["admission"] == "ALLOWED"
    assert result == "started"
    assert len(calls) == 1


def _native_case(admission_case):
    args = dict(admission_case)
    manifest_path = args["manifest_path"]
    manifest = json.loads(manifest_path.read_text())
    profile_dir = manifest_path.parent
    readonly_profile = profile_dir / "readonly.toml"
    readonly_profile.write_text("read-only-profile\n")
    workspace_write_profile = profile_dir / "workspace-write.toml"
    workspace_write_profile.write_text("workspace-write-profile\n")
    environment = manifest["environment"]
    environment.update({
        "runtime_kind": "native_linux",
        "image_id": None,
        "host_fingerprint_sha256": "host-fingerprint",
        "bwrap_sha256": "bwrap-pin",
        "codex_executable_sha256": "codex-pin",
        "wrapper_sha256": "wrapper-pin",
        "readonly_agent_profile_sha256": _sha(readonly_profile),
        "workspace_write_profile_sha256": _sha(workspace_write_profile),
    })
    manifest["manifest_sha256"] = canonical_manifest_sha(manifest)
    manifest_path.write_text(json.dumps(manifest, sort_keys=True))
    args.update({
        "expected_manifest_sha256": manifest["manifest_sha256"],
        "actual_image_id": None,
        "actual_runtime_kind": "native_linux",
        "actual_host_fingerprint_sha256": "host-fingerprint",
        "actual_bwrap_sha256": "bwrap-pin",
        "actual_codex_executable_sha256": "codex-pin",
        "actual_wrapper_sha256": "wrapper-pin",
        "readonly_profile_path": readonly_profile,
        "workspace_write_profile_path": workspace_write_profile,
    })
    return args


def test_native_runtime_admission_requires_host_and_both_profile_pins(admission_case):
    args = _native_case(admission_case)
    calls = []
    proof, result = execute_after_admission(
        dispatcher=lambda admitted: calls.append(admitted) or "started",
        admission_args=args,
    )
    assert proof["runtime_kind"] == "native_linux"
    assert result == "started"
    assert len(calls) == 1


@pytest.mark.parametrize("substitution", [
    "runtime_kind", "host_fingerprint", "bwrap", "codex_binary", "wrapper",
    "readonly_profile", "container_image",
    "workspace_write_profile",
])
def test_native_runtime_substitutions_are_denied_before_dispatch(admission_case, substitution):
    args = _native_case(admission_case)
    if substitution == "runtime_kind":
        args["actual_runtime_kind"] = "container"
    elif substitution == "host_fingerprint":
        args["actual_host_fingerprint_sha256"] = "different-host"
    elif substitution == "bwrap":
        args["actual_bwrap_sha256"] = "different-bwrap"
    elif substitution == "codex_binary":
        args["actual_codex_executable_sha256"] = "different-codex"
    elif substitution == "wrapper":
        args["actual_wrapper_sha256"] = "different-wrapper"
    elif substitution == "readonly_profile":
        args["readonly_profile_path"].write_text("changed\n")
    elif substitution == "workspace_write_profile":
        args["workspace_write_profile_path"].write_text("changed\n")
    elif substitution == "container_image":
        args["actual_image_id"] = "sha256:" + "a" * 64

    calls = []
    with pytest.raises(AdmissionError):
        execute_after_admission(
            dispatcher=lambda admitted: calls.append(admitted),
            admission_args=args,
        )
    assert calls == [], f"native runtime substitution {substitution!r} reached dispatch"


@pytest.mark.parametrize("substitution", [
    "manifest_digest", "source_sha", "dirty_source", "task", "evaluator",
    "portfolio", "profile", "image", "python", "codex", "model",
    "slot", "nonempty_state", "missing_source_pin", "resource_budget",
])
def test_every_pin_substitution_is_denied_before_dispatch(admission_case, substitution):
    args = dict(admission_case)
    if substitution == "manifest_digest":
        args["expected_manifest_sha256"] = "0" * 64
    elif substitution == "source_sha":
        value = json.loads(args["manifest_path"].read_text())
        value["source_sha"] = "0" * 40
        args["manifest_path"].write_text(json.dumps(value))
    elif substitution == "dirty_source":
        (args["source_root"] / "src" / "selector.py").write_text("tampered\n")
    elif substitution in {"task", "evaluator"}:
        name = "TASK.md" if substitution == "task" else "evaluator.py"
        (args["task_root"] / name).write_text("tampered\n")
    elif substitution == "portfolio":
        args["portfolio_path"].write_text("{}\n")
    elif substitution == "profile":
        args["profile_path"].write_text("changed\n")
    elif substitution == "image":
        args["actual_image_id"] = "sha256:" + "b" * 64
    elif substitution == "python":
        args["actual_python_version"] = "3.12.0"
    elif substitution == "codex":
        args["actual_codex_version"] = "codex-cli 0.175.0"
    elif substitution == "model":
        args["requested_model_alias"] = "another-model"
    elif substitution == "slot":
        args["replicate_label"] = 999
    elif substitution == "nonempty_state":
        (args["run_state_root"] / "old-run.json").write_text("{}")
    elif substitution == "missing_source_pin":
        value = json.loads(args["manifest_path"].read_text())
        value["source"]["selector_implementation_sha256"].pop("src/selector.py")
        args["manifest_path"].write_text(json.dumps(value))
    elif substitution == "resource_budget":
        value = json.loads(args["manifest_path"].read_text())
        value["resource_envelope"]["max_total_evaluator_calls"] = 400
        args["manifest_path"].write_text(json.dumps(value))

    calls = []
    with pytest.raises(AdmissionError):
        execute_after_admission(
            dispatcher=lambda admitted: calls.append(admitted),
            admission_args=args,
        )
    assert calls == [], f"pin substitution {substitution!r} reached dispatch"
