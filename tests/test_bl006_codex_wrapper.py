from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


# The published wrapper is deliberately a native-Linux adapter (Bubblewrap
# profile and fcntl-backed invocation ledger). Windows CI still exercises the
# rest of the supported runtime and must not try to import this Linux-only
# executable.
if os.name == "nt":
    pytest.skip("BL-006 Codex wrapper is native Linux only", allow_module_level=True)


WRAPPER_PATH = Path(__file__).parents[1] / "benchmarks/selector_ab_v3/codex-profiles/codex"
LOADER = importlib.machinery.SourceFileLoader("bl006_codex_wrapper", str(WRAPPER_PATH))
SPEC = importlib.util.spec_from_loader("bl006_codex_wrapper", LOADER)
assert SPEC is not None
wrapper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wrapper)


@pytest.fixture
def homes(tmp_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for mode, env_key, profile in (
        ("workspace-write", "BL006_CODEX_HOME_RW", "workspace-write.toml"),
        ("read-only", "BL006_CODEX_HOME_RO", "read-only.toml"),
    ):
        home = tmp_path / mode
        home.mkdir(mode=0o700)
        (home / "config.toml").write_bytes(
            (WRAPPER_PATH.parent / profile).read_bytes()
        )
        auth_source = tmp_path / f"{mode}-auth-fixture"
        auth_source.write_text("fake test credential; never used", encoding="utf-8")
        (home / "auth.json").symlink_to(auth_source)
        (home / "packages").symlink_to(tmp_path, target_is_directory=True)
        result[env_key] = str(home)
    return result


def adapter_argv(mode: str = "workspace-write") -> list[str]:
    return [
        "exec", "--ephemeral", "--sandbox", mode, "--skip-git-repo-check",
        "--output-schema", "/tmp/bananloop-codex-test/schema.json",
        "-o", "/tmp/bananloop-codex-test/result.json",
        "-m", "gpt-6-luna", "-c", "model_reasoning_effort=medium",
        "--ignore-user-config", "--disable", "multi_agent", "-",
    ]


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
def test_routes_adapter_role_to_pinned_cli_and_isolated_home(
    homes: dict[str, str], mode: str,
) -> None:
    env = {
        **homes,
        "PATH": "/trusted/bin:/usr/bin",
        "HOME": "/home/sonik",
        "OPENAI_API_KEY": "must-not-inherit",
        "ANTHROPIC_API_KEY": "must-not-inherit",
        "CODEX_HOME": "/home/sonik/.codex",
        "CODEX_PROFILE": "untrusted",
    }
    command, child_env = wrapper.build_invocation(adapter_argv(mode), env)
    assert command[0] == str(wrapper.CODEX)
    assert command[1:4] == ["exec", "-c", f'default_permissions="bl006-{mode}"']
    assert "--ephemeral" in command
    assert "--sandbox" not in command
    assert "--ignore-user-config" not in command
    assert command[command.index("--disable") + 1] == "multi_agent"
    assert command[-1] == "-"
    assert child_env["CODEX_HOME"] == homes[
        "BL006_CODEX_HOME_RW" if mode == "workspace-write" else "BL006_CODEX_HOME_RO"
    ]
    assert child_env["HOME"] == child_env["CODEX_HOME"]
    assert "OPENAI_API_KEY" not in child_env
    assert "ANTHROPIC_API_KEY" not in child_env
    assert "CODEX_PROFILE" not in child_env


@pytest.mark.parametrize(
    "replacement",
    [
        ("--sandbox", "danger-full-access"),
        ("--dangerously-bypass-approvals-and-sandbox",),
        ("--ignore-user-config",),
        ("--profile", "other"),
        ("--config", "approval_policy=on-request"),
        ("--add-dir", "/"),
        ("--sandbox=workspace-write",),
        ("-s", "danger-full-access"),
        ("-c", "sandbox_mode=danger-full-access"),
        ("-m", "different-model"),
    ],
)
def test_rejects_policy_or_model_substitutions_before_dispatch(
    homes: dict[str, str], replacement: tuple[str, ...]
) -> None:
    argv = adapter_argv()
    if replacement[0] in {"--sandbox", "-m", "-c"} and len(replacement) == 2:
        index = argv.index(replacement[0])
        argv[index:index + 2] = replacement
    else:
        argv[1:1] = replacement
    with pytest.raises(wrapper.WrapperError):
        wrapper.build_invocation(argv, homes)


def test_requires_pinned_profile_and_auth_link(homes: dict[str, str]) -> None:
    home = Path(homes["BL006_CODEX_HOME_RW"])
    (home / "config.toml").write_text(
        'default_permissions = "bl006-read-only"\napproval_policy = "never"\n',
        encoding="utf-8",
    )
    with pytest.raises(wrapper.WrapperError):
        wrapper.build_invocation(adapter_argv(), homes)


def test_rejects_project_local_codex_configuration(
    homes: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    project_config = tmp_path / ".codex" / "config.toml"
    project_config.parent.mkdir()
    project_config.write_text(
        'default_permissions = ":workspace"\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    with pytest.raises(wrapper.WrapperError, match="project-local Codex configuration"):
        wrapper.build_invocation(adapter_argv(), homes)


def test_invocation_ledger_reserves_before_dispatch_and_enforces_run_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    ledger_dir = tmp_path / "trusted-ledger"
    workspace.mkdir()
    ledger_dir.mkdir()
    ledger = ledger_dir / "calls.jsonl"
    ledger.write_text(
        "".join(json.dumps({"run_id": "run-01", "ordinal": n}) + "\n" for n in range(1, 15)),
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    env = {"BL006_RUN_ID": "run-01", "BL006_INVOCATION_LEDGER": str(ledger)}

    wrapper._reserve_invocation(env, "workspace-write")
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 15
    assert rows[-1]["ordinal"] == 15
    with pytest.raises(wrapper.WrapperError, match="allowance is exhausted"):
        wrapper._reserve_invocation(env, "read-only")


def test_invocation_ledger_fails_closed_when_missing_or_symlinked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    ledger_dir = tmp_path / "trusted-ledger"
    workspace.mkdir()
    ledger_dir.mkdir()
    target = ledger_dir / "target.jsonl"
    target.write_text("", encoding="utf-8")
    link = ledger_dir / "link.jsonl"
    link.symlink_to(target)
    monkeypatch.chdir(workspace)

    with pytest.raises(wrapper.WrapperError, match="ledger are required"):
        wrapper._reserve_invocation({"BL006_RUN_ID": "run-01"}, "workspace-write")
    with pytest.raises(wrapper.WrapperError, match="path is missing or unsafe"):
        wrapper._reserve_invocation({
            "BL006_RUN_ID": "run-01", "BL006_INVOCATION_LEDGER": str(link)
        }, "workspace-write")


def test_only_version_and_exec_are_supported() -> None:
    with pytest.raises(wrapper.WrapperError):
        wrapper.build_invocation(["sandbox", "--permission-profile", "bl006"], {})


@pytest.mark.parametrize("extra_args", [
    ["--disable", "network"],
    ["--disable", "multi_agent", "--disable", "multi_agent"],
    ["--ignore-user-config", "--ignore-user-config"],
])
def test_rejects_non_frozen_exec_flags(homes: dict[str, str], extra_args: list[str]) -> None:
    argv = adapter_argv()
    # Replace the frozen extra-argument suffix with the attempted substitution.
    argv = argv[:argv.index("--ignore-user-config")] + extra_args + ["-"]
    with pytest.raises(wrapper.WrapperError):
        wrapper.build_invocation(argv, homes)


def test_real_codex_adapter_argv_composes_with_trusted_wrapper(
    homes: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from bananloop.agents.codex import CodexAdapter

    captured: dict[str, list[str]] = {}

    def fake_run_process(argv, *, cwd, timeout, check=True, input_text=None, **_kwargs):
        captured["argv"] = list(argv)
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps({
            "summary": "synthetic adapter result",
            "changed_paths": [],
            "verification_notes": "fake transport only",
            "blockers": [],
        }), encoding="utf-8")
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr("bananloop.agents.codex.run_process", fake_run_process)
    adapter = CodexAdapter(
        model="gpt-6-luna",
        reasoning_effort="medium",
        extra_args=["--ignore-user-config", "--disable", "multi_agent"],
    )
    monkeypatch.setattr(adapter, "_resolved_command", lambda: [str(WRAPPER_PATH)])
    result = adapter.execute({"role": "implement"}, tmp_path, timeout=30)

    assert result["summary"] == "synthetic adapter result"
    assert captured["argv"][0] == str(WRAPPER_PATH)
    command, child_env = wrapper.build_invocation(captured["argv"][1:], {
        "PATH": "/trusted/bin:/usr/bin",
        "HOME": "/home/sonik",
        "CODEX_HOME": "/home/sonik/.codex",
        "OPENAI_API_KEY": "must-not-inherit",
        "ANTHROPIC_API_KEY": "must-not-inherit",
        **homes,
    })
    assert command[1:4] == ["exec", "-c", 'default_permissions="bl006-workspace-write"']
    assert "--ignore-user-config" not in command
    assert command[command.index("--disable") + 1] == "multi_agent"
    assert child_env["CODEX_HOME"] == homes["BL006_CODEX_HOME_RW"]
    assert "OPENAI_API_KEY" not in child_env


def test_version_passthrough_does_not_inherit_secrets() -> None:
    command, env = wrapper.build_invocation(["--version"], {
        "PATH": "/usr/bin", "HOME": "/home/sonik", "OPENAI_API_KEY": "secret"
    })
    assert command == [str(wrapper.CODEX), "--version"]
    assert "OPENAI_API_KEY" not in env
    assert env["PATH"] == "/usr/bin"
