# BL-054 bounded live run with local HTTP invocation evidence · 2026-11-30

**Outcome: NOT PASSED.** One bounded, genuine public DEV campaign ran on the exact reviewed source and fixture, made real model/evaluator/verifier calls, and stopped early after a post-dispatch evaluator failure. It recovered a verified, strictly improved Champion and cleaned up before the inherited deadline, but did not demonstrate natural deadline termination or complete candidate history; no replay or second campaign was attempted.

## Source, fixture, and command

- Reviewed source and exact runtime candidate SHA: `f330f8fd215cb34ad9ac06343d7494423368167e`.
- Campaign manifest SHA-256: `42c307d7ced3a4e133024b0cb8e2bc837356f5501e04d1dd87d852b983b21971`.
- Selection file SHA-256: `41663d2270a5cff5ef101dca2aedfc2a88097361d7263b1715a31570571026ac`.
- Preflight file SHA-256: `0f65ee49e108d4f6abfd47a72ba65790f746ad9740e09aa186f7203a76d4cada`.
- Fixture: `/home/sonik/bananloop-benchmark-env/runs/bl054-reviewed-fixture-bb18fa0-20261130/sketched-newton-fixture.json`, SHA-256 `5eeebb4d92e38f5bca969f5833dd9c90bc3e7a87108af7017ea0280164526184`.
- Pinned public Newton DEV image: `bananloop-are-newton-public-dev:1.1.0`, ID `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`.
- Selection was `REAL_PROVIDER_AND_PUBLIC_DEV`, `gpt-6-luna`, `automatic_retry=false`; no HOLDOUT or mock substitutions.
- Fresh preflight returned `READY_NON_RPDI_DIAGNOSTIC`, blockers empty, generated `2026-11-30T14:58:50.228874Z`. It explicitly excludes any blind/independent holdout claim because some other catalogue tasks have disclosed private-source exposure; this run used only Newton public DEV.
- Parent campaign: `c-e215d5440781e6b5e236d09ded8b572f`; child: `c-6765ac7ec752ec231365ceab404bbbcd`.
- Shared deadline: `2026-11-30T15:08:50.611865Z` (epoch `1796051330.611865`).
- Exact run command:

```sh
PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sketched-newton-cov-estimator --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-reviewed-fixture-bb18fa0-20261130/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl054-local-http-invocation-f330f8f-20261130T1459Z/live --seconds 600 --approve-live
```

An initial no-call setup attempt used an incorrect runtime-root path and was stopped by preflight before any model/evaluator call. The command above is the single actual campaign; it used the reviewed fixture runtime.

## Results and failure cause

The parent performed two real provider HTTP invocations (researcher and independent verifier). The child recorded 17 `V2_LOCAL_HTTP_REQUEST_INVOKED`, 17 `V2_PROVIDER_DISPATCH_ADMITTED`, and 17 completed `V2_PROVIDER_CALL` events, with dispatch IDs correlated: 9 optimizer calls and 8 integration-verifier calls. Integration verifier decisions were 7 PASS and 1 FAIL. There were 28 completed queue jobs and one `UNKNOWN` evaluator job (`eval-56324aceff80d5353eb070aab9cc8e7a`), which became UNKNOWN at `15:08:25.779723Z`; its dispatched execution was not replayed. The durable reservation/UNKNOWN remains intact.

The worker ended `OPTIMIZATION_FAILED` with `deadline_reached=false`; the launcher did not finalize `DEADLINE_REACHED`. The last candidate's evaluator was dispatched at `15:08:19.567332Z` with about 31.04 seconds remaining. The production evaluator path reserves 25 seconds for cleanup and floors the remainder to whole seconds, leaving about six seconds for execution. The failure is recorded as `TrustedEvaluatorError` at `benchmarks.autoresearchexam.public_devkit:_run_bounded_container:141`; the report intentionally withholds details. The UNKNOWN at `15:08:25.779723Z` is consistent with this short bounded execution timeout. The exact internal evaluator exception/duration is not available in the preserved diagnostic, so this is a code-and-timing-supported cause, not a claim about missing logs.

