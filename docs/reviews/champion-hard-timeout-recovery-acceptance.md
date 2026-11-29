# BL-052 Champion hard-timeout recovery acceptance

**Date:** 2026-11-28  
**Implementation base:** `2570886e95e99314e284a9907c815210746bfb71` (BL-051 worktree base).  
**Implementation commit:** `c8fae6d` (`Recover verified Champion after hard timeout`).  
**Scope:** external timeout recovery in the ARE launcher; no change to BL-050 deadline or budget policy.

## Contract and integration

`benchmarks/autonomous_v01/champion_recovery.py` reads the campaign database through a SQLite read-only URI and a read transaction. It checks SQLite integrity and campaign identity, then accepts either (a) the current pointer at revision zero, with no promotion history and an approved protocol source snapshot matching that pointer, or (b) the current revision in complete promotion history, linked to a digest-valid trusted Integration PASS receipt and digest-valid Core evidence. A missing pointer, incomplete history, damaged receipt/evidence, invalid database, or missing/corrupt Git snapshot raises an explicit recovery error; recovery never substitutes the baseline after such an error.

The external runner uses this lookup for all incomplete/hard-timeout child outcomes, including `DEADLINE_FINALIZED`, without relying on the child final report. It materializes the selected commit in a new sibling staging directory, verifies detached `HEAD`, and renames it into an unused destination. This path invokes neither a model nor an evaluator. Campaign completion reason remains in `status`; `result_status` separately reports `CHAMPION_RECOVERED` or `NO_IMPROVEMENT`.

## Acceptance criteria

| ID | Result | Evidence |
|---|---|---|
| AC-01 | PASS (deterministic integration) | Timeout recovery resolves the committed revision-1 pointer and materialized `HEAD` equals the SQLite Champion SHA. |
| AC-02 | PASS (deterministic integration) | Recovery checkout drops an untracked, unverified file from the stored snapshot worktree; returned project contains only the committed tree. |
| AC-03 | PASS (deterministic integration) | Parameterized candidate-creation and evaluator-verification interruption cases select the prior durable revision. |
| AC-04 | PASS (deterministic integration) | Recovery succeeds with no `reports/v2-optimization-<campaign>.json` file present. |
| AC-05 | PASS (offline path) | Recovery API performs only SQLite reads and Git commands; tested path has no model/evaluator dispatch or repeated candidate check. Live provider-call counters were not available. |
| AC-06 | PASS (deterministic integration) | Materialized detached `HEAD` equals the selected full commit SHA, committed content matches, and working tree is clean. |
| AC-07 | PASS (deterministic integration) | Tests reject missing pointer, missing snapshot, and promotion receipt with `FAIL`; failures do not fall back to baseline. |
| AC-08 | PASS (deterministic integration) | Revision-zero pointer matching the approved source and empty history returns that exact baseline with `NO_IMPROVEMENT`. |

## Commands and results

```text
uv sync --extra test
uv run pytest -q tests/test_champion_recovery.py 'tests/test_evaluator_verification.py::test_optimization_lifecycle_integrates_durable_evaluator_and_verification_queues' --tb=short
uv run ruff check benchmarks/autonomous_v01/champion_recovery.py benchmarks/autonomous_v01/runner.py tests/test_champion_recovery.py
git diff --check
```

Results: recovery integration tests passed (8 parametrized/test cases); BL-051 lifecycle regression passed (3 cases); Ruff reported `All checks passed!`; `git diff --check` passed. No full repository suite was run.

## Follow-up: outer launcher and available state (2026-11-28)

### Existing BL-051 state review

- The saved run `/home/sonik/bananloop-benchmark-env/runs/live-e2e-bl051-20261128/` is the no-fixture run described in the BL-051 report. Its child database is `state/are-07-bananloop_full/campaigns/c-a46400f27494b39de6bf20ded9ad97c9/campaign.sqlite3`; `PRAGMA quick_check` returned `ok`, campaign identity matched `c-a46400f27494b39de6bf20ded9ad97c9`, but `champion_state` contains zero rows, promotion history contains zero rows, and Integration receipts contain zero rows. The saved run report records `DEADLINE_NO_VERIFIED_CHAMPION`, zero Optimization model calls, no candidate iterations, and no Champion; this state cannot prove either a confirmed Champion or a baseline pointer.
- The fixture-assisted Titanic trace names Champion `e33c2ad784f5a1ceab51efbeb0abd8be5fb61ba6` and source `20847f29b4a0605412d6d91c7c84f8042727efc1`, but its `tmp_path` campaign database was not persisted. A read-only scan of campaign SQLite files under the benchmark runs and `/tmp` found no state pointer/history containing those SHAs, and the current repository cannot resolve the candidate commit with `git cat-file`; therefore that trace is not recoverable under the BL-052 SQLite+Git contract.
- Other archived benchmark campaign databases have Champion pointers, but the inspected BL-049 state uses an older Core evidence payload without the BL-051 metric fields. The BL-052 resolver rejects that evidence as corrupt, so those revisions are not accepted as BL-051-confirmed Champions.

