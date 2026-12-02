# BL-054 cooperative deadline drain live evidence

**Result: 12/12 live acceptance criteria PASS for this campaign; BL-054 Definition of Done is not declared complete by this report.** One genuine, bounded 600-second public Newton DEV Full campaign ran on the coordinator-cleared reviewed source `75af3b3c0f095573027870773a02ffa06caedbbf`. It reached Exploration → automatic Pivot → Optimization, produced six scored candidate evaluations and Integration Verifier decisions (five PASS, one FAIL), and finalized the best verified Champion. The launcher reported `DEADLINE_FINALIZED`; no candidate, usage, or verifier decision was assigned to the later canceled candidate.

## Authorization and reproducibility

- Reviewed source SHA: `75af3b3c0f095573027870773a02ffa06caedbbf`, clean at launch; review record `.ai-review/records/ff1ccb622ac64aafafd493c80001c23f.json` had no technical or independent findings, and the coordinator explicitly cleared this SHA for one campaign.
- Branch: `codex/live-e2e-bl049-diagnostics`; no branch or implementation changes were made for the campaign.
- Exact command:

  ```sh
  env -u OPENAI_API_KEY PYTHONPATH=src .venv/bin/python -m benchmarks.autonomous_v01.live_e2e run \
    --case full --task sketched-newton-cov-estimator --model gpt-6-luna \
    --reasoning medium \
    --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-5c4c362-ka6QRx/runtime \
    --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
    --out /home/sonik/bananloop-benchmark-env/runs/bl054-deadline-drain-75af3b3-20261130T181648Z/live \
    --seconds 600 --approve-live
  ```

- Preflight passed against the current reviewed checkout. The existing runtime fixture was rebuilt from the pinned public Newton contract; the campaign fixture digest is `c3bef892791afb9f79aae4c45a9e7316eeeec88895b37d5c8471e9349145ecad`. The reviewed DEV image was `bananloop-are-newton-public-dev:1.1.0`, ID `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`; the contract digest in the prepared runtime config is `4e2559fa007be603adb87eff6749c1301b2e4900e2f7859f84377ec8c94835bb`. Only public DEV was enabled; validation/HOLDOUT was excluded, and the Harbor bridge recorded zero public submissions.
- Campaign manifest SHA-256: `5008375abd44c9bfbbcae9033b838f1174c433ae9f75697486e212a9c7f54dcd`; manifest identity `625dac43284e7eaa96a2b87332dc31e147265c417f2ccc86a24087fe08db0366`. The child campaign spec hash is `58ef5bcd539fe6c50e33be0711302b659540409b207f9a8da071cb9589b77dd5`.
- Absolute shared deadline: `2026-11-30T18:27:04.967645Z` (epoch `1796063224.967645`). Parent and child provider events carry this same deadline; the child admission record matches it exactly. The campaign spec recorded a 592-second budget; the shared absolute epoch remained the launch deadline throughout the parent and child execution.

## Deadline, lifecycle, and cleanup evidence

At `2026-11-30T18:25:16.564083Z`, the optimization report recorded `EVALUATOR_REFUSED_BEFORE_DISPATCH` with reason `INSUFFICIENT_TIME_FOR_APPROVED_DEV_WINDOW_AND_CLEANUP`. This is the deadline fence, not a resource/call limit. The child returned `DEADLINE_DRAINING`; the outer launcher retained the original absolute deadline and waited out the remaining interval before returning `DEADLINE_FINALIZED` with `deadline_outcome=DEADLINE_REACHED` and `deadline_stop_source=COOPERATIVE_DEADLINE_DRAIN`.

The worker process group was absent at `18:25:45.088781Z`, and Harbor cleanup completed at `18:25:45.310798Z`, respectively 79.878864 and 79.656847 seconds before the shared deadline. The receipt proves creator quiescence and reports cleanup `CLEANED`; no scoped containers were found during the final cleanup inventory. A post-run Docker inventory had no resources with the campaign Compose project label (`bl-b687a7420d3358a6b0eebfbb98`): no containers, volumes, or networks remained. The process group and containers were therefore already absent before deadline+5.

Across parent and child SQLite event streams there were 15 `V2_LOCAL_HTTP_REQUEST_INVOKED` events; the latest was `18:25:00.825015Z`. The latest `V2_PROVIDER_CALL` was `18:25:15.400937Z`. Both counts after the shared deadline are zero. This establishes AC-12 at the adopted local HTTP invocation boundary; it does not claim provider-side receipt or processing timestamps.

## Candidate and usage reconciliation

