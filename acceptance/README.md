# Human review index: BananLoop v0.2 Research offline acceptance

**Package disposition: PARTIAL / UNVERIFIED as an archived campaign bundle.**
This index maps the available first-party implementation and test evidence to
the Research acceptance claims. It is not a single archived campaign export:
the durable campaign database, run manifest, timeline, score table and
content-addressed artifact directory for one completed campaign are not
present in this checkout. Do not infer their existence from a passing test.

## Evidence identity

| Field | Value |
| --- | --- |
| Current PR | [#156](https://github.com/ObiVanBanan/BananLoop/pull/156), OPEN / DRAFT |
| Tested PR head | `aa0171c5bf5c7c5405096dd4509fc1713124cde9` |
| Tested target base | `8a42b0054c3aa69577ec43047ed689f66c9afb30` |
| Tested merge | `2f7531d9c2b123b4753ac5564ac3f7c58a9b5464`, parents are the exact head and base above |
| Tests workflow | [50889105840](https://github.com/ObiVanBanan/BananLoop/actions/runs/50889105840), success |
| Browser workflow | [50889105931](https://github.com/ObiVanBanan/BananLoop/actions/runs/50889105931), success |
| Evidence class | Deterministic offline and PUBLIC_DEV fixtures; not a new live Full run |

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
It is a test run, not a campaign receipt. Its transient SQLite databases and
reports are intentionally not described here as retained campaign artifacts.
On 2026-12-22, against source head `aa0171c5bf5c7c5405096dd4509fc1713124cde9`,
the command above passed **126 tests, 0 failures, 0 skips** in 47 seconds; the
JUnit output was written to `/tmp/bl015-review-acceptance.xml` and is not part
of the retained campaign evidence bundle.

## Claim-by-claim index

| Claim | Status | First-party evidence to inspect | Recheck and boundary |
| --- | --- | --- | --- |
| BL-011: one offline command composes Exploration, verified Optimization child and final report | **PASS — offline implementation** | `tests/test_v2_run_cli.py::test_v2_run_composes_durable_stages_and_uses_remaining_allowance`; `src/bananloop/v2_run_cli.py`; malformed response case `tests/test_v2_campaign_cli.py::test_v2_cli_persists_provider_receipt_when_runtime_rejects_reply`; dependency map [`docs/reviews/bl004-011-012-013-exact-gates-20261208.md`](../docs/reviews/bl004-011-012-013-exact-gates-20261208.md) | Current source is covered by the exact-head CI above. The malformed response assertions include exit 2, `RUN_FAILED`, one durable `V2_PROVIDER_CALL`, no published research rows and no later Optimization. No public-provider receipt is claimed. |
| BL-012: 3–5 distinct Optimization epochs retain history and evidence | **PASS — offline fixture** | `tests/test_v2_pivot_resume.py`; `tests/test_rpdi13_integrated_acceptance.py`; same dependency map | Three-candidate fixture checks distinct snapshots/receipts, trace and reopened graph/ledger. It does not prove three live model epochs or a separate optimizer-memory table. |
| BL-013: stop after third candidate and resume same child/allocation without duplicates | **PASS — offline fixture** | `tests/test_v2_pivot_resume.py`; `tests/test_v2_run_cli.py`; `tests/test_rpdi13_integrated_acceptance.py`; same dependency map | Resume and uninterrupted control are compared for semantic trace, candidate data, receipts and budget accounting. Provider/live execution is prohibited by the source card and was not performed. |
| BL-014: candidate decision trace has resolvable evidence/action/outcome links | **PASS — scoped acceptance-run candidates** | [`docs/contracts/research-decision-trace.md`](../docs/contracts/research-decision-trace.md); `tests/test_rpdi13_integrated_acceptance.py`; `src/bananloop/v2_optimization_runtime.py` | Missing/duplicate candidate rows and forged/unresolved references are rejected. The all-campaign denominator for pending, legacy and UNKNOWN decisions is **UNVERIFIED / open policy**, not a pass. |
| One archived completed campaign manifest, timeline, scores and artifact directory | **UNVERIFIED** | No retained campaign bundle in this repository; the historical review maps test assertions, not a packaged run export | Reviewer must not substitute test source, CI logs or a passing fixture for missing campaign files. No SHA or artifact digest is invented. |
| Live Full, HOLDOUT and causal/scientific claims | **BLOCKED / NOT ESTABLISHED** | No new authorized live/HOLDOUT receipt in this package | Offline/PUBLIC_DEV results do not imply these claims. The historical public Full recorded in the dependency review remains `NOT_PASSED`. |

## Artifact locator table

| Requested item | Available locator | Status |
| --- | --- | --- |
| Source/revision identity | Exact PR head/base and CI run links above | PASS |
| Stage/decision behavior | Named CLI and integrated acceptance tests above | PASS for tested fixture behavior |
| Durable campaign manifest and timeline for one retained run | Not included in this checkout | UNVERIFIED |
| Score table and evaluator receipt bytes for one retained run | Test fixture asserts exist in ephemeral test state; no exported bundle is retained | UNVERIFIED as a review artifact |
| Artifact bytes and digest index for one retained run | Runtime validators and test assertions are inspectable; no campaign artifact archive is retained | UNVERIFIED as a review artifact |
| Exceptions and platform boundary | Dependency map and exact CI workflow records | PASS as documented limitation; Windows workflow is regression evidence, not Linux systemd support |

## Reviewer checklist

- [ ] Confirm the PR head/base and synthetic-merge parents match the identity table.
- [ ] Open each named test and inspect assertions before accepting its scoped claim.
- [ ] Keep BL-014's scoped candidate denominator separate from an all-campaign release denominator.
- [ ] Mark missing campaign manifest, timeline, score and artifact files UNVERIFIED; request a retained bundle if the review needs them.
- [ ] Keep live Full, HOLDOUT and causal/scientific claims unestablished unless separate authorized primary receipts are supplied.
- [ ] Record any reviewer exception with a concrete claim, evidence locator, status (`PASS`, `FAIL`, `BLOCKED`, or `UNVERIFIED`) and reason.

This package index improves navigation and prevents evidence classes from being
conflated. Because the expected single-run artifact bundle is missing, BL-015's
full human-review acceptance criterion remains **UNVERIFIED**.
