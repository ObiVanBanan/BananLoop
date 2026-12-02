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

The execution entrypoints call `CampaignRegistry.worker_queue(recover=True)` as
their application startup recovery point. The default `worker_queue()` API
remains unchanged for read-only and inspection callers. Startup recovery
releases expired `LEASED` reservations (dispatch is provably absent), then checks
remaining fenced `LEASED`/`DISPATCHED` rows against deterministic systemd unit
names and re-arms missing units before returning the queue to the runtime. The
recorded reaper PID is diagnostic only and is never used to signal a process.
An unavailable manager or failed readiness handshake prevents queue
initialization and preserves dispatched work and its reservation. Recovery is
driven by the next application startup; it is not an independent daemon or a
recovery deadline.

## Lease state machine

This contract describes durable job state independently of the process
supervisor. systemd and cgroup v2 provide one implementation of expiry and
local-process isolation; they do not define which state transitions are valid.

| Current state | Event and guard | Next state | Usage / retry effect |
| --- | --- | --- | --- |
| `READY` | Claim wins the transaction; increment fence and reserve usage | `LEASED` | Reservation held; no external dispatch yet |
| `LEASED` | Lease expires, or supervisor cannot become ready before dispatch, after registered local scopes are confirmed empty | `READY` | Release reservation; dispatch is known absent, so retry is safe |
| `LEASED` | Durable dispatch boundary commits after supervisor readiness | `DISPATCHED` | Reservation marked dispatched; external effect may now exist |
| `LEASED` | Owner cancels before dispatch, after registered local scopes are confirmed empty | `CANCELLED` | Release reservation; no retry |
| `DISPATCHED` | Verified result and receipt commit under live campaign/job/fence | `COMPLETED` | Settle measured usage once |
| `DISPATCHED` | Lease expires or cancellation arrives without a verified receipt, after registered local scopes are confirmed empty | `UNKNOWN` | Settle reserved usage as unknown once; never automatically retry |
| `UNKNOWN` | Trusted receipt reconciliation for the same campaign/job/fence | `COMPLETED` | Replace unknown settlement with receipt-backed usage; no new dispatch |
| `COMPLETED`, `CANCELLED` | Any late completion, expiry, or retry request | unchanged | Terminal classification is immutable |

`UNKNOWN` is terminal for scheduling. Reconciliation updates accounting/result
evidence only; it does not transition back to `READY` or invoke the provider.
Where cleanup of a registered local process scope cannot be confirmed, an
expired or cancelled `LEASED` job remains `LEASED` with its reservation held,
and a dispatched job remains `DISPATCHED` with its reservation held. This
prevents a crashed pre-dispatch worker's subprocess from running concurrently
with a reclaimed fence. Direct Python/provider I/O has no local scope to kill;
a lost response remains uncertain and is not retried.

The durable fencing identity is `(registry database, campaign_id, job_id,
fence)`. `job_id` is unique in the project registry and `campaign_id` is
immutable. Execution adapters pass their expected campaign to claim, dispatch,
process guard, completion, and failure cancellation; those parameters are
optional at the queue API boundary for compatibility, where omission binds the
operation to the immutable campaign stored with that unique job ID. State
changing SQL compares campaign/job with the observed fence and expected state
(and owner/lease deadline where applicable). The fence is the generation.
Result replay is accepted only for the same fence and result digests. Late
results cannot overwrite a terminal row. Worker failure handlers carry their
claimed fence when cancelling, so a stale worker cannot cancel a newer lease.

Application recovery is idempotent: it expires persisted expired rows through
the same fenced state transition, skips an already active deterministic unit,
and starts a missing unit only for a persisted current `LEASED`/`DISPATCHED`
generation. Cleanup reads only registered scope rows for that job/fence and the
scope validator requires the persisted named scope to be a direct child of the
validated service delegated cgroup v2 root; the detached reaper inherits that
root from the service that launched it. Arbitrary paths elsewhere on a cgroup2
mount are rejected. No PID scan or PID-only signal discovers or kills workload
processes.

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
- Reaper expiry is fenced by campaign ID, job ID, and lease generation. SQLite
  transaction serialization makes the result-vs-expiry race choose one terminal
  state; a stale reaper cannot expire a newer generation.
- Exactly-once remote effects cannot be proved when a provider may have accepted a
  request but its response was lost. This implementation guarantees at-most-once
  automatic dispatch after the durable dispatch boundary, not exactly-once provider
  execution.

## Explicit limits

