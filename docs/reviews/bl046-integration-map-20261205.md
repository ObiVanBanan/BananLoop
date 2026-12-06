# BL-046 · v0.2 integration map · 2026-12-02

## Acceptance scope

BL-046 is the Obsidian card `Задачи/BL-046 Принять интегрированный v0.2 runtime и исправить Windows CI (#135).md`. Its gate is one integration SHA with Linux and Windows CI PASS, plus a source-PR map that records an included SHA or an evidence-based exclusion. It asks to preserve runtime, evaluator, and SIWC scope while following the benchmark integration stack; it does not require upstream PRs to be closed or merged.

Reviewed branch: local BL-046 integration worktree based on `2acd4d10c33877aa03ef861bc8b5634c1bafa11f`; local integration commit includes the resume, generation-fence, and baseline-anchor slice. The prior published exact-SHA workflow evidence below is for `4880e08816e7eaa97588c538e63330a2e8473eb3` and does not attest this worktree SHA.

## CI on the integration SHA

| Workflow | Result on `4880e08816e7eaa97588c538e63330a2e8473eb3` |
|---|---|
| [tests](https://github.com/ObiVanBanan/BananLoop/actions/runs/46810801638) | PASS, 4/4 pytest jobs: Ubuntu Python 3.11/3.12/3.13 and Windows Python 3.12. The workflow also runs `ruff check .` in each matrix job. |
| [dashboard-browser](https://github.com/ObiVanBanan/BananLoop/actions/runs/46810801280) | PASS, Chromium. |
| [role-benchmark-offline](https://github.com/ObiVanBanan/BananLoop/actions/runs/46810801310) | PASS, 4/4 no-provider jobs: Ubuntu Python 3.11/3.12/3.13 and Windows Python 3.12. |
| [critical rule mutation smoke](https://github.com/ObiVanBanan/BananLoop/actions/runs/46810801672) | PASS, mutation policy. |

GitHub run records were checked read-only; all four report the same head SHA above. This satisfies the card's cross-platform exact-SHA CI criterion.

## Source PR decisions

| Source PR | Inclusion/exclusion decision and evidence |
|---|---|
| #117–#124, #126–#130 | **Included foundation commits.** The GitHub merge commits are ancestors of the reviewed SHA: #117 `b129258ac4b9`, #118 `82db20cbc178`, #119 `86e2e85103bd`, #120 `d193f5a379cc`, #121 `a8e753c1da1f`, #122 `7e54122b257f`, #123 `70f015bbd739`, #124 `b84fa5c1b2b3`, #126 `2ead18ca9580`, #127 `b5d205830343`, #128 `21dfeb0c6f11`, #129 `2345ffe7a466`, and #130 `6c89975870b0`. Each listed merge commit passes `git merge-base --is-ancestor <sha> HEAD`. These provide the v2 contracts, queue, gateway, scheduler, API, evaluator-verification, and autonomy-scope base consumed by the integrated runtime. |
| #131 | **Included.** Merge commit `e37d8f92d499477a314d42b3f9350e30fa05ae0f` is an ancestor of the reviewed SHA. |
| #132 | **Included by commit, regardless of PR state.** Head `fa1c33faf397` is an ancestor of the reviewed SHA. The card does not require #132's upstream PR lifecycle to change. |
| [#125](https://github.com/ObiVanBanan/BananLoop/pull/125) | **Selected design incorporated through #140; source head excluded.** PR #140 explicitly adapts the ten role-capability design artifacts to the v0.2 registry/team model. The reviewed SHA contains #140 head `a5714922b4ce` and `benchmarks/agent_capability_v0.2/`; #125 head `58f75f83c611` is not an ancestor. This is a semantic integration, not a claim that #125's branch was merged. |
| [#133](https://github.com/ObiVanBanan/BananLoop/pull/133) | **Partial semantic integration through #140; source head excluded.** The reconciliation at `docs/benchmarks/benchmark-unification-pr135.md` records which owner-gate history, public DiscoveryBench diagnostic assets, and RPDI-14 guards were carried forward, and which older implementation was not copied over the newer runtime. Current guard evidence includes `EXPLORATION_GATE_VERIFIER` checks in `benchmarks/v02_full/prereg.py` and tests, `AF_UNIX` fail-closed checks in `benchmarks/v02_full/provider_broker.py`, and Windows trust-root checks in `benchmarks/v02_full/evidence.py` with corresponding tests. PR #140 head `a5714922b4ce` is an ancestor; #133 head `0c2a4ff90336` is not. Its final staged-data test commit is therefore not claimed as an included commit. |
| [#134](https://github.com/ObiVanBanan/BananLoop/pull/134) | **Research runtime and SIWC backend included in the #135 integration lineage; optional UI commits excluded.** 17 of 19 source commits are ancestors, including the pinned research runtime / gateway code and its tests. The two non-ancestor commits add `src/bananloop/siwc_ui.py` and a follow-up JavaScript escaping fix in that file; this branch's CLI/API runtime does not include that separate consent UI. The source PR head `94820dfd3890` is not an ancestor. |
| [#135](https://github.com/ObiVanBanan/BananLoop/pull/135) | **Core runtime integration included; the final pause/resume acceptance change is now included locally as `a6b0ae44d24de2b77fde2aa1a7fb5e12b8660774` (cherry-picked as the local integration commit below).** The #135 stack's earlier runtime commits (including `d4a39bb0`, durable Exploration/Optimization integration) are ancestors and the integrated runtime/evaluator files and regression suites are present. The earlier reviewed SHA omitted exact commit `a6b0ae44d24de2b77fde2aa1a7fb5e12b8660774`; the current local integration commit restores its `v2 optimize --resume` option and updates the integrated RPDI13 acceptance to exercise durable PAUSED-to-RUNNING resume. The report-only PR tip `48a3bb1fe68b835cdbf8f158fac3e39fea849056` remains absent and is not required for runtime behavior. |
| [#140](https://github.com/ObiVanBanan/BananLoop/pull/140) | **Included.** All 31 source commits and head `a5714922b4ce6bd03401ee946feaadec3ef71c29` are ancestors of the reviewed SHA. Commit `af07e8d7` performs the recorded runtime/benchmark-preregistration reconciliation. |
| [#141](https://github.com/ObiVanBanan/BananLoop/pull/141) | **Stacked content included except its final supervision change.** 79 of 80 listed commits are ancestors; the missing commit is `e4da24c55141`, which changes stalled-Exploration supervision and its related acceptance/OpenSpec files. It is not represented as included. The #144 base (`559621dfa0e9`) and shared #141/#140 work are on the reviewed ancestry. |
| [#142](https://github.com/ObiVanBanan/BananLoop/pull/142) | **Excluded as unrelated parallel UI work.** Its UI/Studio branch is separate from the v0.2 runtime and benchmark chain; none of its 65 source commits is an ancestor. |
| [#143](https://github.com/ObiVanBanan/BananLoop/pull/143) | **Excluded as a parallel benchmark-orchestration extension.** It adds sealed 40-role preparation and DiscoveryBench staging, not the #135 runtime integration. None of its eight source commits is an ancestor; it is not in the #144 → #145 → #146 stack used here. |
| [#144](https://github.com/ObiVanBanan/BananLoop/pull/144) | **Included.** All 81 listed source commits and head `e83196b27821` are ancestors. This is the ARE bridge / runtime continuation in the benchmark stack. |
| [#145](https://github.com/ObiVanBanan/BananLoop/pull/145) | **Included.** All five source commits and head `0232a77ed1ef` are ancestors. |
| [#146](https://github.com/ObiVanBanan/BananLoop/pull/146) | **Included.** All 40 listed source commits and head `be24a2606151` are ancestors. This is the offline autonomous benchmark preparation gate that originally exposed the CI failures. |
| [#147](https://github.com/ObiVanBanan/BananLoop/pull/147) | **Exact source commit excluded; portable test behavior superseded in branch.** `e34bbfcb27d0` is not an ancestor. The current test tree uses synthetic Git fixtures, subprocess-boundary Docker mocks, and interpreter-based fake workers (`f1db2f8`, `1ec68e6`, `bc6561d`; see `tests/test_autonomous_v01_task_catalogue.py`, `tests/test_autonomous_v01_public_task_runner.py`, and `tests/test_autonomous_v01_runner.py`). These paths were exercised by exact-SHA CI. |
| [#148](https://github.com/ObiVanBanan/BananLoop/pull/148) | **Exact source commit excluded; inherited-deadline behavior evolved in branch.** `2189a9edcee3` is not an ancestor. The current autonomous runner and its tests use a shared monotonic deadline and explicit before-start/timeout outcomes; the current full pytest matrix passed on exact SHA. The #148 PR commit itself is not claimed as included. |
| [#150](https://github.com/ObiVanBanan/BananLoop/pull/150) | **Included.** Exact fix commit `21cf527e8d8e9cb2f97292c96840a11c63500545` is an ancestor, with nullable candidate-limit regression coverage in `tests/test_v2_optimization_runtime.py`. |
| [#151](https://github.com/ObiVanBanan/BananLoop/pull/151) | **Reviewed target, not a source PR.** Its exact head is `4880e088…`; the four workflow results above are for this SHA. No PR status transition is needed to establish this evidence. |

## Integration order and remaining criterion

The verified ancestry path is v2 foundations → #135 runtime integration baseline → #140 semantic benchmark/preregistration reconciliation → #141 shared benchmark base → #144 ARE bridge → #145 frozen Newton preparation → #146 autonomous offline gate → current #151 head `4880e088…`. PRs #142/#143 are parallel work; #147/#148's exact commits are replaced by later test/deadline implementations; #150's fix is present.

The prior `4880e08` CI evidence and source-PR ancestry map do not certify the new local SHA. This worktree restores the missing #135 CLI resume path and verifies it offline; the coordinator must obtain CI on the exact local integration SHA before the platform gate can be marked passed. The report-only #135 tip remains excluded. No upstream PR closure or merge is required.


## Local acceptance delta · 2026-12-05

The local integration adds `v2 optimize --resume`, updates RPDI13 acceptance to resume a durably paused campaign through a fresh CLI invocation, fences Champion promotion against stale campaign-control revisions, and commits the source metric anchor before the promotion transaction. Regression tests verify that PAUSED→RUNNING revision changes reject a stale promotion and that a failed promotion transaction leaves the source Champion and metric anchor intact. Offline verification passed for the focused Champion, RPDI13, v2 runtime, CLI, and Titanic terminal-holdout suites; `uv run ruff check .` passed. The full offline pytest rerun completed at 100% without failures. Exact-SHA CI remains pending; no live provider call was made in the offline runs.


## Single opt-in live attempt · 2026-12-05

On committed code SHA `627e4c67313e4104e584cb4fd0dca30f02893658`, the only authorized live test invocation was `BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION=1 uv run pytest -q tests/test_rpdi13_integrated_acceptance.py -k real-bwrap`. It did not pass and is not acceptance evidence: the parent Exploration protocol gate returned `REJECT` (`PROTOCOL_REJECTED`) before the Optimization resume scenario began. The report shows four completed SIWC requests (three Researcher and one Independent Verifier); no child optimizer or holdout call occurred. The failing synthetic test's temporary campaign/repository artifacts were removed. No retry was made.

## REJECT follow-up · 2026-12-05

The retained evidence does **not** contain the verifier's rationale, check results, raw response, or durable receipt payload. It establishes only the independent verifier's `REJECT`, terminal `PROTOCOL_REJECTED`, and the four completed SIWC requests above. The original temporary campaign artifacts were removed, and no matching raw record was found in the repository; therefore the exact rejection cause is unavailable. Any claim that the test fixture caused the rejection is a hypothesis, not a finding.

Offline reproduction on this worktree passed both RPDI-13 branches: `uv run pytest -q tests/test_rpdi13_integrated_acceptance.py -k 'test-runner'` and `uv run pytest -q tests/test_rpdi13_integrated_acceptance.py -k 'real-bwrap'`. Both exercise the protocol through the production verification authority and assert a separately bound verifier receipt; the offline stub itself approves the fixture protocol. No genuine fixture defect was reproduced, so no protocol was weakened and no fix to the acceptance fixture was justified by available evidence. Existing rejection tests remain in `tests/test_v2_campaign_cli.py` and `tests/test_evaluator_verification.py`.

The full offline suite passed with the repository's isolated-home plugin: `PYTHONPATH=tests/plugins:tests:src:. uv run pytest -p isolate_home -q` (100%, two expected skips). Ruff passed with `uv run ruff check .`.

The RPDI-13 harness now emits a structured captured assertion immediately after a live `PROTOCOL_REJECTED` result, before downstream receipt assertions. It contains source SHA, review stage/status, proposal/verifier/receipt digests, the schema-enumerated check names, fixed-vocabulary reason categories derived from the review text, and dispatched-call/token-cap accounting. It excludes rationale text, provider response, prompts, credentials, and grader data. An offline valid `REJECT` exercises this diagnostic and confirms that no pivot or child is created; approval criteria are unchanged.

**Bounded retest proposal:** after coordinator review and explicit owner authorization, run exactly once: `BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION=1 uv run pytest -q tests/test_rpdi13_integrated_acceptance.py -k real-bwrap`. This run is evidence-producing: a verifier rejection will fail with the sanitized structured diagnostic captured before later receipt assertions; stop there on `REJECT`, do not replay, and do not proceed to Optimization/HOLDOUT. This adds observability only and does not change approval criteria.

## Independent RPDI-13 evidence export · 2026-12-05

The exact live invocation retained at `/tmp/bananloop-bl046-live-d68503f-20261205`
has exit code `0`, pytest log `1 passed, 2 deselected`, source SHA
`d68503f20a381652e698f92b5c04200d02063577`, and log SHA-256
`eabbfb2388e224e98d2f53718b2273ed8b648d86949e0857149667d61f30e0ea`. The
retained directory has no raw signed receipt, so this is a successful live test
record, not a signed provider receipt. The four green workflow run IDs supplied
for `codex/bl046-platform-check` are tests `47551388881`, dashboard
`47551388910`, role benchmark `47551738103`, and mutation `47551743289`; those
workflow claims remain tied to their reported head and do not establish this
worktree's combined SHA until confirmed against it.

`BANANLOOP_RPDI13_EVIDENCE_EXPORT=/private/path/export.json` opts the integrated
test into a mode-0600 JSON export, and only when its live child-model run
completes successfully. It contains the full source SHA, declared SIWC test
path, completed phase names, allowlisted `evidence:sha256:<64 hex>` references,
and a SHA-256 over the milestone list. The export validates completed graph
phases and binds allowlisted independent-verifier APPROVE and evaluator PASS
receipt digests from the persisted lifecycle projections. It exports no prompts, credentials,
provider output, raw receipt, campaign identifiers, or HOLDOUT data. Offline
tests and default runs do not write this file. The milestone and log hashes can
detect byte changes when independently recomputed; they are not signatures and
do not establish who produced the evidence. Authenticity requires a separately
retained allowed signed receipt verified against its trusted public key.

Integration map decision: keep the previously recorded included foundation and
runtime stack (#117–#146, #150) and the evidence-based exclusions/semantic
supersessions (#125, #133, optional #134 UI, #141 final supervision commit,
#142/#143 parallel work, #147/#148 superseded exact commits). The map's historic
`4880e08` CI evidence is not silently carried forward to the supplied platform
workflow runs; exact head association must be checked before using them as the
combined-SHA gate.