Read-only reconciliation of the child campaign SQLite checkpoint found six DEV candidate-run receipts, six Integration Verifier receipts, and a separate baseline receipt. All six completed candidates have a numeric DEV metric and terminal Integration decision, including the FAIL. Each candidate snapshot ID resolves to the retained Git checkout `HEAD`; all seven retained candidate checkouts, including the pending one, were clean and their `estimator.py` content hashes were recorded below. Five candidates have PASS decisions; the best verified Champion strictly improves the baseline. The seventh candidate snapshot `c0ea17545333fa9f9974443d902ea8e2434a3dec` remained READY; its evaluator job was canceled before dispatch and it has no score or verifier decision. The launcher reports 22 completed jobs, one canceled job, no unresolved jobs, no UNKNOWN job, and no UNKNOWN usage.

| Candidate snapshot = Git revision | DEV `task_score` (maximize) | `estimator.py` SHA-256 | Integration | Integration receipt digest |
|---|---:|---|---|---|
| `c59602eaf0116025ac133a5fcb2433816295d0d3` | -4.48951997363864 | `fa6408faa8d8d4b60c65c65086b7fab0c0cfa5b1d59cda1c1fdddcc3a9037e30` | FAIL | `ed4bd1764bd3a2fa4dae38dc3f3c0212f5dda8780b14b3b844e5a5d9d5237449` |
| `e5aa6b9a42d063e65c53762780ce478c3c85076e` | -0.22152150487921426 | `4230bf1738b00312391da6f95c028e0c4c10de449ef57f2decec213c119f3d35` | PASS | `e2b4e03c7dd098023c444897ab7379ac2cdcb2b45cd8190d086648bb7ac25925` |
| `f276d16ba958ae8d7096059aee23034ab737446f` | -0.382710637799113 | `a8eed2bf0c73467007020bfa3e6f330f25e4be1a4f297c4d48ca68c468906c7e` | PASS | `2fd73abe0df37222016a6317ce3e38c43fbb566b2fb174d1225c7a750bba4528` |
| `95e1ae650be6152b2880797e5af65af7f501118c` | -0.38923924967545265 | `1dcd89afc9df4a38fd8d51f7ca3e630320b1e4d6dfed9aad6fc5abfa398e186f` | PASS | `acf26d3384e94d9b8a9264ff7ab36f9fb93ebb41079d721a50120c54d6f7ea06` |
| `b2bbee42e96076a1091f80d0ce8190a1039c578e` | -0.38924331927737854 | `2b9a252463ebcdfca8c313a049d0bf9e327ec49d1e3df81a2b33a602c9bedebc` | PASS | `d687937b9658964a274af24f1f6227ad9d093072df2ae6295e38ecd81876d4f8` |
| `94a13e6cd7088a4da14a345b8e352d6e4e621c91` | -0.38924331927737854 | `870bc1104b128b502eadc49d03f8f8fb159e9979b6f778ec0a6bbada4cb368a2` | PASS | `1a61bf1b24611c2b1ce0ccbe2c037af363db2de0687d992ca8c6b89ea427081c` |
| `c0ea17545333fa9f9974443d902ea8e2434a3dec` | **no score** | `7136e9699b0a52718f623b1b38e95798b50cd768e505d79836e8ce4292f993fb` | **canceled before dispatch** | none |

Baseline snapshot `948441fbe12da75230ae7c205ba6f191cc905935` scored `-1.0`; its receipt digest is `c2fff15c175a3deeb6db36da4eff335ba1d92227660807a43fb978bbf8cad850`. The best Champion score is `-0.22152150487921426`, a directional improvement of `+0.7784784951207857`.

Observed usage reconciles to 15 completed model requests: 73,781 input tokens and 8,206 output tokens (81,987 total); unknown usage events: zero. By source, Exploration used 54,674 input / 1,493 output tokens and Optimization used 19,107 input / 6,713 output tokens. Harbor's genuine Optimization trial made 13 calls with complete per-request usage (19,107 input / 6,713 output). The Optimization Harbor agent execution lasted 6m13.84s (`18:19:03.032725Z`–`18:25:16.871505Z`); its public DEV Harbor trial lasted 7m14.53s (`18:18:20.323502Z`–`18:25:34.853453Z`). No subscription cost was exposed by the usage records.

## Final Champion and artifact

Champion recovery selected snapshot/Git revision `e5aa6b9a42d063e65c53762780ce478c3c85076e` at revision 1. The launcher materialized that exact revision as the final artifact from `VERIFIED_CHAMPION`; the final archive and recovered project `estimator.py` both have SHA-256 `4230bf1738b00312391da6f95c028e0c4c10de449ef57f2decec213c119f3d35` (1,535 bytes). The verified comparison and artifact hash checks both passed.

## Acceptance criteria

