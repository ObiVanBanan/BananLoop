# SOPCC production-style runtime reproduction

The checked-in `prepare_sopcc_runtime` command builds the public fixture and ordinary safe Harbor overlay, writes a fresh SOPCC descriptor, then copies the other eleven descriptors only after validating them against the exact frozen catalogue. The receipt records those external descriptor hashes and explicitly marks them as not committed. It hashes attestation bytes from the current checkout itself; no descriptor JSON is edited by hand. The fixture ZIP uses fixed member order and metadata so repeated builds from the same public inputs are byte-identical.

This reproduced exact source checkout is `f9d182d02907da13305212a9288ed18df6d3efec`; the public task checkout is AutoResearchExam `23c0d92e11af1dea821f972b5f0a739060958002`. The producer verified local Docker image ID `sha256:05b5860b99eb49e4d40b3d9053e0a5179793d79e9184bfcddf006f9b247f3f4b` against the frozen catalogue and checked the two-build OCI provenance and attestation for config `sha256:982e54b58632efd2d910b2b20a9fa108b8204eb89f75a60b1d47e5758f055978` and manifest `sha256:bfc289513b7b4da0586a6e2acea4f334e30178c3cf7b186a642fc6b3b2fecb3f`.

Reproduce with new values for `RUN` and the existing verified runtime source. `ARE_SOURCE` must be the exact public task checkout, `VERIFIED_RUNTIME` the independently verified eleven-descriptor source, and `HARBOR` the configured Harbor executable:

```sh
RUN=$(mktemp -d /tmp/bl044-sopcc-runtime.XXXXXX)
chmod 700 "$RUN"
PYTHONPATH=src python -m benchmarks.autoresearchexam.prepare_sopcc_runtime \
  --repo "$PWD" \
  --source-task "$ARE_SOURCE/sopcc-online-chance-constrained-policy" \
  --contract benchmarks/autoresearchexam/sopcc-public-mcp-contract.json \
  --verified-runtime-root "$VERIFIED_RUNTIME" \
  --output-root "$RUN/runtime"
PYTHONPATH=src python -m benchmarks.autonomous_v01.runner preflight \
  --runtime-root "$RUN/runtime" \
  --out "$RUN/offline-preflight.json" \
  --harbor-binary "$HARBOR" \
  --codex-auth-status 'Logged in using ChatGPT' \
  --codex-version 'codex-cli 0.174.0'
```

The observed output was `READY_NON_RPDI_DIAGNOSTIC`, zero blockers, and all 12 task IDs eligible. All six implementation gates passed; `call_limit_policy` remained `OBSERVE_ONLY`; Harbor, AI judge, and live models were not started. Provider, private grader, and HOLDOUT calls were zero. The public contract file SHA-256 was `9b496aba613517689191824be0fae755929db95136e5447fe9c3c3b3c67a51de`; generated fixture SHA-256 was `8db8d94d7c76b4abd33081baed6ab1e2bb8f3691772429a4a74d20f843ad840a`, evaluator bundle SHA-256 `18b4cb3bc9161ecec094518bb6dfe2354b63620dfccf2978fe3984fc6c632dc2`, and attestation SHA-256 `1de83dc5b473292ad10ab38235bce045845c8811537c2497c252aa53db75cd25`. Full catalogue hashes, all twelve descriptor input hashes, gate values, and the offline preflight report digest are in `production-runtime-repro.json`.

Focused offline tests passed: `python -m pytest -q tests/test_prepare_sopcc_runtime.py tests/test_are_sopcc_fixture.py tests/test_are_public_sopcc.py tests/test_autonomous_v01_runner.py` (60 passed). The generation tests cover fixed ZIP metadata, automatic attestation hashing, twelve descriptor inputs, symlink rejection, and wrong-image rejection.

This is internal non-RPDI diagnostic evidence only. Historical private-source exposure remains disclosed; this does not establish independent or holdout acceptance. The live path remains on HOLD under `OBSERVE_ONLY`; this reproduction did not bypass that gate.
