# BL-044 · SOPCC Time Only pre-dispatch fix and controlled DEV attempt

**Worktree/source fix:** `e12fcb14bbdbb6d1cb2650ed6447141e22a8449a` (code commit).  
**Prior review snapshot:** `35f5de9c266d26e104f3df001daef9f5afdb1115`, left untouched.  
**Evidence:** [`evidence/bl044-sopcc-unlimited-budget-and-dev-run-20261129.json`](evidence/bl044-sopcc-unlimited-budget-and-dev-run-20261129.json).  
**Status:** confirmed `EvidenceAdapterError` cause fixed and covered; new controlled SOPCC DEV run is BLOCKED after one live exploration response by a `TypeError` whose safe detail was not persisted. BL-044 SOPCC controlled-cycle criterion remains incomplete.

## Reproduced root cause and fix

The previous arm `c-598180dc9585c3a56bb7d5b38da6a148` had no provider dispatch. I copied its campaign and registry SQLite databases with SQLite's read-only connection plus backup API into a temporary directory, loaded its public fixture and role registry, and invoked the ordinary `EvidenceOnlyAttemptAdapter.enqueue` on the copied state. It failed with `EvidenceAdapterError: cannot build isolated researcher context: ValidationError`; its cause listed five `budget_remaining` fields rejected as non-integer because the Time Only budget ledger represented each as `None` (unlimited). Safe traceback frames ended at `exploration.py:345`; the copied worker queue had zero jobs.

I compared the actual integration implementation in BL-054 before changing code. Its `7d8af03` fix accepts JSON null as explicitly unlimited in `RoleContextV1`, while its queue handling in `38a5e93`/`42d3f3b` translates unlimited quotas to queue sentinel `0`. I applied these boundaries locally and added `test_time_only_unlimited_budget_survives_evidence_enqueue_and_queue`, which proves the SOPCC-shaped Time Only spec serializes null in context but creates a READY job with the queue's unlimited sentinel and a valid per-call upper bound. Existing `6678862` approval propagation continues to pass one native call approval only when `--approve-live` is explicitly set.

## Checks and bounded run

Focused command after the source commit:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q tests/test_are_sopcc_runner.py tests/test_are_sopcc_fixture.py tests/test_exploration_adapter.py tests/test_roles.py
```

Result: **37 passed**. Offline preflight returned `READY_NON_RPDI_DIAGNOSTIC`, no blockers, Harbor 0.25.0; `harbor_started=false` and `live_models_started=false`.

The first post-fix live launcher invocation was rejected before setup because this command requires a clean checkout; it made no calls. After committing the source fix and re-running both checks, one fresh bounded arm was launched:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sopcc-online-chance-constrained-policy --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl044-sopcc-rootfix-e12fcb1-20261129 --seconds 300 --approve-live
```

The arm used campaign `c-50c1a2cbeeba77a96ce58baa18cbd7c8`, public DEV fixture SHA `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`, and manifested source SHA `e12fcb14bbdbb6d1cb2650ed6447141e22a8449a`. It made one completed provider call with known usage of 5,175 input and 918 output tokens (6,093 total); no USD charge was exposed by the receipts. It terminated with `EXPLORATION_FAILED`, `TypeError`, and no retained safe stack frames or failure diagnostics. The DB contains only the initial graph mutation and provider-call receipt; protocol approval, pivot, Optimization, evaluator/Harbor invocation, and scored candidate receipt are absent. No holdout/private grader was accessed and the run was not repeated.

**Remaining condition to unblock:** instrument or reproduce the local post-response `TypeError` using a deterministic no-provider replay while preserving the one-call/no-retry constraint, then add a regression and rerun checks before a separately authorized fresh arm. The failed attempt is not accepted as SOPCC cycle completion.

## Artifacts

The evidence JSON records the before/after hashes of the previous attempt and new run artifacts, plus the fresh preflight hash and exact local enqueue reproduction facts. The prior review snapshot, historical run reports, and BL-054 worktree were not modified. No LLM-as-a-judge was used.
