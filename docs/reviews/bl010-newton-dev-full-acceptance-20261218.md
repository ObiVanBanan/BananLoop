# BL-010 — Newton DEV Full evidence audit (2026-12-18)

## Scope and verdict

BL-010 requires two clean Harbor DEV runs of one pinned task, with terminal report, transition trace, independently recorded DEV score and no remaining child processes, plus a negative-preflight proof that prevents any series launch. Three Full arms exist in separate run directories. Runs 3 and 4 are the comparable pair: both used source `af9e51787a446a47b4315695f4049fc418ce900c`, identical manifest SHA `2b6a075767aab6371fc38c21a25caa963ba9f96bba37b229ed3634610af2e529`, same task/instruction/image/Harbor/Codex pins, separate candidate clones and state roots, and each has a fresh protocol approval.

**Result after the read-only content audit: evaluator behavior/content is functionally equivalent, but the exact runtime pin digests are NOT identical.** Run 3 and run 4 have distinct raw ZIP SHA-256 and exact evaluator fixture/approval digests. A normalized audit of the original archives shows 19 members in the same order, matching uncompressed content SHA-256 and all recorded metadata except each member’s DOS timestamp; rewriting only those timestamps to a fixed value produces identical normalized ZIP bytes (`af3626f9…`); additionally, in-place normalization of all 19 local and 19 central DOS timestamp fields makes every other raw archive byte equal. The outer fixture metadata and public task cases also match, and the Newton runtime freshness check reads member contents (`archive.read(name)`) without consulting ZIP timestamps. The formal approval bindings nevertheless pin distinct raw bundle and fixture digests, so the exact “same pins” claim required for acceptance is not established; keep BL-010 open. No historical receipt changed and no new paid run was started.

## Comparable Full pair

| Evidence | Run 3 | Run 4 |
|---|---|---|
| Candidate source SHA | `af9e51787a446a47b4315695f4049fc418ce900c` | same |
| Manifest SHA-256 | `2b6a075767aab6371fc38c21a25caa963ba9f96bba37b229ed3634610af2e529` | same |
| Task / instruction SHA-256 | `df9b2bacf143f20d139d8cad8112ce8ee5a3902a679cf6c99b28dd77fffae9f8` / `1e843187ae1ca642747afec357b4f931b0fb8eeaf077e15b9545a157a2b4a2da` | same |
| Public DEV image ID | `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8` | same |
| Harbor / Codex | `0.25.0` / `codex-cli 0.179.0` | same |
| Runtime descriptor SHA-256 | `5b099c4c281687e223cbfc7f948054c1af57d852d172de67e5fd610b1578ffd3` | `ef996b792619e1b6216672a27aa13da2d81d10bc95cc9c98b33ec39796b129f` |
| Runtime fixture JSON SHA-256 | `cce40bb389ed236d01b7e7d14e4b42e6a1a255ee6fb7ed680853d7d9007be797` | `6af6a8a09994867e8512ea9b5ec1899dd10ce7468486b7175a07e96f3d29904c` |
| Effective evaluator ZIP SHA-256 | `dbcd248a10c10311cd51296bed9fe9875f8c2bd0d33c0f2915da2f07ab8bce1d` | `6f175c7cf2768a8ec37854c2c1975eb1e961c7dd661af2bf94d41363f9d4e5f6` |
| Public DEV Champion task_score (`n=1`) | `-0.12109217202855091` | `-0.12077222234450614` |
| Score receipt digest | `ef84badbfcb27e7d935b43a7aeefb8f3db652aa6ad51d6e006dacfb6526da1f9` | `2008ac220d90a2c4678986bdf06ca2de96c518ec92f1efb51368d893588c5bb1` |
| Full result / Champion | `DEADLINE_FINALIZED` / `CHAMPION_RECOVERED` | `DEADLINE_FINALIZED` / `CHAMPION_RECOVERED` |
| Internal worker report | `DEADLINE_DRAINING`, finalized at launcher layer | same |
| Cleanup / process group | `CLEANED`, creator quiescence proven, process group absent | same |
| Terminal UNKNOWN / public submission | none / 0 | none / 0 |

