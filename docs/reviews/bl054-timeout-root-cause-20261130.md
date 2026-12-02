# BL-054 timeout and setup investigation (2026-11-30)

## Findings

The 3600-second timeout in the 09:06 arm came from the **campaign task selection plus genuine model output**, not runtime rewriting. `live_e2e` maps `--case full` to `shortest-valid-ci-l2-ece`; the researcher received that task's pinned scope (24 settings × 32 replications, up to 1536 seconds of candidate subprocess work) and explicit guidance that a safe full-cycle timeout does not fit a 600-second campaign. The genuine Researcher nevertheless proposed `timeout_seconds=3600`; the genuine independent verifier rejected it for the stated feasibility reason. The runtime preserved the proposal, and the verifier correctly blocked it before Optimization/evaluator dispatch.

The established BL-054 task context targeted `sketched-newton-cov-estimator`, whose runner guidance says `timeout_seconds=120`, `repeatability_runs=1`; it stops each candidate run at 90 seconds and uses the inherited campaign deadline as the authority. This mismatch is corrected as a **launch configuration** by specifying `--task sketched-newton-cov-estimator` explicitly. The task mapping/default was not changed.

## One bounded Newton campaign

One fresh 600-second real-provider/public-DEV arm was launched on exact source SHA `7828a41f8f47a43b1cb77cc7926b63e5dc50faf6`, explicitly selecting Newton. Command:

```sh
PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sketched-newton-cov-estimator --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-continuation-preflight-adbfc93-20261130/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-newton-600s-7828a41-20261130T0912Z --seconds 600 --approve-live
```

Offline preflight passed (`READY_NON_RPDI_DIAGNOSTIC`, blockers empty). Campaign `c-7ec3ce13a5cf9e64c3136bfef92552fa` had immutable deadline `2026-11-30T09:21:13.079970Z` (start `09:11:13.079970Z`, 600 seconds); its child inherited the same deadline. The real Researcher proposed a 120-second Newton evaluator timeout and the real independent protocol verifier **APPROVED** it. The run auto-pivoted and started Optimization, then failed before evaluator dispatch with `sketched-Newton public backend bundle is missing or malformed`. The campaign SQLite contains zero evaluator run and integration receipts; the optimization report records a pre-dispatch `TrustedEvaluatorError`, no submissions, no retry, and no UNKNOWN evaluator job. No public DEV score or model-authored evaluated candidate resulted.

The cause is a stale fixture in the reused runtime descriptor, not a bad model output or unsafe verifier behavior. The selected descriptor points to `/home/sonik/bananloop-benchmark-env/runs/bl054-continuation-preflight-adbfc93-20261130/sketched-newton-fixture.json`, source fixture digest `1cf21bc0d899a53a1626487b56f561cb78228077ac92e0c6becd92e96e4b0eb5`. Its approved bundle digest is `ff393c5323970382194d18e0f9b145af47629e0bbf7d6ca8d8ef7cd29ffd6e73`, and its three content-addressed child assets were transferred intact. However, bundle members `public_devkit.py` and `optimization_runner.py` do not byte-match this checkout: both contain the earlier timeout/cleanup implementation. This explains the runtime's exact-byte backend validation failure. The candidate evaluator was not dispatched. The launch preflight validated the descriptor's declared fixture hash and task/MCP pins but did not compare bundled runtime source files to the current checkout, so it reported READY despite that known incompatibility.

Worker process group was absent at `09:13:16.460979Z`; cleanup completed at `09:13:16.657608Z`, status `CLEANED`, creator quiescence `PROVEN`, no containers found/stopped/removed at that check, and no active compose mutation. A later read-only `docker ps -a` query for the campaign prefix was empty. These are early-stop cleanup results; they do not demonstrate a deadline stop, deadline+5 observation, or no-call-after-deadline behavior. Known model usage was 54,704 input and 2,013 output tokens across three completed provider requests; monetary cost is not available in receipts. No HOLDOUT call or submission occurred.

## Focused fix and validation

The preflight now checks that the Newton fixture's bundled runtime files byte-match the current checkout. This moves the same strict compatibility failure already enforced at evaluator admission to offline preflight, before launching a model or Harbor. A regression test covers both a current bundle and a stale runtime member. The stale external descriptor was rerun through that validator and is now reported as a preflight blocker: `evaluator fixture bundle runtime sources differ from this checkout; rebuild the fixture`.

