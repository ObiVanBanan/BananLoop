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
| AC-08 live Optimization update | PARTIAL (promotion observed) | One live GPT-6 Luna optimizer response plus production evaluator and trusted Integration pipeline produced PASS and promoted `e33c2ad784f5a1ceab51efbeb0abd8be5fb61ba6` from `20847f29b4a0605412d6d91c7c84f8042727efc1`; accuracy rose from `0.7022900763358778` to `0.7099236641221374` under MAXIMIZE before campaign completion. The test constrained the model prompt to a specific coefficient edit, and the integration-role executor was a deterministic fixture. |

## Live Optimization attempt

Date: 2026-11-28. The one-call live attempt used the existing ChatGPT subscription session and the real optimizer/evaluator paths; the response and evaluator result were not replaced, and no retry was made. The test appended an instruction to set one named coefficient to a fixed value, so model choice was constrained; the integration-role executor also came from a deterministic fixture. The production trusted Integration pipeline persisted a PASS receipt with all Core checks true, then SQLite revision 1 pointed at the improved candidate SHA above.

Command:

```text
BANANLOOP_TITANIC_LIVE=1 BANANLOOP_TITANIC_LIVE_EPOCHS=1 timeout 300s uv run pytest -o addopts= -q -ra tests/test_titanic_benchmark.py::test_titanic_v2_optimization_campaign_runs_to_terminal_holdout
```

The model returned one completed response (`resp_007f7bf6fb1348a9016b0b0def452487d298e68a6c5067c842`) with 13,782 input and 205 output tokens (13,987 total). The command exited 1 because the run reached `STEP_LIMIT` at the harness's three-step ceiling while the test expected `ALL_NODES_COMPLETE`; Champion promotion had already committed, but HOLDOUT/terminal completion was not reached. No additional live invocation was made. Full live terminal acceptance and a live Integration Verifier model decision remain NOT_PROVEN.

The changes were verified with:

```text
uv run pytest -q tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py --tb=short
uv run ruff check src/bananloop/champion_promotion.py src/bananloop/evaluator_verification.py src/bananloop/trusted_evaluator.py src/bananloop/v2_optimization_runtime.py tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py
```

Result: `56 passed`; Ruff reported `All checks passed!`; `git diff --check` passed. The forced process-exit test covers both sides of the Champion commit. Full live terminal acceptance and a live Integration Verifier model decision remain NOT_PROVEN.
