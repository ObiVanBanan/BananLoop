# BL-054 authority-fence live attempt (2026-11-30)

## Outcome

**NOT_PASSED / INCONCLUSIVE.** One bounded production-runtime DEV arm was run on exact source commit `bf47a507ff5fb9a59e95f35a5d366dedd5a69a7f`; genuine `gpt-6-luna` Researcher and independent protocol-verifier requests ran, and the verifier rejected the submitted protocol before Optimization or any evaluator dispatch. The campaign terminated about 9 minutes before its immutable deadline, so it does not demonstrate natural deadline finalization, Champion improvement/restoration, or post-deadline fencing; no retry or second live run was made.

## Preflight and invocation

The checkout was clean and `git cat-file -t bf47a507ff5fb9a59e95f35a5d366dedd5a69a7f` returned `commit`. Offline preflight was `READY_NON_RPDI_DIAGNOSTIC`, blockers empty, source SHA exact, manifest SHA256 `2f4a028eb5c011e7127bc12039f87e28ec9447908f114b42e0cd7ae4188d9a29`, Harbor `0.25.0`, Codex CLI `0.172.0`, and Docker evaluator image `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`. The task was `shortest-valid-ci-l2-ece`, public DEV only, fixture SHA256 `243fcda802333b9a5b4de2322757a538b9354373705c05d474f3d6dca5d424e2`. Preflight disclosed prior private-source exposure for three other catalog tasks and prohibited any blind/HOLDOUT claim; this one task arm did not contact HOLDOUT.

Exact launch command:

```sh
PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-continuation-preflight-adbfc93-20261130/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-600s-bf47a50-20261130T0906Z --seconds 600 --approve-live
```

The launcher reported mode `REAL_PROVIDER_AND_PUBLIC_DEV`, `automatic_retry=false`, and `Preflight passed; starting one real Full arm`. A fresh campaign ID was `c-2d597279ff59e2bc839eee23c4711d0d`; its immutable deadline record specifies 599 seconds from `2026-11-30T09:06:19.166951Z` to `2026-11-30T09:16:18.166951Z`. The worker process group was absent at `09:07:10.474199Z`; the launcher exited at that point, approximately 52 seconds after start and 9m07.7s before deadline. There was no deadline stop and no deadline+5 observation.

## Blocker, accounting, and cleanup

The real independent protocol verifier rejected the protocol proposal. Its recorded reason was that the requested 3600-second protocol timeout could not fit the 599-second campaign: the frozen DEV panel had 768 candidate subprocess calls, up to 1536 seconds of candidate-call time alone, before overhead. Its rationale explicitly disallowed shortening candidate-call limits or claiming a 300-second timeout safe. Therefore the safety rejection is a protocol feasibility decision, not a deadline-admission-fence failure; no Optimization candidate or evaluator call was admitted. This run did not establish an already-dispatched evaluator UNKNOWN, and no such job was replayed.

Two real model requests completed (Researcher and independent protocol verifier); usage was recorded as 50,800 input and 1,644 output tokens, with no unknown usage events. Monetary cost was not recorded by the receipts and remains UNKNOWN. Campaign database state counts show two completed jobs. The final artifact was captured by the worker, but is not a verified Champion and must not be treated as one. Cleanup reports `CLEANED`, `creator_quiescence=PROVEN`, process group absent, no active compose mutation, and Harbor inventory `KNOWN` with zero configs/projects; cleanup says no scoped container removal was needed. These are positive early-termination cleanup facts, not deadline+5 cleanup proof.

## Acceptance criteria

| AC | Status | Evidence |
|---|---|---|
| 01 Full Exploration → Pivot → Optimization cycle | NOT_PASSED | Exploration ran; verifier rejected protocol, so no pivot or Optimization. |
| 02 Autonomous execution | PARTIAL | Real autonomous Researcher and verifier ran; no candidate evaluation or promotion. |
| 03 Shared inherited deadline | PASS | Immutable campaign deadline record exists and pins 599 seconds; no child was created. |
| 04 At least two fully verified candidates | NOT_PASSED | No evaluator candidate was dispatched. |
| 05 Strictly improved verified Champion | NOT_PASSED | No evaluator evidence or Champion promotion. |
| 06 Natural hard-deadline stop/finalization | NOT_PROVEN | Launcher stopped about 9 minutes before deadline after protocol rejection. |
| 07 No research action after deadline | NOT_PROVEN | Run did not reach deadline; no post-deadline interval was observed. |
| 08 Process/container absence by deadline+5s | NOT_PROVEN | Process/cleanup completed early; no deadline+5 check occurred. |
| 09 Exact returned project equals best verified Champion | NOT_PASSED | No verified Champion was established or restored. |
| 10 Cleanup/quiescence | PASS (early-stop scope) | Cleanup `CLEANED`, creator quiescence proven, process group absent, no projects/configs or active compose mutation. |
| 11 Candidate/metric/verifier history and UNKNOWN accounting | PARTIAL | Full exploration and protocol-verifier evidence retained; no evaluator candidates or UNKNOWN jobs. |
| 12 Zero post-deadline model/evaluator calls | NOT_PROVEN | No call after deadline appears, but this run ended before the deadline. |

Overall acceptance is **NOT_PASSED / INCONCLUSIVE**, not a 12/12 pass. There is no evidence of a failure in the authority fence because the run ended before testing its deadline boundary; independent review should validate the code separately before another live attempt.

## Evidence index

Evidence root: `/home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-600s-bf47a50-20261130T0906Z`.

| Artifact | SHA-256 |
|---|---|
| `preflight.json` | `bcef217c963d6c50b9f252bf9534a313fcc07c26b05e588470809e9f68fd91ed` |
| `live-e2e-report.json` | `b0c717250182af39c8061a623ca0b6420bdc7924fcd008a264e042fcedca11ec` |
| `arm/result.json` | `1f1137954810c119dab714ddc95fcd7155ee03ac64663e2c7bae5a7755d0d2a6` |
| `arm/worker-result.json` | `27edad318d4942cdbdc1ffc739ae913a6cb4be0f63f4f047007209a621f1ffaa` |
| `arm/bananloop-exploration.jsonl` | `97ef95d72518b41986fc747608e92ef4cc9e22cdcadf144ebd4a1268458c154d` |
| `arm/observed-usage.sqlite3` | `9eb088e216ac60c7361b90177c91302f70790091161d3c10e57532825f2887c1` |
| Campaign SQLite | `9fcf6b9e7bae7185335fded6587b48dcc3f1393b083d4e4136644b52efc72d49` |

The exploration trace contains the full model/verifier request history and rejection rationale. No previous campaign report or outcome was modified.
