# BL-050–054 contract-visible 600s live arm (2026-11-29)

## Finding

The public Newton contract was missing from the optimizer's model-visible paths even though the optimizer goal referred to it. The task instruction defines stream entries `t:int`, `x:(d,)`, `alpha:float`, `g:(d,)`, `H:(d,d)`, `B:(d,d)`, and `sketch_idx:(tau,)`; candidate arrays are read-only and the stream is a one-pass iterable. The two earlier `-1.0` candidates used nonexistent `gradient`/`hessian` keys and therefore returned a zero covariance estimate (score breakdown: projected estimate `0`, target `0.0018632040776952535`, relative error `1`, score `-1`). The earlier third candidate's `list(stream)` exhausted/violated the one-pass contract and it remained UNKNOWN; it was not replayed.

The earlier effective ~22s evaluator budget was the correct remaining-deadline calculation (`47s remaining - 25s cleanup reserve`), not a clamp defect. The 25s reserve covers bounded process/container shutdown. The missing budget cap was the task's own 90s limit, now applied by both the Newton runner and public DEV CLI. A separate valid public DEV probe completed in 22.831s with score `-0.3825435498529303`; its source was kept outside the live candidate workspace.

## Changes and preflight

Code fix commit: `2d6024f3502378bc1bc55064cf58b87ebb4a0028` (`fix: expose pinned Newton input contract to optimizer`). It exposes the pinned instruction read-only to the optimizer while keeping candidate-only write scope, and adds the 90s task timeout cap. Targeted regression command passed: `uv run --extra test pytest -q tests/test_newton_paired_dev_contract.py tests/test_v2_optimization_runtime.py tests/test_v2_campaign_cli.py` (98 passed).

The rebuilt public fixture is `/home/sonik/bananloop-benchmark-env/runs/bl054-contract-600s-preflight-2d6024f-20261129/sketched-newton-fixture.json`, SHA256 `89f2c8b4b357088acf029e5ca11796cd21d281e6eae4a5d35ecf4ff2f0d33dbb`; it has 19 entries including `public_dev_cli.py`. Offline preflight was `READY_NON_RPDI_DIAGNOSTIC`, no blockers. Independent public probe receipt: `/home/sonik/bananloop-benchmark-env/runs/bl054-contract-600s-preflight-2d6024f-20261129/public-probe-receipt.json`, SHA256 `b678c1b98e6d65b4cf2e18cc6edf38abefd8123bfa6fc51ca5ec7e1c8434eae0`.

## Fresh production DEV arm

Exactly one new arm was launched with the existing authorization; no prior UNKNOWN was replayed and no HOLDOUT was contacted. Command:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run \
  --case full --task sketched-newton-cov-estimator --model gpt-6-luna \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-contract-600s-preflight-2d6024f-20261129/runtime \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-600s-contract-visible-2d6024f-20261129 \
  --seconds 600 --approve-live
```

The fresh campaign ID was `c-f1e4fc804ceff0d9682140323a9b7912`; source SHA was `2d6024f3502378bc1bc55064cf58b87ebb4a0028`; manifest SHA256 was `99ca389edca1a7b6f99aaf5fe1714fc23752b93604e31762cccf830414669587`. Shared deadline: `2026-11-29T07:26:42.831577Z` (`12:26:42.831577 +05:00`). The 600s arm completed Exploration, created the automatic Optimization pivot, and ran 10 optimizer candidates through the real public DEV evaluator; all 10 integration decisions were PASS. Baseline was `-1.0`; durable Champion revision 1 was snapshot `a4b0a9fceefb2e58a38f51117e15fad6bf063961`, with real DEV receipt `70ca061d7e5456c4fe9aa35b18da3f5e8f2a2726addb7d27473357934534f7f7`, score `-0.23489231405364952`, directional improvement `+0.7651076859463505` (+76.51%). The captured Champion source and recovered launcher artifact match at SHA256 `c6042fa0377e00220ccd0f2e10f37ac51e9ab8ec31074dcff2887e73fb809aca` (1700 bytes); no unverified changes are in that artifact. The live worker generated this candidate in its isolated optimizer workspace; the separate offline probe was not copied or used as a live candidate.

The launch ended `INTERRUPTED_UNKNOWN`, not fully passed. The last evaluator job `eval-2d88ca8da52a1615a6444100b279d51a` became `JOB_UNKNOWN` at `07:26:38.617Z`, about 4.2s before the shared deadline, leaving `campaign_completed=false`, `selected_best_verified=false`, and `verified_champion_archived=false`; it was not replayed. Event log review found zero campaign DB events after the shared deadline and the report found no post-deadline dispatch, but its deadline-finalization flags remain false. Cleanup reports `CLEANED`, process group absent, and zero scoped containers, but measured cleanup was 5.4002s (stop bound 4.9098s), so the strict +5s criterion is not demonstrated. No run processes or scoped Docker containers remain now.

Provider usage recorded 23 completed requests: 82,776 input tokens and 11,536 output tokens (94,312 total): researcher 1, independent verifier 1, optimizer 11, integration verifier 10. The report's aggregate usage is null because of the unresolved evaluator job, so no reliable USD amount is available; that uncertainty is preserved rather than estimated. There were 34 completed jobs and 1 UNKNOWN; no automatic retry occurred.

## AC disposition

Public input contract delivery and evaluator timeout cap are fixed and regression-tested; DEV evaluator preflight and measured probe passed; Exploration, pivot, real receipts for more than two candidates, strict improvement, and durable Champion are demonstrated. The complete BL-054 acceptance remains **NOT_PROVEN** because the arm hit the shared hard deadline with an UNKNOWN evaluation, the campaign and Harbor did not finalize, verified archive did not complete, and the measured cleanup crossed +5s by 0.4002s. Do not replay the UNKNOWN; the next attempt needs enough time for a 90s evaluation plus observed integration/finalization/cleanup, with a tighter iteration cutoff that leaves the terminal reserve intact.

## Evidence root

All immutable run artifacts, logs, receipts, usage DB, recovered Champion, and launcher report are under `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-600s-contract-visible-2d6024f-20261129/`; the summary report is `live-e2e-report.json`, worker terminal result is `arm/result.json`, and provider token events are `arm/observed-usage.sqlite3`.
