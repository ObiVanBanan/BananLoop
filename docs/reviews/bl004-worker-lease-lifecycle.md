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
`queue.process_guard`; each dispatch gets a durable, per-fence cgroup v2 scope.
The reaper uses `cgroup.kill` and waits for `cgroup.events` to report `populated 0`
before committing `UNKNOWN`. `run_process` and the Pi RPC adapter launch through a
gate: the child cannot execute its command until it is attached to that cgroup and
the cgroup path is committed to SQLite. A worker crash therefore leaves a durable
kill handle, and launch failure before registration cannot start the requested
command.

## Policy and guarantees

- Before `mark_dispatched`, expiry proves dispatch absent: release the reservation
  and make the job retryable.
- After `mark_dispatched`, an absent verified receipt means `UNKNOWN`: do not retry
  automatically, retain unknown usage in the ledger, and allow reconciliation only
  with trusted provider evidence.
- On Linux with a writable delegated cgroup v2 scope and `cgroup.kill`, managed
  subprocess trees are canceled when the lease expires, even after worker SIGKILL;
  the reaper confirms the cgroup is empty before writing `UNKNOWN`. A late result
  cannot commit after expiry.
- On hosts without that OS boundary, lease-scoped `run_process`/Pi launches fail
  closed before executing the command. Non-process Python/provider I/O is not
  killable by this mechanism and remains `UNKNOWN` if it has no verified receipt.
- The database gives one durable terminal classification and one usage settlement
  per job. Idempotent result replay returns the existing result; conflicting writes
  are rejected.
- Exactly-once remote effects cannot be proved when a provider may have accepted a
  request but its response was lost. This implementation guarantees at-most-once
  automatic dispatch after the durable dispatch boundary, not exactly-once provider
  execution.

## Explicit limits

The crash-surviving process-tree guarantee depends on Linux cgroup v2 and a
delegated writable cgroup subtree exposing `cgroup.kill` and `cgroup.events`.
Windows Job Objects and macOS process groups are not implemented as equivalent
backends; managed subprocess launch fails closed there while inside a lease guard.
The cgroup guarantee applies to processes that remain in the registered subtree;
host-run workload code with permission to write to the parent cgroup hierarchy
could move itself out. Isolated Bubblewrap execution does not mount host `/sys`,
but deployments that run arbitrary plugins as the service user must also restrict
writable cgroupfs access.
Provider calls made directly in Python can still outlive lease expiry until their
transport returns, but they are classified `UNKNOWN` and are not automatically
repeated. Exactly-once remote effects still require provider idempotency or an
authoritative receipt.

## Verification

Command:

```sh
uv run --locked pytest -o addopts='' \
  tests/integration/test_worker_lease_lifecycle.py \
  tests/test_worker_queue.py tests/test_process.py tests/test_capability_gateway.py \
  tests/test_pi_adapter.py \
  tests/test_exploration_adapter.py tests/test_v2_optimization_runtime.py \
  tests/test_evaluator_verification.py tests/test_v2_research_runtime.py
```

Result: `148 passed in 19.98s` on Linux 7.2.9 with a writable delegated cgroup v2
scope. The hard-crash test verifies the marker advances after worker SIGKILL but
before expiry reaping, then stops after `expire()` kills the persisted cgroup;
the child PID is no longer running and the ledger records the reserved usage as
UNKNOWN exactly once. A separate negative test injects cgroup cleanup failure and
confirms the reaper leaves the job DISPATCHED and usage reserved until it can prove
the process scope is empty.

Command:

```sh
uv run --locked ruff check src/bananloop/process_cgroup.py src/bananloop/worker_queue.py \
  src/bananloop/process.py src/bananloop/agents/pi.py src/bananloop/exploration.py \
  src/bananloop/v2_optimization_runtime.py src/bananloop/evaluator_verification.py \
  tests/integration/test_worker_lease_lifecycle.py
git diff --check
```

Result: Ruff passed; `git diff --check` passed.
