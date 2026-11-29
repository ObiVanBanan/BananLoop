# BL-044 · SOPCC arm on reconciled BL-054 source

**Reconciled source commit:** `3691aed301025745baf2ed43a02f654b9afb5047`.  
**BL-054 source used for merge/run:** `46f1f480767eb29b2d8c8992cad47c51b1473c92`. During final evidence check its active worktree had independently advanced to `f49a88f8741c7382baad90edb1db7cb4e210df27` (`fix: distinguish deadline refusals from evaluator unknowns`); this worker did not modify that worktree.
**Merge base:** `82b84306c3f96afad4a865fc86cd6cb95a79ad89`.  
**Campaign:** `c-88a5e810b32b924b86a46de0c8d1ba7c`.  
**Disposition:** the previous queue TypeError is fixed and the live queue completed; protocol review rejected the proposal, so BL-044's SOPCC controlled cycle remains incomplete. No retry was made.

## Reconciled source and authorization boundary

The current B044 worktree was merged with BL-054 at `46f1f48`; only the B044 worktree changed. This brings its newer Time Only pivot/optimizer/runtime fixes into the exact arm source. It retains B044 commit `66788621811c952f3332956f509102b60f8d7168` for the outer live approval hand-off and B044 regression commit `7154c32c834f4217871dfa74ab3c2dc4238290b3` for SOPCC-shaped synthetic durable completion. The merge also retains BL-054 `7d8af03` (unlimited RoleContext), `38a5e93`/`42d3f3b` (queue unlimited sentinels), and `28d6dd2` (nullable queue completion cap and sanitized diagnostics); equivalent B044 patch hunks were not substituted for those upstream changes.

The explicit `live_e2e --approve-live` hand-off records `approve_up_to_calls=1`, while the native Time Only route also passes `--approve-time-only-unlimited-calls`. Runtime checks use `remaining_calls=None` when `benchmark_time_only` is true. The campaign registry shows the `agent_calls` root cap sentinel `0` and 2 settled calls, so the finite initial approval did not become a one-call budget cap. `OBSERVE_ONLY` usage accounting and the inherited 300-second arm deadline remain in force.

## Offline checks and public evaluator binding

At exact candidate source SHA `3691aed301025745baf2ed43a02f654b9afb5047`, the focused profile passed **318 tests in 37.19s**:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q tests/test_are_sopcc_runner.py tests/test_are_sopcc_fixture.py tests/test_exploration_adapter.py tests/test_worker_queue.py tests/test_roles.py tests/test_v2_campaign_cli.py tests/test_autonomous_v01_runner.py tests/test_v2_optimization_runtime.py tests/test_v2_optimization_cli.py tests/test_v2_pivot_saga.py tests/test_evaluator_verification.py tests/test_champion_recovery.py
```

The fresh offline preflight was `READY_NON_RPDI_DIAGNOSTIC`, no blockers, Harbor 0.25.0, `harbor_started=false`, `live_models_started=false`; its SHA-256 is `25622e712a9a09c8ba6228eedd8608386bfeeea7910c0c9d9d5d05f95a03c274`.

Before the arm, the pinned fixture was loaded by `EvaluatorFixtureV1`; fixture file and canonical content SHA-256 both equal `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`. It is backend `autoresearchexam-sopcc-public-v1`, entrypoint `python3 {evaluator}/public_sopcc_dev.py`, and only tier `dev`. Its 15-file bundle manifest has no `validation`, `holdout` or `are-grader-ctx` member. The public backend contract pins `sopcc_score` / `sopcc_score` / `MAXIMIZE` / `MEAN`, four DEV episodes/repeats, timeout 3600 seconds, and public image `sha256:5fc63eccd0a3448db1dd9240c3fe7ecb4cef02511bafc77e2c91f294c3d82b8e`.

## One bounded Full arm

Exact command:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run --case full --task sopcc-online-chance-constrained-policy --model gpt-6-luna --reasoning medium --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor --out /home/sonik/bananloop-benchmark-env/runs/bl044-sopcc-merged-3691aed-20261129 --seconds 300 --approve-live
```

Selection, manifest, preflight and arm all bind source SHA `3691aed301025745baf2ed43a02f654b9afb5047`. The run reached these stages:

| Stage | Evidence/status |
|---|---|
| Runtime preflight | `READY_NON_RPDI_DIAGNOSTIC`, no blockers |
| Public scope | `PUBLIC_DEV_ONLY_DURING_ARM`, fixture SHA `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`, `dev` only |
| Researcher exploration | Provider request `COMPLETED`; durable queue job `COMPLETED`; `EXPLORATION_COMPLETED` committed |
| Protocol verifier | Provider request `COMPLETED`; durable queue job `COMPLETED`; receipt `c81443617e4db6d005dd3adf3065c172931c1794882ffcbf7126a9d727e9497e`, decision `REJECT`, public diagnostics empty |
| Pivot / Optimization | Not reached; terminal `PROTOCOL_REJECTED` |
| Harbor / candidate evaluation | No evaluator run receipts; not reached |
| Cleanup | `CLEANED`; worker stdout/stderr and exploration stderr empty |

The frozen proposed protocol in the campaign DB identifies protocol
`sopcc-online-chance-constrained-policy-public-dev-v1`, metric
`sopcc_score` / `sopcc_score`, `MAXIMIZE` / `MEAN`, 4 repeats, timeout 3600,
DEV case count 1. Proposal digest is
`671adc49e3f69670fe07c36b8f0bf580e10123a127c6f188958e14591f5a0b03`;
verifier receipt digest is above. The receipt lists the eight review dimensions
but includes no public diagnostics; this evidence records the product decision
without inferring which dimension caused it. No evaluator score was produced.

Usage is known: one researcher call consumed 6,178 tokens and one independent
protocol-verifier call consumed 47,423 tokens; total **53,601 tokens**, two
completed provider requests, zero unknown usage events. No USD cost field is
provided by the reports. No holdout/private grader access or submission took
place, and no automatic retry was made.

## Evidence file inventory

The evidence JSON records hashes of selection, manifest, preflight, report,
arm result, worker result, public scope/fixture, stage logs, observed-usage DB,
campaign DB, campaign registry, and preflight evidence. The complete run is at
`/home/sonik/bananloop-benchmark-env/runs/bl044-sopcc-merged-3691aed-20261129`.

**Review criterion:** queue-completion defect/regression PASS; public DEV scope/package and exact-SHA preflight PASS; bounded launch and cleanup PASS; controlled SOPCC cycle **BLOCKED** because the production protocol verifier rejected the proposal before pivot, Optimization or evaluator receipts. Do not retry this proposal or treat `PROTOCOL_REJECTED` as `UNKNOWN`; any follow-up must use a new reviewed protocol proposal and a new campaign.