| AC | Result | Evidence |
|---|---|---|
| AC-01 Full cycle | PASS | Exploration, automatic Pivot child creation, and Optimization with terminal verifier decisions. |
| AC-02 Autonomous | PASS | No operator intervention after campaign start; one launcher command, no retries. |
| AC-03 Inherited deadline | PASS | Parent and child traces/admission use identical epoch `1796063224.967645`; difference 0s. |
| AC-04 Iterative | PASS | Six completed scored candidates; five received Integration PASS. |
| AC-05 Champion promotion | PASS | Durable, receipt-backed Champion improves baseline `-1.0` to `-0.22152150487921426`. |
| AC-06 Deadline stop reason | PASS | Approved DEV-window admission refused before dispatch at the deadline fence; cooperative drain, not resource limit; launcher retained and waited through the shared deadline. |
| AC-07 No research actions after cutoff | PASS | Latest candidate graph mutation at `18:25:16.226625Z`; no later HTTP invocation or provider call, and zero after deadline. |
| AC-08 Stop within +5s | PASS | Worker group absent and cleanup complete 79.88s before deadline. |
| AC-09 Final project | PASS | Exported revision equals best verified Champion; final archive SHA matches recovered project SHA. |
| AC-10 Docker cleanup | PASS | Cleanup receipt `CLEANED`; final scoped container, volume, and network inventories empty. |
| AC-11 History retained | PASS | All six completed candidates have Git snapshot, DEV metric/receipt, and Verifier decision, including one FAIL; pending/canceled candidate separately has no score; no UNKNOWN. |
| AC-12 No calls after deadline | PASS | All 15 local HTTP invocation timestamps precede cutoff; zero invocation events after it. |

## Evidence files and hashes

Run directory: `/home/sonik/bananloop-benchmark-env/runs/bl054-deadline-drain-75af3b3-20261130T181648Z/live`.

| File | SHA-256 |
|---|---|
| `selection.json` | `02ab24700c0fc87dc29331d6abcda4e92fb6694c97862e8c612c54399ce9428b` |
| `manifest.json` | `5008375abd44c9bfbbcae9033b838f1174c433ae9f75697486e212a9c7f54dcd` |
| `preflight.json` | `4726509b92565fb31d630d921c74d4ac23d27a4bde0e5bbc30bd34dfceec3002` |
| `live-e2e-report.json` | `1fbd6e4103385de27bcb50240b9f98777314f80dcd1e76f44a0bd60d5398f65d` |
| `arm/started.json` | `d7965fa358664674729d40da203c12d7aaaaa482af9e9afb0d404f1fda17d056` |
| `arm/worker-result.json` | `07ac3113ae97728e58307bb8d94acc3e72c32ea82b6d7a731621c8de8ce78dc7` |
| `arm/result.json` | `600b5f9367f8e386e35b402672098ee9d69dc223d0f0a19856c4ed942c9da370` |
| `arm/observed-usage.sqlite3` | `78949e4e543639f7438d5cafe315b9f9208f151abed6934091c5a76c8a500e5b` |
| `arm/benchmark-public-dev-fixture.json` | `c3bef892791afb9f79aae4c45a9e7316eeeec88895b37d5c8471e9349145ecad` |
| `arm/final-artifacts/estimator.py` | `4230bf1738b00312391da6f95c028e0c4c10de449ef57f2decec213c119f3d35` |
| Child `campaign.sqlite3` | `c404e967ac32ed350721f4e490b889e892321c70a4c8b9c975d8dd4de0e39e45` |
| Parent `campaign.sqlite3` | `db40fee0e42b4b7cc8dbb02aae213f1a849d1c754cba26f464c8139110e443a9` |

## Remaining Definition of Done dependencies

The full CI-equivalent profile suite was run on the current code without launching a campaign or using a live/HOLDOUT evaluator:

```sh
env -u OPENAI_API_KEY PYTHONPATH=tests/plugins .venv/bin/python -m pytest -p isolate_home
```

Result: **1,509 passed, 4 failed, 4 skipped, 7 subtests passed** in 118.16s. A focused rerun reproduced all four failures: `test_public_sopcc_wait_timeout_after_eof_is_sanitized_and_cleaned` raised `PublicSOPCCError: public DEV cleanup could not be verified`; `test_sopcc_dev_runs_through_trusted_evaluator_runner_contract` raised `EvaluatorDeadlineAdmissionClosed`; both `test_exploration_research_handoff_child_agrees_through_api_and_cli` parameters (`test-runner`, `real-bwrap`) raised `TypeError` because the test `MockOptimizer` does not accept `dispatch_observer`. AC-07 must remain unchecked until these failures are addressed and the full suite passes.

The vault still lists BL-050 and BL-052 as `В работе`, while BL-051 and BL-053 are `Готово`. BL-050's saved evidence still lacks a controlled model transport interruption proving zero retries (AC-05). BL-052's deterministic recovery matrix records 8/8 PASS, but production hard-timeout recovery after a persisted verified Champion remains NOT_PROVEN; the campaign in this report used cooperative deadline drain rather than a hard kill. No code or benchmark runtime was changed, no live/HOLDOUT campaign was repeated, no Obsidian status was set to complete, and no commit was made for this follow-up. BL-054's 12/12 live ACs apply only to its recorded campaign; overall BL-054 and BL-042 remain open.
