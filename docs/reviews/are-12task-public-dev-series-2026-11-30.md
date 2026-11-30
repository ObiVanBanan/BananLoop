# ARE 12-task public DEV series · 2026-11-30 UTC

## Run configuration

- Branch: `codex/live-e2e-bl049-diagnostics`; source SHA: `e182502af07fa0f083c5d38bb3b48a0343e3fd28`. Runs used a temporary detached checkout of that exact commit after the shared worktree acquired a concurrent BL-054 report edit; no branch was created.
- Selection: all 12 frozen catalogue task IDs, catalogue order; BananLoop Full only, one separate production `live_e2e run` invocation per task. This is not the documented paired 24-arm Codex comparison.
- Deadline: `--seconds 1800` on every invocation; early protocol/setup/runtime terminal states were kept as observed. The two deadline-finalized tasks measured 1,800.278s and 1,800.235s to terminal report.
- Model argument: `gpt-6-luna`; reasoning label `medium`. Runtime role routing remained authoritative. Public DEV only; no VALIDATION/HOLDOUT/private grader or LLM-as-judge. Automatic retry disabled; UNKNOWN outcomes not replayed.
- Launch configuration: `--case full --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/autonomous-v01-task-runtime-v1-rebuilt-e182502 --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --seconds 1800 --approve-live`; each run overrode `--task` and used its own output root.
- Catalogue SHA-256: `b27bc81a5d335923846e21674a968dba7bd4e77508f3f0e25145686622dbf17b`; manifest SHA-256: `9dbca95a5f9c2bfeab28af78813b1323647f5ddab5c54c334b5d3909182da16f`. Offline preflight `READY_NON_RPDI_DIAGNOSTIC`, zero blockers; report `/home/sonik/bananloop-benchmark-env/runs/bl054-followup-preflight-rebuilt3-e182502.json`.
- Runtime preparation was external to the repository: nine DEV-only overlays rebuilt from pinned public source, eight existing public evaluator fixtures rebuilt against their frozen contract pins, and Newton fixture rebuilt against current source SHA; all 12 descriptors passed the repeated preflight.
- The three previously disclosed source-exposure tasks (`act-tensor…`, `causalpfn…`, `hicard…`) remain internal diagnostics; they do not support blind/independent holdout claims.

## Per-task results

| # | Task | Terminal status | Elapsed (s) | Usage (input/output tokens) | Public DEV score | Cleanup | Result note |
|---:|---|---|---:|---:|---|---|---|
| 1 | `budgeted-imputation-mcar50` | `DEADLINE_FINALIZED` | 1800.278 | 53732/7236 | imputation_r2: -0.0017 → 0.3659 | `CLEANED` | DEV imputation_r2 -0.0017 → 0.3659 (VERIFIED); deadline finalization and verified Champion archived. |
| 2 | `carps-star-discrepancy-subset-select` | `PROTOCOL_REJECTED` | 45.470 | 47061/1607 | — | `CLEANED` | Protocol rejected: pinned public DEV image contents and exclusion of hidden/grader assets were not evidenced. |
| 3 | `cpu-decoder-graph-executor` | `EXPLORATION_FAILED` | 34.061 | 6050/907 | — | `CLEANED` | Exploration failed during protocol-review material construction (EvaluatorVerificationError). |
| 4 | `cpu-llm-decode-throughput` | `EXPLORATION_FAILED` | 32.745 | 6131/882 | — | `CLEANED` | Exploration failed during protocol-review material construction (EvaluatorVerificationError). |
| 5 | `dctabeval-aeac-pooled-cat-statistics` | `DEADLINE_FINALIZED` | 1800.235 | 54406/2109 | — | `CLEANED` | Deadline finalized to baseline; no candidate score/verified comparison available. |
| 6 | `label-efficient-risk-estimator` | `OPTIMIZATION_FAILED` | 150.211 | 54050/2954 | — | `CLEANED` | Optimization failed during durable comparison recovery; evaluator outcome UNKNOWN; not replayed. |
| 7 | `shortest-valid-ci-l2-ece` | `PROTOCOL_REJECTED` | 59.585 | 53003/1730 | — | `CLEANED` | Protocol rejected: 1,799s evaluator timeout was not safe for the 768-call panel. |
| 8 | `sketched-newton-cov-estimator` | `PROTOCOL_REJECTED` | 44.087 | 54656/1476 | — | `CLEANED` | Protocol rejected: 120s evaluator timeout conflicts with 90s candidate-run cap. |
| 9 | `sopcc-online-chance-constrained-policy` | `PROTOCOL_REJECTED` | 51.836 | 53399/1894 | — | `CLEANED` | Protocol rejected: public image content/data boundary not evidenced. |
| 10 | `act-tensor-sparse-panel-imputation-r2` | `PROTOCOL_REJECTED` | 47.711 | 15472/1676 | — | `CLEANED` | Protocol rejected: scorer maps invalid/failing candidate runs to numeric scores. |
| 11 | `causalpfn-cate-pehe-ihdp-surfaceb` | `PROTOCOL_REJECTED` | 47.462 | 21115/1432 | — | `CLEANED` | Protocol rejected: declared CausalPFN backend did not match supplied adapter/backend evidence. |
| 12 | `hicard-latent-encoder` | `PROTOCOL_REJECTED` | 47.436 | 16710/1662 | — | `CLEANED` | Protocol rejected: scorer maps invalid/failing candidate runs to numeric scores. |

