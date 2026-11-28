from __future__ import annotations

import copy
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from benchmarks.selector_ab_v2.preflight import PreflightError, dispatch_after_preflight


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def bindings():
    pins = {
        "schema_version": 1,
        "status": "READY",
        "model": {"provider": "openai-codex", "id": "gpt-6-luna", "revision_sha256": _sha("model revision"),
                  "reasoning_effort": "medium"},
        "evaluator": {"sha256": _sha("evaluator")},
        "dataset": {"TASK.md": _sha("task"), "portfolio.json": _sha("portfolio")},
        "dataset_paths": {"TASK.md": "/fixtures/TASK.md", "portfolio.json": "/fixtures/portfolio.json"},
        "image": {"id": "sha256:" + _sha("image")},
        "flags": ["--ignore-user-config", "--disable", "multi_agent"],
        "seeds": [503, 607],
        "arm_order_by_seed": {"503": ["llm", "deterministic"],
                              "607": ["deterministic", "llm"]},
        "codex_cli_version": "codex-cli 0.165.0",
    }
    return pins, copy.deepcopy(pins)


@pytest.mark.parametrize("field", ["model", "evaluator", "dataset", "image", "flags", "seeds", "arm_order_by_seed", "codex_cli_version"])
def test_each_critical_mismatch_blocks_before_model_dispatch(bindings, field):
    pins, observed = bindings
    if field == "model":
        observed[field]["revision_sha256"] = _sha("different model")
    elif field == "evaluator":
        observed[field]["sha256"] = _sha("different evaluator")
    elif field == "dataset":
        observed[field]["TASK.md"] = _sha("different task")
    elif field == "image":
        observed[field]["id"] = "sha256:" + _sha("different image")
    elif field == "flags":
        observed[field].append("--unregistered-flag")
    else:
        observed[field] = [503]

    calls = []
    with pytest.raises(PreflightError, match=f"{field} mismatch"):
        dispatch_after_preflight(
        pins, observed, seed=503, arm="llm", ordinal=1,
        dispatch=lambda: calls.append("called")
        )
    assert calls == []


def test_missing_immutable_model_revision_blocks_dispatch(bindings):
    pins, observed = bindings
    pins["model"]["revision_sha256"] = None
    calls = []
    with pytest.raises(PreflightError, match="model.revision_sha256"):
        dispatch_after_preflight(
            pins, observed, seed=503, arm="llm", ordinal=1,
            dispatch=lambda: calls.append("called")
        )
    assert calls == []


def test_exact_bindings_allow_dispatch_only_after_validation(bindings):
    pins, observed = bindings
    calls = []
    result = dispatch_after_preflight(
        pins, observed, seed=503, arm="llm", ordinal=1,
        dispatch=lambda: calls.append("called") or "ok"
    )
    assert result == "ok"
    assert calls == ["called"]


def test_campaign_launcher_stops_before_init_when_preflight_is_blocked(tmp_path):
    root = Path(__file__).resolve().parents[1]
    script = root / "benchmarks/selector_ab_v2/docker_context/run_campaign.sh"
    pins = root / "benchmarks/selector_ab_v2/runtime-pins.json"
    preflight = root / "benchmarks/selector_ab_v2/preflight.py"
    env = os.environ.copy()
    env.pop("BANANLOOP_RUNTIME_OBSERVED_JSON", None)
    env["BANANLOOP_PREFLIGHT_SCRIPT"] = str(preflight)
    env["BANANLOOP_RUNTIME_PINS"] = str(pins)
    result = subprocess.run(
        ["bash", str(script), "503", "llm", "1"], cwd=tmp_path,
        env=env, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 78
    assert "PREFLIGHT_BLOCKED" in result.stderr
    assert not (tmp_path / "init.log").exists()
    assert not (tmp_path / "run.log").exists()
