# BL-050–052–054 bounded live follow-up · 2026-11-29

## Disposition

The `MISSING_OUTPUT` regression is fixed, and the external deadline recovery now accepts only a baseline proven by a validated parent protocol handoff when the pivot child has no Champion pointer and has no promotion or passing Integration evidence. The final isolated full-suite run and Ruff pass. BL-054 is **BLOCKED / NOT_PASSED**: the one fully preflighted campaign reached the real public DEV evaluator, whose single candidate evaluation exceeded the pinned 90-second limit and became `UNKNOWN`. That job was not replayed; no holdout or public validation submission was made.

Final implementation HEAD: `86009b7dc7765a8fe4fcbfbe53e9085b59c8225c`. The earlier commits are `c58cb65d5fb66c231114d0bf32331888326aebe6` (missing output classification) and `03ebc35d031f709647b67992ef7bbcf18449d706` (baseline recovery from validated handoff); `86009b7dc7765a8fe4fcbfbe53e9085b59c8225c` adds typed public DEV timeout propagation.

## Regression and recovery fixes

`inventory_output_files()` now treats a genuinely absent output directory as an empty inventory. `snapshot_final_artifacts()` therefore returns `MISSING_OUTPUT` when no output root exists, while symlinked and other unsafe roots remain invalid. Regression coverage exercises the pre-clone timeout path, absent roots, and unsafe roots; the exact archive file set, digest, and Git-tree provenance checks remain strict.

Champion recovery after a hard stop now reads the baseline from the bound parent protocol handoff only when the child pointer is absent, the child campaign spec and approved hash agree, the inherited handoff approves that baseline, and there is no promotion or passing Integration evidence. It fails closed on missing or damaged handoffs and promotion evidence. The compatibility patch from `764ce1ffb804f8212a670cbca080a83201b77476` was applied without its unrelated report file; `tests/test_champion_recovery.py` passed.

The 90-second public DEV timeout now has a typed, sanitized path through the public Newton runner and `AREPublicEvaluatorRunner`. An initiated evaluator timeout remains `UNKNOWN` in durable queue state, so it cannot be retried or used as a score. The typed reason is `PUBLIC_DEV_CANDIDATE_TIMEOUT`; no raw evaluator output is retained.

## Current-code evaluator provenance

The campaign source SHA was `03ebc35d031f709647b67992ef7bbcf18449d706`. Before its live dispatch, the Newton fixture was rebuilt from that checkout with `build_sketched_newton_fixture.py`; the only later changes in the following patch were to deadline recovery and tests, and the evaluator runtime files were byte-identical to this fixture build. The bundle contained 19 pinned entries, including `public_dev_cli.py`; its SHA-256 was `3f758beef2a5bfa57e131cd0b3603d7365632f663136682c4644addea10b77d6`. The effective arm fixture was DEV-only, SHA-256 `3f4e22cb7ff5c63d87d6c0b1a5f5207790dbeb65ecf4c20138847e39a02d3b9c`; offline preflight was `READY_NON_RPDI_DIAGNOSTIC` with zero blockers and no model or Harbor start.

Pinned task source and public contract were verified read-only: instruction SHA-256 `1e843187ae1ca642747afec357b4f931b0fb8eeaf077e15b9545a157a2b4a2da`; task SHA-256 `df9b2bacf143f20d139d8cad8112ce8ee5a3902a679cf6c99b28dd77fffae9f8`; public MCP contract SHA-256 `f6aba79a9d3ea6ff6889a8c46e77c817acc47560b7310579bb48f2b6b2319aab5`. The task instruction explicitly defines input keys `g` and `H`. The pre-arm public DEV baseline receipt scored `-1.0`, status `GRADED`, with zero provider and holdout calls; receipt SHA-256 `3038096ee502a7e557c2763385e9445978410fab5d34c2e2355150524fb0f697`. The evidence is limited to public DEV and makes no holdout claim.

## Live attempts

Two earlier 600-second attempts used stale evaluator bundles and stopped in Optimization before evaluator dispatch. Both remain preserved as `NOT_PASSED`; neither had an UNKNOWN job, and neither was retried. The effective evaluator bundle was then rebuilt from the current source as described above. No previous arm or job was reused.

The final campaign was started from clean source `03ebc35d031f709647b67992ef7bbcf18449d706` with model `gpt-6-luna`, Harbor `0.25.0`, the pinned Newton public DEV image `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`, and a 600-second outer hard deadline. Campaign ID: parent `c-f6730b2b324444ef1a240d8ae0ff5dbe`; pivot child `c-701d47a14999851b17d6e3864a3ad85c`. Parent `started.json`, worker input, and child Harbor configuration carried the same absolute deadline epoch `1795973989.7757792`. The campaign entered Exploration, received a real independent Protocol Verifier response, automatically created a Pivot child, and made one real Optimization request. The public DEV evaluation was dispatched once at `2026-11-29T17:32:07.685076Z`; it became `UNKNOWN` at `2026-11-29T17:33:38.647806Z`, 90.96273 seconds after dispatch. The safe source frame is `public_devkit._run_bounded_container:128`, where the pinned 90-second budget expires. No validation submission, holdout call, follow-up call, or replay occurred.

