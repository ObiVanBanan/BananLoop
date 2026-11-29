# BL-050: Time Only unlimited acceptance

Implementation base: `66cb98f4b1ac33080efb9cb2aae22666aeedf47b`.
Implementation commits: `9500cb6a048e9b3369443788b885a55599e60fe1`; live-launch cleanup correction `49e082df930d5162d0873ab8d7738fc706be049e`; explicit no-call usage correction `0e904fbd7dadf0179f702100ddd87421f7d1d6b0`.

Time Only carries no agent/evaluator call, token, attempt, iteration, step, candidate, or per-role quota. Resource use remains observable. Exploration and optimization accept unbounded work and share the inherited campaign deadline; provider timeouts are clipped to remaining time. Finite-budget Supervised HIL behavior is retained.

## Investigation: apparent 15.9-second timeout

The first `--seconds 5` invocation took 15.9 seconds end to end, but that is not the arm duration. File timestamps show about 10 seconds for manifest/preflight/setup, 4.65 seconds from arm start to final launcher receipt, and about 0.30 seconds for finalization. Its arm deadline was `2026-11-28 22:42:43.029 +0500`; the worker receipt was written at `22:42:42.388` and the launcher result at `22:42:42.686`, before the deadline. The worker process returned exit code 0 with `READY_FOR_OWNER_APPROVAL`; no model turn was observed.

The first `INTERRUPTED_UNKNOWN` was a launcher classification defect after successful work: `full_arm_launch` did not recognize `READY_FOR_OWNER_APPROVAL` as a pre-Harbor terminal state. The worker had not created its isolated `harbor-jobs` directory, but cleanup tried to inventory that absent directory, got `ENOENT`, and overwrote the successful worker status with `INTERRUPTED_UNKNOWN`. Added this explicit pre-Harbor status and regression coverage. A repeat run returned `READY_FOR_OWNER_APPROVAL`, `cleanup_status=CLEANED`, exit 0 from the worker, and no Harbor invocation.

A separate exact five-second `full` case did exercise the watchdog: arm start `22:48:27.856 +0500`, deadline `22:48:32.847`, launcher result `22:48:32.851`; `run_arm_command` recorded `TIMED_OUT` and worker return code `-9` (SIGKILL). The top-level result remains `INTERRUPTED_UNKNOWN` because a killed worker cannot write a receipt and no Harbor inventory is available; this is the correct fail-closed usage/cleanup status. A one-second diagnostic similarly recorded `TIMED_OUT`, return code `-9`, and no worker receipt. At post-run inspection there were no matching arm/worker/Harbor processes and `docker ps` showed no running containers. Thus the measured 15.9 seconds was setup + arm + finalization, while the five-second watchdog run ended the worker group at its deadline; bounded process termination is reported separately from preflight.

## Acceptance criteria

| ID | Status | Evidence |
|---|---|---|
| AC-01 | PASS | Exact five-second production Full arm recorded `worker.status=TIMED_OUT`, return code `-9`, with arm timestamps spanning 4.995 seconds. Top-level status is still `INTERRUPTED_UNKNOWN` because termination preceded a worker receipt; this does not negate the watchdog stop evidence. The one-second production diagnostic independently produced the same timeout/kill behavior. |
| AC-02 | NOT_PROVEN | The 30-second real production run ended `READY_FOR_OWNER_APPROVAL`, before any pivot or child optimization campaign. The parent DB has no child; no parent/child deadline comparison exists. `--approve-live` authorizes quota only and does not grant owner approval, and no decision was forced. |
| AC-03 | PASS | Code review across v2 campaign construction, pivot child, role allocation, worker queue, ledger, scheduler, and runtime loops found no finite resource caps in Time Only. Unbounded resource accounting, queue, role and scheduler tests passed. |
| AC-04 | NOT_PROVEN | There were no provider receipts or completed model calls. The 30-second run explicitly reported `live_model_called=false`; after the usage fix its durable ledger records 0 turns, 0 tokens, and 0 unknown usage events. This proves a no-call case, not usage capture for real calls. |
| AC-05 | NOT_PROVEN | No real provider request was dispatched, so a controlled transport interruption and no-duplicate behavior were not exercised live. Existing durable UNKNOWN/no-replay handling is unchanged. |
| AC-06 | PASS | Runtime checks the shared deadline before research calls and before optimization evaluation/finalization. Targeted research, optimization, and deadline regression tests passed. |
| AC-07 | PASS | Supervised HIL regression suite passed (100%; command below). |

## Live runs and artifacts

All invocations used the installed Harbor venv, existing pinned DEV runtime, `env -u OPENAI_API_KEY`, and `--approve-live`; no fake provider, evaluator, or approval was used.