Each approval used its own unique campaign and one-use launch claim. The two archives each contain the same 19 named files in the same order, with matching content hashes, CRCs, sizes, compression and all other recorded ZIP metadata; only member timestamps differ (`2026-12-18 11:58:12` vs `2026-12-18 12:11:48`). The runs used separate local checkouts, run/state roots and Harbor project namespaces on the same host; this is not evidence of two independent physical machines. Full ended at the 600-second deadline and recovered the durable Champion; it does not prove that the optimizer naturally completed its research budget.

## Read-only evaluator content audit

The original fixture JSON files differ because the embedded raw ZIP differs; their full SHA-256 and the run-specific runtime descriptor SHA-256 therefore differ too. The run 3/4 runtime descriptor JSON differs only in `fixture_path`, `overlay_path` and `fixture_sha256`; the production receipts consequently differ in descriptor and fixture hashes. The separately approved Full inputs bind different `evaluator_bundle_sha256` and `evaluator_fixture_sha256`, while manifest, task, instruction and public DEV image pins match. The normalized archive digest is posthoc evidence only; it was not the digest used by either historical approval.

This distinguishes functional payload identity from exact pin identity. The archive contents and non-time ZIP metadata support functional equivalence for the recorded Newton ZIP-reading path, but do not retroactively make the original approval digests equal. If acceptance requires exact evaluator pins, next build one deterministic immutable evaluator fixture and use that exact artifact and digest in two fresh, separately approved clean Harbor runs; obtain authorization for any additional paid runs first. Detailed hashes and per-member metadata are in [the posthoc comparison evidence](evidence/bl010-run3-run4-evaluator-content-audit-20261218.json).

## Third Full

Run 6 used later source SHA `20b5e36e3d0c154b287ce50c1572d6e57f4ece1c`, so it is not part of the identical-source pair. Its public DEV Champion score was `-0.2215133571724253`; it also ended `DEADLINE_FINALIZED`, recovered a Champion and cleaned up with no UNKNOWN. See its separate evidence directory.

## Negative preflight and local checks

Added an operational regression test that signs the READY inputs, changes preflight to `PREP_BLOCKED`, then invokes the actual `run_authorized_series` boundary. It asserts rejection before dispatch, zero launcher callback calls, no consumed launch receipt, and no result/archive roots. It is an offline test, not a live paid series run. The focused set passed **62 tests**, and Ruff passed; raw output and its digest are recorded in the evidence JSON.

Also corrected the derived run 3 `cleanup.json`: the original wrapper wrote `NOT_REQUIRED_FULL_NOT_DISPATCHED` before a separate exact-approved-child continuation ran. The primary `full-arm/result.json` proves the Full arm was `CLEANED`, the worker `COMPLETED`, process group absent and Harbor inventory `KNOWN`. The stale pre-correction summary is preserved as `cleanup-pre-wrapper-correction.json`; no primary receipt or historical campaign result was edited.

## Evidence locations

- Run 3: `/home/sonik/bananloop-benchmark-env/runs/single-full-af9e517-20261218-run3/` — `final-report.md`, `full-arm/result.json`, `exploration-result.json`, campaign SQLite and `evidence-index.json`.
- Run 4: `/home/sonik/bananloop-benchmark-env/runs/single-full-af9e517-20261218-run4/` — same primary evidence set.
- Run 6: `/home/sonik/bananloop-benchmark-env/runs/single-full-20b5e36-20261218-run6/` — separate later-source Full and evidence index.
- Read-only run 3/4 evaluator content audit: `docs/reviews/evidence/bl010-run3-run4-evaluator-content-audit-20261218.json`.
- Focused test output: `/home/sonik/bananloop-benchmark-env/runs/bl010-local-checks-20261218/check-output.log`.
- Machine-readable pins, receipts, hashes and checks: [BL-010 evidence JSON](evidence/bl010-newton-dev-full-acceptance-20261218.json).

ChatGPT consultation through Orca could not be completed: `Browsers: Error: The browser access host is unavailable`. No secrets or private benchmark material were sent.
