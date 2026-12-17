# SOPCC public image build check · 2026-12-05

This procedure uses only the public `environment/` build context from AutoResearchExam commit `23c0d92e11af1dea821f972b5f0a739060958002`. The `.dockerignore` excludes `are-grader-ctx`; no grader or holdout input is part of the context. `public-input-manifest.json` records every file digest in the allowlist.

Starting from the public context at that exact commit, create two copies and normalize all file, symlink, and directory mtimes. Touch directories deepest-first so updates to their children cannot change directory mtimes afterward:

```sh
PUBLIC_CONTEXT=/path/to/AutoResearchExam/sopcc-online-chance-constrained-policy/environment
CONTEXT_A=/tmp/sopcc-public-a
CONTEXT_B=/tmp/sopcc-public-b
mkdir -p "$CONTEXT_A" "$CONTEXT_B"
cp -a "$PUBLIC_CONTEXT/." "$CONTEXT_A/"
cp -a "$PUBLIC_CONTEXT/." "$CONTEXT_B/"
for context in "$CONTEXT_A" "$CONTEXT_B"; do
  find "$context" -type f -exec touch -h -d @1700000000 {} +
  find "$context" -type l -exec touch -h -d @1700000000 {} +
  find "$context" -depth -type d -exec touch -h -d @1700000000 {} +
done
```

Metadata checks confirmed every path had identical mtimes in both copies. Build each without cache or pulling the pinned base:

```sh
docker build --platform linux/amd64 --pull=false --no-cache \
  --build-arg SOURCE_DATE_EPOCH=1700000000 \
  --file "$CONTEXT_A/Dockerfile" --tag bl044-sopcc-canonical-20261205:a "$CONTEXT_A"
docker build --platform linux/amd64 --pull=false --no-cache \
  --build-arg SOURCE_DATE_EPOCH=1700000000 \
  --file "$CONTEXT_B/Dockerfile" --tag bl044-sopcc-canonical-20261205:b "$CONTEXT_B"
```

Both builds used the task Dockerfile and pinned base `public.ecr.aws/docker/library/python:3.13-slim-bookworm@sha256:01f42367a0a94ad4bc17111776fd66e3500c1d87c15bbd6055b7371d39c124fb`. Public file manifests matched byte-for-byte, and the fixed epoch produced the same image `Created` timestamp. The four base rootfs layers matched. Layers 4, 5, 6, 7, 8, and 12 differ, covering the Debian snapshot package install, Git apt install, user creation, requirements copy, pip install, and final git config layers. `SOURCE_DATE_EPOCH` normalized `Created` to the same value, and visible image Config fields match; config digests differ because their rootfs diff IDs differ. File contents and every context path mtime match. The images contain 6,661 package `.pyc` files each; 6,354 have different contents despite identical observed installed package versions. The task requirements pin NumPy, SciPy, and Torch directly, but not transitive Python dependencies; a later Git installation also uses live Debian indexes. The dated snapshot package layer still differs across fresh no-cache builds. These images therefore do not support reproducible image pins. Do not update SOPCC pins from them.

The canonical first image passed the no-model public baseline smoke (`GRADED`, 4 episodes, mean reward `3.3136`, failure rate `0`). The public runner bytes inside it hash to `ebaa669d4c23137cb50cb656e361e7c22c6fc8aa9e40513d9471559d88ad7b70`. The public DEV runner completed and removed its container; `docker ps -a` found no remaining containers for that image. Full image config and rootfs layer IDs are in `build-comparison.json`.

The offline global preflight was run with the Harbor virtualenv and is preserved in `offline-preflight.json`. It returned `PREP_BLOCKED`: the SOPCC runtime descriptor does not match frozen catalogue pins, Newton's evaluator fixture bundle is stale, and seven other task runtime overlays are unsafe. It started neither Harbor nor models. The standalone shell Python lacked Pydantic and failed before preflight; the saved result is from the configured Harbor virtualenv.

The `live_e2e run` CLI was inspected without dispatch. It offers a wall-clock `--seconds` limit and `--approve-live`, but no aggregate token ceiling or hard total provider-call cap; the finite-budget requirement is therefore not enforceable through this entry point. No provider request was made and campaign policy was not changed.

A read-only Newton fixture rebuild attempt used the public task files and the existing public contract artifact, but stopped at `public MCP contract digest or scope does not match its content`. No runtime descriptor or gate was edited or bypassed. Newton remains a separate stale-fixture blocker for its owning task.

Evidence from commit `8150aa3` remains unchanged. This follow-up adds the normalized-input comparison without replacing earlier image or retry evidence.

## Patched runner retry acceptance

The stock build above is preserved as the original negative comparison. The retry build uses the public task context at the same source revision with the reviewed retry patch applied only to `app/harness/runner.py` (patch SHA-256 `e6f9d9ffc44068ab8b706d7b61355bbda3e9d8a9930883310310eca6074aafff`; resulting runner SHA-256 `cda09e8181f900677a17f6525402a4e6c4841734484abbaa845b8267b9eee5b7`). The manifest identifies every public app input and the replacement dependency lock. The copied context contains no grader or holdout data.

