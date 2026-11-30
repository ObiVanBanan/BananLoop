# BL-054 bounded live continuation — 2026-11-30

## Outcome

**INCONCLUSIVE / NOT_PASSED.** This continuation met the offline gates and produced nine independently verified public DEV candidate comparisons, including a strictly better durable Champion. The actual 600-second deadline was not reached: the arm process group and cleanup completed 2.247 seconds before it, after the tenth public DEV evaluator dispatch became `UNKNOWN`; therefore deadline-triggered stop, deadline+5 process/container absence, complete-run best selection, and all-AC acceptance are not proven. The unknown evaluator was preserved and not replayed.

This is a new report. It does not alter or replace the prior campaign findings in `bl054-bounded-live-followup-20261129.md` or prior BL-050 through BL-053 results.

## Offline gates and execution

The exact source commit used by the live arm is `adbfc938c280edf7556aa6b1a66d2575f309f00d` (40 hex characters); `git cat-file -t` resolves it locally as a commit. Its offline preflight was `READY_NON_RPDI_DIAGNOSTIC`, with no blockers, public DEV fixture digest `1cf21bc0d899a53a1626487b56f561cb78228077ac92e0c6becd92e96e4b0eb5`, 19 public fixture entries, Harbor `0.25.0`, Codex CLI `0.172.0`, 600-second arm budget, and a 90-second public DEV evaluator timeout. The input contract uses the public one-pass stream iterator (`g`, `H`) and a single estimator entrypoint; baseline ran through the real Harbor evaluator in the preflight and graded `-1.0` on one DEV cell, with zero model or holdout calls. The pinned evaluator image was `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`.

A first fresh live arm on the pre-fix source was rejected by the real independent protocol verifier because error semantics were underspecified. The verifier feedback was encoded in commit `adbfc938c280edf7556aa6b1a66d2575f309f00d`; the task-specific protocol asset tests, Ruff, and diff check passed before starting the fresh arm below. This second arm used a newly built fixture and fresh campaign IDs, real model/evaluator/verifier, public DEV only, and no fixed candidate. No HOLDOUT or public Validation submission occurred; no prior `UNKNOWN` job was replayed.

- Parent campaign: `c-c4dc40371e14426b782132c9cdb215d5`; pivot child: `c-20125e94d6187fef8f95f62336db4b35`.
- Arm start/deadline: `2026-11-30T02:42:50.803836Z` / `2026-11-30T02:52:50.803836Z` (epoch `1796007170.8038366`). Both parent and child used this deadline.
- Last event in the child campaign database: `2026-11-30T02:52:19.651683Z`. The tenth evaluator job `eval-72b790f6c8541ef07edfb5d24633371c` was recorded `UNKNOWN` at `2026-11-30T02:52:24.036763Z`. With only about 22 seconds remaining after the 25-second reserve, its effective budget was shorter than the evaluator's roughly 28-second observed runtime. This is the minimum evidenced cause; it was not retried.
- Process group absent: `2026-11-30T02:52:48.354612Z`; cleanup started `02:52:48.355745Z` and finished `02:52:48.556950Z`, status `CLEANED`, creator quiescence `PROVEN`. These timestamps precede the hard deadline by 2.449s and 2.247s respectively; they do not show a deadline-triggered stop or a deadline+5 observation. The cleanup receipt has no container stop timestamps because no arm-owned containers remained to stop.

## Verified candidates and recovered Champion

The child SQLite evidence records nine `PASS` evaluator integration receipts for distinct candidate snapshots, each compared with the `-1.0` baseline. The durable best scored snapshot was promoted to Champion revision 3: `4b6e4818586df90e33b806e4c8aec323d7ab18a5`, score `-0.21043671169559047`, direction `MAXIMIZE`, absolute improvement `0.7895632883044095` (78.9563% relative). The comparison has one DEV case and is `VERIFIED`; campaign completion is false, so this is the best verified Champion before failure, not a proven best over a completed campaign.

The recovered checkout at `arm/recovered-project` has clean status and HEAD exactly `4b6e4818586df90e33b806e4c8aec323d7ab18a5`; the full object resolves locally as a commit. The captured archive entry `arm/final-artifacts/estimator.py` is 1,461 bytes with SHA-256 `85050ac25ab1831cdace37618b1481d4e572d5ae21f2fd707f6a64fcbf1303b7`. It byte-compares equal to the estimator at `benchmarks/autoresearchexam/solutions/sketched_newton/estimator.py` from that exact local Git object. This proves archive provenance from the local immutable Git object; no GitHub publication is required or claimed.

