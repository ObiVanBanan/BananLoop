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

`mark_dispatched` first validates the current fence, starts a transient
`bananloop.worker_reaper` systemd user service for that exact job/fence, and waits
up to five seconds for its DB-ready row before committing the dispatch event.
The queue resolves and stores the registry path as an absolute path before any
database connection, and passes that same path to systemd. If readiness fails
before the durable dispatch boundary, it releases the pre-dispatch reservation
back to `READY`; an expired lease encountered before startup is also reconciled
without waiting for a reaper.
The service uses `Restart=on-failure`, so systemd restarts it after SIGKILL while
the user manager remains available. The reaper polls only that fence every 100 ms,
runs targeted expiry, records heartbeat/error state, and exits after the job
becomes terminal or the fence changes. If service startup or readiness fails,
`mark_dispatched` fails before the provider boundary; a job that cannot obtain a
ready supervisor is not dispatched. The transient unit sets
`StartLimitIntervalSec=0` locally and uses systemd's exponential restart backoff
from one to five seconds; no manager-wide settings change. This permits recovery
after arbitrarily many reaper process crashes without a busy loop or a second
watchdog. A reaper that cannot clean a scope stays alive with bounded exponential
backoff up to 30 seconds and stores a single capped error string instead of
emitting an unbounded error log.

## Policy and guarantees

- Before `mark_dispatched`, expiry proves dispatch absent: release the reservation
  and make the job retryable.
- After `mark_dispatched`, an absent verified receipt means `UNKNOWN`: do not retry
  automatically, retain unknown usage in the ledger, and allow reconciliation only
  with trusted provider evidence.
- On Linux with a running systemd user manager, writable delegated cgroup v2 scope,
  and `cgroup.kill`, managed subprocess trees are canceled when the lease expires,
  even after worker SIGKILL; systemd restarts a reaper killed after readiness, and
  the reaper confirms the cgroup is empty before writing `UNKNOWN`. A late result
  cannot commit after expiry.
- If an expired dispatched job still has a registered process scope, new dispatch
  boundaries are rejected until cleanup confirms isolation and the old job reaches
  terminal classification. A cleanup error preserves the scope and reservation;
  it cannot be counted as `UNKNOWN` until isolation is confirmed.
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

Reaper restart depends on a running systemd user manager (systemd 254 or newer for
`RestartSteps` and `RestartMaxDelaySec`) that can start transient services. Systems
without that manager or policy support fail closed before dispatch and return the
pre-dispatch lease to `READY`. Transient units are not enabled across host reboot;
host shutdown or loss of the entire user manager can leave persisted work awaiting
recovery; restoring the manager alone does not recreate its transient unit, so an
application/operator recovery action is required. A persistently crashing reaper
restarts at the configured five-second cap while the manager remains alive; a
stable cleanup failure preserves the registered scope and reservation and blocks
new dispatch until cleanup is confirmed. Process-tree cleanup also depends on
Linux cgroup v2 and a delegated writable subtree exposing `cgroup.kill` and
`cgroup.events`. Windows Job Objects and macOS process groups are not implemented
as equivalent backends; managed subprocess launch fails closed there while inside
a lease guard.
The cgroup guarantee applies to processes that remain in the registered subtree;
host-run workload code with permission to write to the parent cgroup hierarchy
could move itself out. Isolated Bubblewrap execution does not mount host `/sys`,
but deployments that run arbitrary plugins as the service user must also restrict
writable cgroupfs access.
Provider calls made directly in Python can still outlive lease expiry until their
transport returns, but they are classified `UNKNOWN` and are not automatically
repeated. Exactly-once remote effects still require provider idempotency or an
authoritative receipt.

The reaper is not itself a kernel-level guarantee. Recovery after its SIGKILL is
provided by the external systemd user service manager; host shutdown or loss of
that manager can stop polling, and the transient unit is not restored automatically
when the manager returns. If the manager is unavailable at dispatch time,
dispatch fails closed and the reservation is released. If it becomes unavailable
after dispatch, the persisted lease and heartbeat remain evidence but cannot
trigger recovery until an application/operator re-arms the unit. A persistent inability to
kill or inspect a cgroup intentionally leaves the job `DISPATCHED` and blocks later
dispatches rather than claiming isolation or recording `UNKNOWN` prematurely.

## Verification

Command:

```sh
uv run --locked --extra test pytest -o addopts='' \
  tests/integration/test_worker_lease_lifecycle.py \
  tests/test_worker_queue.py tests/test_process.py tests/test_capability_gateway.py \
  tests/test_trusted_evaluator.py tests/test_pi_adapter.py tests/test_optimization_lifecycle.py \
  tests/test_exploration_adapter.py tests/test_v2_optimization_runtime.py \
  tests/test_evaluator_verification.py tests/test_v2_research_runtime.py
```

Result: `181 passed in 76.91s` on Linux with systemd 261 user manager and writable
delegated cgroup v2 scopes. The focused lifecycle suite verifies normal expiry,
then sends SIGKILL to both the worker and systemd-managed reaper and observes systemd
restart the reaper and expire the lease without a test-side `expire()` call. It
forces six sequential reaper SIGKILL/restarts, observes the unit restart counter
and SQLite state, then observes natural expiry, cleanup, and one `UNKNOWN`
settlement without `reset-failed` or manual expiry. It starts a relative-path
registry from one working directory and dispatches after changing directories,
and verifies failed startup returns a pre-dispatch lease to `READY`. A persistent
invalid-scope fault retains scope/reservation, stores a capped diagnostic, and
blocks another dispatch. Race/fencing and late-result rejection are also covered.
After the final worker changes, the lifecycle file passed `10 passed in 36.89s`;
Ruff and `git diff --check` passed.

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