Despite terminal evaluator failure, SQLite held verified Champion revision 4, snapshot `b3da7e65a43b9381b1340927295b64d65ed916bf`. The campaign report's durable comparison verified same DEV protocol/task, baseline `task_score=-1.0`, Champion `-0.1935540706056458`, directional improvement `+0.8064459293943542` (+80.6445929%). Recovery source is `DURABLE_PRE_FAILURE_CHAMPION`; archive `arm/final-artifacts/estimator.py` matches recovered Newton estimator SHA-256 `d7b140e4eaafeb36bc3f0a153c0247fff4a3ed5e73fb476af9e3f452d49e33b6`. This is a verified improvement even though the overall run failed.

All 19 returned model requests have settled usage: total 78,318 input + 10,681 output = 88,999 tokens; Optimization contributed 24,678 input + 9,293 output over 17 model turns; Exploration contributed 53,640 input + 1,388 output over 2 turns. Provider cost was not available. The evaluator UNKNOWN is separately retained; this token sum does not represent evaluator resource cost.

## Stop, cleanup, and post-deadline evidence

The evaluator became UNKNOWN at `15:08:25.779723Z`, roughly 24 seconds before the deadline. Cleanup started `15:08:45.520404Z` and completed `15:08:45.717148Z`, about 4.895 seconds before deadline. It reports `CLEANED`, `creator_quiescence=PROVEN`, complete Harbor inventory, and no discovered/stopped/removed campaign resources (`found=[]`, `stopped=[]`, `removed=[]`). Thus this run exited on evaluator failure and performed cleanup before deadline; it did **not** follow the natural deadline termination path.

SQLite contains 19 local HTTP invocation timestamps, with the latest at `15:07:59.043050Z`, about 51.57 seconds before deadline. All are before deadline. Both campaign processes were quiescent and the cleanup inventory was empty before deadline, so there is no campaign process left that could start a later local invocation. This supports zero post-deadline calls under the accepted local guarded-HTTP-invocation operational boundary. It does not prove remote provider receipt or processing time, nor atomicity against a scheduler pause between the local boundary and provider transport. There is no post-deadline call evidenced; the campaign itself did not remain alive until the deadline.

Primary artifact digests:

- `live-e2e-report.json`: `9b1402f3fdbfe809d0ad55b2e065dac39c37bc3f912e489162b83850978ceacb`.
- `arm/result.json`: `0b01694a4aade378c4ab724a426fbbc878b01789fe4c804a82919ea947d20d14`.
- `arm/worker-result.json`: `42a0250c655d2b78f069c26704820d8b3a086f576acdc3026f0c9602073607bb`.

## Acceptance criteria

| AC | Result | Evidence and limit |
|---|---|---|
| AC-01 Full Exploration → Pivot → Optimization cycle | PARTIAL | Real Exploration, automatic pivot, and child Optimization occurred; the full scenario did not complete because the evaluator failed before deadline. |
| AC-02 Autonomous operation | PASS | One unattended actual campaign after launch; no manual intervention or retry. |
| AC-03 Shared inherited deadline | PASS | Parent and child were bound to epoch `1796051330.611865`; equality is recorded in the run state. |
| AC-04 Iterative verification | PASS | Seven distinct integration decisions are PASS; eight candidates reached verifier decisions (one FAIL). |
| AC-05 Strictly improved Champion | PASS | Matched DEV baseline `-1.0` and verified Champion `-0.1935540706056458`, delta `+0.8064459293943542`; durable receipt comparison. |
| AC-06 Natural deadline termination | NOT_PROVEN | Worker terminal status is `OPTIMIZATION_FAILED`, `deadline_reached=false`; launcher `launcher_deadline_finalized=false`. It exited before the 600s deadline. |
| AC-07 No post-deadline research admission | PASS, local durable scope | All available research/job events precede deadline; the process was quiescent before deadline. The run did not observe a natural deadline transition. |
| AC-08 Process/container stop by deadline +5s | PASS, earlier cleanup | Cleanup reports creator quiescence and empty process/resource inventory roughly 4.895s before deadline; therefore nothing remained to stop at deadline +5. No resource-removal lag was measured because inventory was already empty. |
| AC-09 Final project equals verified Champion | PASS | Recovered snapshot `b3da7e65a43b9381b1340927295b64d65ed916bf`; archive and recovered estimator SHA-256 match. |
| AC-10 Docker resource cleanup | PASS | `CLEANED`, inventory known and complete, no resources found/removed. Cleanup was on early failure, not deadline. |
| AC-11 Complete candidate history | PARTIAL | 7 PASS + 1 FAIL integration decisions and 28 completed jobs are preserved, but one evaluator job is UNKNOWN, so not every candidate result/usage is complete. |
| AC-12 Zero calls after deadline | PASS at local invocation boundary | All 19 `V2_LOCAL_HTTP_REQUEST_INVOKED` events precede deadline; last was `15:07:59.043050Z`; process quiescence/empty cleanup happened before deadline. Remote provider receipt/processing is not observable. |

