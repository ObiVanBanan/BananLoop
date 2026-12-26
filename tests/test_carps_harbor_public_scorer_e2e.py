"""Opt-in no-model Full/Harbor wiring check against the real CARPS scorer.

Run with BANANLOOP_RUN_CARPS_HARBOR_SCORER_E2E=1 and
BANANLOOP_CARPS_PUBLIC_TASK_ROOT pointing at the pinned public task bundle.
Only run_v2_optimize is replaced: its Harbor-supplied evaluator factory is
called and the resulting runner executes the real public DEV scorer.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.skipif(
    os.environ.get("BANANLOOP_RUN_CARPS_HARBOR_SCORER_E2E") != "1",
    reason="requires explicit Docker-backed real public scorer opt-in",
)
def test_full_harbor_factory_reaches_real_carps_public_scorer_without_model(monkeypatch, tmp_path):
    from benchmarks.autoresearchexam import harbor_agent as module
    from benchmarks.autoresearchexam.carps_runner import AREPublicCARPSEvaluatorRunner
    from benchmarks.autoresearchexam.prepare_autonomous_task_job import carps_public_dev_timeout_seconds

    task_root = Path(os.environ["BANANLOOP_CARPS_PUBLIC_TASK_ROOT"])
    candidate = Path("benchmarks/autoresearchexam/solutions/carps/select_subset.py").read_bytes()
    observations = {}

    class Environment:
        async def exec(self, command, timeout_sec):
            assert "test -d /app/output" in command
            return SimpleNamespace(return_code=0)

    child = SimpleNamespace(benchmark_integration_tier="dev")
    monkeypatch.setattr(module, "require_frozen_optimization_child", lambda raw: child)

    def no_model_optimizer(args, *, evaluator_runner_factory, deadline_cleanup_handoff=False):
        protocol = SimpleNamespace(
            execution_backend_id=AREPublicCARPSEvaluatorRunner.backend_id,
            repeatability_runs=1,
            timeout_seconds=300,
        )
        runner = evaluator_runner_factory(protocol)
        observations["timeout"] = runner.total_dev_timeout_seconds
        observations["score"] = runner._evaluate_public_dev(candidate, 300)
        observations["model_called"] = False
        return {"status": "REGRESSION_ONLY", "live_model_called": False}

    monkeypatch.setattr(module, "run_v2_optimize", no_model_optimizer)
    raw = {
        "adapter_id": "carps-public-v1", "task_id": "carps-star-discrepancy-subset-select",
        "task_version": "1.0.0", "benchmark_time_only": False,
        "local_public_dev_only": True, "task_deadline_epoch": None,
        "state_dir": str(tmp_path / "state"),
        "public_submission_ledger_path": str(tmp_path / "state" / "ledger.sqlite3"),
        "task_id": "carps-star-discrepancy-subset-select",
        "mcp_contract_sha256": "a" * 64, "repeatability_runs": 1,
        "repo": str(Path.cwd()), "role_registry": "unused", "visible_path": [],
        "write_path": [], "model_call_limit": 0, "max_steps": 0,
        "timeout_seconds": 120, "public_dev_image": AREPublicCARPSEvaluatorRunner.default_dev_image,
        "public_dev_image_id": AREPublicCARPSEvaluatorRunner.default_dev_image_id,
        "public_task_root": str(task_root),
        "public_dev_timeout_seconds": carps_public_dev_timeout_seconds(),
        "campaign_id": "cp_test", "deadline_cleanup_handoff": False,
    }
    agent = module.AREBananLoopOptimizationAgent.__new__(module.AREBananLoopOptimizationAgent)
    agent.config_path = tmp_path / "unused.json"
    agent._public_output_path = "/app/output/select_subset.py"
    monkeypatch.setattr(agent, "_load_config", lambda instruction: raw)
    context = SimpleNamespace(metadata={})

    asyncio.run(agent.run("", Environment(), context))

    assert observations["timeout"] == 270
    assert observations["model_called"] is False
    assert observations["score"]["status"] == "GRADED"
    assert "dev_score" in observations["score"]


def test_carps_one_over_budget_return_is_scored_in_complete_panel():
    from benchmarks.autoresearchexam.carps_runner import AREPublicCARPSEvaluatorRunner

    runner = object.__new__(AREPublicCARPSEvaluatorRunner)
    runner._active_public_task_root = Path(os.environ["BANANLOOP_CARPS_PUBLIC_TASK_ROOT"])
    runner.total_dev_timeout_seconds = 300
    runner.dev_image = AREPublicCARPSEvaluatorRunner.default_dev_image
    runner.dev_image_id = AREPublicCARPSEvaluatorRunner.default_dev_image_id
    source = b"""import time
def select(points, k, seed, time_budget_s):
    if len(points) == 2436:
        time.sleep(time_budget_s + 0.1)
    return list(range(k))
"""
    result = runner._evaluate_public_dev(source, 300)
    assert result["status"] == "GRADED" and result["dev_cells"] == 8
    assert -1.0 <= result["dev_score"] <= -1 / 8
    assert result["candidate_failures"] == [{
        "case_id": "cloud_00.npy", "failure_code": "TIME_BUDGET",
        "classification": "PROVEN_CANDIDATE_INVALID",
    }]