All three model request receipts in this campaign are `COMPLETED` with known usage: total 54,369 input and 2,203 output tokens (56,572 total). Monetary cost is not surfaced by the provider and remains UNKNOWN. The evaluator job `eval-fff5ec3b429ab7392dee1827346bda97` remains `UNKNOWN`; durable job history is preserved in the campaign registry.

Recovery failed closed to the baseline because no verified promotion existed. The handoff-based recovery returned clean Git HEAD `cdf222d71f936f9f5329ed060a1be2346e2931c7` (revision 0, `NO_IMPROVEMENT`); this 40-character SHA is the `snapshot_id` in the machine-readable `live-e2e-report.json` and matches the `overlay_commit` in `arm/result.json`. The returned project and archived `final-artifacts/estimator.py` have the same SHA-256 `da9ec92b4eebae20b4a5f819409340b455cbafcbac8a014c435e994bc9c1908d`. Archive inventory and recorded artifact hashes matched. Launcher cleanup reported `CLEANED`, creator quiescence was proven, and the process group was absent at `2026-11-29T17:34:00.778265Z`; cleanup completed at `17:34:01.003915Z`. This was roughly 5m49s before the campaign deadline, so it does not prove deadline stop or deadline+5 container cleanup.

Campaign artifacts are in `/home/sonik/bananloop-benchmark-env/runs/bl054-bounded-600s-03ebc35-20261129/`:

- `live-e2e-report.json` SHA-256 `4b697abbb70b41088d78905ce57f5fa177036fa0203dd4a40770e786cca91814`.
- `arm/result.json` SHA-256 `d1d175b3cac611f182348b2bbe76c0415133292af7e3433a8f06dde69ab9f176`.
- `arm/worker-result.json` SHA-256 `d7b25e2436ee552b22eba23a1b1eaeb50bf6a08c3da5383a81565e7559e938a9`.
- `arm/benchmark-public-dev-fixture.json` SHA-256 `3f4e22cb7ff5c63d87d6c0b1a5f5207790dbeb65ecf4c20138847e39a02d3b9c`.

## BL-054 AC status for the final arm

| AC | Status | Evidence |
|---|---|---|
| 01 Full Exploration → Pivot → Optimization cycle | PARTIAL | All phases began, but Optimization ended with the evaluator job `UNKNOWN` before candidate verification. |
| 02 Autonomous execution | PASS | Exploration, Protocol Verifier, pivot, Optimization, and recovery proceeded without manual changes after launch. |
| 03 Shared parent/child deadline | PASS | Parent and child configuration epoch both equal `1795973989.7757792`. |
| 04 At least two fully verified candidates | NOT_PROVEN | Zero candidates completed the real DEV evaluation and Integration Verifier. |
| 05 Confirmed improved Champion | NOT_PROVEN | No scored candidate or promotion receipt exists. The recovered result is baseline `NO_IMPROVEMENT`. |
| 06 Stop due to common deadline | NOT_PROVEN | Campaign stopped on the evaluator timeout well before the outer deadline. |
| 07 No research actions after deadline | NOT_PROVEN | The campaign never reached the outer deadline. |
| 08 No process/container at deadline+5s | NOT_PROVEN | Launcher cleaned up early; no deadline+5 observation exists. |
| 09 Returned project equals best confirmed Champion | PASS for available evidence | The only confirmed Champion was the baseline; recovery returned its exact Git tree and archived candidate bytes. No claim is made about an unverified improvement. |
| 10 Docker cleanup | PASS | Cleanup `CLEANED`, creator quiescence proven, process group absent, and no residual arm-owned containers were found. |
| 11 Candidate/metric/Verifier history | NOT_PROVEN | No candidate completed verification; the evaluator UNKNOWN is durably preserved, but there is no complete candidate receipt set. |
| 12 No model/evaluator calls after deadline | NOT_PROVEN | The campaign did not reach its deadline, so no post-deadline interval was observed. |

Overall BL-054 remains **BLOCKED / NOT_PASSED**, not 12/12. The earlier BL-050, BL-051, BL-052, and BL-053 evidence remains documented in their existing acceptance reports; this campaign adds no new PASS for the unavailable same-arm deadline conditions.

## Verification and remaining work

The full repository suite passed with isolated test state using `env HOME=/tmp/bananloop-bl054-profile-home uv run --offline pytest -q`. Ruff and `git diff --check` passed. The bounded fake-clock/mock-Docker timeout regression passed and verifies bounded stop/cleanup without making a provider call. The timed-out live evaluator was not replayed.

To pursue complete BL-054 acceptance, first review the preserved UNKNOWN evaluator evidence and the sanitized timeout-classification fix. Any later campaign must use a fresh ID and rebuilt evaluator fixture for its source SHA, retain the 90-second task cap, and prove at least two verified candidates, an actual improved Champion, common-deadline termination, exact recovered archive, and no post-deadline calls in the same arm. No acceptance claim should be made until those observations exist.
