# BL-054 human-approved live DEV acceptance

**Outcome: NOT PASSED.** One bounded genuine production DEV campaign ran on the reviewed source and fixture. It reached the inherited 600-second deadline, recovered the best verified Champion, and cleaned up; however, an evaluator attempt ended `UNKNOWN` and one optimizer request remained `DISPATCHED`, so the campaign cannot establish complete evaluation/history or a finished full cycle. No retry or second live run was made.

## Identity and command

- Source HEAD and `candidate_source_sha`: `3c1bbdf887acb61324427b2b17b30592f0c235e0`.
- Campaign manifest SHA-256: `f5f5136886815e247b32e146da831279a207849206b355911a230d78ea7e1eea`.
- Fresh bound preflight: `READY`, blockers empty; preflight file SHA-256 `8df0489b6b2430e09273248675c7bef1d76716beb997366374fc3693733959aa`.
- Reviewed fixture: `/home/sonik/bananloop-benchmark-env/runs/bl054-reviewed-fixture-bb18fa0-20261130/sketched-newton-fixture.json`, SHA-256 `5eeebb4d92e38f5bca969f5833dd9c90bc3e7a87108af7017ea0280164526184`.
- Pinned DEV image: `bananloop-are-newton-public-dev:1.1.0`, image ID `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`.
- Protocol used the feasible Newton settings (`timeout_seconds=120`, `repeatability_runs=1`); real `gpt-6-luna` provider and public ARE DEV evaluator. Selection was `REAL_PROVIDER_AND_PUBLIC_DEV`; `automatic_retry=false`; validation/HOLDOUT excluded.
- Exact command:

```sh
PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sketched-newton-cov-estimator --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-reviewed-fixture-bb18fa0-20261130/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl054-human-policy-continued-600s-3c1bbdf-20261130T134123Z/live --seconds 600 --approve-live
```

Run root: `/home/sonik/bananloop-benchmark-env/runs/bl054-human-policy-continued-600s-3c1bbdf-20261130T134123Z/live`. Parent campaign `c-3146e6cb5814ddef4f4d15a8e0907f10`; child `c-46f76547a3194c0941cb428148441db2`. The shared hard deadline was `2026-11-30T13:52:06.381786Z` (epoch `1796046726.381786`). Launcher finalized `DEADLINE_REACHED` with `WATCHDOG_HARD_STOP`; worker return code `-9` and status `TIMED_OUT`.

## Evidence and resources

- Live report SHA-256: `fd184c9f5a7e176838387776fc48d7152fd8957a85ae6a7e9d7e689159d31551`.
- Launcher result SHA-256: `125a75e2c2b352e263d74cccf547fd3ed44e252828ec6c70ea6b3ec484645add`.
- Run manifest SHA-256: `50af7c85e1521538f5be5edbb32bb12c4d23468fe5bdca13428bccdae1dc9290`.
- The report records 17 completed real provider receipts: researcher 1, independent verifier 1, optimizer 8, integration verifier 7. Summed settled usage from those receipts is 75,347 input + 8,733 output = 84,080 tokens. Provider cost was not available. The unresolved optimizer dispatch has no completed receipt, so this sum does not represent all possibly incurred usage.
- Seven candidates received independent integration `PASS`. Champion revision 3 / snapshot `47ed4865ca9a53f8aebee0da24c58918fc9a9bae` was recovered from SQLite and materialized as the final artifact. Archive entry `estimator.py`, 1,172 bytes, SHA-256 `6829aaca1adcf44c2b2d40d7bcc1d7094ec5eff8fb847e25231c534f3bf32a6f`; the report says artifact hashes match and source is `VERIFIED_CHAMPION`. SQLite Champion metric is `task_score=-0.22152150492194145`. The report's comparison field is empty because the hard-killed worker did not write its final optimization report; separate read-only verification of the baseline and Champion receipts and their digest-named private result blobs establishes baseline `-1.0`, Champion `-0.22152150492194145`, directional improvement `+0.7784784950780586` (`+77.8478495%`). Thus AC-05 is PASS on durable data even though the original automated comparison field was missing; see [forensic analysis](bl054-live-evidence-root-cause-20261130.md).
- At finalization the durable queue had 25 `COMPLETED`, one `UNKNOWN`, and one `DISPATCHED` job. The evaluator job `eval-8000d187d2859988fff564f2585b3279` became `UNKNOWN` at `13:51:39.910940Z`; optimizer job `opt-6f88935d50a0b3b43f126ebdbc4ec62900d248bb` was dispatched at `13:51:42.413328Z` and has no terminal provider receipt. Both are pre-deadline. UNKNOWN accounting was retained; neither job was replayed. No evidence establishes whether the last optimizer provider request completed remotely.
- Process group 403348 was absent at `13:52:06.458446Z`, 0.077s after deadline. Containers were confirmed stopped at `13:52:07.451412Z` and `13:52:10.409242Z` (+1.070s and +4.027s). Cleanup reported `CLEANED`, creator quiescence `PROVEN`, and removed the two containers, network and volume. Cleanup finalization was `13:52:11.713713Z` (+5.332s); the process/container stop condition was met before +5s, while full cleanup bookkeeping/removal completion was later than +5s. The final Docker inventory was empty for the campaign prefix.
- No post-deadline durable graph/job admission or evaluator job dispatch is present: the child graph last changed at `13:51:41.483201Z`, and all 27 registry jobs / 108 worker events precede the deadline. However, AC-12's external model-call claim is NOT_PROVEN because the pre-deadline optimizer worker job has no provider dispatch-start receipt; `V2_PROVIDER_CALL` is recorded after completed responses only. The campaign report has `terminal_launcher=true`, `launcher_deadline_finalized=true`, `cleanup_verified=true`, `verified_champion_archived=true`, but `no_unknown_jobs_or_usage=false`, `dev_comparison_verified=false` (automated comparison extraction omitted; AC-05 independently proven above), `harbor_completed=false`, and `worker_completed=false`.

