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
