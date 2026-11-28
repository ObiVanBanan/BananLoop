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

## NOT_PROVEN

- Live short-deadline E2E with production model/evaluator components was not run in this worktree. No live run artifacts or runtime authorization were supplied here; deterministic integration fixtures do not establish live acceptance.
- Whole-launcher hard-kill timing and provider/evaluator call counters under a production Harbor process remain `NOT_PROVEN`.

The test evidence proves the recovery component's input/output contract; it does not claim live E2E acceptance.
