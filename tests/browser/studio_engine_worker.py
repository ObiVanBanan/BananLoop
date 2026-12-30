"""Isolated process entrypoint for Studio/Engine browser acceptance tests.

Only the agent adapter is controlled; CampaignStore, Engine, API state and
operator-control polling are the production implementations.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bananloop.agents.base import AgentAdapter, AgentError
from bananloop.contracts import (
    AgentConfig, BudgetSpec, CampaignSpec, Direction, GuardrailSpec,
    MetricSpec, RuntimePaths,
)
from bananloop.engine import Engine
from bananloop.process import ProcessCancelled, check_process_control, terminate_process_tree
from bananloop.registry import CampaignRegistry
from bananloop.store import CampaignStore
from bananloop.workspace import WorkspaceManager


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.DEVNULL)


def _child_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def main() -> int:
    repo = Path(sys.argv[1]).resolve()
    request_id, scenario, goal = sys.argv[2:5]
    source = repo / "value.txt"
    evaluator = repo / "evaluator.py"
    if not (repo / ".git").exists():
        source.write_text("0\n", encoding="utf-8")
        (repo / "guard.txt").write_text("0\n", encoding="utf-8")
        evaluator.write_text(
            "import json\nfrom pathlib import Path\n"
            "print(json.dumps({'status':'ok','metrics':{'quality':float(Path('value.txt').read_text()),'regressions':float(Path('guard.txt').read_text())},'checks':{'tests':True}}))\n",
            encoding="utf-8",
        )
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "studio-e2e@example.invalid")
        _git(repo, "config", "user.name", "Studio E2E")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "isolated Engine acceptance fixture")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()
    registry = CampaignRegistry(repo)
    entry, state_root, _ = registry.reserve(goal, request_id)
    paths = RuntimePaths.for_repo(repo, state_root)
    paths.ensure()
    spec = CampaignSpec(
        goal=goal, source_repo=str(repo), base_commit=base,
        evaluation_command=[sys.executable, "evaluator.py"],
        primary_metric=MetricSpec(name="quality", direction=Direction.MAXIMIZE,
                                  target=1.0, min_improvement=0.1),
        guardrails=[GuardrailSpec(metric="regressions", operator="<=", bound=0.0)],
        mandatory_checks=["tests"], editable_scope=["value.txt", "guard.txt"],
        protected_paths=["evaluator.py"],
        budget=BudgetSpec(max_experiments=3, max_attempts=3,
                          max_agent_calls=8, max_evaluator_calls=8,
                          plateau_experiments=1),
        agent=AgentConfig(kind="command", command=[sys.executable, "unused-agent.py"]),
    )
    store = CampaignStore(paths.db)
    store.initialize(spec)
    marker = repo / ".bananloop-studio" / f"e2e-{request_id}.json"
    marker.parent.mkdir(exist_ok=True)

    class ControlledAgent(AgentAdapter):
        child: subprocess.Popen | None = None

        def probe(self):
            return {"available": True, "kind": "controlled-test-adapter"}

        def execute(self, task, workspace, timeout):
            payload = {"phase": "ACTION_STARTED", "role": task["role"],
                       "request_id": request_id, "campaign_id": entry.campaign_id,
                       "worker_pid": os.getpid()}
            if scenario == "failure":
                marker.write_text(json.dumps({**payload, "phase": "CONTROLLED_FAILURE"}), encoding="utf-8")
                raise AgentError("controlled adapter failure; external provider not called")
            if scenario == "stages":
                marker.write_text(json.dumps({**payload, "phase": "STAGE_ACTION"}), encoding="utf-8")
                if task["role"] == "propose":
                    evidence = task["research_state"].get("experiment_evidence", [])
                    refs = [f"exp:{evidence[-1]['ordinal']}"] if evidence else ["INSUFFICIENT_EVIDENCE"]
                    def candidate(candidate_id, mechanism_key, evaluator_calls):
                        hypothesis = {
                            "hypothesis": "set fixture value to one",
                            "rationale": "fixture",
                            "expected_effect": "up",
                            "files_or_area": ["value.txt", "guard.txt"],
                            "falsification_condition": "no improvement",
                            "mechanism_key": mechanism_key,
                            "prior_experiment_refs": [evidence[-1]["ordinal"]] if evidence else [],
                            "novelty_rationale": "latest DEV result motivates a new bounded step" if evidence else "",
                        }
                        return {
                            "candidate_id": candidate_id, "hypothesis": hypothesis,
                            "evidence_refs": refs, "suspected_failure_mode": "",
                            "predicted_observable": "quality metric",
                            "discriminating_test": "same frozen fixture produces measured delta",
                            "scope_eligibility": True, "estimated_agent_calls": 1,
                            "estimated_evaluator_calls": evaluator_calls,
                            "estimated_work_units": None, "rationale": "fixture alternative",
                            "uncertainty": "toy measurement only", "inference": "agent_inference",
                        }
                    return {"candidates": [candidate("step-1", "fixture-stage-success", 1),
                                           candidate("alt-1", "fixture-stage-alternative", 2)]}
                if task["role"] == "implement":
                    (workspace / "value.txt").write_text("1\n", encoding="utf-8")
                    return {"summary": "set measured target", "changed_paths": ["value.txt", "guard.txt"],
                            "verification_notes": "controlled fixture edit", "blockers": []}
                raise AgentError(f"unexpected deterministic stage role: {task['role']}")
            self.child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(120)"],
                cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"),
            )
            payload.update({"phase": "INTERRUPTION_BARRIER", "child_pid": self.child.pid})
            marker.write_text(json.dumps(payload), encoding="utf-8")
            try:
                while True:
                    check_process_control()
                    time.sleep(0.05)
            except ProcessCancelled:
                terminate_process_tree(self.child)
                self.child.wait(timeout=5)
                marker.write_text(json.dumps({
                    **payload, "phase": "CANCELLED", "child_returncode": self.child.returncode,
                    "child_alive_after": _child_alive(self.child.pid),
                }), encoding="utf-8")
                raise

    adapter = ControlledAgent()
    engine = Engine(store, WorkspaceManager(repo, paths.workspace),
                    test_agent_factory=lambda _config: adapter)
    try:
        result = engine.run()
        try:
            prior = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prior = {"request_id": request_id, "campaign_id": entry.campaign_id}
        marker.write_text(json.dumps({
            **prior, "phase": "TERMINAL", "status": result["status"],
            "campaign_id": result["id"], "stop_reason": result.get("stop_reason"),
            "event_types": [event["event_type"] for event in store.events()],
            "portfolio_events": [
                event["payload_json"] for event in store.events()
                if event["event_type"] == "PORTFOLIO_DECISION"
            ],
            "stage_events": [
                event["payload_json"] for event in store.events()
                if event["event_type"] == "STAGE_ENTERED"
            ],
        }), encoding="utf-8")
        return 0
    except Exception as exc:
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {"request_id": request_id, "campaign_id": entry.campaign_id}
        marker.write_text(json.dumps({**payload, "phase": "ENGINE_ERROR",
                                      "error_type": type(exc).__name__,
                                      "error": str(exc)[:300],
                                      "engine_status": store.campaign()["status"],
                                      "action_status": (store.action("exp:1:propose") or {}).get("status")}),
                           encoding="utf-8")
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