- Five-second deadline case before cleanup fix: `/home/sonik/bananloop-benchmark-env/runs/bl050-time-only-deadline-20261128/`. Worker completed before its deadline with `READY_FOR_OWNER_APPROVAL`; launcher misclassified cleanup as unknown because `harbor-jobs` did not exist.
- Five-second deadline case after cleanup fix: `/home/sonik/bananloop-benchmark-env/runs/bl050-time-only-deadline-fixed-20261128/`. Worker completed before deadline, status preserved, cleanup known/cleaned. No model turn, pivot, or Harbor run.
- One-second watchdog diagnostic: `/home/sonik/bananloop-benchmark-env/runs/bl050-time-only-watchdog-1s-20261128/`. Worker was SIGKILLed at deadline before it wrote a receipt; result remains UNKNOWN by design.
- Exact five-second watchdog diagnostic with the `full` task: `/home/sonik/bananloop-benchmark-env/runs/bl050-time-only-full5s-20261128/`. Worker timed out at the deadline and returned `-9`; no worker receipt was possible.
- Thirty-second real deadline case after usage fix: `/home/sonik/bananloop-benchmark-env/runs/bl050-time-only-30s-20261128/`. Worker completed in about 14.6 seconds with `READY_FOR_OWNER_APPROVAL`; cleanup is known/cleaned; no model call, provider receipt, pivot, or optimization campaign occurred. Ledger reports zero turns/tokens and zero unknown usage.
- The subsequent five-second attempt `/home/sonik/bananloop-benchmark-env/runs/bl050-time-only-usagefix-20261128/` hit the watchdog before an exploration receipt could be written; it is not evidence for call usage.

Representative exact command:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --seconds 5 --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl050-time-only-full5s-20261128 --approve-live
```

The explicit no-call usage fix records zero only when the exploration report says `live_model_called=false` and the durable dispatched-call count is zero. Missing usage after any possible call remains UNKNOWN. It is covered by `test_exploration_usage_marks_explicit_no_call_as_zero_but_missing_call_usage_unknown`.

## Test results

- `uv run --extra test pytest -q tests/test_autonomous_v01_runner.py tests/test_autonomous_v01_full_arm_launch.py tests/test_autonomous_v01_arm_watchdog.py tests/test_autonomous_v01_full_arm_worker.py tests/test_autonomous_v01_full_arm_series.py` — passed (53 tests).
- `uv run --extra test pytest -q tests/test_engine.py tests/test_pivot.py tests/test_attempt_accounting.py tests/test_budget_policy.py tests/test_cli.py tests/test_campaign_spec_v2.py tests/test_trusted_evaluator.py tests/test_v2_pivot_saga.py tests/test_v2_optimization_cli.py` — passed (100%).
- `uv run --extra test pytest -q tests/test_v2_campaign_cli.py tests/test_v2_research_runtime.py tests/test_v2_optimization_runtime.py tests/test_v2_optimization_cli.py` — passed (100%).
- `git diff --check` — passed.

DoD remains incomplete: AC-02, AC-04, and AC-05 need an owner-approved live exploration/pivot/optimization run with real provider calls, plus a naturally controlled transport interruption. No automated or human decision was substituted to bypass the `READY_FOR_OWNER_APPROVAL` gate.

## BL-054 integration follow-up · real Time Only Optimization

2026-11-29 bounded 600s run `bl054-timeonly-600s-sketched-newton-rerun4-20261129` was launched with `--approve-live`; it automatically crossed Exploration → independently approved Protocol → pivot child → Optimization while retaining the normal explicit permission model. This benchmark-only auto-child path did not change the ordinary Supervised HIL gate.

The run exposed a second nullable quota boundary after the first enqueue fix: Integration Verifier allocation attempted `None // None`. Commits `38a5e936c6b5c64585d6be0a0ea344634b86d1ab` and `42d3f3b14238af83d28e209d12909847c86dc780` translate unbounded role quotas only at queue storage and retain finite Supervised behavior. Regression tests now call the real Optimization adapter enqueue + durable queue claim in both Time Only and finite Supervised configurations; Integration Verifier lifecycle also runs in both configurations.

The run traversed these stages with real calls, then ended early after a strict-JSON parse failure and one durable UNKNOWN optimizer job; no retry occurred. It did not reach the shared deadline, so deadline-stop criteria remain NOT_PROVEN. The complete result and all BL-054 AC statuses are recorded in [time-only-e2e-acceptance.md](time-only-e2e-acceptance.md). The final profile command passed 299 tests after the BL-052 recovery fix; run details and the exact test command are in that report.

## BL-050 live follow-up · bounded campaign 2026-11-29

The fresh campaign documented in [time-only-e2e-acceptance.md](time-only-e2e-acceptance.md) upgrades BL-050 AC-02 and AC-04 evidence: a real Exploration request, independently approved protocol, automatic Pivot child, Optimization, and 7 real provider completions with known token usage (55,631 input + 4,203 output). Parent and child shared the persisted 300s hard deadline; all Time Only resource budgets persisted as unlimited (`None`). The campaign ended before deadline, so the controlled interruption/deadline AC and deadline cleanup AC remain NOT_PROVEN. Monetary provider cost remains UNKNOWN because it is not surfaced by the provider route.