Overall is **NOT PASSED**: AC-01 and AC-11 remain partial and AC-06 is not proven. This one bounded campaign is complete; do not retry the UNKNOWN or infer a natural deadline path from early cleanup.

## Root-cause verification addendum

The partial/not-proven statuses are directly supported by this campaign's artifacts, not inherited from another run. Exploration and the parent→child pivot are recorded (`exploration_status=BENCHMARK_AUTO_CHILD_CREATED`); the child performed nine optimizer calls and reached eight integration-verifier decisions (seven PASS, one FAIL). The ninth candidate's evaluator did not produce a terminal score/receipt, so this proves the Optimization phase was entered and iterated but does not prove a completed Exploration→Pivot→Optimization cycle (AC-01 remains PARTIAL). Likewise, the queue has 28 `COMPLETED` jobs plus `eval-56324aceff80d5353eb070aab9cc8e7a` in `UNKNOWN`; it is not complete history for every candidate/result (AC-11 remains PARTIAL). The provider usage aggregate is complete for the 19 returned model requests; that does not settle the evaluator's unknown execution/resource accounting.

The early stop is explicit: the evaluator job changed to UNKNOWN at `15:08:25.779723Z`, while the shared deadline was `15:08:50.611865Z`. The child CLI report is `RUN_FAILED`, type `TrustedEvaluatorError`, safe failure site `benchmarks.autoresearchexam.public_devkit:_run_bounded_container:141`, `automatic_replay=false`, and details withheld. Source line 141 raises `PublicDevkitTimeoutError` when the bounded container execution expires. The evaluator runner's pre-dispatch guard allows dispatch when integer remaining time is greater than 25 seconds, then passes `remaining - 25` as the container budget. At the recorded dispatch time `15:08:19.567332Z`, 31.044533 seconds remained, so the effective timeout was six seconds; UNKNOWN followed 6.212391 seconds later. The existing deterministic regression in `tests/test_are_optimization_runner.py` exercises exactly the 31-second boundary, asserts the evaluator receives six seconds, and asserts the dispatched failure stays UNKNOWN with unknown reservation accounting. These facts support timeout as the triggering event. They do **not** establish the cleanup receipt's precise missing/invalid field: the broad `TrustedEvaluatorError` and withheld detail do not preserve it. The later ARM cleanup at `15:08:45Z` is campaign/Harbor cleanup and cannot substitute for the evaluator's per-timeout cleanup receipt.

There was no hard-deadline termination: worker result says `deadline_reached=false`, top-level optimization status is `OPTIMIZATION_FAILED`, `termination_reason=null`, `launcher_deadline_finalized=false`; the worker process group was already absent at `15:08:45.519251Z` and ARM cleanup completed at `15:08:45.717148Z`, both before deadline. Therefore AC-06 is correctly NOT_PROVEN. The stop was an early fail-closed evaluator error with recovery/cleanup, not a watchdog or deadline path. This outcome does not justify replaying the UNKNOWN or continuing research from its uncertain evaluator outcome.

No runtime change is justified by this trace: code and an existing focused regression reproduce the six-second timeout boundary and preserve UNKNOWN/no-replay semantics. Smallest next step before any further live authorization is to retain a sanitized evaluator timeout/cleanup subcategory in the durable run report (verified timeout cleanup vs unverified cleanup) so the next failure can distinguish those outcomes without exposing exception text or changing behavior. Any such observability change should be independently reviewed before live use. Until then, report the precise cleanup subcause as NOT_PROVEN; keep this campaign NOT PASSED and do not combine it with other campaign evidence to claim 12/12.
