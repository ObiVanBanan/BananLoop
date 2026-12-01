from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_t2_module_cli_fails_closed_before_creating_evidence_without_opt_in(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "isolated-state"
    run_root = tmp_path / "evidence"
    env = os.environ.copy()
    env.pop("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT", None)
    env.pop("OPENAI_API_KEY", None)
    env["PYTHONPATH"] = os.pathsep.join((str(repo / "src"), str(repo)))
    command = [
        sys.executable,
        str(repo / "benchmarks/autonomous_v01/live/t2_transport_interruption.py"),
        "--repo", str(repo),
        "--state-dir", str(state_dir),
        "--campaign-id", "c-" + "0" * 32,
        "--role-registry", str(repo / "benchmarks/autonomous_v01/roles.json"),
        "--visible-path", "src/model.py",
        "--write-path", "src/model.py",
        "--run-root", str(run_root),
        "--seconds", "300",
        "--deadline-epoch", "4102444800",
        "--approve-live-transport-fault",
    ]

    result = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True,
                            check=False, timeout=15)

    assert result.returncode == 2
    assert "explicit test-only live transport opt-in is missing" in result.stderr
    assert "NameError" not in result.stderr
    assert not run_root.exists()
    assert not state_dir.exists()
