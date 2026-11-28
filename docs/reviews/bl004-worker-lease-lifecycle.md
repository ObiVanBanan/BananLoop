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
command. Trusted evaluator subprocesses and the optimizer's post-dispatch Git
candidate build also use the managed launcher while the lease guard is active.

`mark_dispatched` first validates the current fence, starts a detached
`bananloop.worker_reaper` process for that exact job/fence, and waits up to five
seconds for its DB-ready row and local readiness handshake before committing the
dispatch event. The reaper polls only that fence every 100 ms, runs targeted
expiry, records heartbeat/error state, and exits after the job becomes terminal or
the fence changes. If startup fails, `mark_dispatched` fails before the provider
boundary; a job that cannot obtain a ready supervisor is not dispatched.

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
- Reaper expiry is fenced by both job ID and lease generation. SQLite transaction
  serialization makes the result-vs-expiry race choose one terminal state; a stale
  reaper cannot expire a newer generation.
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

The detached reaper is itself a process, not a kernel or service-manager promise.
Startup failure prevents dispatch, but an external SIGKILL, host shutdown, or
service-manager cleanup of the reaper after startup can stop future polling; the
persisted RUNNING heartbeat exposes that loss but cannot restart itself. A
deployment that requires availability across reaper death or host shutdown must
run it under an external service manager/watchdog. No cleanup guarantee is made
while that supervisor is unavailable.

## Verification

Command:

```sh
uv run --locked pytest -o addopts='' \
  tests/integration/test_worker_lease_lifecycle.py \
  tests/test_worker_queue.py tests/test_process.py tests/test_capability_gateway.py \
  tests/test_trusted_evaluator.py tests/test_pi_adapter.py tests/test_optimization_lifecycle.py \
  tests/test_exploration_adapter.py tests/test_v2_optimization_runtime.py \
  tests/test_evaluator_verification.py tests/test_v2_research_runtime.py
```

Result: `177 passed in 39.90s` on Linux 7.2.9 with a writable delegated cgroup v2
scope. The multi-process hard-crash test verifies the marker advances after worker
SIGKILL and before expiry, then stops without any test-side `expire()` call; the
child PID is no longer running, the per-fence reaper exits as STOPPED, and the
ledger records reserved usage as UNKNOWN exactly once. Other tests verify startup
failure blocks dispatch, cleanup failure keeps the job DISPATCHED with usage
reserved, and a stale fence cannot expire a newer generation.

Command:

```sh
uv run --locked ruff check src/bananloop/process_cgroup.py src/bananloop/worker_queue.py \
  src/bananloop/process.py src/bananloop/agents/pi.py src/bananloop/exploration.py \
  src/bananloop/v2_optimization_runtime.py src/bananloop/evaluator_verification.py \
  src/bananloop/trusted_evaluator.py src/bananloop/worker_reaper.py \
  tests/integration/test_worker_lease_lifecycle.py tests/test_worker_queue.py \
  tests/test_trusted_evaluator.py tests/test_capability_gateway.py \
  tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py
git diff --check
```

Result: Ruff passed; `git diff --check` passed.
