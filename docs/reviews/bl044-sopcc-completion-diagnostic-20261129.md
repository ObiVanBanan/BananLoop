# BL-044 · SOPCC durable completion diagnosis and next-run plan

**Current code commit:** `7154c32c834f4217871dfa74ab3c2dc4238290b3`.  
**Upstream comparison checkout (read only):** BL-054 `46f1f480767eb29b2d8c8992cad47c51b1473c92`.  
**Merge base:** `82b84306c3f96afad4a865fc86cd6cb95a79ad89`.  
**Evidence:** [`evidence/bl044-sopcc-completion-diagnostic-20261129.json`](evidence/bl044-sopcc-completion-diagnostic-20261129.json).  
**Live requests this task:** none.

## Root cause proved without provider

The previous live Full arm at `e12fcb14bbdbb6d1cb2650ed6447141e22a8449a`
recorded one successful provider response (`COMPLETED`, 6,093 known tokens) and
then failed with `TypeError`; its report did not persist a safe trace. To find the
source deterministically, I reused the SOPCC Time Only enqueue regression setup
and supplied a synthetic valid success response through the pinned executor.
No network/provider call was made. Standard `enqueue` returned a READY queue job;
standard `run_one` claimed and dispatched it, validated the synthetic response,
and reached `DurableWorkerQueue.complete`. The exact exception was:

```text
TypeError: '>' not supported between instances of 'int' and 'NoneType'
frames:
  tests/test_exploration_adapter.py::test_time_only_unlimited_budget_survives_evidence_enqueue_and_queue:128
  src/bananloop/exploration.py::EvidenceOnlyAttemptAdapter.run_one:554
  src/bananloop/worker_queue.py::DurableWorkerQueue.complete:619
```

The current Time Only budget snapshot has an unlimited (`None`) campaign cap.
`complete` used to compare `spent + reserved + unknown > cap` unconditionally.
This exactly explains why the real response dispatch completed but the outer
Full worker recorded an Exploration failure before campaign-local protocol
approval. It is reproduced from the current source and does not depend on
reconstructing private provider response data.

## Minimal fixes and regression coverage

The change from upstream BL-054 commit `28d6dd244d099efbe68773184b326a59e1f80473`
was compared line-for-line. This branch now uses the same nullable-cap guard in
`worker_queue.complete`, and the same diagnostic policy in
`v2_campaign_cli._safe_failure_diagnostics`: retain only bounded repo-relative
file/line/function frames for ordinary Python exceptions, never exception text
that could contain provider-authored data. Regressions cover (1) SOPCC-shaped
Time Only enqueue + pinned synthetic success + durable `COMPLETED` result with
`cap=None`, (2) direct unlimited `queue.complete` accounting, and (3) frame-only
sanitized CLI diagnostics. The earlier `e12fcb1` fix for `RoleContextV1` and queue
allocation is retained.

## Ancestry-aware integration plan

BL-054 is newer than this branch after common base `82b8430`; its source already
contains `7d8af03` (unlimited RoleContext), `38a5e93` and `42d3f3b` (optimizer /
integration queue sentinels), and `28d6dd2` (nullable-cap completion and safe
diagnostics). Those fixes must be retained; do not replay the corresponding
older BL-044 patches on top of them. The BL-044 live wrapper still carries a
separate launch fix in `66788621811c952f3332956f509102b60f8d7168`: outer
`--approve-live` explicitly passes one call to the native explorer approval gate,
while the backend default stays zero. The BL-054 checkout at its current HEAD has
`--approve-live` but no `approve_up_to_calls` pass-through, so the integration
sequence is:

1. Target BL-054 `46f1f480767eb29b2d8c8992cad47c51b1473c92`; preserve its existing
   `7d8af03`, `38a5e93`, `42d3f3b`, and `28d6dd2` source fixes.
2. Port/cherry-pick `66788621811c952f3332956f509102b60f8d7168` for the
   explicit `live_e2e` approval hand-off, adapting only if its runner context
   changed.
3. Bring the full adapter regression from `7154c32c834f4217871dfa74ab3c2dc4238290b3`
   (the equivalent direct queue and diagnostics regression tests already exist
   on BL-054). Do not cherry-pick `e12fcb1`'s role-context/sentinel changes on
   that target, because they are already covered by BL-054 commits.

This combines the known root fixes before another run rather than using each
symptom as a separate live iteration. This task did not change the BL-054 worktree
or any review snapshot.

## Checks

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q tests/test_are_sopcc_runner.py tests/test_are_sopcc_fixture.py tests/test_exploration_adapter.py tests/test_worker_queue.py tests/test_roles.py tests/test_v2_campaign_cli.py
```

Result: **123 passed**. The standard offline preflight returned
`READY_NON_RPDI_DIAGNOSTIC`, no blockers, Harbor 0.25.0; `harbor_started=false`
and `live_models_started=false`. Preflight artifact:
`/home/sonik/bananloop-benchmark-env/runs/bl044-sopcc-complete-fix-preflight-20261129.json`
(SHA-256 `25622e712a9a09c8ba6228eedd8608386bfeeea7910c0c9d9d5d05f95a03c274`).

## Next bounded run plan (not executed)

The earlier user instruction allows the bounded SOPCC DEV run without additional
authorization; this task explicitly deferred further live calls. After the
ancestry-aware integration above and the same offline checks on that resulting
clean source, run exactly one fresh campaign with the normal launcher and a new
output directory:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sopcc-online-chance-constrained-policy --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl044-sopcc-complete-fix-20261129 --seconds 300 --approve-live
```

Use only fixture `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`
with the `PUBLIC_DEV_ONLY_DURING_ARM` scope. Capture the fresh source SHA,
preflight, report, arm/worker result, evaluator scope, public fixture, exploration
log, and sanitized failure frames. One arm only; never retry an `UNKNOWN`. Do not
open holdout or private grader data. If it still fails, stop and diagnose solely
from safe retained artifacts without another model call.
