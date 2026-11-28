# BL-004 worker lease lifecycle

## Trace from the integrated code

`DurableWorkerQueue.claim` atomically fences a READY job, reserves its bounded
usage, and records `LEASED`. `mark_dispatched` is the durable boundary before a
provider/executor call. `complete` persists the output, receipt, usage settlement,
and `COMPLETED` state in one transaction, checking the worker fence and live lease.
The expiry reaper releases a pre-dispatch lease back to `READY`; after dispatch it
settles usage as unknown and moves the job to `UNKNOWN`. Runtime adapters already
refuse to dispatch jobs in `UNKNOWN`, and late completion cannot pass the current
state/fence check. A lost worker response therefore cannot be mistaken for success.

Before this change, expiry only changed SQLite state. It did not stop subprocesses
started inside the worker. The updated adapters scope executor dispatch under
`queue.process_guard`; `run_process` and the Pi RPC poller observe lease loss,
terminate the invocation process group with a graceful signal followed by a hard
kill if needed, and confirm that no live group member remains before returning.

## Policy and guarantees

- Before `mark_dispatched`, expiry proves dispatch absent: release the reservation
  and make the job retryable.
- After `mark_dispatched`, an absent verified receipt means `UNKNOWN`: do not retry
  automatically, retain unknown usage in the ledger, and allow reconciliation only
  with trusted provider evidence.
- Within a live BananLoop worker, managed subprocesses are canceled when their
  lease expires or fence is lost. A late result cannot commit after expiry.
- The database gives one durable terminal classification and one usage settlement
  per job. Idempotent result replay returns the existing result; conflicting writes
  are rejected.
- Exactly-once remote effects cannot be proved when a provider may have accepted a
  request but its response was lost. This implementation guarantees at-most-once
  automatic dispatch after the durable dispatch boundary, not exactly-once provider
  execution.

## Explicit limits

The process guard is cooperative: Python/provider I/O that does not poll
`process_control` cannot be interrupted until it returns. If the worker process
itself is killed abruptly, the kernel does not automatically kill every descendant
process. The reaper has no durable process-group/cgroup handle, so it can classify
the job as `UNKNOWN` but cannot prove that an arbitrary orphaned descendant stopped.
The real-process integration test proves cleanup for a live worker observing lease
expiry; it does not claim cleanup after the worker supervisor itself crashes. A
stronger crash guarantee requires an OS supervisor boundary (for example a
per-worker cgroup/job object) that survives the worker process.

## Verification

Command:

```sh
uv run --locked pytest -o addopts='' \
  tests/integration/test_worker_lease_lifecycle.py \
  tests/test_worker_queue.py tests/test_process.py tests/test_capability_gateway.py \
  tests/test_exploration_adapter.py tests/test_v2_optimization_runtime.py \
  tests/test_evaluator_verification.py tests/test_v2_research_runtime.py
```

Result: `132 passed in 19.40s`.

Command:

```sh
uv run --locked ruff check src/bananloop/worker_queue.py src/bananloop/process.py \
  src/bananloop/exploration.py src/bananloop/v2_optimization_runtime.py \
  src/bananloop/evaluator_verification.py tests/integration/test_worker_lease_lifecycle.py
git diff --check
```

Result: Ruff passed; `git diff --check` passed.
