# BL-006 post-review repair evidence

## Scope and disposition

This change addresses the confirmed dispatch-boundary findings T-001, T-002, T-003 and I-001 from the BL-006 review. The selector `cd753c9` historical replay remains BLOCKED: no historical model revision can be recovered or inferred, and the current Codex CLI exposes a model alias but no immutable provider revision identifier. The current runtime manifest also remains explicitly `BLOCKED` with `model.revision_sha256: null`; this work is gate hardening and negative-path evidence, not a successful model replay.

## Changes

- Runtime pins and preflight are read only from `/run/selector/runtime-pins.json`; `BANANLOOP_RUNTIME_PINS`, `BANANLOOP_PREFLIGHT_SCRIPT`, and caller-supplied observed identity JSON do not select trusted inputs.
- `bananloop` CLI commands `goal`, `start`, `prepare`, `init`, `run`, and `resume` pass through the gate before invoking their handlers. The campaign shell entrypoint calls the fixed gate before workspace or state setup.
- The host launcher obtains the image ID with `docker image inspect`; the in-container gate checks a launch attestation tied to the pinned image and slot. Caller-provided `model` or `image` identity is rejected.
- A missing immutable model revision fails closed before dispatch, even when the caller supplies a plausible revision. No model callback is reached by the gate.
- The runtime manifest pins the actual locally built image ID `sha256:31bbc9b3a499599864170955ab615690cb7153d44cc80e201c5516bdac77d042`, evaluator/dataset SHA-256s, flags, CLI version, seeds, and arm order.

## Acceptance evidence and reproduction

1. Static identity mismatch tests change evaluator, dataset, flags, seeds, arm order, or CLI version individually and assert rejection before the fake dispatch callback. Additional tests reject caller-supplied model/image fields, absent or mismatched launch attestation, null model revision, and supplied-but-unverifiable model revision.
2. `docker_context/tests/test_dispatch_gate_integration.py` exercises direct `init`, `run`, and `resume` CLI calls with forged environment overrides; each exits before the command handler. Its shell-entrypoint case sets the same overrides and verifies rejection before repository/state setup. The root suite also tests the launcher’s actual `docker image inspect` query and its fail-closed result.
3. Two successful replay launches are intentionally not claimed: the runtime cannot independently observe an immutable model revision. The manifest’s `BLOCKED` state is the required outcome until that identity is exposed; consequently no model calls or spend were made. The historical selector replay is separately still blocked by its unavailable historical provenance and archived attempts’ task input hash mismatch.

Commands run:

```sh
uv run --extra test pytest tests/test_selector_runtime_preflight.py tests/test_selector_report.py tests/test_selector_preregistration.py -q
docker build -f docker_context/Dockerfile -t bananloop-selector-ab:bl006-gated .
docker run --rm --entrypoint codex sha256:31bbc9b3a499599864170955ab615690cb7153d44cc80e201c5516bdac77d042 exec --help
docker run --rm \
  -e BANANLOOP_PREFLIGHT_SCRIPT=/bin/true \
  -e BANANLOOP_RUNTIME_PINS=/tmp/forged.json \
  -e BANANLOOP_RUNTIME_OBSERVED_JSON='{"model":{"revision_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}' \
  -v "$PWD/benchmarks/selector_ab_v2/runtime-pins.json:/run/selector/runtime-pins.json:ro" \
  sha256:31bbc9b3a499599864170955ab615690cb7153d44cc80e201c5516bdac77d042 503 llm 1
```

Results: Docker image build passed, including its packaged integration suite (`19 passed`); root tests passed (`26 passed, 1 skipped`; skip is unavailable historical selector Git object). The image's `codex exec --help` only offers `-m/--model <MODEL>` and no revision SHA parameter. The forged-env container probe returned `PREFLIGHT_BLOCKED: model.revision_sha256 must be pinned to a SHA-256 value` with exit code 78, before initialization. `bash -n`, `py_compile`, JSON parsing, and `git diff --check` passed.

## I-002 review

I-002's “not ready” conclusion is confirmed for the acceptance requirement of two real replay launches: no successful launches can be established while model identity is unobservable, and that blocker is preserved above. Its separate concern about unlocked apt package versions does not change the implemented acceptance boundary: the manifest records and preflight checks the exact launched image ID, while the request does not require that rebuilding the Dockerfile reproduce the same image digest. If reproducible image rebuilds are made a criterion, apt package version pinning remains outstanding. No success is inferred from local build/test evidence.
