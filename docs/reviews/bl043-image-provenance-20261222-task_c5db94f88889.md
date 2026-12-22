# BL-043 image provenance gate — 2026-12-22

## Primary REJECT and contract

The primary Full result is `PROTOCOL_REJECTED` in `bl043-live-pair-20261222-task_ced0c7719438.md`. Its verifier was given the public image pin and the local build/inventory comparison evidence. The review material includes `public_image_evidence`, `public_image_pin_checks`, and `public_attestations`; the evidence is not lost before verification. The material itself labels the comparison as operator-asserted consistency, and the verifier rejected it because it does not authenticate the publisher or rule out undisclosed data already in the image. No verifier policy or historical receipt was changed.

The local image is `bananloop-are-carps-public-dev:1.1.0`, pinned locally as `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2`. It has no registry-qualified reference in local inspect output. A Docker Hub lookup for the name was unauthorized, which does not establish that no private or alternate registry exists. The public source commit `23c0d92e11af1dea821f972b5f0a739060958002` is signed by GitHub web-flow and its signature verified against GitHub's published key; that authenticates the source commit only, not the target image digest.

A clean `buildx --pull --no-cache` build from the signed source and pinned public base completed as image `sha256:0469204e3df61fecf9b52e5c4ad328faecc1357432179541becf6a9b5ee27e47`. It did not match the pinned image `59f83...e2e2`: the base layers and final app layer matched, but build layers 5–11 differed. Therefore clean local reproducibility does not establish the exact target digest. The previous locally matching rebuild evidence also remains operator-generated and cannot satisfy publisher authentication.

## Code and offline checks

The pair preflight now requires a `cosign verify-attestation --type slsaprovenance` check bound to an immutable `image@sha256:...` and an independently pinned certificate identity and OIDC issuer before Python preflight or Direct admission. The trust policy is deliberately not taken from the runtime descriptor. Since no independently verified publisher identity/policy for this image is available, the production constant remains unset and preflight fails closed before Direct. No grant, pair, or benchmark model was started.

Offline tests cover a digest-bound successful cosign invocation, missing policy, mutable reference, verifier failure, empty evidence, plus serialized preflight evidence and the pre-Direct blocker. Targeted suite: `.venv/bin/python -m pytest -q tests/test_autonomous_v01_pair_diagnostic_runner.py` — 53 passed. The mock-positive test validates argument binding and evidence transport only; it is not publisher evidence.

## Remaining external input

To proceed, the image owner/publisher must provide an independently verifiable SLSA provenance/signature for the exact digest and its trusted certificate identity and OIDC issuer (or the contract must be revised by its owners to permit another attested image process). The current verifier receives the local proof but not such a publisher statement, so the existing REJECT remains correct. The clean build digest mismatch must not be substituted for the pin.
