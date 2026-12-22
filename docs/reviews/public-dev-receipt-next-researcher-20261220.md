# PUBLIC_DEV receipt → next Researcher restart E2E (2026-12-20)

## Result

Implemented a deterministic integrated fixture at `tests/test_public_dev_restart_e2e.py`. It creates parent and child campaigns pinned as `FULL_AUTO` and `time_only=True`, uses a DEV-only frozen evaluator protocol and a local deterministic evaluator runner, then creates the evaluator run and integration receipts through `TrustedEvaluatorAdapter` / `OptimizationAttemptCoordinator` and the durable worker queue. The Researcher source node is linked to the child receipt through the production `ResearchTree.record_evaluation` provenance validator.

The fixture closes and reopens the parent and child `GraphRepository` instances and recovers a fresh `DurableWorkerQueue`. It then invokes the normal `V2ResearchRuntime.run_one` path on the sibling Researcher node. The captured next Researcher input contains the persisted child campaign ID, integration receipt digest, baseline and candidate run receipt digests, PASS decision, and `quality` metric; it contains no validation or holdout references.

## Negative provenance checks

- A made-up integration receipt digest is rejected.
- The real receipt cannot be imported under a foreign child campaign ID.
- Corrupting the source Researcher portfolio bytes causes receipt revalidation to fail with a digest mismatch; the fixture restores those bytes after the check.
- Idempotent import after restart returns the original record and leaves the parent verified-evaluation row count unchanged at one.
- The child graph retains exactly one evaluator integration receipt after reopening.

## Verification

At repository HEAD `48cafba06d33101bb4b503827a0b184cc543ce06`, the exact test command passed twice:

```text
uv run --offline --extra test pytest tests/test_public_dev_restart_e2e.py -q --tb=short
1 passed
```

Also passed:

```text
uv run --offline --extra test ruff check tests/test_public_dev_restart_e2e.py
All checks passed!

git diff --check
```

This is a deterministic offline integration test with real durable evaluator receipts and controlled local evaluator execution. It does not claim a live provider/model run or a real benchmark deployment. The existing shared changes were preserved; this task added only the new test and this report.