## Artifacts

Run root: `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502`. Each task folder contains its `selection.json`, frozen manifest/preflight, arm logs/state, `live-e2e-report.json`, and (when launched) `arm/result.json` and `arm/worker-result.json`. Per-task report paths:

1. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/01-budgeted-imputation-mcar50/live-e2e-report.json`
2. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/02-carps-star-discrepancy-subset-select/live-e2e-report.json`
3. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/03-cpu-decoder-graph-executor/live-e2e-report.json`
4. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/04-cpu-llm-decode-throughput/live-e2e-report.json`
5. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/05-dctabeval-aeac-pooled-cat-statistics/live-e2e-report.json`
6. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/06-label-efficient-risk-estimator/live-e2e-report.json`
7. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/07-shortest-valid-ci-l2-ece/live-e2e-report.json`
8. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/08-sketched-newton-cov-estimator/live-e2e-report.json`
9. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/09-sopcc-online-chance-constrained-policy/live-e2e-report.json`
10. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/10-act-tensor-sparse-panel-imputation-r2/live-e2e-report.json`
11. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/11-causalpfn-cate-pehe-ihdp-surfaceb/live-e2e-report.json`
12. `/home/sonik/bananloop-benchmark-env/runs/are-12task-1800s-e182502/12-hicard-latent-encoder/live-e2e-report.json`

## Summary

- 12/12 pinned task IDs were invoked; each selection records a 1,800-second deadline and the exact source SHA.
- One task (`budgeted-imputation-mcar50`) produced a verified public DEV improvement and archived Champion: R² −0.0017 → 0.3659, four Integration Verifier PASS decisions, 53,732 input + 7,236 output tokens, cleanup and artifact checks passed. Its overall `full` scenario was still `NOT_PASSED`; `deadline` was `PASS`.
- One task (`dctabeval-aeac-pooled-cat-statistics`) reached `DEADLINE_FINALIZED` but selected baseline; it had no candidate score/comparison.
- One evaluator dispatch on `label-efficient-risk-estimator` became `UNKNOWN`; durable comparison recovery failed. It was preserved without replay.
- Remaining terminal outcomes: 7 protocol rejections and 2 exploration failures. Each produced no score and was cleaned; protocol decisions are not treated as task scores.
- No monetary cost estimate is available; subscription spend remains `UNKNOWN`. No AI judge, private grader, VALIDATION, or HOLDOUT was used.
