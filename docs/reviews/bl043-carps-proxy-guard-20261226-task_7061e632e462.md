# CARPS proxy guard and diagnostic outcome · 2026-12-26

## Diagnostic outcome

The one-time pair admitted under task `task_7061e632e462` / dispatch `ctx_10b6615e1e52` dispatched exactly one arm: Codex Direct. Direct's model turn completed, but the arm was rejected after dispatch with `DIRECT_PUBLIC_DEV_GRADED_RECEIPT_MISSING`; the public DEV evaluation status was `NOT_CONFIGURED`. The final artifact was captured, but no graded receipt exists. Full was marked `NOT_DISPATCHED_AFTER_PAIR_ABORT`; scoring did not start, there is no pair score, and no official archive was produced. No replay or second claim was made.

Observed usage was 1,522,422 input and 14,133 output tokens, with usage marked known. The state/output/work trees and Direct evidence were retained for diagnosis. At inspection there were no active matching Codex, public DEV, or pair runner processes, and no matching Docker containers. The consumed one-time claim remains consumed. Daily budget admission recorded 1,982 seconds used of 5,400 seconds, including the 1,981-second reservation and one-second preparation charge; remaining recorded budget was 3,418 seconds.

## Root cause

The fresh runtime descriptor used an absolute interpreter path from the candidate checkout's `.venv/bin/python` as `dev_command[0]`. `HostEvaluatorProxy` intercepts the literal PATH-routed command `python -m benchmarks.autoresearchexam.public_dev_cli score`; an absolute interpreter bypasses its wrapper. This was a preparation/runtime command mismatch, not a CARPS candidate score or Full verifier result. The public evaluator therefore never produced the graded receipt required to admit Full.

## Offline guard fix

On clean runner base `93aea6d390b1be6e8e001a56beb37c1adac3b757`, branch `codex/bl043-carps-proxy-guard-20261226`, the runner now checks CARPS runtime descriptors during preflight and checks the effective descriptor again before model dispatch. CARPS requires the command to begin with the exact literal sequence:

```json
["python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score"]
```

The backend also fails closed before invoking Codex if the runtime root or command is invalid. The same predicate controls proxy installation. Other task IDs are unaffected by the CARPS-only validation.

Three targeted tests passed:

- `test_carps_proxy_preflight_accepts_dec25_template_and_rejects_dec26_interpreter`
- `test_carps_runtime_preflight_blocks_absolute_interpreter_but_accepts_proxy_template`
- `test_carps_backend_rejects_dec26_absolute_python_before_model`

The tests cover the Dec 25 command template, the absolute-interpreter command shape observed on Dec 26, preflight rejection, and no model invocation on backend rejection.

## Next valid preparation

The runtime preparation template for CARPS must use literal `python` as argv[0], followed by `-m benchmarks.autoresearchexam.public_dev_cli score` and the pinned arguments. Do not write an absolute interpreter path into this command. Run the normal fresh preflight gates before any future separately authorized diagnostic. This report does not authorize or perform another benchmark run.

## Evidence locations

The run root is `/home/sonik/bananloop-benchmark-env/runs/bl043-short-integration-20261226-task_7061e632e462`. The pair manifest, admission, and dispatch receipt are in `pair-output/`; arm result, event log, usage summary, and captured artifact are under `pair-output/carps-star-discrepancy-subset-select--codex_direct/`. The pair receipt records `STOPPED_AFTER_REJECTION`, `dispatched_arms: 1`, and `scoring_started: false`. The Full result records `NOT_DISPATCHED_AFTER_PAIR_ABORT`.
