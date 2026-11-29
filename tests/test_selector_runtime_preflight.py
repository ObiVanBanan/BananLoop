from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

preflight = importlib.import_module("benchmarks.selector_ab_v2.preflight")
PreflightError = preflight.PreflightError


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def bindings():
    pins = {
        "schema_version": 1,
        "status": "READY",
        "model": {"provider": "openai-codex", "id": "gpt-6-luna",
                  "revision_sha256": _sha("not a real provider attestation"), "reasoning_effort": "medium"},
        "evaluator": {"sha256": _sha("evaluator")},
        "dataset": {"TASK.md": _sha("task"), "evaluator.py": _sha("evaluator")},
        "dataset_paths": {"TASK.md": "/fixtures/TASK.md", "evaluator.py": "/fixtures/evaluator.py"},
        "image": {"id": "sha256:" + _sha("image")},
        "flags": {
            "init": ["init", "--repo", "/tmp/repo", "--goal", "g", "--eval-cmd", "true",
                     "--metric", "m", "--target", "1", "--min-improvement", "0.1"],
            "run": ["run", "--repo", "/tmp/repo", "--state-dir", "/tmp/state",
                    "--agent-timeout-seconds", "60"],
        },
        "seeds": [503, 607],
        "arm_order_by_seed": {"503": ["llm", "deterministic"], "607": ["deterministic", "llm"]},
        "codex_cli_version": "codex-cli 0.165.0",
    }
    observed = {
        "evaluator": dict(pins["evaluator"]),
        "dataset": dict(pins["dataset"]),
        "command": "init",
        "flags": ["init", "--repo", "/tmp/repo", "--goal", "g", "--eval-cmd", "true",
                  "--metric", "m", "--target", "1", "--min-improvement", "0.1"],
        "seeds": list(pins["seeds"]),
        "arm_order_by_seed": dict(pins["arm_order_by_seed"]),
        "codex_cli_version": pins["codex_cli_version"],
    }
    attestation = {
        "source": "docker-image-inspect",
        "image_id": pins["image"]["id"],
        "manifest_sha256": preflight._gate.manifest_digest(pins),
        "seed": 503,
        "arm": "llm",
        "ordinal": 1,
    }
    return pins, observed, attestation


