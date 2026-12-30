# Human review index: BananLoop v0.2 Research offline acceptance

**Package disposition: PASS for retained deterministic offline evidence.**
This index maps first-party implementation/test evidence, one retained
parent/child campaign fixture, and a historical public BoardGames campaign
replay to the Research acceptance claims. The BoardGames replay reruns only the
deterministic scorer from saved public data; it does not repeat the campaign's
model calls or claim official benchmark performance.

## Evidence identity

| Field | Value |
| --- | --- |
| Current PR | [#156](https://github.com/ObiVanBanan/BananLoop/pull/156), OPEN / DRAFT |
| Campaign source revision | `aa0171c5bf5c7c5405096dd4509fc1713124cde9` (named fixture was generated here) |
| Reviewer-confirmed code/evidence baseline | `2e66e0e9e687e3ec85668f712fc16b9b3f79f2d2` |
| Tested target base | `8a42b0054c3aa69577ec43047ed689f66c9afb30` |
| Tests workflow | [50989357804](https://github.com/ObiVanBanan/BananLoop/actions/runs/50989357804), PASS on exact baseline SHA; Linux Python 3.11/3.12/3.13 and Windows Python 3.12 PASS; Windows: 1749 passed, 132 skipped, 7 subtests passed |
| Dashboard workflow | [50989357864](https://github.com/ObiVanBanan/BananLoop/actions/runs/50989357864), PASS on the same exact baseline SHA |
| Latest checksum-index revision | `afde6ae177fe20571d623b513d0373deee6f7671` |
| Latest tests workflow | [51000231293](https://github.com/ObiVanBanan/BananLoop/actions/runs/51000231293), PASS on exact revision; Linux Python 3.11/3.12/3.13 and Windows Python 3.12 PASS; Windows 1749 passed, 132 skipped, 7 subtests passed |
| Latest dashboard workflow | [51000231322](https://github.com/ObiVanBanan/BananLoop/actions/runs/51000231322), PASS on the same exact revision |
| Evidence class | Deterministic offline and PUBLIC_DEV fixtures; not a new live Full run |

The retained campaign bundle is
[`acceptance/evidence/bl015-test-runner-20261222/`](evidence/bl015-test-runner-20261222/).
It includes parent and child SQLite stores, source snapshot, human/machine final
reports, 42-event timestamped timeline, score/decision summary, closed child
allocation ledger, 71-file checksum index and a read-only link verifier.
Reproduce the verifier with:

```sh
python acceptance/evidence/bl015-test-runner-20261222/verify_bundle.py
```

The independent reviewer confirmed that the read-only verifier passes, all 42
durable events and all 12 report references resolve, and all 71 indexed payload
files match their digest/size entries. The verifier checks the DB event timeline,
parent/child allocation and campaign identities. The bundle's synthetic holdout
tier remains fixture-only and does not establish benchmark HOLDOUT performance.

The focused local reproduction is:

```sh
uv run pytest -q \
  tests/test_v2_run_cli.py \
  tests/test_v2_campaign_cli.py \
  tests/test_v2_pivot_resume.py \
  tests/test_rpdi13_integrated_acceptance.py \
  tests/test_public_dev_restart_e2e.py \
  tests/test_research_tree.py \
  tests/test_research_strategy.py
```

This suite exercises the normal CLI/runtime paths with deterministic fixtures.
On 2026-12-22, against source head `aa0171c5bf5c7c5405096dd4509fc1713124cde9`,
the command above passed **126 tests, 0 failures, 0 skips** in 47 seconds; the
JUnit output was written to `/tmp/bl015-review-acceptance.xml`. The named
`[test-runner]` E2E campaign created by that suite is retained separately in
the bundle above, not confused with the test-suite JUnit result.

## Claim-by-claim index

| Claim | Status | First-party evidence to inspect | Recheck and boundary |
| --- | --- | --- | --- |
| BL-011: one offline command composes Exploration, verified Optimization child and final report | **PASS — offline implementation** | `tests/test_v2_run_cli.py::test_v2_run_composes_durable_stages_and_uses_remaining_allowance`; `src/bananloop/v2_run_cli.py`; malformed response case `tests/test_v2_campaign_cli.py::test_v2_cli_persists_provider_receipt_when_runtime_rejects_reply`; dependency map [`docs/reviews/bl004-011-012-013-exact-gates-20261208.md`](../docs/reviews/bl004-011-012-013-exact-gates-20261208.md) | Current source is covered by the exact-head CI above. The malformed response assertions include exit 2, `RUN_FAILED`, one durable `V2_PROVIDER_CALL`, no published research rows and no later Optimization. No public-provider receipt is claimed. |
| BL-012: 3–5 distinct Optimization epochs retain history and evidence | **PASS — offline fixture** | `tests/test_v2_pivot_resume.py`; `tests/test_rpdi13_integrated_acceptance.py`; same dependency map | Three-candidate fixture checks distinct snapshots/receipts, trace and reopened graph/ledger. It does not prove three live model epochs or a separate optimizer-memory table. |
| BL-013: stop after third candidate and resume twice on the same child/allocation without duplicate allocation, score or applied commit; retain prior results | **PASS — offline fixture** | `tests/test_v2_pivot_resume.py::test_public_run_creates_and_uses_original_fresh_pivot_handoff`; `tests/test_v2_run_cli.py`; same dependency map | The named scenario performs two successful `resume_child` calls (`DEV_EVALUATED`, then `GOAL_MET`), checks three unique canonical Git commit snapshot IDs and their matching integration candidate IDs, one closed allocation, unique evaluator receipt digests, worker job/action IDs and settled reservations. It verifies pre-resume evaluator receipt rows are unchanged after both resumes and compares the final trace, candidates and accounting with the uninterrupted control. Provider/live execution is prohibited by the source card and was not performed. |
| BL-014: decision traces link evidence, action, outcome and decision | **PASS — bounded candidate and registered-experiment paths** | [`docs/contracts/research-decision-trace.md`](../docs/contracts/research-decision-trace.md); `tests/test_rpdi13_integrated_acceptance.py`; `tests/test_boardgames_decision_trace_replay.py`; `src/bananloop/v2_optimization_runtime.py`; `src/bananloop/v2_research_runtime.py` | Optimization acceptance traces cover durable candidate nodes; Exploration traces cover Core registered-experiment findings. Both reject missing links in the tested scenarios. This does not resolve an all-campaign denominator for other decision types, pending/legacy records or UNKNOWN attempts. The BoardGames replay is historical public diagnostic evidence, not an official score or causal claim. |
| One archived completed campaign manifest, timeline, scores and artifact directory | **PASS — deterministic offline fixture** | [`manifest.json`](evidence/bl015-test-runner-20261222/manifest.json), [`timeline.jsonl`](evidence/bl015-test-runner-20261222/timeline.jsonl), [`scores.json`](evidence/bl015-test-runner-20261222/scores.json), retained parent/child DBs and [`bundle-files.sha256.json`](evidence/bl015-test-runner-20261222/bundle-files.sha256.json) | `verify_bundle.py` confirms both campaign identities, the child allocation, 42 durable events, report refs and retained file digests. The evidence is explicitly fixture-only. |
| Live Full, HOLDOUT and causal/scientific claims | **BLOCKED / NOT ESTABLISHED** | No new authorized live/HOLDOUT receipt in this package | Offline/PUBLIC_DEV results do not imply these claims. The historical public Full recorded in the dependency review remains `NOT_PASSED`. |

## Artifact locator table

| Requested item | Available locator | Status |
| --- | --- | --- |
| Source/revision identity | Exact PR head/base and CI run links above | PASS |
| Stage/decision behavior | Named CLI and integrated acceptance tests above | PASS for tested fixture behavior |
| Durable campaign manifest and timeline for one retained run | `evidence/bl015-test-runner-20261222/manifest.json`, `timeline.jsonl`, parent and child DBs | PASS — deterministic fixture |
| Historical public benchmark manifest, scorer, campaign and evidence | [`evidence/bl014-boardgames-bg01-replay/`](evidence/bl014-boardgames-bg01-replay/) and `tests/test_boardgames_decision_trace_replay.py` | PASS — offline replay of saved BoardGames campaign; no model calls in the replay |
| Score table and evaluator receipt bytes for one retained run | `scores.json`, child report JSON and campaign SQLite receipt tables | PASS — synthetic fixture only |
| Artifact bytes and digest index for one retained run | Parent `rpdi05/published/`, child `rpdi05/published/`, `bundle-files.sha256.json` | PASS — content-addressed links verified by `verify_bundle.py` |
| Exceptions and platform boundary | Dependency map and exact CI workflow records | PASS as documented limitation; Windows workflow is regression evidence, not Linux systemd support |

## Reviewer checklist

- [x] Confirm the reviewed evidence baseline `2e66e0e9e687e3ec85668f712fc16b9b3f79f2d2`, target base and exact-SHA tests/dashboard workflow records.
- [ ] Open each named test and inspect assertions before accepting its scoped implementation claim.
- [x] Keep BL-014's scoped candidate denominator separate from an all-campaign release denominator; broader denominator remains UNVERIFIED.
- [x] Run the bundle verifier and inspect its campaign/database checksums; independent reviewer confirmed PASS, 42 events, 12 refs and 71 indexed payload files.
- [x] Keep the synthetic fixture tier results separate from public benchmark/HOLDOUT claims.
- [x] Keep live Full, HOLDOUT and causal/scientific claims unestablished unless separate authorized primary receipts are supplied.
- [ ] Record any reviewer exception with a concrete claim, evidence locator, status (`PASS`, `FAIL`, `BLOCKED`, or `UNVERIFIED`) and reason; no exception was provided in the scoped reviewer confirmation.

The independent reviewer confirmed package integrity and exact-SHA CI for the
`2e66e0e` evidence baseline. This correction records those findings and fixes
stale CI links; it does not expand implementation claims. Inspection of each
named test and acceptance of broader dependency criteria remain open. Live
Full/HOLDOUT/causal claims remain unestablished. The review-index correction
commit `8850a358c406427d5e55fd8dc21eccadf58b9507` passed exact-head tests
[50995494417](https://github.com/ObiVanBanan/BananLoop/actions/runs/50995494417)
and dashboard [50995500320](https://github.com/ObiVanBanan/BananLoop/actions/runs/50995500320);
Windows passed 1749 tests, skipped 132 and passed 7 subtests. This records CI
for `8850a35`. The later exact CI baseline after the checksum-index refresh is
`afde6ae177fe20571d623b513d0373deee6f7671` with tests [51000231293](https://github.com/ObiVanBanan/BananLoop/actions/runs/51000231293)
and dashboard [51000231322](https://github.com/ObiVanBanan/BananLoop/actions/runs/51000231322) PASS. This index update records that exact result; it makes no change to the archived payloads or production claims.
