# BL-051 Champion promotion acceptance

Base: `66cb98f4b1ac33080efb9cb2aae22666aeedf47b`.

## Contract implemented

- SQLite `champion_state` remains the authoritative campaign pointer and revision. Pointer and score updates happen in one `BEGIN IMMEDIATE` transaction.
- SQLite `champion_metric_state` stores the primary metric value for the current snapshot, its frozen field/direction and the Core evidence digest that supplied it. Pointer changes and candidate score writes share one `BEGIN IMMEDIATE` transaction. The initial source score is committed as a separate anchor before attempting promotion so a crash before the pointer transaction leaves the previous Champion comparable.
- Promotion accepts only an exact trusted Integration Verifier PASS and reads metric values from digest-validated Core integration evidence bound to the candidate Git snapshot and frozen evaluator protocol. Callers cannot supply scores. Promotion is strict (`>` for `MAXIMIZE`, `<` for `MINIMIZE`); ties and worse scores leave the pointer unchanged. Secondary metrics do not participate.
- Git object IDs remain the code snapshot identity. A declined promotion does not delete or rewrite candidate/evaluation evidence. SQLite read-only recovery for BL-052 should read `(campaign_id, snapshot_id, revision)` from `champion_state` in a read transaction, then verify that snapshot as a Git commit. An absent pointer is `ChampionUninitialized`; a pointer whose Git commit cannot be resolved is `ChampionCorruptSnapshot`; a non-baseline current pointer without a valid score anchor is `ChampionMetricUnavailable`. Recovery must fail closed and must not select a Git ref as a fallback.

## Acceptance status

| Criterion | Status | Evidence |
|---|---|---|
| AC-01 better metric + verifier PASS | PASS (deterministic) | `tests/test_champion_promotion.py`, `tests/test_optimization_lifecycle.py` |
| AC-02 worse metric does not promote | PASS (deterministic) | MAXIMIZE/MINIMIZE rejection cases |
| AC-03 verifier FAIL does not promote | PASS (deterministic) | Lifecycle verifier failure cases |
| AC-04 equal metric does not promote | PASS (deterministic) | Strict tie cases for both directions |
| AC-05 crash leaves old or new complete Champion | PASS (process termination) | A child process exits with `os._exit` immediately before or after the promotion transaction's SQLite commit; reopening sees respectively the old pointer plus source score anchor or new pointer plus candidate score and history. |
| AC-06 rejected candidate and evaluation archive | PASS (deterministic production runtime) | Lifecycle test resolves the rejected candidate SHA to a Git commit and verifies durable DEV/VALIDATION receipts plus linked FAIL Integration evidence remain in SQLite. |
| AC-07 MAXIMIZE and MINIMIZE | PASS (deterministic) | Service tests cover strict improvement and tie/worse decisions in both directions |
| AC-08 live Optimization update | NOT_PROVEN (partial live traces only) | The earlier Titanic smoke did promote after a constrained model prompt and deterministic integration-role fixture; it is only partial evidence. The no-fixture live full arm below stopped before the optimizer call because the shared 300-second deadline left less than the CLI's 240-second model-plus-finalization admission window. |

## Live Optimization attempt

Date: 2026-11-28. The one-call live attempt used the existing ChatGPT subscription session and the real optimizer/evaluator paths; the response and evaluator result were not replaced, and no retry was made. The test appended an instruction to set one named coefficient to a fixed value, so model choice was constrained; the integration-role executor also came from a deterministic fixture. The production trusted Integration pipeline persisted a PASS receipt with all Core checks true, then SQLite revision 1 pointed at the improved candidate SHA above.

Command:

```text
BANANLOOP_TITANIC_LIVE=1 BANANLOOP_TITANIC_LIVE_EPOCHS=1 timeout 300s uv run pytest -o addopts= -q -ra tests/test_titanic_benchmark.py::test_titanic_v2_optimization_campaign_runs_to_terminal_holdout
```

The model returned one completed response (`resp_007f7bf6fb1348a9016b0b0def452487d298e68a6c5067c842`) with 13,782 input and 205 output tokens (13,987 total). The command exited 1 because the run reached `STEP_LIMIT` at the harness's three-step ceiling while the test expected `ALL_NODES_COMPLETE`; Champion promotion had already committed, but HOLDOUT/terminal completion was not reached. No additional live invocation was made. Full live terminal acceptance and a live Integration Verifier model decision remain NOT_PROVEN.