Reaper restart depends on a running systemd user manager (systemd 254 or newer for
`RestartSteps` and `RestartMaxDelaySec`) that can start transient services. Systems
without that manager or policy support fail closed before dispatch and return the
pre-dispatch lease to `READY`. Transient units are not enabled across host reboot.
After host reboot or loss of the entire user manager, work awaits the next normal
application startup that can connect to the restored user manager. There is no
recovery while the application is stopped and no maximum recovery delay is
promised; merely restoring the user manager does not recreate the unit. An
operator may restart/resume the normal campaign application after confirming the
user manager is available; its queue factory performs the re-arm before runtime
scheduling. A persistently crashing reaper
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
trigger recovery until an application startup re-arms the unit. A persistent
inability to kill or inspect a cgroup intentionally leaves the job `DISPATCHED`
and blocks later dispatches rather than claiming isolation or recording `UNKNOWN`
prematurely.

The repository has Windows-specific CLI examples and process termination code,
but they do not establish Windows support for v2 durable worker leases. The
existing `process_guard` requires a process scope, while the cgroup backend
returns no scope off Linux; lease supervision also requires a systemd user
manager. Those paths therefore fail closed for lease-scoped execution today.
This change does not add or claim Windows Job Object support. If Windows v2
worker dispatch is a product requirement, it needs a separately implemented and
tested supervisor backend and an explicit platform acceptance decision.

## Operator recovery

After a reboot or user-manager outage, confirm the user systemd manager is running
and delegated cgroup v2 controls are available, then restart/resume the normal
BananLoop campaign execution entrypoint for the existing campaign.
`run_v2_explore` and `run_v2_optimize` open the queue with recovery enabled, which
re-arms missing per-fence transient services before runtime scheduling. Read-only
queue consumers do not start or alter lease supervisors.
Verify queue state and usage afterward: expired pre-dispatch work returns to
`READY`; dispatched work becomes `UNKNOWN` only after local scope cleanup is
confirmed, and remains non-retryable without trusted receipt reconciliation. If
queue initialization reports supervisor failure, preserve the registry and
resolve the manager/cgroup issue before retrying startup. This procedure does
not change manager-wide systemd settings.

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

The startup-recovery integration case stops only its test-owned transient unit,
reopens the production `CampaignRegistry.worker_queue()` factory, and verifies a
new reaper start for the same persisted fence while the lease remains
`DISPATCHED` and its reservation remains held. The test then waits for natural
expiry and verifies one `UNKNOWN` event, unknown usage, and rejection of a retry.
This models a lost transient unit after the manager returns; it does not
kill/restart the user manager or prove recovery without a subsequent application
startup.

Final worker verification on this worktree:

```sh
uv run --locked --extra test pytest -o addopts='' \
  tests/integration/test_worker_lease_lifecycle.py tests/test_worker_queue.py \
  tests/test_exploration_adapter.py tests/test_v2_optimization_runtime.py \
  tests/test_trusted_evaluator.py tests/test_evaluator_verification.py \
  tests/test_optimization_lifecycle.py tests/test_v2_research_runtime.py \
  tests/test_capability_gateway.py -q
uv run --locked ruff check src/bananloop/registry.py src/bananloop/v2_campaign_cli.py \
  src/bananloop/v2_optimization_cli.py src/bananloop/worker_queue.py \
  src/bananloop/worker_reaper.py src/bananloop/exploration.py \
  src/bananloop/v2_optimization_runtime.py src/bananloop/trusted_evaluator.py \
  src/bananloop/evaluator_verification.py tests/integration/test_worker_lease_lifecycle.py \
  tests/test_worker_queue.py
git diff --check
```

Result: `166 passed in 79.66s`; Ruff and `git diff --check` passed on Linux with a live
systemd user manager. The test suite does not restart the shared user manager or
the host.

## Decisions for independent review

- The implementable recovery guarantee is: after an execution entrypoint starts
  again and can connect to the systemd user manager, it re-arms missing lease
  units before scheduling. There is no reaper or maximum recovery delay while
  the application or manager is down. If BL-004 requires cleanup at lease expiry
  even while both are down, this change does not satisfy that criterion; options
  are an independently supervised persistent service, an external durable task
  service, or an explicit acceptance of deferred recovery with operator action.
- The repository documents Windows workflows generally, but the existing v2
  lease path already requires a systemd user service and a process scope. The
  managed process-scope backend is Linux cgroup v2; Windows Job Objects are not
  implemented, and Windows behavior was not exercised in this Linux integration
  run. Decide whether Windows v2 worker dispatch is required. If it is, a
  platform backend and real Windows lifecycle acceptance are needed; this work
  must not be read as approving a product-wide Windows exclusion.
- The systemd host contract depends on capabilities (including the restart
  properties available in systemd 254+) and delegated cgroup v2 controls. The
  tested environment proves one Linux/systemd configuration, not a general
  deployment matrix. A deployment owner must confirm the target host class and
  whether next-application-start recovery is an acceptable availability policy.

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
