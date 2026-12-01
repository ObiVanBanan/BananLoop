# T2 early-stop root cause and bounded fix

## Finding

The saved live attempt stopped because the normal Time Only invalid-response continuation path failed, not because the T2 integration omitted `benchmark_time_only` and not because the inherited deadline closed. This is an objectively confirmed defect: the child had one fully settled invalid optimizer response, the Time Only runtime attempted its documented fresh non-scoring continuation, and continuation threw `ChampionPromotionError` before scheduling that follow-up.

## Evidence from the saved attempt

The exact saved attempt and artifact hashes are in [`t2-live-attempt-7a7b5f0-20261201.md`](t2-live-attempt-7a7b5f0-20261201.md). Additional relevant facts:

- Source HEAD when the live campaign ran: `7a7b5f0900bb4bb6d03032bd8c61ca89952e9af4`; parent `c-46b64d0a05961bf1c27807f57f0431f3`, child `c-5b35b8f1d4f5689c2349d55b6c255bc0`.
- Saved Harbor configuration has `benchmark_time_only=true`, `test_only_t2_promotion_handoff=true`, `deadline_cleanup_handoff=true`, and the inherited deadline `1796124536.5687456`. The frozen child spec has `time_only=true`, `max_candidate_iterations=null`, and DEV integration tier.
- The arm began at `2026-12-01T11:18:56.568746Z`; cleanup finished at `11:21:33.181274Z`, leaving about 443 seconds before the `11:28:56.568746Z` deadline.
- The child CLI report is `RUN_FAILED`, `failure_type=ChampionPromotionError`, `provider_call_attempts=1`, `automatic_replay=false`; the completed response usage is durably reported as 1,976 input and 812 output tokens. The child database has zero `champion_state` rows, zero promotion-history rows, and zero Integration receipts; its T2 arm event is present once.
- The invalid response is already a terminal `COMPLETED` job with settled reservations and one durable dispatch/invocation/receipt. No follow-up intent was committed. The source pointer is initialized only on the first Integration PASS in the normal lifecycle; the invalid-output repair then called `ChampionPromotionService.current()` before any such PASS, and that method raises `ChampionPromotionError` when the Champion table is empty.
- `run_t2_campaign_handoff` returned `T2_NOT_REACHED` for the failed Optimization result, which hides the nested failure type in its summary. The persisted child CLI report retains the failure type above. No second request or retry occurred.

The `benchmark_time_only` flag was therefore wired correctly. The stop was an exception during the otherwise authorized continuation, with ample deadline remaining; it was not a regular terminal scheduler result.

## Fix

For a fully receipted invalid optimizer response in Time Only, the repair path now handles a missing initial Champion only when the child has no promotion history, metric anchor, or Integration receipts. It initializes revision 0 from the exact durable optimizer request's source snapshot only after verifying that the graph node names that same source and the Git commit is available. The queued follow-up remains non-scoring and uses the same revision-0 source; the queue rejects revision-zero intents unless the job request and follow-up both bind to that exact source.

The intent table migration preserves existing immutable rows and triggers while relaxing its revision check to allow zero. Existing unknown outcomes still take the separate terminal path, completed invalid jobs remain settled and are never replayed, and no evaluator result or promotion is fabricated.

## Verification

Passed offline:

- `uv run --offline pytest -q tests/test_v2_optimization_runtime.py tests/test_worker_queue.py tests/test_v2_optimization_cli.py tests/test_v2_campaign_cli.py tests/test_t2_transport_interruption.py --tb=short`
- `uv run --offline ruff check src/bananloop/v2_optimization_runtime.py src/bananloop/worker_queue.py tests/test_v2_optimization_runtime.py tests/test_worker_queue.py`
- `git diff --check`

Coverage now exercises the fresh missing-Champion revision-0 continuation, source binding rejection, preservation of existing immutable intents during migration, idempotent repair, and no replay of the completed invalid request. No live/model calls were made for this diagnosis or fix; the previous live attempt remains `NOT_PROVEN` for T2 and was not repeated.

## Additional saved artifact hashes

The raw live files remain in the private evidence root and are not copied here.

| Artifact | SHA-256 |
|---|---|
| `live/arm/harbor-prepared/bananloop.json` | `8c3aab67a5f7626dddaed90fb28023f88fd98f766681db2cf5a9ff38882b6533` |
| `live/state/are-08-bananloop_full/campaigns/c-5b35b8f1d4f5689c2349d55b6c255bc0/reports/v2-optimization-cli-c-5b35b8f1d4f5689c2349d55b6c255bc0.json` | `c27f6e1dd744652f1320a149529f3d5e9a2deef83e271b4bfbaa755b7ffb8b6c` |
| Child `campaign.sqlite3` | `46b337c658f04033b59178cb54c8e78ae736da8fbb9d4f0238c0b4e55cddea90` |
| `live/arm/worker-result.json` | `84674494582c5be2994d8530a0292ca375b37a86e927d7797356fb30b45f9870` |
