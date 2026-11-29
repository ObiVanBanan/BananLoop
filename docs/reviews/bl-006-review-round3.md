# BL-006 review round 3 repair evidence

## Repair

Review T-001 was valid. The manifest described one full `init` argv, while the real campaign subsequently invoked `run` with a different argv, so the run step could never satisfy the gate. The manifest now pins `flags.init` and `flags.run` separately. The gate reads the actual command and argv at each CLI boundary and compares each only with that command's exact ordered argv. The launcher preflight declares `--command init`; direct `run` uses its own pinned argv. Unsupported gated lifecycle commands such as `resume` fail closed because they have no contract in this campaign manifest.

## Tests and evidence

- Added a CLI integration test using a synthetic READY manifest and synthetic provider-observer fixture. It calls the actual CLI parser/gate in sequence for the manifest's `init` argv and then its `run` argv, and both reach mock handlers in order. The model observer and handlers are mocks; no provider/model call is made.
- Added CLI-level negative tests which alter a pinned `init` argument and a pinned `run` argument independently. Both exit with code 2 before their respective handlers. Lower-level tests also verify exact argv mismatch independently for both commands.
- Current production provider observation remains fail-closed. The synthetic fixture exists only in tests and does not alter runtime pins' `BLOCKED` status or the earlier historical replay disposition.
- Rebuilt Docker image ID: `sha256:24f9c8b9157cb28980586e63ae8655814b5ad162b22f982727f7c6991608f282`; the manifest records this ID. Container startup without the fixed host-mounted manifest exits 78 before workspace setup.

Commands/results:

```sh
uv run --extra test pytest tests/test_selector_runtime_preflight.py tests/test_selector_report.py tests/test_selector_preregistration.py -q
# 31 passed, 1 skipped (historical selector Git object unavailable)
docker build -f docker_context/Dockerfile -t bananloop-selector-ab:bl006-gated-r3 .
# Docker embedded suite: 19 passed
docker image inspect bananloop-selector-ab:bl006-gated-r3 --format '{{.Id}}'
# sha256:24f9c8b9157cb28980586e63ae8655814b5ad162b22f982727f7c6991608f282
docker run --rm bananloop-selector-ab:bl006-gated-r3 503 llm 1
# PREFLIGHT_BLOCKED: cannot read fixed runtime manifest ... ; exit 78
```

Also passed `git diff --check`, `py_compile`, `bash -n` for the campaign launcher, and JSON parsing of the runtime manifest. Historical selector replay remains BLOCKED and is not represented as a pass; model revision SHA remains unavailable from Codex CLI, so no real model dispatch or replay was attempted.
