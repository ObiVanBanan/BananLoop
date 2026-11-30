# BL-054 Newton DEV deadline drain

**Result: NOT PASSED.** The 600-second campaign reached its original deadline and retained all five completed candidates. The launcher failed to confirm Docker cleanup and withheld final Champion export.

Source `5c4c362f2c189ae83fa17e059cea88a5d8d1c551` on `codex/live-e2e-bl049-diagnostics`. Reviewed local changes passed 127 focused tests. Live used genuine GPT-6 Luna medium responses, the production launcher and public Newton DEV only. Preflight passed with a rebuilt fixture (`7be31a07c0c68b12e9a9113246aea55221343806c6db43ee431e3487f00a1e13`) and image ID `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`. No automatic retry.

```sh
run_dir=/home/sonik/bananloop-benchmark-env/runs/bl054-5c4c362-ka6QRx
PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run \
  --case full --task sketched-newton-cov-estimator --model gpt-6-luna \
  --reasoning medium --runtime-root "$run_dir/runtime" \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out "$run_dir/live" --seconds 600 --approve-live
```

Parent `c-d61379a33d1d13bcc2e319c81c2245ee` recorded `PIVOT_CHILD_ACTIVE` at 16:33:23.830809 UTC. Child `c-e4c76ea241668eadd154c1d00368a987` recorded `CAMPAIGN_CREATED_FROM_PIVOT` and bound deadline 16:42:14.849437 UTC, matching the launcher. The child recorded 2 Integration PASS and 3 FAIL. Its durable Champion `57b803369d8160c4b17f6373707ed279347b7360` scored −0.382543549874726.

| Criterion | Result | Evidence |
|---|---|---|
| AC-01 full cycle | PARTIAL | Exploration, automatic Pivot and Optimization with five terminal Verifier decisions are present. Launcher output is `INTERRUPTED_UNKNOWN` and has no final project. |
| AC-06 shared deadline | PASS | Last evaluator job was cancelled at 16:40:23.725753 UTC with zero `JOB_DISPATCHED` events. Worker remained in the deadline wait. Launcher recorded `DEADLINE_REACHED` via `WATCHDOG_HARD_STOP`, with worker group absent at 16:42:14.938005 UTC (about +0.089 s). |
| AC-11 completed history | PASS | Read-only SQLite reconciliation by candidate node, candidate Git SHA and receipt digest verified 5/5 completed candidates. Each retained Git checkout resolves to its recorded SHA and has a linked DEV receipt, hash-matched result blob, numeric metric and matching Verifier decision. The sixth snapshot remained READY with a pre-dispatch cancellation and is listed separately. |

AC-08 failed: one scoped container was still running beyond the +5 s bound. AC-09 and AC-10 are not satisfied by the automatic launcher: it withheld recovery as `CLEANUP_NOT_CONFIRMED` and did not remove all resources. The worker queue contained 19 COMPLETED and 1 CANCELLED, with no unresolved jobs. The launcher's interrupted-worker usage summary remained unknown. Local HTTP invocation events ended at 16:40:01.536214 UTC, before the deadline.

The cleanup loop kills, inspects and removes each container before moving to the next. The first container was confirmed stopped at +4.499 s and removed. The second exceeded the shared stop window. The remaining container, network and volume were subsequently removed manually after verifying their exact Compose labels. That remediation does not change the timed acceptance result. The concrete next change is to submit all scoped stop operations before any resource removal, then verify each container against the same +5 s cutoff. Test the two-container case where a slow first stop or removal currently delays the second, while preserving fail-closed behavior when a stop cannot be verified.

Local evidence resides under the run directory in the command above:

- `candidate-archive-check.json` SHA-256 `6ba0a0eb373d47835560365239358dab5e3d1f858e3943063c57929ec2dd5b42`
- `live/arm/result.json` SHA-256 `8dd724a83c9e0c777df866d020a1a3800db980ec44ed24775dc7261a57f5b2f6`
- `live/live-e2e-report.json` SHA-256 `222eb8e0dc81a8d94e038df912be516a890a5d27e1855f8b64683d408dabd878`