### Runtime and controlled launcher checks

The production task descriptor directory is present at `/home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime`, including `shortest-valid-ci-l2-ece.json`; Harbor reports version `0.25.0`, and Docker Engine responds with server version `29.8.2`. This establishes available runtime components, not a saved verified campaign state.

The actual `launch_full_arm.launch_full_arm()` entry point was invoked with the saved BL-051 manifest, preflight, task checkout at source `dd8f8a60e5e7ebb805442ad270cbc0370f8a19c6`, the production runtime/state roots, and a controlled `ArmDeadline.start(0.001)`. The real outer launcher returned `TIMED_OUT_BEFORE_START`; recovery inspected the existing campaign DB and reported `RECOVERY_FAILED: Champion pointer is uninitialized`, returned `final_artifact: UNKNOWN`, and recorded cleanup as `CLEANED`. No worker started, so this check made no model/evaluator calls and confirms the real saved state fails closed rather than falling back to an unrecorded Git ref.

The new integration test `tests/test_autonomous_v01_full_arm_launch.py::test_real_external_launcher_watchdog_recovers_sqlite_champion_without_provider_calls` exercises the actual external launcher and watchdog with a controlled blocking child process. The watchdog killed the worker during its initial Git clone, before worker receipt, Harbor, model or evaluator dispatch; the parent launcher read the staged digest-valid Champion state, materialized the exact commit, and excluded the supplied unverified candidate artifact. This test uses a deterministic synthetic campaign DB because no compatible persisted production Champion database was available.

Follow-up implementation commit: `5f52f0a770a1ba47ac023f40a966cd446c14e24f`. Verification command:

```text
uv run pytest -o addopts= -q tests/test_autonomous_v01_full_arm_launch.py tests/test_champion_recovery.py --tb=short
uv run ruff check benchmarks/autonomous_v01/champion_recovery.py benchmarks/autonomous_v01/full_arm_launch.py benchmarks/autonomous_v01/runner.py tests/test_autonomous_v01_full_arm_launch.py tests/test_champion_recovery.py
git diff --check
```

Results: `18 passed in 8.51s`; Ruff reported `All checks passed!`; `git diff --check` passed.

## NOT_PROVEN

- A post-start hard timeout against a production arm with its own persisted BL-051-confirmed Champion remains `NOT_PROVEN`: the saved no-fixture campaign has no initialized pointer, and the earlier fixture-assisted campaign database/snapshot pair was not retained. The actual watchdog recovery test proves the outer-launcher path using deterministic durable evidence, but does not replace that missing production state.
- Live recovery with provider/evaluator counters from a production Harbor campaign remains `NOT_PROVEN`. The checks above did not dispatch a model or evaluator during recovery.

## BL-054 saved production DB recovery follow-up · 2026-11-29

The actual pivot-child DB in `bl054-timeonly-600s-sketched-newton-rerun4-20261129` contained an approved parent protocol plus a digest-bound child protocol handoff, while the recovery resolver searched for a child-owned approval. It also did not contain a cloned baseline commit in the private candidate snapshot store. The initial external recovery therefore failed closed; it did not fall back to an unproven ref.

Commit `26ec6ecf4a43148a569c1b272ee91a19107b2940` now validates the child spec hash, parent approval, protocol digest, allocation lineage and handoff digest before treating the parent-approved source as the baseline Champion. If the exact baseline is absent from the private snapshot store, it may materialize only from the source repository inside the arm artifact root, after revalidating the durable pointer and exact clean Git HEAD. A deterministic pivot-child test covers both bindings and baseline materialization.

The new read-only recovery check against the saved live DB returned `NO_IMPROVEMENT`, selected SHA `79152269d07656272bd4318dabd83307f04a6342`, and materialized a clean detached Git tree at that same SHA. It made no model or evaluator calls. This proves baseline recovery after the recorded early worker failure; it does **not** prove recovery after the campaign's common hard deadline because that run ended before deadline. The full acceptance matrix is in [time-only-e2e-acceptance.md](time-only-e2e-acceptance.md).

## BL-052 bounded production recovery follow-up · 2026-11-29

The fresh campaign in [time-only-e2e-acceptance.md](time-only-e2e-acceptance.md) ended before the common deadline after one public DEV evaluator dispatch timed out; the external launcher recovered the exact durable baseline Champion SHA as `VERIFIED_CHAMPION`, with a clean checkout and cleanup/quiescence evidence. This strengthens live recovery evidence for an early worker failure, but it does not exercise a hard timeout or deadline-triggered recovery. The card's production hard-timeout acceptance remains NOT_PROVEN.
