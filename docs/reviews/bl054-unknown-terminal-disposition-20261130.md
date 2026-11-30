# BL-054 evaluator UNKNOWN terminal disposition

## Change

After a public evaluator job has dispatched and timed out, the queue keeps the
job in `UNKNOWN` and retains its unknown reservation. The lifecycle only accepts
this recovery path when the typed timeout includes verified container absence,
verified evaluator process group absence, and a read-only candidate mount. A
timeout with incomplete cleanup evidence stays fail-closed and cannot schedule
another candidate.

The registry DB now has an additive `evaluator_candidate_dispositions` table.
It stores an append-only, digest-checked trace of the UNKNOWN job, dispatch and
timeout events, full reservation rows, cleanup receipt, verified Champion
snapshot/revision, follow-up command/payload, and the shared deadline. Existing
`worker_jobs` and budget rows are not rewritten; no verifier FAIL or evaluator
result is fabricated. The job result API remains empty for the UNKNOWN job,
late completion is rejected by its existing fence, and exact same-job replay is
not scheduled.

The scheduler skips only candidate node IDs with a verified terminal
disposition. A new optimization node gets a fresh identity and is sourced from
the current verified Champion. The disposition is committed first; graph
creation uses the stored command ID and payload, so restart repairs a missing
graph mutation idempotently. Repair and new scheduling are deadline-gated. On
deadline, no repair or dispatch occurs; the existing deadline path chooses the
best SQLite verified Champion. The report exposes the terminal UNKNOWN attempt
separately from campaign stop and cleanup status.
If the evaluator returns UNKNOWN at the deadline, the runtime appends a
terminal non-scoring event with its cleanup and reservation trace, records no
follow-up, and stops with the deadline status. A missing inherited deadline is
reported explicitly and is never relabeled as deadline reached.

## Compatibility and migration

This is an additive registry-side schema change; graph schema v5, its status
enum, and the verifier `READY -> FAILED` evidence invariant remain unchanged.
Queue initialization creates the table and append-only triggers with
`CREATE ... IF NOT EXISTS`; no user-version change or existing row rewrite is
needed. Existing UNKNOWN rows are not auto-disposed: without the exact typed
timeout and verified cleanup receipt, they remain indeterminate and the
scheduler fails closed. Champion revision must be positive, and its full Git
object must be present in the campaign snapshot store before follow-up creation.

The graph DB and queue registry are separate SQLite databases, so cross-DB
atomicity is not claimed. Recovery is instead a durable two-step protocol:
record disposition and complete follow-up intent in the registry, then issue
the deterministic graph command. A crash between these commits is repairable
before the deadline. The immutable campaign deadline is registered separately
in both authorities; `GraphRepository.mutate` checks it inside the same
`BEGIN IMMEDIATE` transaction that adds graph nodes, and `DurableWorkerQueue`
checks it inside claim and dispatch transactions. A deadline-crossing graph
mutation therefore rolls back, while a dispatch denied after lease acquisition
is still provably pre-dispatch and its reservation is released by cancellation.
A corrupt digest, stale job trace, changed reservation,
missing Champion object, or expired deadline prevents repair and further
dispatch. The old graph node remains as historical graph state but is filtered
from scheduling only after its matching disposition validates.

## Verification

Deterministic tests cover UNKNOWN disposition idempotency, unchanged UNKNOWN
budget usage, no result or late completion, crash/restart graph command replay,
the deadline boundary, append-only receipt protection, and corrupt receipt
rejection. A deadline terminal event is idempotent and excludes its candidate
from future scheduler plans. The focused lifecycle, queue, and Optimization runtime tests pass;
Ruff passes for changed Python files. No live provider, evaluator, or Harbor
campaign was run. A separate independent review is still required before any
new live run.
