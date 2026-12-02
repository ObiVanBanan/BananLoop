# BL-044 · CARPS and SOPCC evidence follow-up · 2 Dec 2026

**Checkout:** `codex/live-e2e-bl049-diagnostics`, source HEAD `4880e08816e7eaa97588c538e63330a2e8473eb3`. The original Obsidian task card was not present in this checkout. This follow-up uses its quoted criterion from the saved BL-044 reports: each historical fault is either fixed with regression evidence or has a reproducible `BLOCKED` status. The machine-readable evidence is [`evidence/bl044-carps-sopcc-followup-20261202.json`](evidence/bl044-carps-sopcc-followup-20261202.json).

## CARPS

**Historical zero-dispatch cause: reproducibly BLOCKED.** The preserved audit DB SHA-256 is `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08`; the existing read-only audit reports no initiating exception, empty stdout/stderr, and zero reservations, jobs, events, or model turns. Later scoring/import and protocol-rejection failures are distinct events and cannot explain that missing exception. Per the card criterion, this is an evidence-gap blocker, not a reason to recreate unknown operations. The archive was not rerun or modified.

The previously saved current public CARPS reproduction remains valid as current-path evidence: public preflight ready; a fresh campaign stopped at `READY_FOR_OWNER_APPROVAL` with `--approve-up-to-calls 0`, zero provider events, and no reservations; the pinned public scorer graded eight DEV cells at `-0.3746940097424377`. This does not repair or explain the historical record. No additional CARPS operation was needed.

## SOPCC image discrepancy and acceptance

The SOPCC fixture and runner pin image `bananloop-are-sopcc-public-dev:2026-11-12` to `sha256:5fc63eccd0a3448db1dd9240c3fe7ecb4cef02511bafc77e2c91f294c3d82b8e`. A read-only Docker inspection on this checkout returned that exact image ID and the same local RepoDigest. The other file named `imputation-public-dev-image-evidence.json` pins a different image (`sha256:5d2bac…`) for the imputation task. It is a separate task image, so its differing digest is not evidence of a SOPCC pin mismatch.

The public AutoResearchExam checkout is exactly commit `23c0d92e11af1dea821f972b5f0a739060958002`. An allowlisted manifest of the SOPCC environment's public Dockerfile, `.dockerignore`, requirements, and five public app harness files has SHA-256 `3ab269cc12d92d4565a007346b8d88d5664794b8985522683abc39a0dce66af4`; individual path and hashes are in the JSON. The public Dockerfile copies `./app`; `.dockerignore` excludes `are-grader-ctx`. These public source facts establish intended build inputs, not that this existing image was built byte-for-byte from that source revision. The local image inspection had no source revision/build-context attestation. Therefore **runtime pin acceptance is PASS**, while **source-to-image provenance is BLOCKED** pending reproducible build-context evidence.

A fresh short public DEV smoke used the pinned checked-in baseline policy and image, with the public task source at the commit above. It returned `GRADED`, 4 DEV cells, score `3.3136` (exit 0). This independently confirms the pinned local image runs the public SOPCC scorer for the smoke panel. It does not prove image build provenance, representativeness, or external VALIDATION equivalence. No model/provider request, HOLDOUT, private grader, or validation endpoint was used.

**Narrow verifiable provenance fix:** create a build context from an explicit tracked-file allowlist at the pinned public commit, hash a canonical path-plus-content manifest before build, and keep generated caches out of the context. Record that manifest digest, Dockerfile/base-image digests, build command, resulting immutable image ID, and a fresh `docker image inspect` match in a SOPCC-specific evidence record. Re-run the same public smoke against the resulting pinned image. Until this is done, keep source provenance blocked; do not substitute the imputation image record.

The independent SOPCC controlled-cycle status remains **BLOCKED** as documented in the saved BL-044 reconciliations: the earlier verifier rejected the proposal, and later bounded arms did not produce a complete approved cycle. The smoke does not change that status.

## Evidence boundary

While preparing a source manifest, an initial read-only command enumerated the whole task environment, including `are-grader-ctx`, and read files there to compute hashes. I stopped immediately; those contents were not printed, decoded, or used for inference, and the broad command's output and all derivatives are excluded from the findings above. The allowlisted public manifest was recomputed from only the listed public build inputs. This scope incident is recorded explicitly; no private content or derivatives are used in the conclusions.
