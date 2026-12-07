# BL-044 exact-head offline recheck · 2026-12-07

## Source and safety boundary

- Tested source: `45c8bd750238d9f87e9975115d50893e2ed8295f` (`Fence manual pivots after durable usage breach`). The live PR #152 ref returned the same SHA from `git ls-remote origin refs/pull/152/head`.
- Worktree: the task's isolated child worktree, on `ObiVanBanan/bl044-harbor-luna-pr152-c6afb8`, tracking `origin/pr-152-head`. The initial tree was clean. The sibling PR, `main`, and BL-046 card were not changed.
- No production-code defect reproduced in the checked source, so this recheck adds no code patch. It records current offline regression results and does not replace or rewrite earlier campaign reports.
- All four pytest profiles below ran with `OPENAI_API_KEY` and `AZURE_OPENAI_API_KEY` unset. No live model call, Harbor dispatch, evaluator dispatch, validation submission, or holdout access was started by this recheck.

## Current-head offline checks

Each profile exited 0:

| Profile | Result | Coverage |
|---|---:|---|
| Harbor trial projects, binary protocol assets, CARPS metric, shortest-CI, public evaluator/fixture, Newton, SOPCC, safe overlays, pivot and public runner contracts | **285 passed** in 32.74 s | Includes candidate-entrypoint and ZIP-before-pivot regressions, public metric contract and fixture-builder checks, and pivot saga/CLI tests. |
| Champion recovery, autonomous runner, CARPS metric, evaluator verification and v2 campaign CLI | **167 passed** in 49.70 s | Includes recovery binding, UNKNOWN/receipt verification, and replay-related regression coverage. |
| ARE optimization runner, public DEV kit, public SOPCC and SOPCC runner | **62 passed** in 2.15 s | Covers evaluator deadline and cleanup-reserve boundaries. |
| Trusted evaluator | **15 passed** in 0.51 s | Covers trusted-evaluator result and failure handling. |

The profiles overlap; their counts are per command, not a count of unique tests. Exact reproduction commands:

```sh
env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_autonomous_v01_harbor_trial_projects.py \
  tests/test_protocol_review_binary_assets.py tests/test_are_carps_metric_contract.py \
  tests/test_shortest_ci_runner.py tests/test_are_public_task_evaluator.py \
  tests/test_are_public_fixture_builder.py tests/test_newton_paired_dev_contract.py \
  tests/test_are_sopcc_runner.py tests/test_are_sopcc_fixture.py \
  tests/test_are_safe_harbor_overlay.py tests/test_prepare_sketched_newton_job.py \
  tests/test_pivot.py tests/test_v2_pivot_saga.py tests/test_v2_campaign_cli.py \
  tests/test_autonomous_v01_runner.py tests/test_autonomous_v01_task_catalogue.py \
  tests/test_autonomous_v01_public_task_runner.py \
  tests/test_autonomous_v01_full_arm_series.py

env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_champion_recovery.py tests/test_autonomous_v01_runner.py \
  tests/test_are_carps_metric_contract.py tests/test_evaluator_verification.py \
  tests/test_v2_campaign_cli.py

env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_are_optimization_runner.py tests/test_are_public_devkit.py \
  tests/test_are_public_sopcc.py tests/test_are_sopcc_runner.py

env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_trusted_evaluator.py
```

`git diff --check` was clean before documentation was added. It is rerun after these edits.

## Failure-matrix disposition

