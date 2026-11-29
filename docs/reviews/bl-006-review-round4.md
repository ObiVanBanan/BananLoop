# BL-006 · Schema and blocked-runtime follow-up

**Result: schema/runtime contract repaired; live replay remains BLOCKED.**
This follow-up addresses the confirmed `T-001` schema/runtime mismatch from
`.ai-review/records/62b57a4be687492da0535239d379e00b.json`. It does not claim
that the historical selector or immutable provider model revision was recovered.

## Contract and consumers

`benchmarks/run-manifest.schema.json` now describes the runtime's separate
`flags.init` and `flags.run` argv arrays. It accepts a null
`model.revision_sha256` only when status is `BLOCKED`; `READY` requires a
SHA-256 revision, and `BLOCKED` may carry either null or a valid SHA-256 revision. The checked-in
`benchmarks/selector_ab_v2/runtime-pins.json` remains `BLOCKED` with a null
revision. The runtime validator accepts this as a valid blocked manifest, then
rejects it before `init`, `run`, or container launch. It requires the revision
field to be present and rejects malformed non-null values. A known revision
never turns BLOCKED status into `READY`.

Repository search found no code that loads the JSON Schema. The executable
consumer is the selector dispatch gate, called by the container preflight and
again by direct CLI `init`/`run` entrypoints. That gate validates the pins
independently and now shares the schema's status/revision rules. Any external
consumer that relied on the old `flags` string array must migrate to the
separate argv object. The old schema also rejected null revisions, so consumers
of that schema must accept null for BLOCKED manifests; existing BLOCKED manifests
with a valid hash remain compatible. No in-repository consumer of the old
schema was found.

## Integration and anti-bypass evidence

- Focused suite: `uv run --extra test pytest -q
  tests/test_selector_runtime_preflight.py tests/test_selector_report.py
  tests/test_selector_preregistration.py` — **40 passed, 1 skipped**. The skip
  is the existing historical-source check because the pinned Git object is
  unavailable.
- The suite exercises valid mock `init` then `run`, and verifies that
  mismatched argv, caller-supplied model/image identity, and BLOCKED manifests
  with null or pinned revisions stop before either CLI handler. It also
  exercises the actual shell entrypoint's fixed-gate behavior, rejects missing
  revision fields, and tests direct CLI and container-launch bypass attempts.
- JSON Schema draft 2020-12 check: schema meta-validation passed; the actual
  BLOCKED pins and a READY manifest with a hash revision validate; READY with a
  null revision and legacy array flags are rejected.
- `bash -n` on `run_campaign.sh`, `python -m json.tool` for both JSON files,
  and `git diff --check` passed.
- A Docker rebuild reached the dependency-install layer but PyPI timed out
  while downloading `pydantic-core`. The new gate was therefore tested through
  the local CLI and shell anti-bypass tests, not a freshly rebuilt container.

## Immutable revision and historical provenance

The checked host CLI (`codex-cli 0.172.0`) and pinned-container CLI
(`codex-cli 0.165.0`) model catalogs each list 12 models and expose no revision
key. CLI help exposes a model selector but no provider
revision pin or attestation option. This is local CLI/catalog evidence, not a
claim about every provider API. The selector container is pinned to CLI 0.165.0
and likewise has no revision observer in its dispatch gate. No provider-native
or signed attestation source is configured in this runtime, so inventing a
model revision from the alias would be unsupported.

The requested source commit
`cd753c97c62148c3ccd3f030251e96a4d19b23bd` is absent from this worktree's object
database (`git cat-file -t` fails); `git fetch --dry-run --no-tags origin
<sha>` reports `upload-pack: not our ref`. It cannot serve as the immutable
source for replay. The alternate current-runtime manifest pins a different,
manual preregistration, so it cannot substitute for that history.

No model or evaluator dispatch was attempted. Two replays from one manifest
remain impossible to claim: the manifest has null model revision and is
BLOCKED, and the historical selector commit cannot be obtained from the
configured origin. Treat both as concrete acceptance blockers; do not mark
BL-006 complete or READY until authoritative revision evidence and the exact
historical source (or a separately accepted replacement experiment) exist.