## No-fixture full-circuit attempt

Command, source revision, and artifacts:

```text
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --model gpt-6-luna --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/live-e2e-bl051-20261128 --seconds 300 --approve-live
```

The run used source `dd8f8a60e5e7ebb805442ad270cbc0370f8a19c6`, the real ChatGPT subscription route, real researcher and independent Protocol Verifier calls, and the project's unmodified full-arm launcher. It created the Optimization child, but the child started with only 153 seconds remaining; `v2_optimization_runtime` declines a model dispatch when remaining time is at most its 120-second finalization reserve plus the 120-second optimizer timeout. The durable child report says `DEADLINE_NO_VERIFIED_CHAMPION`, `candidate_iterations_used=0`, and no optimizer provider attempts; therefore no candidate evaluation, Integration Verifier call, or Champion promotion occurred. The arm exited 1 (`DEADLINE_NO_VERIFIED_CHAMPION`); the run did not reach the branch where a candidate edit or verifier result could be supplied.

Two genuine parent calls completed before the deadline gate: Researcher `resp_05e21dadf3c323d2016b0b0f3d61d887d2b3f4b8e9f6bb247d` (5,546 tokens) and independent Protocol Verifier `resp_0d085ae290268d78016b0b0f6b0c6c87d292ac164683edad2c` (46,442 tokens). No optimizer or evaluator output was fabricated, no retry was made, and no Champion exists for this run. The complete private run artifacts, including the manifest, provider receipts, child SQLite state, Harbor job result, reports and logs, are preserved under `/home/sonik/bananloop-benchmark-env/runs/live-e2e-bl051-20261128/`; the top-level summary is `live-e2e-report.json`.

This attempt established that the environment can run the project's real provider route and that real researcher/reviewer decisions complete, but it did not prove live Optimization. With a 300-second whole-arm budget, the Exploration and Protocol Verification portion consumed enough time to trigger the child CLI's fail-closed optimizer admission rule. A fresh real candidate and a live Integration Verifier decision remain NOT_PROVEN.

The changes were verified with:

```text
uv run pytest -q tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py --tb=short
uv run ruff check src/bananloop/champion_promotion.py src/bananloop/evaluator_verification.py src/bananloop/trusted_evaluator.py src/bananloop/v2_optimization_runtime.py tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py
```

Result: `56 passed`; Ruff reported `All checks passed!`; `git diff --check` passed. The forced process-exit test covers both sides of the Champion commit. Full live Optimization, AC-08, live Integration Verifier decision, and terminal/HOLDOUT acceptance remain NOT_PROVEN.

## BL-054 public DEV Full-arm follow-up · 2026-11-29

The integrated live source was `42d3f3b14238af83d28e209d12909847c86dc780`. The real ARE campaign created three Git candidate snapshots; all three passed the actual public DEV evaluator path and had trusted Integration evidence plus independent model Integration Verifier `PASS` receipts. Baseline and every candidate scored `task_score=-1.0`, so the Champion correctly stayed on the initial baseline at revision 0; no improvement or promotion is claimed.

The next real Optimizer response after those three completed candidates failed strict JSON validation. Its token usage was recorded, but the dispatched durable job was `UNKNOWN`; no retry was issued. The Harbor arm returned `RUN_FAILED`, so deadline termination and live Champion promotion remain NOT_PROVEN. All run DBs, snapshots, receipts and logs are retained under `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-600s-sketched-newton-rerun4-20261129/`; full SHA, public-only scope and 12 acceptance statuses are in [time-only-e2e-acceptance.md](time-only-e2e-acceptance.md).

## BL-051 live candidate evidence · 2026-11-29

The bounded campaign recorded in [time-only-e2e-acceptance.md](time-only-e2e-acceptance.md) evaluated two genuine candidates on the public DEV evaluator and obtained independent Integration Verifier PASS receipts for both. Each scored `-1.0`, tying the `-1.0` baseline, so no strict improvement, promotion, or positive live Champion transition is claimed; the durable Champion remained the exact baseline SHA. A third dispatched DEV evaluation timed out to UNKNOWN and was not replayed. The card's strict-improvement/promotion criterion remains NOT_PROVEN.