| Matrix item | Exact-head disposition | Evidence boundary |
|---|---|---|
| Missing candidate entrypoints and opaque ZIP pivot handoff | **PASS** | Current 285-test profile includes `test_all_catalogue_candidates_exist_in_repository` and `test_benchmark_pivot_accepts_opaque_zip_bundle_before_hypothesis_selection`. Resume coverage also includes `test_application_execute_resumes_each_saga_boundary_after_restart` and `test_v2_cli_prepares_full_campaign_without_provider_call_and_resumes_same_spec`; pivot, saga and CLI modules passed. |
| CARPS historical zero-dispatch cause | **BLOCKED** | The retained historical database records zero dispatch but no initiating setup exception. This recheck cannot reproduce a missing historical exception; later scorer and protocol failures remain distinct. Do not recast this as PASS. |
| CARPS external final scorer / NumPy interpreter boundary | **PASS for archived launcher; BLOCKED for current-checkout continuation-scorer replay** | The prior digest-bound Harbor-interpreter receipt remains the available end-to-end evidence. The preserved limitation that the continuation scorer is absent from this checkout remains open; current contract tests do not replace that replay. |
| Label-risk and shortest-CI metric semantics | **PASS for offline contract and fixture-builder regressions** | Current 285-test profile passed CARPS, shortest-CI, public evaluator and fixture-builder tests. Prior descriptor/fixture pins remain historical evidence; this test run does not approve any new campaign. |
| Newton/SOPCC offline preparation | **PASS, offline only** | The saved receipt `/home/sonik/bananloop-benchmark-env/runs/bl044-newton-public-rebuild-45c8bd7.acocal/offline-preflight.json` is byte-bound by SHA-256 `b1b10d5aecc17141547c5b815ec615186427579d3a0dc45bc156b61d96fea173`: `READY_NON_RPDI_DIAGNOSTIC`, 12 planned/eligible tasks, zero blockers, `OBSERVE_ONLY`, `live_models_started=false`, `harbor_started=false`, `ai_judge_started=false`. This is preflight, not a live DEV acceptance run. |
| Newton bounded public DEV history | **PASS, narrowly, on its recorded campaign; current live acceptance BLOCKED** | The earlier bounded run and its two verified evaluations remain bound to their historical source/campaign. The 45c8bd7 offline recheck makes no new model call and does not claim Full completion or promotion. |
| Newton candidate-error classification and historical T2 exit 2 | **PASS for current regression coverage; BLOCKED for the old initiating cause** | The current 285-test profile includes the candidate-failure cases for return codes 5, 8 and 10 and the no-score-on-unverified-cleanup guard. The retained T2 run remains `UNKNOWN` because its initiating exception was not saved; it is not reclassified from aggregate status. |
| SOPCC historical public DEV diagnosis | **PASS, narrowly, as negative diagnostic evidence** | The earlier campaign's score/Integration FAIL receipts remain historical and campaign-bound. They do not prove a successful candidate, promotion, or current live acceptance. |
| SOPCC verifier rejection, representativeness and unresolved evidence gaps | **BLOCKED** | Existing verifier rationale and historical receipts remain the evidence. No independent representativeness proof or new ordinary verifier approval was produced by offline tests. |
| SOPCC reported three-layer clean-rebuild discrepancy | **BLOCKED / unresolved** | No authoritative, digest-bound source/image receipt was produced to resolve the reported discrepancy. The prior review finding is disputed, not a confirmed code defect; no explanation or equivalence is inferred here. |
| SOPCC invalid optimizer output and UNKNOWN usage | **BLOCKED / UNKNOWN, historical** | The prior campaign has no score receipt and no replay. It remains separate from the scored negative diagnostic campaign; this recheck neither retries nor reclassifies it. |
| Evaluator deadlines, cleanup reserve and trusted result handling | **PASS for current offline regressions** | The 62-test deadline profile, 167-test verification/recovery profile and 15-test trusted-evaluator profile passed at the exact source SHA. This does not resolve old campaign UNKNOWNs. |
| Provider-enforced hard output cap | **BLOCKED; HOLD preserved** | The configured SIWC route still lacks provider-enforced `max_output_tokens`: the [official preview limits](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) list it as unsupported, and the current adapter records the same limitation. The exact-head receipt is `OBSERVE_ONLY`; no alternate metered route was configured or used. No live call is authorized by this evidence. |

## Result

The verified offline code paths pass on exact HEAD `45c8bd7`; no additional production fix was justified by a reproduced defect. BL-044 remains open: historical CARPS setup cause, current continuation-scorer replay, SOPCC evidence/approval limits, and provider-enforced cap are unresolved. Do not infer a provider cap, successful Full campaign, HOLDOUT acceptance, or fresh live result from these offline checks. The saved preflight receipt is current-head evidence; CI statements from older SHAs are not re-certified here.
