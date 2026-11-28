# BL-050: Time Only unlimited acceptance

Base: `66cb98f4b1ac33080efb9cb2aae22666aeedf47b` (local task branch `ObiVanBanan/bl050-time`). Implementation SHA is recorded in the completion message.

Time Only now carries no agent/evaluator call, token, attempt, iteration, step, candidate, or per-role quota. Resource usage continues to be tracked for analytics. Exploration and optimization accept unbounded iteration/step counts and use a shared inherited campaign deadline; each provider call is clipped to remaining time. Ordinary Supervised HIL keeps finite budget behavior. Legacy campaign serialization omits the default `time_only=false` field.

## Acceptance criteria

| ID | Status | Evidence |
|---|---|---|
| AC-01 | NOT_PROVEN | Attempted five-second live deadline diagnostic using the existing Harbor runtime; launch refused before preflight with `Run from a clean checkout` because the working tree contains the implementation under review. No watchdog run or provider call occurred. |
| AC-02 | NOT_PROVEN | Parent/child monotonic deadline inheritance is implemented; no real Exploration → Pivot → Optimization live run completed. |
| AC-03 | PASS | Reviewed Time Only construction, pivot child budget, role allocation, scheduling, ledger, and runtime loops. None use finite resource caps in this path; unbounded usage remains observable. Targeted unbounded queue/ledger/role/scheduler tests pass. |
| AC-04 | NOT_PROVEN | No provider call was dispatched, so live usage persistence and UNKNOWN representation were not observed end to end. |
| AC-05 | NOT_PROVEN | Existing durable UNKNOWN/no-replay behavior was preserved; a controlled real transport interruption was not exercised. |
| AC-06 | PASS | Runtime checks the shared deadline before research calls and optimization finalization/evaluation; the targeted runtime and optimization tests pass, including deadline status behavior. |
| AC-07 | PASS | Supervised HIL regression suite passed: `uv run --extra test pytest -q tests/test_engine.py tests/test_pivot.py tests/test_attempt_accounting.py tests/test_budget_policy.py tests/test_cli.py tests/test_campaign_spec_v2.py tests/test_trusted_evaluator.py tests/test_v2_pivot_saga.py tests/test_v2_optimization_cli.py` (100%). |

## Verification

- `uv run --extra test pytest -q tests/test_v2_campaign_cli.py tests/test_v2_research_runtime.py tests/test_v2_optimization_runtime.py tests/test_v2_optimization_cli.py tests/test_worker_queue.py tests/test_budget_ledger.py tests/test_roles.py tests/test_node_scheduler.py tests/test_v2_pivot_saga.py tests/test_autonomous_v01_runner.py tests/test_autonomous_v01_arm_watchdog.py tests/test_chatgpt_plan.py` — passed (100%).
- Supervised regression command above — passed (100%).
- `git diff --check` — passed.
- Live diagnostic attempted with `env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case deadline --seconds 5 --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl050-time-only-deadline-20261128 --approve-live`; result: exit 2, `Run from a clean checkout`. Duration <1 second; provider usage 0 / not dispatched.

Definition of Done is incomplete because AC-01, AC-02, AC-04, and AC-05 remain NOT_PROVEN. The live runner requires a clean checkout, so re-run acceptance from a clean checkout containing the implementation to collect those observations.