`retry-public.Dockerfile` is the accepted public recipe and `retry-requirements.lock` pins every transitive Python wheel by version and SHA-256. It installs from a local wheelhouse with `--no-index --no-cache-dir --no-compile --require-hashes`, disables Python bytecode writes, uses an exact Debian snapshot and package versions, removes apt/ldconfig caches, and sets all source and directory mtimes to `SOURCE_DATE_EPOCH=1700000000`. The wheelhouse itself is intentionally not checked in; the hashes and package requirements make its exact contents verifiable.

Two separate normalized contexts were built from scratch with BuildKit 0.35.1 via buildx 0.37.2, `--no-cache`, and OCI `rewrite-timestamp=true`. The Docker exporter cannot apply timestamp rewriting while unpacking, so OCI output was converted to Docker load archives by the included digest-checking helper. Both OCI archives had manifest `sha256:bfc289513b7b4da0586a6e2acea4f334e30178c3cf7b186a642fc6b3b2fecb3f`, config `sha256:982e54b58632efd2d910b2b20a9fa108b8204eb89f75a60b1d47e5758f055978`, created time `2023-11-14T22:13:20Z`, and identical twelve rootfs diff IDs and compressed layers. After import, both local images had ID `sha256:05b5860b99eb49e4d40b3d9053e0a5179793d79e9184bfcddf006f9b247f3f4b` and identical rootfs layers. This is a local image ID and OCI build digest evidence; no registry RepoDigest is claimed.

The patched runner bytes were verified inside each independently built app layer. A no-model public DEV baseline smoke on the pinned imported image returned `GRADED`, 4 episodes, mean reward `3.3136`, failure rate `0`, and provider calls `0`; the runner cleaned up its container. The copied public runtime descriptor now validates its updated catalogue image pin, patched SOPCC fixture, observed normalized public MCP contract and regenerated safe DEV overlay. The fixture bundle SHA-256 is `9c32f5342995a108443b84c2e16b2e4a10da76c7b93737f62b52bf95d45c53b1`; the MCP contract file SHA-256 is `9b496aba613517689191824be0fae755929db95136e5447fe9c3c3b3c67a51de`.

An initial retry preflight against the older copied runtime root remained `PREP_BLOCKED` on seven unsafe overlays and the Newton fixture stale against this checkout; its output is preserved as failed evidence. The final control-root preflight below uses the coordinator-verified twelve-descriptor set, changes only SOPCC, and returns READY. The `live_e2e` entry point has only a wall-clock `--seconds` cap and an explicit live-approval flag, with no total provider-call or aggregate-token ceiling; therefore no finite hard budget can be enforced through that command. No provider request, campaign policy change, private grader access, validation submission, or independent protocol approval claim is part of this evidence.

See `retry-input-manifest.json`, `retry-build-comparison.json`, and `offline-preflight-after-pins.json` for machine-readable evidence. Earlier `8150aa3` evidence and the failed stock-image comparison above remain intact.

### Retry build recipe

Start from a clean checkout of AutoResearchExam at the recorded source commit. Copy only its `sopcc-online-chance-constrained-policy/environment/` directory into two independent context directories, keep its `.dockerignore`, and apply the compressed patch from the source checkout root (`gzip -dc retry-runner.patch.gz | patch -p1`). Replace `Dockerfile` with `retry-public.Dockerfile`, and use `retry-requirements.lock` as `requirements.txt`. Create the local wheelhouse from that hash-locked file with a current pip supporting `--require-hashes`:

```sh
python -m pip download --only-binary=:all: --dest wheelhouse --require-hashes -r requirements.txt
```

Place the same wheelhouse in both contexts. Normalize file and symlink mtimes to epoch `1700000000`, then normalize directory mtimes deepest-first. Build both contexts with the two recorded Buildx commands in `retry-build-comparison.json`, changing only the destination archive to `e.oci.tar` or `f.oci.tar`. Convert and load each exact OCI result:

```sh
python docs/reviews/evidence/bl044-sopcc-public-build-20261205/oci_to_docker_archive.py \
  --input e.oci.tar --output e.docker.tar --tag bl044-sopcc-retry:e
docker load --input e.docker.tar
python docs/reviews/evidence/bl044-sopcc-public-build-20261205/oci_to_docker_archive.py \
  --input f.oci.tar --output f.docker.tar --tag bl044-sopcc-retry:f
docker load --input f.docker.tar
```

Check the OCI manifests/configs and imported Docker IDs/layers against `retry-build-comparison.json`, then run the public no-model smoke using either loaded tag and the usual public DEV runner entry point. The checked-in lock and patch are the frozen inputs; use the recorded manifests and image IDs to detect any drift.

## Final global offline preflight

The earlier blocked run in `offline-preflight-after-pins.json` is retained as failed evidence from the original stale control set. For the final check, the coordinator supplied a verified control root with twelve task descriptors; I copied that set and changed only SOPCC's descriptor to the new public image, fixture, normalized MCP contract, safe overlay, and indexed attestation. The other eleven descriptor bytes are unchanged. The global offline preflight returned `READY_NON_RPDI_DIAGNOSTIC` with no blockers, all 12 tasks eligible, and Harbor, live models, and AI judge not started. The sanitized result and exact cloned runtime root are recorded in `offline-preflight-control-root.json`; no gate was bypassed.
