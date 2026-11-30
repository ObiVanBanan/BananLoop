# BL-054 nonzero evaluator exit cleanup · 2026-11-30

## Finding

`_run_bounded_container` starts the Docker CLI with `start_new_session=True`, giving that invocation a private process group whose ID is the CLI PID. Before this fix, a nonzero CLI exit called `_stop_container` and returned `None` without verifying or stopping that process group. A deterministic local reproducer demonstrated the gap: a Python CLI process spawned a 60-second same-session child with stdout detached, wrote its PID, and exited 23; the helper returned `None` while `os.kill(child_pid, 0)` still succeeded. This used no Docker daemon, model, evaluator, or HOLDOUT.

## Fix and safety boundary

On nonzero CLI exit, the helper now attempts the named-container stop/removal and the private process-group stop independently. It returns the ordinary no-result failure only when both cleanup proofs succeed; otherwise it raises the existing fail-closed cleanup error. The cleanup uses only the dedicated process group created for this evaluator invocation, not process-name matching or broad process kills. The regression starts both a same-group child and an unrelated child in a separate session, verifies the same-group child is gone and the detached child survives, then kills the detached test child in `finally`.

The dispatched evaluator job remains non-scoring on this failure path: cleanup uncertainty raises the sanitized cleanup failure, is recorded as `UNKNOWN`, retains the unknown reservation, and cannot be replayed. No timeout, deadline, or evaluator budget was changed.

## Verification

```sh
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q tests/test_are_public_devkit.py tests/test_are_optimization_runner.py tests/test_v2_optimization_cli.py tests/test_worker_queue.py
.venv/bin/ruff check benchmarks/autoresearchexam/public_devkit.py benchmarks/autoresearchexam/optimization_runner.py src/bananloop/trusted_evaluator.py src/bananloop/v2_optimization_cli.py tests/test_are_public_devkit.py tests/test_are_optimization_runner.py tests/test_v2_optimization_cli.py
git diff --check
```

The first focused suite passed 72 tests and Ruff/diff-check passed. No live campaign was run.

## Successful-exit follow-up

Independent review record `792847c4235e493081c7a902dc45e1f6` confirmed the same leak remained on exit code zero. The success path now verifies/stops the same private process group before returning decoded evaluator output; if absence cannot be verified, it fails closed with the sanitized cleanup error, so no score is accepted and the dispatched job remains UNKNOWN. The added local subprocess regression confirms valid output is preserved, the same-session sleeper is gone, and a separate-session process survives; cleanup uncertainty still maps to UNKNOWN without replay. The follow-up changed no timeout or deadline value and used no live/model/evaluator/HOLDOUT route.

The follow-up focused suite passed 74 tests; Ruff and `git diff --check` passed.
