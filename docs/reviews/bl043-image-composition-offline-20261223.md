# BL-043 image composition and offline provenance gate — 2026-12-23

## Decision

Removed the mandatory Cosign preflight introduced in `f54888e`. Its production policy was unset, and its target used the local Docker image ID as `image@digest`; this value is not a registry manifest digest. The public task contract supplies a local image pin and no publisher identity, OIDC issuer, registry reference, or signature policy. The code no longer invents that trust policy or labels local evidence as publisher authentication.

The pair remains blocked before Python/Direct admission because the complete layer audit found three unresolved effective-file content differences between the pinned image and a fresh public-source build. The blocker is `CARPS image composition not proven: 3 layer content differences remain review-required; Docker image ID is not a registry manifest digest`. No verifier decision or historical receipt was changed.

## Build chain and image identities

The source input is public `bespokelabsai/AutoResearchExam` commit `23c0d92e11af1dea821f972b5f0a739060958002`. The recorded task Dockerfile SHA-256 is `db4287837f939b925e9ded958953713889f16044efb71ddc853e86aa802f3714`, `.dockerignore` is `172c9772dd4171f99e71b3648c2da214e5e24c74d8b8166159cddfca1acb64bb`, and the earlier public source build receipt records the nine-file `/app` inventory and requirements digest. The source paths are `carps-star-discrepancy-subset-select/environment/Dockerfile` and `.dockerignore` at the pinned commit.

The retained local tag `bananloop-are-carps-public-dev:1.1.0` inspected as `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2`. A clean `buildx --pull --no-cache` build from the pinned public source is separately retained as `sha256:0469204e3df61fecf9b52e5c4ad328faecc1357432179541becf6a9b5ee27e47`. It is a candidate clean pin only; the existing pin was not changed. The clean build matches four base layers and the final application layer; layers 5–11 differ. Five of twelve layers compare identical by the recorded DiffID values.

The Docker-save exports do not contain a registry manifest digest. Their exported config hashes differ from the locally inspected Docker image IDs, and exported layer-tar hashes differ from the config-declared DiffIDs. The audit records those values separately and marks the Docker-save-to-DiffID binding as unverified. It does not promote the export to OCI registry evidence.

## Full content audit

`carps-public-image-layer-content-audit.json` inventories all 12 layers of both exports, all layer entries (including dot paths and whiteouts), file hashes, modes, ownership, link targets and effective root filesystems. It records 5,940 per-layer entry differences. The effective inventories each contain 15,214 paths; 5,922 path records differ, mostly metadata timestamps and Python bytecode timestamp headers. One locked agent account last-change field differs. After normalizing only those categories and one dpkg log's timestamps, three effective contents remain unresolved: the `ldconfig` cache and two apt build logs. Their file bytes and hashes differ; equal file sizes do not prove equal contents. The effective-rootfs content difference count is therefore 3, and pair preflight stops.

Audit SHA-256: `03959e3d8a409580e09fef5bfa817d2c7bf77bf08a0bc1c420791aed299e4f65`. The report contains inventory metadata and hashes, not file payloads. Deleted entries and whiteouts remain in the per-layer inventory, so the effective-rootfs view does not erase lower-layer evidence.

## Evidence transfer and verifier boundary

The fixture builder places the compressed audit alongside the public image comparison and build receipt. The backend manifest binds the audit hash, status and image pin. CARPS runner validates these bytes before execution; pair preflight follows the runtime fixture binding and repeats the audit, source-revision and image-pin checks before any Direct admission. The preflight field is `image_layer_content_audit`, with authority explicitly marked operator-generated and not publisher-authenticated.

An offline fixture-transfer regression checks exact binding and confirms the three unresolved differences survive transfer. Negative tests reject wrong/tampered audit scope, invalid authority, malformed layer inventories, DiffID conflation, and a preflight with review-required or unclassified differences. The verifier remains responsible for its own decision if evidence is later complete; this report is not verifier approval.

## Reproduction

Save the two local images with `docker save` using the pinned tag and clean candidate tag, then run `python -m benchmarks.autoresearchexam.image_layer_audit` with both archive paths, both locally inspected image IDs, source revision `23c0d92e11af1dea821f972b5f0a739060958002`, and the Dockerfile and `.dockerignore` hashes above. The generated canonical audit should report 12 layers per image, 5 identical layers, 5,940 changed entries, zero unclassified differences, and three review-required content differences. The focused offline suite passes with `.venv/bin/python -m pytest -q tests/test_are_image_layer_audit.py tests/test_autonomous_v01_pair_diagnostic_runner.py`.

No live model or evaluator was started; no grant was used; no historical UNKNOWN or REJECT was edited or replayed.
