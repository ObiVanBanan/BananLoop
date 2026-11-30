# BL-054 reviewed Newton fixture live attempt (2026-11-30)

## Outcome

**INCONCLUSIVE / NOT_PASSED.** The reviewed checkout at exact source commit `bb18fa05c1ade82870c9f5a059beb796c382caaf` passed offline preflight with a freshly rebuilt Newton fixture; one bounded real-provider/public-DEV arm then produced five fully verified candidate comparisons and a durable, strictly improved Champion. The arm stopped approximately 178 seconds before its inherited deadline because the genuine optimizer returned invalid JSON on its sixth optimization response; that response's usage is UNKNOWN, it was not replayed, and no second arm was launched.

## Fixture and offline preflight

The reviewed source checkout was clean at the exact full SHA above. The fixture was rebuilt at a new path with `benchmarks.autoresearchexam.build_sketched_newton_fixture`, the pinned public ARE task source, the observed and validated public MCP contract, and the locally inspected pinned DEV image `bananloop-are-newton-public-dev:1.1.0` / `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`. The builder recorded `private_grader_accessed=false`; no Validation or HOLDOUT evaluation was run. A copied runtime descriptor under the new runtime root was updated to the new fixture path and digest; the old shared runtime descriptor was left untouched.

New fixture: `/home/sonik/bananloop-benchmark-env/runs/bl054-reviewed-fixture-bb18fa0-20261130/sketched-newton-fixture.json`, fixture digest `5eeebb4d92e38f5bca969f5833dd9c90bc3e7a87108af7017ea0280164526184`. The independently generated exact-HEAD preflight was `READY_NON_RPDI_DIAGNOSTIC`, blockers empty, manifest digest `284d7917231868cb1ec6a4ef4cfd69ef73b873bbd8cee783de181a6056246ace`, Codex CLI `0.172.0`, Harbor `0.25.0`. Its copied Newton descriptor pins the same fixture digest. Preflight capacity recorded 12 logical CPUs, 32,011 MB RAM, 22,624 MB available RAM, 907,577,794,560 bytes free disk, and one conservative arm slot; the arm's requested bounds are 8 CPUs and 14,336 MB RAM.

## Live command, timing, and blocker

Exactly one fresh campaign was run, on public DEV only, with explicit Newton task selection and no fixed candidate:

```sh
PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sketched-newton-cov-estimator --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-reviewed-fixture-bb18fa0-20261130/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-reviewed-600s-bb18fa0-20261130T0924Z --seconds 600 --approve-live
```

The launcher declared `REAL_PROVIDER_AND_PUBLIC_DEV`, `automatic_retry=false`, and fresh campaign `c-853bdea64f0e688a1c961c3730e88ade` (parent `c-e8ead0e89d9e7ea570033e0bab4518dd`). The shared absolute deadline was `2026-11-30T09:34:30.276313Z`; arm start was `09:24:30.276313Z`. The protocol timeout was 120 seconds, repeatability one, and the real independent verifier approved it. The last event was `V2_PROVIDER_CALL` for optimizer request `resp_05eeaf2197cc265c016b0d424f584087d2affdcd1e1203ebeb` at `09:31:13.477982Z`, status `COMPLETED_INVALID_OUTPUT`. The optimization CLI records `V2OptimizationError`: “optimizer received a completed provider response with invalid JSON; the failed job is terminal and will not be replayed.” This is a worker/model-output error, not a deadline event, evaluator timeout, or artificial resource reserve. No retry or repeat was made.

Process group absence was proven at `09:31:32.338435Z`; cleanup finished at `09:31:32.531313Z`, about 177.745 seconds before the deadline. Cleanup status is `CLEANED`, creator quiescence is `PROVEN`, there was no active compose mutation, and no matching container was found or required stopping/removal; a later read-only `docker ps -a` query for the run prefix was empty. These prove cleanup for early termination only, not deadline or deadline+5 behavior.

The arm recorded 13 observed model turns: Researcher 1, independent protocol verifier 1, optimizer role completed requests 5, Integration Verifier completed requests 5, plus the optimizer's invalid-JSON response. Known usage across receipts was 67,908 input and 6,597 output tokens; one optimizer request had unknown usage, so campaign usage is incomplete. No reliable monetary cost is present in receipts (`UNKNOWN`). The campaign DB has five candidate integrations with `PASS`, six evaluator run receipts including the shared baseline, and no unresolved evaluator job. Thus the unknown is optimizer output/usage, not an evaluator UNKNOWN. The Harbor bridge made zero public submissions. The six evaluator reservations are evidenced by the six durable baseline/candidate run receipts (one baseline plus five candidate runs); no unaccounted evaluator dispatch is indicated.

## Verified candidates and Champion

The real frozen DEV baseline scored `-1.0` (snapshot `1996fb3247d34fe0c8ad93c16f26fe42b8369b1d`). Five distinct model-authored candidate snapshots each received an Integration Verifier `PASS`:

| Candidate snapshot | DEV score | Integration receipt |
|---|---:|---|
| `ba065b63acca5094a47da739d62b949daabebc40` | `-0.2349129002941366` | `4aec3eb0501ce891b53c177e27f2eaea89c26aea3c9ed01da0d5f17db2cf72fd` |
| `d83af890e0e1e92f08fdae47252c7d130aa54eac` | `-0.382553842973175` | `3e09ebdcde75137ca0d24ce1edab92f7b083d6335a7df3138acc91ff0353412a` |
| `a652303c35653d650a6d2e97c99a6663d665c605` | `-0.2349129002941373` | `0f5186735564f153f3ae139b3cf5c7545e9e6b692fa71a64a57538821c994793` |
| `02fa163ebe135c47d52edca3784608a20f3208b1` | `-0.23491290029413778` | `387add7c4a440d18ad6c3450ce88cb04a6771b540b38bda88114c3a5849428de` |
| `b3b54bb0b2ad9a8136b444afd73d96ba1806683e` | `-0.23489231405364952` | `380c42bbf9f4e38c436e89722037a653e13ca1c53c3bb9c38e613050f7685c41` |

