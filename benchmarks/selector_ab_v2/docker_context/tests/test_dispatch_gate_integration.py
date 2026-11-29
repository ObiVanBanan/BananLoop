from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "args",
    [
        ["init", "--repo", "{repo}", "--goal", "g", "--eval-cmd", "true", "--metric", "m", "--target", "1", "--min-improvement", "0.1"],
        ["run", "--repo", "{repo}", "--state-dir", "{state}"],
        ["resume", "--repo", "{repo}", "--state-dir", "{state}"],
    ],
)
def test_direct_cli_commands_do_not_reach_handlers_without_fixed_manifest(tmp_path, args):
    repo, state = tmp_path / "repo", tmp_path / "state"
    args = [part.format(repo=repo, state=state) for part in args]
    env = os.environ.copy()
    env["BANANLOOP_PREFLIGHT_SCRIPT"] = "/bin/true"
    env["BANANLOOP_RUNTIME_PINS"] = str(tmp_path / "forged-ready.json")
    env["BANANLOOP_RUNTIME_OBSERVED_JSON"] = json.dumps({"model": {"id": "fake"}, "image": {"id": "fake"}})
    result = subprocess.run([sys.executable, "-m", "bananloop.cli", *args], cwd=tmp_path,
                            env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 2
    assert "fixed runtime manifest" in result.stderr
    assert not repo.exists()
    assert not state.exists()


def test_launcher_ignores_env_preflight_and_observation_claims(tmp_path):
    env = os.environ.copy()
    env["BANANLOOP_PREFLIGHT_SCRIPT"] = "/bin/true"
    env["BANANLOOP_RUNTIME_PINS"] = str(tmp_path / "forged-ready.json")
    env["BANANLOOP_RUNTIME_OBSERVED_JSON"] = json.dumps({"model": {"id": "fake"}, "image": {"id": "fake"}})
    result = subprocess.run(["/usr/local/bin/run-campaign", "503", "llm", "1"], cwd=tmp_path,
                            env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 78
    assert "PREFLIGHT_BLOCKED" in result.stderr
    assert not Path("/work/repo").exists()
    assert not Path("/work/state").exists()
