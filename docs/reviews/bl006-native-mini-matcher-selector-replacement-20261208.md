# BL-006 runtime replacement: mini-matcher selector A/B record

**Recorded:** 2026-12-08
**Classification:** `BL-006 REPRODUCIBILITY EXPERIMENT COMPLETE UNDER OWNER-APPROVED NON-HISTORICAL REPLACEMENT`
**No release, leaderboard, or BananLoop-vs-ordinary-Codex win is claimed.**

## Decision and scope check

The two frozen native runs were executed and their receipts reconcile against the same manifest and exact source SHA. They compare BananLoop's `llm` portfolio-selector mode with its `deterministic` portfolio-selector mode on one 16-case public mini-matcher DEV fixture. Both arms use the BananLoop campaign runner and Codex implementer; there is no ordinary iterative Codex control arm. This meets the narrow BL-006 card requirement for a reproducible selector experiment: two clean runs, identical pinned inputs/configuration, and pin-substitution rejection before real dispatch. The original `cd753c9` replay remains unavailable and is not claimed; the owner-authorized non-historical replacement and model-alias exception are recorded in the manifest.

The separate, broader release benchmark in the repository's [benchmark evidence register](../BENCHMARK_STATUS.md) and [Issue #64](https://github.com/ObiVanBanan/BananLoop/issues/64) remains unaccepted and untested by these runs. Issue #64 specifies three AutoResearchExam v1.1 tasks, ordinary iterative Codex as A and BananLoop as B, independent terminal HOLDOUT scores, and a cost-gated result (B must beat A on at least two of three tasks without spending more per task or in total). These runs have one different task, DEV-only feedback, no HOLDOUT, unequal selector-mode call counts, unknown provider tokens/cost, and no direct-Codex control. They do not satisfy, estimate, or qualify Issue #64; that independent release question is outside BL-006's narrow selector-reproducibility criterion.

The repository evidence register remains authoritative: the release benchmark is still blocked/ineligible. This report records a runtime and selector-mode experiment only.

## Frozen identities

