# BL-006 · Current runtime pins and preflight

**Result: launch gate implemented; live replay acceptance remains BLOCKED.**
This is a new current-runtime path and does not recover or validate historical
selector commit `cd753c97c62148c3ccd3f030251e96a4d19b23bd`.

## Integration boundary and code

The selector container entrypoint is
`benchmarks/selector_ab_v2/docker_context/run_campaign.sh`: it invokes CLI
`init`, then CLI `run`, where model dispatch can occur. The entrypoint now
calls `benchmarks/selector_ab_v2/preflight.py` before creating the repo/state
directories or invoking either CLI command. It returns exit 78 on any missing
or mismatched binding. The container build copies in that gate and the
runtime pin file. `benchmarks/run-manifest.schema.json` describes required
pins for a future READY run.

The gate compares exact model/provider/revision and reasoning effort,
evaluator SHA, dataset and portfolio SHAs, Docker image digest, ordered launch
flags, Codex CLI version, seeds, and per-seed arm order. It also verifies the
requested arm/ordinal against the seed schedule. The tests exercise each
critical mismatch through a dispatch callback and exercise the actual shell
entrypoint to show it exits before `init` or `run`.

## Pinned values and exact blockers

`benchmarks/selector_ab_v2/runtime-pins.json` records pins for this new
current-runtime build: model identifier `gpt-6-luna`, effort `medium`, current
evaluator/dataset/portfolio/profile hashes, image ID
`sha256:62ecdf2507c72e6fb5ef5646f114d2ad5b48c1619476e6d35ec6d874912041ec`,
Codex CLI `0.165.0`, the exact CLI flags, and paired seeds
`503, 607, 709, 811, 919` with arm order. The file is marked `BLOCKED` and
keeps `model.revision_sha256` null because the available provider/runtime
metadata exposes no immutable model revision to pin. The gate rejects that
value before it reads observation data or dispatches a model. It is marked
BLOCKED and intentionally does not validate as a READY schema instance.

Further runtime evidence:

- The new runtime pins match the files in its built image. The older archived
  manifest has different input hashes; in particular, it expected `TASK.md`
  `9125c7c6e245477adafda063e8f24e84de560f7950ae57f83ca3c52bf149e90e`,
  while the current built image has
  `03d5b78aac838ddcef46428817dabdc5e1fa23029f8f34cefbd7eb4bada008d7`.
- The preflight image was built from digest-pinned base
  `node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb`;
  its local Docker image ID is the digest above. The image build's embedded
  process/workspace tests passed `15 passed`.
- Running the built image's CLI reports `codex-cli 0.165.0`, matching this
  runtime pin. The host CLI is `0.172.0` and is not used for container dispatch.
- The in-container entrypoint requires `BANANLOOP_RUNTIME_OBSERVED_JSON` and
  obtains the actual Codex CLI version itself. No outer launcher in this
  checkout provides a trusted image/runtime observation. Missing observations
  fail closed.

## Replay and verification status

Two artifact-report replay attempts used the same archived manifest; both
stopped at input validation with `task input hash mismatch: TASK.md`. They are
failed attempts, not replay passes. No model or evaluator calls were started;
two current-runtime experiment replays are therefore **not demonstrated**.

Commands and results:

```sh
uv run --extra test pytest tests/test_selector_report.py tests/test_selector_preregistration.py tests/test_selector_runtime_preflight.py -q
# 20 passed, 1 skipped (historical selector Git object unavailable)

bash -n benchmarks/selector_ab_v2/docker_context/run_campaign.sh
# passed

python -m json.tool benchmarks/run-manifest.schema.json >/dev/null
python -m json.tool benchmarks/selector_ab_v2/runtime-pins.json >/dev/null
# both passed JSON parsing

# Run these Docker commands from benchmarks/selector_ab_v2/:
docker build -f docker_context/Dockerfile -t bananloop-selector-ab:bl006-preflight .
# completed; embedded process/workspace suite: 15 passed
docker image inspect bananloop-selector-ab:bl006-preflight --format '{{.Id}}'
# sha256:62ecdf2507c72e6fb5ef5646f114d2ad5b48c1619476e6d35ec6d874912041ec

docker run --rm -e BANANLOOP_RUNTIME_OBSERVED_JSON='{}' -v "$PWD/runtime-pins.json:/run/selector/runtime-pins.json:ro" sha256:62ecdf2507c72e6fb5ef5646f114d2ad5b48c1619476e6d35ec6d874912041ec 503 llm 1
# PREFLIGHT_BLOCKED: model.revision_sha256 must be pinned to a SHA-256 value; exit 78

python benchmarks/selector_ab_v2/preflight.py --pins benchmarks/selector_ab_v2/runtime-pins.json --seed 503 --arm llm --ordinal 1 --actual-flags-json '[]'
# PREFLIGHT_BLOCKED: model.revision_sha256 must be pinned to a SHA-256 value; exit 78

uv run python -m benchmarks.selector_ab_v2.report --manifest benchmarks/selector_ab_v2/manifest.json --portfolio benchmarks/selector_ab_v2/frozen_portfolio.json --trials benchmarks/selector_ab_v2/trials.jsonl --root .
# run twice; both exited 2 at TASK.md hash validation
```

To unblock live replay, recover an immutable model revision from the provider
and provide a host launcher that supplies authenticated runtime observations.
Then create a READY manifest and run the two replay slots under that same
manifest; do not reuse the historical manifest as evidence for this run.
