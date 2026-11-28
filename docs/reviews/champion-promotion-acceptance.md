# BL-051 Champion promotion acceptance

Base: `66cb98f4b1ac33080efb9cb2aae22666aeedf47b`.

## Contract implemented

- SQLite `champion_state` remains the authoritative campaign pointer and revision. Pointer and score updates happen in one `BEGIN IMMEDIATE` transaction.
- SQLite `champion_metric_state` stores the primary metric value for the current snapshot, its frozen field/direction and the Core evidence digest that supplied it. The first verified receipt anchors the approved source snapshot's baseline value, including when its candidate is rejected.
- Promotion accepts only an exact trusted Integration Verifier PASS and reads metric values from digest-validated Core integration evidence bound to the candidate Git snapshot and frozen evaluator protocol. Callers cannot supply scores. Promotion is strict (`>` for `MAXIMIZE`, `<` for `MINIMIZE`); ties and worse scores leave the pointer unchanged. Secondary metrics do not participate.
- Git object IDs remain the code snapshot identity. A declined promotion does not delete or rewrite candidate/evaluation evidence. SQLite read-only recovery for BL-052 should read `(campaign_id, snapshot_id, revision)` from `champion_state` in a read transaction, then verify that snapshot as a Git commit. An absent pointer is `ChampionUninitialized`; a pointer whose Git commit cannot be resolved is `ChampionCorruptSnapshot`; a non-baseline current pointer without a valid score anchor is `ChampionMetricUnavailable`. Recovery must fail closed and must not select a Git ref as a fallback.

## Acceptance status

| Criterion | Status | Evidence |
|---|---|---|
| AC-01 better metric + verifier PASS | PASS (deterministic) | `tests/test_champion_promotion.py`, `tests/test_optimization_lifecycle.py` |
| AC-02 worse metric does not promote | PASS (deterministic) | MAXIMIZE/MINIMIZE rejection cases |
| AC-03 verifier FAIL does not promote | PASS (deterministic) | Lifecycle verifier failure cases |
| AC-04 equal metric does not promote | PASS (deterministic) | Strict tie cases for both directions |
| AC-05 crash leaves old or new complete Champion | PARTIAL | SQLite abort trigger before commit rolls back pointer and score; successful commit survives reopen. Forced process termination/SIGKILL NOT_PROVEN. |
| AC-06 rejected candidate and evaluation archive | NOT_PROVEN | No dedicated repository archive retrieval test was run. Promotion code does not delete snapshots or receipts. |
| AC-07 MAXIMIZE and MINIMIZE | PASS (deterministic) | Service tests cover strict improvement and tie/worse decisions in both directions |
| AC-08 live Optimization update | NOT_PROVEN | No live model/evaluator E2E was run. |

The changes were verified with:

```text
uv run pytest -q tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py --tb=short
uv run ruff check src/bananloop/champion_promotion.py src/bananloop/evaluator_verification.py src/bananloop/trusted_evaluator.py src/bananloop/v2_optimization_runtime.py tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py
```

Result: `54 passed`; Ruff reported `All checks passed!`. Live E2E and process-kill crash proof remain NOT_PROVEN.