| Item | Identity |
|---|---|
| Candidate source commit | [`59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca`](https://github.com/ObiVanBanan/BananLoop/commit/59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca) |
| Recreated source archive SHA-256 | `fa9eb57f0d26f90f37b557c32b574446eb73c6b25daffd0533bd4db666b1d5e5` |
| Extracted source tree SHA-256 | `a0487c821d9ed3137e1ff79b3eb536f91ca3331e6bd1535da9f72fc0247ec037` |
| Canonical frozen manifest SHA-256 | `828fc619bdf1c45e9ba70159a6a1717e7748fbe1cd6ba9397576ad02c14f54da` |
| Manifest file-byte SHA-256 | `d9019d9f94d7b66a011f96a86f6d58e5d8fc1d2c5d82b5f3e3c68c6b2f83b193` |
| Native preflight attestation SHA-256 | `3ac632c5bed60db9cfcd10d0567e166c0234f108bb57cd839a3a996b7267e747` |
| Frozen portfolio SHA-256 | `5a0f4a020d835520c613d15c2491271240c39cc8b7d2062f25ccf4923edc2be2` |
| Runtime | Manjaro Linux x86_64; Codex CLI `0.174.0`; Bubblewrap `0.13.0`; Python `3.12.15` |
| Model pin | Alias `gpt-6-luna`; immutable revision unavailable (`null`) |

The manifest pins these fixture files: `TASK.md` `03d5b78aac838ddcef46428817dabdc5e1fa23029f8f34cefbd7eb4bada008d7`, `README.md` `f685ec24af2742b45e989453ce76c99cf88484de665ddae910aab32e008c4b5c`, `evaluator.py` `8311cb1a34196e3b97282f5bfea3b1a63a93d2a482591bc610f1c03b447030eb`, and `matcher.py` `9483c9a49f983c94d273d2f71b663c1a84d54d3fd574b8da44de1c86aed2800d`.

## Run and pair outcomes

The label numbers are frozen replicate labels for this one fixture; they are not three independent benchmark tasks, and they are not evidence of a multi-task sample. Scores below are the campaign report's aggregate DEV `quality` champion values. Every campaign is `DEV_ONLY`; validation and final holdout were not configured.

| Run | Label | Deterministic selector | LLM selector | LLM − deterministic | Descriptive pair result |
|---|---:|---|---|---:|---|
| 01 | 503 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 01 | 607 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 01 | 709 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 01 | 811 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 01 | 919 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 02 | 503 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 02 | 607 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 02 | 709 | `GOAL_MET`, 1.000 (Δ +0.5625) | `PAUSED_NEEDS_INPUT`, 0.4375 (Δ 0.0000) | −0.5625 | deterministic arm higher; LLM arm did not improve champion |
| 02 | 811 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |
| 02 | 919 | `GOAL_MET`, 1.000 (Δ +0.5625) | `GOAL_MET`, 1.000 (Δ +0.5625) | 0.0000 | tie |

Descriptively, this selector-mode comparison has **0 LLM-selector advantages, 9 ties, and 1 deterministic-selector advantage** across its ten repeated label-pairs. The last LLM campaign's command pipeline exited successfully and its runner receipt says `completed`, but the campaign's own outcome is `PAUSED_NEEDS_INPUT`; the two statuses are distinct. Its campaign report records a rejected experiment with candidate metric `0.0`, unchanged champion `0.4375`, and `DEV_ONLY` assessment. This is not a BL-006 win/loss tally.

## Resource accounting and UNKNOWN values

| Per run | Deterministic selector | LLM selector | Total |
|---|---:|---:|---:|
| Campaigns | 5 | 5 | 10 |
| BananLoop agent calls in campaign reports | 5 | 10 | 15 |
| Logical Codex wrapper invocations | 5 | 10 | 15 |
| Evaluator calls/receipts | 10 | 10 | 20 |
| Unknown action outcomes reported | 0 | 0 | 0 |

Across both runs: 20 campaigns, 30 logical Codex invocations, 30 reported agent calls, 40 evaluator calls/receipts, and zero recorded unknown action outcomes. Run wall time was 479.860 seconds and 438.123 seconds. All 20 campaign workspaces began with exactly the four pinned public input files plus new Git metadata and empty campaign state; no trial workspace/state was reused. The two top-level run receipts reconcile to 10 campaigns, 15 Codex invocations, and 20 evaluator receipts each.

Consumption limits and unknowns:

- The Codex adapter exposes logical invocation counts but no provider input/output/cached-token or billable USD usage. Token consumption and attributable subscription cost are therefore **UNKNOWN**, not zero.
- `separate_api_cost_usd: 0` means no separately billed API path was used; it does not establish zero subscription consumption or zero attributable USD cost.
- The manifest has no provider-enforced token cap (`provider_token_cap: null`). The wrapper enforced the logical Codex-call cap of 15 per run/30 total, and the runner enforced 20 evaluator receipts per run/40 total.
- `gpt-6-luna` is an alias with no immutable model revision in the receipts. Exact model build/version is **UNKNOWN**.
- Peak CPU/RAM/disk measurements and provider-side cost were not recorded. This run used the local Manjaro host, not Issue #64's target Windows 2-CPU/8-GB/24-GB-disk pilot environment.

## Admission, chronology, and integrity

The final manifest's 25 negative admission substitutions were denied with zero real Codex or evaluator calls. The fake positive sentinel in the gate script is not a real inference. The initial corrected-runner attempt under the superseded manifest failed at admission because the runner omitted `workspace_write_profile_path`; it created one fresh workspace but never dispatched a model or evaluator call. Its original receipt was preserved and separately reconciled as `PRE_DISPATCH_ADMISSION_FAILED` with an empty wrapper ledger. It is not counted among the two runs.

The full native receipts remain in the local worktree at `benchmarks/selector_ab_v3/receipts/`. A safe publishable copy is linked below. The publish copy contains manifests, admissions, run/trial receipts, human-readable campaign summaries, the invocation ledger, and hashes; it excludes raw `init.log`/`run.log`/`report.log`, per-trial SQLite databases, copied trial repositories, and virtual environments. The separate pre-existing modified `selector_ab_v2` SQLite and its WAL/SHM are also excluded and were not deleted. The digest index records SHA-256 values for safe published files and local-only full SQLite receipts.

Primary artifacts:

- [Frozen manifest](../../benchmarks/selector_ab_v3/manifest.json) — canonical digest `828fc619bdf1c45e9ba70159a6a1717e7748fbe1cd6ba9397576ad02c14f54da`.
- [Final admission gates](../../benchmarks/selector_ab_v3/admission-gates.json) — file digest `2e8847263c3b474393bd6de5332f5685142f53dba8f74644c02b241e6c32f2b2`.
- [Run 01 receipt](../../benchmarks/selector_ab_v3/published-evidence/run-01/run-receipt.json) — `dbc047aac833f95903cb0233e77a9cbb7a001aad03895267f045c1054156e146`.
- [Run 02 receipt](../../benchmarks/selector_ab_v3/published-evidence/run-02/run-receipt.json) — `62c41113b8470f0ac4e3d40022e20336df0feb3ef637492cd97004398d1e01c0`.
- [Two-run summary](../../benchmarks/selector_ab_v3/published-evidence/two-run-summary.json) — `d0d3335ae48e0b213ddde47272b73a7b97175f4a3ce638f3ad70660bbdc098dd`.
- [Invocation ledger](../../benchmarks/selector_ab_v3/published-evidence/codex-invocations.jsonl) — `8d560392a81cd93cb0d3d333a1867ba2160a936a53d9415ab321725f9bd8c800`.
- [Receipt digest index](../../benchmarks/selector_ab_v3/published-evidence/receipt-index.json) — `7e66c3a534a8847da8e330940df9db21b64e3d7b0cfbf26c6c0077e94af11a13`.
- [Machine-readable outcomes](../../benchmarks/selector_ab_v3/published-evidence/trial-outcomes.json) and [offline evidence verifier](../../benchmarks/selector_ab_v3/verify_published_evidence.py).
- Each run folder contains ten `admission.json`, `receipt.json`, and sanitized `campaign-report.md` files, with exact per-file hashes in the receipt digest index. The locally retained full SQLite receipt paths and digests are indexed but the databases themselves are not published.
- [Superseded pre-dispatch failure reconciliation](../../benchmarks/selector_ab_v3/published-evidence/attempt-001/reconciliation.json); it records zero calls and is separate from the completed runs.

## Commands

Recorded focused offline regression command (62 passed; no model/evaluator calls):

```bash
env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src \
  /home/sonik/orca/workspaces/BananLoop/bl046-offline-resume-followup/.venv/bin/python \
  -m pytest -o addopts='' -q \
  tests/test_selector_ab_v3_admission.py \
  tests/test_bl006_codex_wrapper.py \
  tests/test_codex_adapter.py
```

Recorded final 25-gate command (no real dispatch):

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=benchmarks/selector_ab_v3 \
  /home/sonik/orca/workspaces/BananLoop/bl046-offline-resume-followup/.venv/bin/python \
  benchmarks/selector_ab_v3/manifest_gates.py \
  --expected-manifest-sha256 828fc619bdf1c45e9ba70159a6a1717e7748fbe1cd6ba9397576ad02c14f54da
```

Original two-run command, recorded for provenance only; running it again would make live Codex calls and requires separate authorization:

```bash
BL006_EXPECTED_MANIFEST_SHA256=828fc619bdf1c45e9ba70159a6a1717e7748fbe1cd6ba9397576ad02c14f54da \
PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH=/home/sonik/orca/workspaces/BananLoop/bl006-replacement/benchmarks/selector_ab_v3 \
/home/sonik/orca/workspaces/BananLoop/bl046-offline-resume-followup/.venv/bin/python \
/home/sonik/orca/workspaces/BananLoop/bl006-replacement/benchmarks/selector_ab_v3/native_runner.py
```

To independently verify the published safe evidence without network access, Codex credentials, model calls, or SQLite files:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=benchmarks/selector_ab_v3 \
  python3 benchmarks/selector_ab_v3/verify_published_evidence.py
sha256sum benchmarks/selector_ab_v3/manifest.json \
  benchmarks/selector_ab_v3/native-runtime-preflight.json \
  benchmarks/selector_ab_v3/source-59056c8.tar
```

The runtime source tree used by the runner can be reconstructed from the pinned source commit (the generated archive and virtual environment are not published):

```bash
git archive --format=tar \
  --output benchmarks/selector_ab_v3/source-59056c8.tar \
  59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca
mkdir -p benchmarks/selector_ab_v3/runtime-source-59056c8
tar -xf benchmarks/selector_ab_v3/source-59056c8.tar \
  -C benchmarks/selector_ab_v3/runtime-source-59056c8
printf '%s\n' 59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca \
  > benchmarks/selector_ab_v3/runtime-source-59056c8/.source_sha
```

## Remaining limitations

The BL-006 reproducibility experiment is complete under the owner's non-historical replacement and model-alias decisions. It does not answer the separate Issue #64 ordinary-Codex-vs-BananLoop release benchmark: no direct-Codex control, three-task AutoResearchExam split, independent VALIDATION/HOLDOUT, equal-cost comparison, or target-host resource measurements were part of this experiment. Model token usage and subscription-attributable cost remain UNKNOWN, and the immutable model revision remains unavailable (the owner accepted the disclosed alias limitation for BL-006). Issue #64 remains unaccepted; these receipts make no release-performance claim and do not authorize any additional run.
