# BL-004 reaper lock and deadline outcome trace

This is a read-only follow-up to
[`bl004-public-newton-delegated-scope-live-20261201.md`](bl004-public-newton-delegated-scope-live-20261201.md).
No additional live run was started.

## Reaper failure and restart

For optimizer job `opt-f8b3d38cb8c90f476b495862e4a22bc543677605`, fence 1:

1. Registry events show `JOB_DISPATCHED` at `2026-12-01T05:08:26.469593Z`.
2. The optimizer's `JOB_COMPLETED` committed at `05:08:47.570612Z`, with a
   verified output receipt and one unit of usage settled.
3. The reaper row for PID 434252 was marked `FAILED` at
   `05:08:47.624644Z`, with only
   `OperationalError: database is locked` retained as `last_error`.
4. The user journal shows service `bananloop-lease-e26ad85fa4da1ea3cb33e705`
   exited status 1 at local `10:08:47`, then systemd scheduled restart counter
   1 at `10:08:48` and started it again.
5. The restarted process exited status 2 (`INVALIDARGUMENT`) at `10:08:49`.
   In `worker_reaper.run`, return 2 means the persisted job was already
   terminal or the fence no longer matched. `RestartPreventExitStatus=2`
   prevents another restart. The restart found the already-completed job and
   correctly did not resume lease polling or any work dispatch.

The error was recorded 54 ms after the completion event, and the same job has
exactly one dispatch and one completion at fence 1. This strongly indicates a
transient SQLite writer-contention race during terminal completion/heartbeat
handling. The service journal records lifecycle only; `worker_reaper.run`
catches the exception and stores its type/message without a traceback, so this
evidence cannot identify the precise failing SQL statement. The final row
remains `FAILED` for the first reaper PID; it is historical process status, not
an active failed supervisor.

## Safety state and fix decision

Final registry state was 23 unique job IDs/enqueue keys, all fence 1: 22
completed after one dispatch each, plus one cancellation before dispatch
(`EVALUATOR_REFUSED_BEFORE_DISPATCH`). There were zero READY, LEASED, or
DISPATCHED jobs, zero UNKNOWN jobs, zero unknown usage, and zero rows in
`worker_process_scopes`. No completed job was replayed. The failed reaper's job
completed normally; the systemd restart was observed; all other reaper rows
were `STOPPED`; and the run's deadline cleanup reported `CLEANED`.

No code fix is justified by this evidence alone: the event was transient,
systemd performed its configured restart, the restarted reaper recognized the
terminal fence, and there is no unresolved lease or process scope. A future
change could improve diagnostics by preserving the original exception site,
but it should first reproduce a meaningful failure rather than mask lock
errors or change queue/reaper classification. No test was added or run because
no implementation change was made.

## Why `full` is `NOT_PASSED`

The exact two failed `full_checks` are `worker_completed=false` and
`harbor_completed=false`. At the inherited deadline the launcher result was
`DEADLINE_FINALIZED`, not `COMPLETED`, and the BananLoop bridge was
`DEADLINE_DRAINING`, not `ALL_NODES_COMPLETE`; Harbor itself had completed its
trial. Every other full check passed, including verified DEV comparison,
verified Champion archive, clean-up, and no UNKNOWN jobs/usage. The deadline
scenario deliberately excludes the two normal-completion checks and adds
deadline finalization plus recovered-best verification, so it correctly
passed. This is the intended distinction between a bounded deadline recovery
and a completed full campaign, not evidence that the lease/reaper safety path
failed. The natural integration FAIL remains review evidence, but it does not
make those two booleans false.

Evidence sources: run report
`/home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/live/live-e2e-report.json`;
registry
`/home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/live/state/are-08-bananloop_full/campaign-registry.sqlite3`;
systemd user journal for `2026-12-01 10:08:25`–`10:08:52` local time.