@pytest.mark.parametrize(
    "field,change",
    [
        ("evaluator", lambda value: value.update(sha256=_sha("other evaluator"))),
        ("dataset", lambda value: value.update({"TASK.md": _sha("other task")})),
        ("seeds", lambda value: value.append(919)),
        ("arm_order_by_seed", lambda value: value.update({"503": ["deterministic", "llm"]})),
        ("codex_cli_version", lambda _value: "codex-cli 0.172.0"),
    ],
)
def test_static_mismatches_block_before_dispatch(bindings, field, change):
    pins, observed, attestation = bindings
    actual = copy.deepcopy(observed)
    value = actual[field]
    actual[field] = change(value) if field == "codex_cli_version" else (change(value) or value)
    calls = []
    with pytest.raises(PreflightError, match=f"runtime {field} mismatch"):
        preflight.dispatch_after_preflight(
            pins, actual, seed=503, arm="llm", ordinal=1, attestation=attestation,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


@pytest.mark.parametrize("command", ["init", "run"])
def test_command_argv_mismatch_blocks_before_dispatch(bindings, command):
    pins, observed, attestation = bindings
    observed = copy.deepcopy(observed)
    observed["command"] = command
    observed["flags"] = list(pins["flags"][command])
    observed["flags"][-1] = "forged"
    calls = []
    with pytest.raises(PreflightError, match=f"runtime {command} argv mismatch"):
        preflight.dispatch_after_preflight(
            pins, observed, seed=503, arm="llm", ordinal=1, attestation=attestation,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


def test_forged_caller_model_and_image_claims_are_rejected(bindings):
    pins, observed, attestation = bindings
    forged = copy.deepcopy(observed)
    forged["model"] = copy.deepcopy(pins["model"])
    forged["image"] = copy.deepcopy(pins["image"])
    calls = []
    with pytest.raises(PreflightError, match="caller-supplied model/image identity"):
        preflight.dispatch_after_preflight(
            pins, forged, seed=503, arm="llm", ordinal=1, attestation=attestation,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


def test_host_image_attestation_mismatch_blocks_before_dispatch(bindings):
    pins, observed, attestation = bindings
    attestation["image_id"] = "sha256:" + _sha("different running image")
    calls = []
    with pytest.raises(PreflightError, match="host-observed image ID differs"):
        preflight.dispatch_after_preflight(
            pins, observed, seed=503, arm="llm", ordinal=1, attestation=attestation,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


def test_missing_host_attestation_blocks_before_dispatch(bindings):
    pins, observed, _ = bindings
    calls = []
    with pytest.raises(PreflightError, match="trusted host launch attestation is missing"):
        preflight.dispatch_after_preflight(
            pins, observed, seed=503, arm="llm", ordinal=1,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


def test_matching_caller_values_still_cannot_assert_provider_revision(bindings):
    pins, observed, attestation = bindings
    calls = []
    with pytest.raises(PreflightError, match="not independently observable"):
        preflight.dispatch_after_preflight(
            pins, observed, seed=503, arm="llm", ordinal=1, attestation=attestation,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


def test_cli_campaign_init_then_run_reaches_only_mock_dispatch(bindings, monkeypatch):
    from benchmarks.selector_ab_v2.docker_context.bananloop.src.bananloop import cli

    pins, _, attestation = bindings
    gate = sys.modules[cli.enforce_cli_dispatch.__globals__["__name__"]]
    monkeypatch.setattr(gate, "_load_fixed_inputs", lambda: (pins, attestation))
    monkeypatch.setattr(gate, "_runtime_observations", lambda _pins, command, flags: {
        "command": command,
        "evaluator": pins["evaluator"],
        "dataset": pins["dataset"],
        "flags": flags,
        "seeds": pins["seeds"],
        "arm_order_by_seed": pins["arm_order_by_seed"],
        "codex_cli_version": pins["codex_cli_version"],
    })
    monkeypatch.setattr(gate, "_observe_provider_model_revision", lambda: pins["model"]["revision_sha256"])
    dispatches = []
    monkeypatch.setattr(cli, "cmd_init", lambda _args: dispatches.append("init") or 0)
    monkeypatch.setattr(cli, "cmd_run", lambda _args, resume=False: dispatches.append("run") or 0)

    for command in ("init", "run"):
        argv = list(pins["flags"][command])
        monkeypatch.setattr(sys, "argv", ["bananloop", *argv])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 0
    assert dispatches == ["init", "run"]


@pytest.mark.parametrize("command", ["init", "run"])
def test_cli_command_argv_tampering_never_reaches_handler(bindings, monkeypatch, command):
    from benchmarks.selector_ab_v2.docker_context.bananloop.src.bananloop import cli

    pins, _, attestation = bindings
    gate = sys.modules[cli.enforce_cli_dispatch.__globals__["__name__"]]
    monkeypatch.setattr(gate, "_load_fixed_inputs", lambda: (pins, attestation))
    monkeypatch.setattr(gate, "_runtime_observations", lambda _pins, selected, flags: {
        "command": selected,
        "evaluator": pins["evaluator"],
        "dataset": pins["dataset"],
        "flags": flags,
        "seeds": pins["seeds"],
        "arm_order_by_seed": pins["arm_order_by_seed"],
        "codex_cli_version": pins["codex_cli_version"],
    })
    monkeypatch.setattr(gate, "_observe_provider_model_revision", lambda: pins["model"]["revision_sha256"])
    calls = []
    monkeypatch.setattr(cli, "cmd_init", lambda _args: calls.append("init") or 0)
    monkeypatch.setattr(cli, "cmd_run", lambda _args, resume=False: calls.append("run") or 0)
    argv = list(pins["flags"][command])
    argv[-1] = "61" if command == "run" else "forged"
    monkeypatch.setattr(sys, "argv", ["bananloop", *argv])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2
    assert calls == []


@pytest.mark.parametrize("command", ["init", "run"])
@pytest.mark.parametrize("revision", [None, _sha("known revision")])
def test_cli_blocked_revision_never_reaches_handler(bindings, monkeypatch, command, revision):
    from benchmarks.selector_ab_v2.docker_context.bananloop.src.bananloop import cli

    pins, _, attestation = bindings
    pins["status"] = "BLOCKED"
    pins["model"]["revision_sha256"] = revision
    assert preflight.validate_pins(pins)["status"] == "BLOCKED"
    gate = sys.modules[cli.enforce_cli_dispatch.__globals__["__name__"]]
    monkeypatch.setattr(gate, "_load_fixed_inputs", lambda: (pins, attestation))
    monkeypatch.setattr(gate, "_runtime_observations", lambda _pins, selected, flags: {
        "command": selected,
        "evaluator": pins["evaluator"],
        "dataset": pins["dataset"],
        "flags": flags,
        "seeds": pins["seeds"],
        "arm_order_by_seed": pins["arm_order_by_seed"],
        "codex_cli_version": pins["codex_cli_version"],
    })
    calls = []
    monkeypatch.setattr(cli, "cmd_init", lambda _args: calls.append("init") or 0)
    monkeypatch.setattr(cli, "cmd_run", lambda _args, resume=False: calls.append("run") or 0)
    monkeypatch.setattr(sys, "argv", ["bananloop", *pins["flags"][command]])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2
    assert calls == []


def test_blocked_manifest_accepts_null_revision_without_becoming_ready(bindings):
    pins, _, _ = bindings
    pins["status"] = "BLOCKED"
    pins["model"]["revision_sha256"] = None
    assert preflight.validate_pins(pins)["status"] == "BLOCKED"
    calls = []
    with pytest.raises(PreflightError, match="manifest status is BLOCKED"):
        preflight.dispatch_after_preflight(
            pins, {}, seed=503, arm="llm", ordinal=1,
            dispatch=lambda: calls.append("called"),
        )
    assert calls == []


def test_ready_manifest_cannot_have_null_revision(bindings):
    pins, _, _ = bindings
    pins["model"]["revision_sha256"] = None
    with pytest.raises(PreflightError, match="model.revision_sha256"):
        preflight.validate_pins(pins)


@pytest.mark.parametrize("status", ["READY", "BLOCKED"])
def test_missing_revision_is_rejected(bindings, status):
    pins, _, _ = bindings
    pins["status"] = status
    del pins["model"]["revision_sha256"]
    with pytest.raises(PreflightError, match="model.revision_sha256"):
        preflight.validate_pins(pins)


def test_blocked_manifest_rejects_malformed_revision(bindings):
    pins, _, _ = bindings
    pins["status"] = "BLOCKED"
    pins["model"]["revision_sha256"] = "invalid"
    with pytest.raises(PreflightError, match="model.revision_sha256"):
        preflight.validate_pins(pins)


@pytest.mark.parametrize("revision", [None, _sha("known revision")])
def test_blocked_manifest_never_launches_container(bindings, tmp_path, monkeypatch, revision):
    pins, _, _ = bindings
    pins["status"] = "BLOCKED"
    pins["model"]["revision_sha256"] = revision
    path = tmp_path / "blocked.json"
    path.write_text(json.dumps(pins), encoding="utf-8")
    calls = []
    monkeypatch.setattr(preflight._gate.subprocess, "run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(PreflightError, match="manifest status is BLOCKED"):
        preflight.launch_container(path, "local:tag", seed=503, arm="llm", ordinal=1)
    assert calls == []


def test_host_launcher_uses_docker_inspect_not_caller_image_json(bindings, tmp_path, monkeypatch):
    pins, _, _ = bindings
    path = tmp_path / "ready.json"
    path.write_text(json.dumps(pins), encoding="utf-8")
    calls = []

    def inspect_only(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "sha256:" + _sha("wrong image") + "\n", "")

    monkeypatch.setattr(preflight._gate.subprocess, "run", inspect_only)
    with pytest.raises(PreflightError, match="docker-inspected image ID differs"):
        preflight.launch_container(path, "mutable:tag", seed=503, arm="llm", ordinal=1)
    assert calls == [["docker", "image", "inspect", "mutable:tag", "--format", "{{.Id}}"]]


def test_matching_host_inspection_still_blocks_unobservable_model_revision(bindings, tmp_path, monkeypatch):
    pins, _, _ = bindings
    path = tmp_path / "ready.json"
    path.write_text(json.dumps(pins), encoding="utf-8")
    calls = []

    def inspect_only(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, pins["image"]["id"] + "\n", "")

    monkeypatch.setattr(preflight._gate.subprocess, "run", inspect_only)
    with pytest.raises(PreflightError, match="not independently observable"):
        preflight.launch_container(path, "local:tag", seed=503, arm="llm", ordinal=1)
    assert calls == [["docker", "image", "inspect", "local:tag", "--format", "{{.Id}}"]]


def test_campaign_shell_ignores_environment_preflight_and_manifest_overrides(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = (root / "benchmarks/selector_ab_v2/docker_context/run_campaign.sh").read_text()
    marker = tmp_path / "after_gate"
    fixed_gate = tmp_path / "fixed_gate.py"
    fixed_gate.write_text(
        "import sys\n"
        "if '--pins' in sys.argv: raise SystemExit(0)\n"
        "print('FIXED_GATE')\n"
        "raise SystemExit(78)\n",
        encoding="utf-8",
    )
    script = tmp_path / "run_campaign.sh"
    source = source.replace("/opt/preflight.py", str(fixed_gate))
    source = source.replace('repo=/work/repo; state=/work/state',
                            f'repo={tmp_path / "repo"}; state={tmp_path / "state"}')
    source = source.replace('mkdir -p "$repo" "$state"', f'touch {marker}; exit 99')
    script.write_text(source, encoding="utf-8")
    fake_gate = tmp_path / "fake_preflight.py"
    fake_gate.write_text("raise SystemExit(0)\n", encoding="utf-8")
    env = os.environ.copy()
    env.update({
        "BANANLOOP_PREFLIGHT_SCRIPT": str(fake_gate),
        "BANANLOOP_RUNTIME_PINS": str(tmp_path / "forged-ready.json"),
        "BANANLOOP_RUNTIME_OBSERVED_JSON": json.dumps({"model": {}, "image": {}}),
    })
    result = subprocess.run(["bash", str(script), "503", "llm", "1"],
                            env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 78
    assert "FIXED_GATE" in result.stdout
    assert not marker.exists()


@pytest.mark.parametrize(
    "command",
    [
        ["init", "--repo", "{repo}", "--goal", "g", "--eval-cmd", "true", "--metric", "m", "--target", "1", "--min-improvement", "0.1"],
        ["run", "--repo", "{repo}", "--state-dir", "{state}"],
        ["resume", "--repo", "{repo}", "--state-dir", "{state}"],
    ],
)
def test_direct_cli_dispatch_cannot_bypass_fixed_gate(tmp_path, command):
    root = Path(__file__).resolve().parents[1]
    package_src = root / "benchmarks/selector_ab_v2/docker_context/bananloop/src"
    repo, state = tmp_path / "repo", tmp_path / "state"
    args = [part.format(repo=repo, state=state) for part in command]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(package_src)
    env["BANANLOOP_PREFLIGHT_SCRIPT"] = "/bin/true"
    env["BANANLOOP_RUNTIME_PINS"] = str(tmp_path / "forged-ready.json")
    env["BANANLOOP_RUNTIME_OBSERVED_JSON"] = json.dumps({"model": {}, "image": {}})
    result = subprocess.run([sys.executable, "-m", "bananloop.cli", *args], cwd=tmp_path,
                            env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 2
    assert "BananLoop error:" in result.stderr
    assert not repo.exists()
    assert not state.exists()