## Acceptance criteria

| AC | Result | Evidence |
|---|---|---|
| AC-01 Full cycle | PARTIAL | Exploration, auto-pivot and optimization occurred; deadline interrupted the full scenario. |
| AC-02 Autonomous operation | PASS | One unattended launcher run; no operator intervention after launch is recorded. |
| AC-03 Inherited deadline | PASS | Parent/child campaign used shared epoch `1796046726.381786`; finalizer records deadline reached. |
| AC-04 Iterative verification | PASS | Seven distinct candidates have integration PASS receipts. |
| AC-05 Champion improvement | PASS | Same-protocol durable DEV result blobs: baseline snapshot `42ab2c2d4c6605094fb7c48dd48d6a95bc8c68a1` score `-1.0`; verified Champion score `-0.22152150492194145`; maximize-direction delta `+0.7784784950780586`. |
| AC-06 Deadline termination | PASS | Inherited deadline `13:52:06.381786Z`; launcher says `DEADLINE_REACHED` / `WATCHDOG_HARD_STOP`; process group absent at `13:52:06.458446Z` (+0.077s). |
| AC-07 No new post-deadline research | PASS for durable admissions | Child graph last event at `13:51:41.483201Z`; registry's 27 jobs and 108 worker events are all pre-deadline. The in-flight optimizer job was dispatched before deadline. |
| AC-08 Stop within +5s | PASS | Worker group absent +0.077s; containers confirmed stopped at +1.070s and +4.027s. |
| AC-09 Final project is verified Champion | PASS | SQLite snapshot recovered; materialized HEAD/snapshot match; archived entry hash verified. |
| AC-10 Docker cleanup | PASS | Cleanup returned `CLEANED` at `13:52:11.713713Z` (+5.332s), after removal of two containers, network and volume and an empty final inventory; this criterion has no +5s cutoff. |
| AC-11 Complete history | PARTIAL | 17 completed receipts and seven verifier decisions retained, but one evaluator UNKNOWN and one optimizer DISPATCHED job remain unresolved. |
| AC-12 No calls after deadline | NOT_PROVEN for this historical campaign | No evaluator job was dispatched post-deadline, but the optimizer worker job dispatched at `13:51:42.413424Z` has no provider dispatch-start receipt and was killed at deadline; its remote call start cannot be placed relative to the deadline. Provider receipts are written after response, so the last completed receipt at `13:51:37.516517Z` cannot prove the missing interval. A later instrumentation change is documented in [AC-12 dispatch observability follow-up](bl054-ac12-dispatch-observability-20261130.md); it cannot retroactively establish this run's call start. |

Overall acceptance remains **NOT PASSED** because the deadline interrupted the cycle with unresolved work. The special continuation path for a completed invalid optimizer JSON response was not exercised: all eight optimizer receipts in this run are `COMPLETED`; the last optimizer worker job is indeterminate. Human authorization of that policy is therefore recorded, but this run is not evidence that the branch executed correctly in production.

## Offline checks and limitation

The exact-HEAD offline preflight and candidate-bound preflight passed before launch. This was one bounded 600s genuine DEV campaign; no HOLDOUT, mock evaluator/provider, replay, or blind retry was used. The result is a factual deadline/cleanup/Champion recovery proof with the above explicit gaps, not a successful 12/12 acceptance.
