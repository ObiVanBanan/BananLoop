# Human review index: BananLoop v0.2 Research offline acceptance

**Package disposition: PASS for retained deterministic offline evidence.**
This index maps first-party implementation/test evidence and one retained
parent/child campaign fixture to the Research acceptance claims. The bundle is
fully deterministic and uses synthetic inputs/test doubles; it is not a public
provider workload, live Full acceptance, or benchmark performance receipt.

## Evidence identity

| Field | Value |
| --- | --- |
| Current PR | [#156](https://github.com/ObiVanBanan/BananLoop/pull/156), OPEN / DRAFT |
| Campaign source revision | `aa0171c5bf5c7c5405096dd4509fc1713124cde9` (named fixture was generated here) |
| Exact package CI head | `ce5dae339d70f50a39fb75175c052343c785b761` |
| Tested target base | `8a42b0054c3aa69577ec43047ed689f66c9afb30` |
| Tests workflow | [50982972500](https://github.com/ObiVanBanan/BananLoop/actions/runs/50982972500), success; Windows Python 3.12: 1747 passed, 132 skipped, 7 subtests passed |
| Dashboard workflow | [50982972489](https://github.com/ObiVanBanan/BananLoop/actions/runs/50982972489), success |
| Evidence class | Deterministic offline and PUBLIC_DEV fixtures; not a new live Full run |

The retained campaign bundle is
[`acceptance/evidence/bl015-test-runner-20261222/`](evidence/bl015-test-runner-20261222/).
It includes parent and child SQLite stores, source snapshot, human/machine final
reports, 42-event timestamped timeline, score/decision summary, closed child
allocation ledger, 223-file checksum index and a read-only link verifier.
Reproduce the verifier with:

```sh
python acceptance/evidence/bl015-test-runner-20261222/verify_bundle.py
```

It validates the DB event timeline, parent/child allocation, campaign identities,
all 12 report evidence references and every retained file digest. The bundle's
synthetic holdout tier remains fixture-only and does not establish benchmark
HOLDOUT performance.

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
| BL-013: stop after third candidate and resume same child/allocation without duplicates | **PASS — offline fixture** | `tests/test_v2_pivot_resume.py`; `tests/test_v2_run_cli.py`; `tests/test_rpdi13_integrated_acceptance.py`; same dependency map | Resume and uninterrupted control are compared for semantic trace, candidate data, receipts and budget accounting. Provider/live execution is prohibited by the source card and was not performed. |
| BL-014: candidate decision trace has resolvable evidence/action/outcome links | **PASS — scoped acceptance-run candidates** | [`docs/contracts/research-decision-trace.md`](../docs/contracts/research-decision-trace.md); `tests/test_rpdi13_integrated_acceptance.py`; `src/bananloop/v2_optimization_runtime.py` | Missing/duplicate candidate rows and forged/unresolved references are rejected. The all-campaign denominator for pending, legacy and UNKNOWN decisions is **UNVERIFIED / open policy**, not a pass. |
| One archived completed campaign manifest, timeline, scores and artifact directory | **PASS — deterministic offline fixture** | [`manifest.json`](evidence/bl015-test-runner-20261222/manifest.json), [`timeline.jsonl`](evidence/bl015-test-runner-20261222/timeline.jsonl), [`scores.json`](evidence/bl015-test-runner-20261222/scores.json), retained parent/child DBs and [`bundle-files.sha256.json`](evidence/bl015-test-runner-20261222/bundle-files.sha256.json) | `verify_bundle.py` confirms both campaign identities, the child allocation, 42 durable events, report refs and retained file digests. The evidence is explicitly fixture-only. |
| Live Full, HOLDOUT and causal/scientific claims | **BLOCKED / NOT ESTABLISHED** | No new authorized live/HOLDOUT receipt in this package | Offline/PUBLIC_DEV results do not imply these claims. The historical public Full recorded in the dependency review remains `NOT_PASSED`. |

## Artifact locator table

| Requested item | Available locator | Status |
| --- | --- | --- |
| Source/revision identity | Exact PR head/base and CI run links above | PASS |
| Stage/decision behavior | Named CLI and integrated acceptance tests above | PASS for tested fixture behavior |
| Durable campaign manifest and timeline for one retained run | `evidence/bl015-test-runner-20261222/manifest.json`, `timeline.jsonl`, parent and child DBs | PASS — deterministic fixture |
| Score table and evaluator receipt bytes for one retained run | `scores.json`, child report JSON and campaign SQLite receipt tables | PASS — synthetic fixture only |
| Artifact bytes and digest index for one retained run | Parent `rpdi05/published/`, child `rpdi05/published/`, `bundle-files.sha256.json` | PASS — content-addressed links verified by `verify_bundle.py` |
| Exceptions and platform boundary | Dependency map and exact CI workflow records | PASS as documented limitation; Windows workflow is regression evidence, not Linux systemd support |

## Reviewer checklist

- [ ] Confirm the PR head/base and synthetic-merge parents match the identity table.
- [ ] Open each named test and inspect assertions before accepting its scoped claim.
- [ ] Keep BL-014's scoped candidate denominator separate from an all-campaign release denominator.
- [ ] Run the bundle verifier and inspect its campaign/database checksums.
- [ ] Keep the synthetic fixture tier results separate from public benchmark/HOLDOUT claims.
- [ ] Keep live Full, HOLDOUT and causal/scientific claims unestablished unless separate authorized primary receipts are supplied.
- [ ] Record any reviewer exception with a concrete claim, evidence locator, status (`PASS`, `FAIL`, `BLOCKED`, or `UNVERIFIED`) and reason.

This package index and its retained deterministic bundle satisfy the offline
review-package criterion: every fixture claim has a status and a resolvable
primary locator. Human review of the checklist is still pending, and live
Full/HOLDOUT/causal claims remain unestablished.
