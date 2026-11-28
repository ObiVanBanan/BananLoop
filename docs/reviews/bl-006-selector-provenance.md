# BL-006 · Historical selector provenance gate

**Status: BLOCKED — historical selector replay is not admissible.** Checked in
the `bl006-manifest` worktree on 2026-11-29. No selector replay or model call
was started for this check.

## Evidence

- The manifest names historical source commit
  `cd753c97c62148c3ccd3f030251e96a4d19b23bd`. It is absent from every visible
  local ref and cannot be read from this object database:
  `git cat-file -t cd753c97c62148c3ccd3f030251e96a4d19b23bd` returns
  `fatal: git cat-file: could not get object info`. The prior acceptance record
  reports GitHub's commit endpoint returned HTTP 422, `No commit found for
  SHA`; the current checkout has no evidence that overturns that result.
- `git fsck --full --no-reflogs --unreachable` found unreachable commits, but
  none of their commit subjects mention this selector/revision, and none makes
  the requested SHA resolvable. Prior source and archive scans recorded in the
  acceptance evidence found no exact frozen profile match.
- `benchmarks/selector_ab_v2/manifest.json` explicitly marks its portfolio as
  `FROZEN_MANUAL_PREREGISTERED_NOT_HISTORICAL` and records a later Docker image
  ID. It is a separate experiment, not a substitute for the missing historical
  source. It pins model name `gpt-6-luna`, not immutable hosted model weights or
  a provider model revision.
- The expected `benchmarks/run-manifest.schema.json` is absent in this
  worktree and in the inspected `bl004-lease` tree. The existing selector
  preregistration test skips source integrity when the Git object is absent;
  that skip is not a successful provenance check. There is no accepted
  digest-selected launcher/preflight in the inspected historical artifacts.

## Decision

Do not mark BL-006's historical selector criteria PASS and do not dispatch a
model. In particular, the current manifest and archived A/B outcomes cannot
prove two replays of the historical selector under one exact manifest, nor
that configuration mismatches are rejected before model dispatch. Filling in
missing historical model/evaluator/image pins from guesses would create false
provenance. Resume only after the exact source snapshot and runtime inputs are
recovered and independently verified; then bind the recovered image by digest
and demonstrate pre-dispatch rejection for every pinned-field mismatch.

## Checks and commands

Run from the repository root:

```sh
git show-ref
git cat-file -t cd753c97c62148c3ccd3f030251e96a4d19b23bd
git fsck --full --no-reflogs --unreachable
test -e benchmarks/run-manifest.schema.json
uv run --extra test pytest tests/test_selector_report.py tests/test_selector_preregistration.py -q
```

Observed: the SHA lookup failed; the schema existence check failed; the focused
tests reported `9 passed, 1 skipped`. The skipped test is the unavailable
historical source integrity check. These results verify the existing manifest
and archived report data only; they do not constitute a historical replay or
model-dispatch preflight acceptance.
