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

The focused suite passed 72 tests and Ruff/diff-check passed. No live campaign was run; the fix is pending independent review.