## Usage, receipts, and cost

There were 21 completed provider requests: researcher 1, independent protocol verifier 1, optimizer 10, integration verifier 9. Known usage is 80,837 input and 10,708 output tokens (91,545 total); all 21 provider receipts have known token usage. The 19 optimization-bridge calls account for 28,070 input and 9,117 output tokens. Monetary cost is **UNKNOWN** (not provided by the receipts). There were nine completed verified evaluator integrations and one unresolved `UNKNOWN` evaluator job; no evidence indicates a post-deadline provider/evaluator call, but since the arm exited before the deadline the full post-deadline interval was not observed. No model or usage event is marked unknown; the evaluator's score/usage remains unknown.

## BL-054 acceptance criteria

| AC | Status | Evidence |
|---|---|---|
| 01 Full Exploration → Pivot → Optimization cycle | PARTIAL | Real Exploration, independent protocol approval, automatic pivot, Optimization, and nine verified integrations; tenth evaluation `UNKNOWN`. |
| 02 Autonomous execution | PASS | Real workflow and pivot proceeded without manual candidate selection; campaign recovered the durable Champion. |
| 03 Shared parent/child deadline | PASS | Parent and child configs carry epoch `1796007170.8038366`. |
| 04 At least two fully verified candidates | PASS | Nine distinct candidate snapshots have `PASS` evaluator integration evidence. |
| 05 Confirmed improved Champion | PASS, pre-failure scope | Revision 3 score `-0.21043671169559047` beats `-1.0`, with durable promotion and verified DEV comparison. Not a completed-campaign best claim. |
| 06 Stop due to common hard deadline | NOT_PROVEN | Arm and cleanup finished 2.247s before deadline; no deadline finalization. |
| 07 No research actions after deadline | NOT_PROVEN | Last observed campaign event precedes deadline, but the run never reached the deadline interval. |
| 08 No process/container at deadline+5s | NOT_PROVEN | Process group absent and cleanup completed before deadline; no explicit deadline+5 observation. |
| 09 Returned project equals best confirmed Champion | PASS for available evidence | Recovered local Git HEAD is the revision-3 Champion, and exact estimator bytes match the captured archive. Campaign-wide best remains unproven because the campaign did not complete. |
| 10 Docker cleanup | PASS | Cleanup `CLEANED`, creator quiescence proven, process group absent, no arm-owned container remained. |
| 11 Candidate/metric/Verifier history | PARTIAL | Nine complete candidate/evaluator/verifier records and Champion promotions; one tenth evaluator remains `UNKNOWN`. |
| 12 No model/evaluator calls after deadline | NOT_PROVEN | No post-deadline call appears in the available receipts, but campaign termination preceded the deadline. |

Overall BL-054 remains **INCONCLUSIVE / NOT_PASSED**, not 12/12. Do not hide or retry the `UNKNOWN` evaluator. Any future continuation needs a fresh campaign and enough evaluator budget before dispatch to finish the full public DEV timeout; deadline and deadline+5 observations must occur in the same arm.

## Immutable local evidence index

Evidence root: `/home/sonik/bananloop-benchmark-env/runs/bl054-continuation-live-600s-adbfc93-20261130`.

| Artifact | SHA-256 |
|---|---|
| `live-e2e-report.json` | `ce9f93b517ad7f80693785f6989f59b4572d475229ec8c6a7adcfd20538c103a` |
| `preflight.json` | `0feb8a3259952b675b74bfc54d5e72fef11d766aba0e418d4a82c861e332ad89` |
| `arm/result.json` | `60c4dd0ef2ed3b5cf8c322e71cc381787adca3dde8983bf911b08d8d9c28e0ab` |
| `arm/worker-result.json` | `b8b87f5993ca31007582ae9b3c03e3cfbbb498380fffeb159a8564fd234bc207` |
| Child SQLite `campaigns/c-20125e94d6187fef8f95f62336db4b35/campaign.sqlite3` | `a66fccaf8299bbf36b0bb0d154672071670c18442aed5d47f54df9284615dabd` |
| `arm/final-artifacts/estimator.py` | `85050ac25ab1831cdace37618b1481d4e572d5ae21f2fd707f6a64fcbf1303b7` |

The campaign DB is the primary machine-readable source for candidate integrations, promotions, and event timestamps; the machine report and worker result carry the unresolved evaluator, stop/cleanup records, and archive digest. The immutable local Git object supplies Champion identity and exact source bytes.