Champion revision 2 is `b3b54bb0b2ad9a8136b444afd73d96ba1806683e`, strictly better than baseline by `+0.7651076859463505` (`76.51076859463505%` relative improvement, MAXIMIZE). The recovered project's Git HEAD equals that full local snapshot commit, which `git cat-file` resolves as a commit. Captured `arm/final-artifacts/estimator.py` is 1,579 bytes, SHA-256 `66a4f4fac4c548b938d3639a87ee5db86dc5bde64455a16f980797fd5f98619f`; its bytes match the estimator file read from that exact Git commit. The returned project is the best durable Champion among completed verified work; because the campaign did not complete, no claim is made that it would remain best over all planned work.

## Acceptance criteria

| AC | Status | Evidence |
|---|---|---|
| 01 Full Exploration → Pivot → Optimization cycle | PARTIAL | Real Researcher, approved protocol, auto-pivot, Optimization, and five verified comparisons; sixth optimizer response was invalid JSON and stopped the campaign. |
| 02 Autonomous execution | PASS (observed scope) | Genuine autonomous Researcher/Optimizer actions and automatic pivot; no fixed candidate or manual selection. |
| 03 Shared inherited deadline | PASS | Parent and child inherited `2026-11-30T09:34:30.276313Z`. |
| 04 At least two fully verified candidates | PASS | Five distinct candidate snapshots have DEV evaluator receipts and Integration Verifier `PASS`. |
| 05 Strictly improved verified Champion | PASS (pre-failure scope) | Durable Champion revision 2 scores `-0.23489231405364952` versus baseline `-1.0`. |
| 06 Stop due to common hard deadline | NOT_PROVEN | Worker stopped on invalid JSON about 178 seconds before deadline. |
| 07 No research actions after deadline | NOT_PROVEN | Run never reached the deadline interval. |
| 08 No process/container at deadline+5s | NOT_PROVEN | Process group absent and cleanup completed before deadline; no deadline+5 observation. |
| 09 Returned project equals best confirmed Champion | PASS for completed evidence; campaign-wide best NOT_PROVEN | Recovered HEAD equals durable revision-2 Champion and archive bytes match its Git source. |
| 10 Cleanup/quiescence | PASS (early-stop scope) | Cleanup `CLEANED`, creator quiescence proven, no active compose mutation, and later read-only container query empty. |
| 11 Candidate, metric, verifier, and UNKNOWN history | PARTIAL | Five complete score/Integration Verifier receipts retained; final optimizer response is invalid JSON with UNKNOWN usage, not replayed. |
| 12 No model/evaluator calls after deadline | NOT_PROVEN | No post-deadline receipt exists, but the arm terminated before deadline. |

Overall BL-054 remains **INCONCLUSIVE / NOT_PASSED**, not 12/12. This attempt supplies five real verified candidates and exact Champion recovery evidence, but it does not establish natural deadline finalization, deadline+5 cleanup, or post-deadline fencing. The optimizer invalid-output trace is the concrete terminal blocker; do not retry that request or claim completed-campaign best selection.

## Evidence index

Evidence root: `/home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-reviewed-600s-bb18fa0-20261130T0924Z`.

| Artifact | SHA-256 |
|---|---|
| New fixture | `5eeebb4d92e38f5bca969f5833dd9c90bc3e7a87108af7017ea0280164526184` |
| Updated runtime descriptor | `0ea15867e632aa1a624d1ae5819dc0773352632fc8fdf3b590109a634962d5ba` |
| Offline preflight | `560dde9151e776d36c9fbcc6d9fd251378ea75b702dfd45cc6451ccb989f0e5e` |
| Live preflight | `20eb055e7d6d5d6d4e161741457c7c68161222d22d3eababc4c53a525d9a81c1` |
| Manifest | `284d7917231868cb1ec6a4ef4cfd69ef73b873bbd8cee783de181a6056246ace` |
| `live-e2e-report.json` | `6c98b1b440fa3db20bf54920dbb9f75dffc12a0a6d84661882735f0ac0044e76` |
| `arm/result.json` | `609fec37d5e6f54ea8cce58070a507ee989599d71e83328d11480c34491f3288` |
| `arm/worker-result.json` | `6fb358e7e2ea642c06a7e20a12b9c583c27ee811ba5b3fea24333e02ed5acd22` |
| Exploration JSONL | `a13a7b9c64ac7dc5478554df29af3ca4c6232108df141df56cde6584da0add64` |
| Optimization stdout | `4ab856adc8a03b63d35e04229bcfe5fb594ebad02e31783d25b89008b8ceda73` |
| Optimization stderr | `713f06855fd61d1df09972c5de742d1a4d73070ee32e8dd96484dd2100fd9ece` |
| Observed usage SQLite | `f01ab5b5441dae8961e3c325687a082ec787f5d711f3586d605e963891b27216` |
| Campaign SQLite | `efe2b3c44112678d8e8c6671586a45c37955eddb5e7f6c7e735fdf2e3fda80db` |
| Champion archive `estimator.py` | `66a4f4fac4c548b938d3639a87ee5db86dc5bde64455a16f980797fd5f98619f` |