Validation commands:

```sh
uv run --extra test pytest -q tests/test_autonomous_v01_runner.py -k 'newton_fixture_preflight or other_task_fixture_preflight'
uv run --extra test pytest -q tests/test_autonomous_v01_runner.py
uv run ruff check benchmarks/autonomous_v01/runner.py tests/test_autonomous_v01_runner.py
git diff --check
```

Results: focused tests **2 passed**; complete `test_autonomous_v01_runner.py` **18 passed**; Ruff passed; diff check passed. No further live run is warranted until this code receives independent review and the operator rebuilds the stale Newton fixture/runtime descriptor from the reviewed checkout. The two attempted campaigns were not replayed.

## Acceptance status for the Newton arm

| AC | Status | Evidence |
|---|---|---|
| 01 Full Exploration → Pivot → Optimization cycle | PARTIAL | Real Exploration, protocol approval, pivot, and optimizer call; strict pre-dispatch bundle validation stopped before evaluator work. |
| 02 Autonomous execution | PARTIAL | Genuine Researcher and optimizer requests; no candidate was evaluated. |
| 03 Shared inherited deadline | PASS | Parent and child share the immutable 600-second deadline. |
| 04 At least two fully verified candidates | NOT_PASSED | Zero evaluator run/integration receipts. |
| 05 Strictly improved verified Champion | NOT_PASSED | No DEV scores or Champion promotion; recovered revision 0 is baseline only. |
| 06 Natural hard-deadline stop/finalization | NOT_PROVEN | Arm exited about eight minutes before deadline. |
| 07 No research action after deadline | NOT_PROVEN | Run did not reach the deadline boundary. |
| 08 Process/container absence by deadline+5s | NOT_PROVEN | Process and cleanup ended early; no deadline+5 observation. |
| 09 Returned project equals best verified Champion | NOT_PROVEN | Only the baseline/revision 0 snapshot was available; no campaign best was established. |
| 10 Cleanup/quiescence | PASS (early-stop scope) | Process group absent, creator quiescence proven, cleanup `CLEANED`; read-only Docker query found no matching containers. |
| 11 Candidate/metric/verifier history and UNKNOWN accounting | PARTIAL | Researcher, real protocol verifier approval, and optimizer trace retained; no evaluator receipts or UNKNOWN jobs. |
| 12 Zero post-deadline model/evaluator calls | NOT_PROVEN | No post-deadline calls are recorded, but deadline was not reached. |

Overall BL-054 remains **NOT_PASSED / INCONCLUSIVE**. The preflight validation fix is committed for independent review; rebuilding the external fixture and another live attempt must wait for review.

## Evidence index

Evidence root: `/home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-newton-600s-7828a41-20261130T0912Z`.

| Artifact | SHA-256 |
|---|---|
| `preflight.json` | `c9f0ad285bcef827a9de5f10146c84341a61610256e52bb14454a3a2e7597735` |
| `live-e2e-report.json` | `e78b419d129c0dced0d6537cfc8d87688e78bd3593a0de5b02fa4b6b83a556fb` |
| `arm/result.json` | `23d4c5bb883dca0255b7c5a4b6719b9a5768857f116a6b60ef6b1a7dd6b46387` |
| `arm/worker-result.json` | `d5e0a812422fd9384e89a4eade9c7a94e3b716add5479c7e134355dbd23d9024` |
| `arm/bananloop-exploration.jsonl` | `6c82d8ccfe21feb0f75f15d12c00a9cc7c4c205f907d174fc7e85b79fa165708` |
| `arm/bananloop-optimization.stdout` | `7ddf0550bfcddf32095d25459c3b55dcbd7738e52a979f8766ffb364eaceac0a` |
| `arm/bananloop-optimization.stderr` | `713f06855fd61d1df09972c5de742d1a4d73070ee32e8dd96484dd2100fd9ece` |
| `arm/observed-usage.sqlite3` | `66fa0a3f9eb6975612a6eb5560dd634b0f80cec8a05aaad15b2144c34925940e` |
| Child campaign SQLite | `6f667359e4f110745601c848ede7874deb686196a4ffcb99b59a6592a0e5e5cc` |
| Parent published evaluator bundle | `ff393c5323970382194d18e0f9b145af47629e0bbf7d6ca8d8ef7cd29ffd6e73` |
