# BL-054 external deadline finalization

## Result ownership

The external `launch_full_arm` owns the authoritative arm result and writes `arm/result.json`. The worker's `worker-result.json` is evidence about worker execution, not a prerequisite for recording the shared-deadline outcome: the launcher recognizes a watchdog `TIMED_OUT`/`TIMED_OUT_BEFORE_START`, or a cooperative deadline receipt only once the inherited absolute deadline has elapsed. It then waits for creator quiescence, records cleanup separately, and resolves campaign state from the existing read-only Champion recovery path.

If cleanup is not confirmed, the launcher records `deadline_outcome=DEADLINE_REACHED`, preserves the original worker/result status and `usage_unknown`, reports `deadline_finalization=NOT_ATTEMPTED`, keeps `cleanup_status=UNKNOWN`, and does not select or export a candidate. After confirmed cleanup, the launcher calls `locate_campaign` and `resolve_champion`; it materializes only the exact full Git snapshot selected by the durable SQLite pointer, verifies its HEAD, and archives only that tree under `final-artifacts`. A revision-zero approved baseline is exported as `BASELINE`; a receipt-backed durable promotion is exported as `VERIFIED_CHAMPION`. Worker-produced files are preserved separately as `worker-final-artifacts` and cannot substitute for recovery.

On successful recovery the external result becomes `DEADLINE_FINALIZED` with `selection_policy=BEST_DURABLE_VERIFIED_CHAMPION_OR_BASELINE`, `selection_source=EXTERNAL_LAUNCHER_SQLITE_RECOVERY`, and an exact `selected_snapshot_id`. `worker_result_status`, `usage_unknown`, the worker receipt, and cleanup status remain separately observable. A real UNKNOWN remains UNKNOWN; malformed or corrupt campaign state yields `DEADLINE_RECOVERY_FAILED` and no selected snapshot or final artifact. No model, evaluator, or research work is started after the deadline. There is no fixed 90s or 115s pre-deadline runtime stop.

The previous production arm remains historically incomplete: its saved report still says `INTERRUPTED_UNKNOWN`, `campaign_completed=false`, and `selected_best_verified=false`. This code does not rewrite that immutable evidence or turn it into a live acceptance pass.

## Deterministic checks

The launcher tests cover cooperative deadline completion and watchdog hard-kill, the exact-before-deadline non-finalization boundary, selection of an earlier durable Champion over an unverified worker artifact, approved-baseline fallback, cleanup failure without selection, and corrupt-state fail-closed behavior. The end-to-end diagnostic test reads the new launcher-owned selection fields and still requires the independent acceptance checks to pass.

Passed command:

```sh
uv run pytest -q tests/test_autonomous_v01_full_arm_launch.py tests/test_autonomous_v01_arm_watchdog.py tests/test_autonomous_v01_harbor_cleanup.py tests/test_live_e2e_diagnostic.py tests/test_champion_recovery.py
```

Result: 56 passed. `uv run ruff check benchmarks/autonomous_v01/full_arm_launch.py benchmarks/autonomous_v01/live_e2e.py tests/test_autonomous_v01_full_arm_launch.py tests/test_live_e2e_diagnostic.py` and `git diff --check` also passed. No production run, provider call, evaluator call, or source campaign DB modification was performed.

## One bounded production-run plan (not launched)

Use one fresh unique 600-second public-DEV arm under the existing bounded authorization after the separate review gate. The previous 600-second run already exercised Exploration, Pivot, Optimization, ten DEV-scored candidates, and receipt-backed Champion promotion; the remaining failure was terminalization after worker deadline interruption, which this launcher path now handles. Keep the same production runtime and provider/evaluator path, one shared absolute parent/child deadline, no replay of old UNKNOWN jobs, no HOLDOUT access, and no injected model or verifier decisions.

Archive the preflight and manifest digests, source and runtime SHAs, command, campaign ID, UTC/epoch deadline, every real evaluation/integration receipt, candidate metrics, provider usage and cost, worker/watchdog receipt, Docker stop timestamps, cleanup status, SQLite recovery diagnostics, selected Git snapshot SHA, exported-file hashes, and the final outer launcher record. Verify Exploration → Pivot → Optimization, at least two fully verified candidates, at least one receipt-backed strict improvement, no model/evaluator/research dispatch after the deadline, no campaign process or container by deadline+5s, and exact equality among selected snapshot ID, recovered Git HEAD, and archived output. Treat cleanup failure, true UNKNOWN usage/jobs, corrupt state, or absent improvement as separate visible statuses; any unmet acceptance criterion remains NOT_PROVEN. The 600-second duration is the bounded arm budget, not a fixed early stopping threshold; the evaluator timeout remains bounded by the actual remaining deadline and the existing cleanup reserve.
