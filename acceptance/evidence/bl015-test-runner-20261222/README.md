# Retained deterministic campaign bundle

This bundle comes from the passing parameterized case
`test_exploration_research_handoff_child_agrees_through_api_and_cli[test-runner]`
in `tests/test_rpdi13_integrated_acceptance.py`. It exercises the real local
Exploration/ResearchLedger, verified child Optimization, SQLite persistence,
report, and local API/CLI read paths using deterministic test doubles and a
synthetic evaluator fixture. It is not a public-provider or live benchmark run.

| Item | File | Purpose |
| --- | --- | --- |
| Run manifest | `manifest.json` | Parent/child identity, source test, source SHA, outcome and evidence limits |
| Timeline | `timeline.jsonl` | Ordered durable DB event types/timestamps with payload digests |
| Scores and decisions | `scores.json` | Baseline/candidate metric, verification statuses and candidate trace links from the final report |
| Final report | `campaign/reports/v2-optimization-*.json` and `.md` | Durable machine/human report, decision trace, stage outcomes and receipts |
| Durable campaign stores | `parent/campaign.sqlite3`, `campaign/campaign.sqlite3` | Parent/child primary keys, events, evaluator/integration receipts and graph records |
| Artifact bytes and candidate snapshots | `parent/rpdi05/`, `campaign/rpdi05/`, `campaign/v2_optimization/`, `campaign/s/`, `source/` | Content-addressed evidence and candidate source snapshots referenced by the reports |
| Closed child allocation registry | `registry/campaign-registry.sqlite3` | Parent/child allocation identity and terminal state |
| File checksums | `bundle-files.sha256.json` | SHA-256 and size for every retained campaign file plus timeline and scores |
| Bundle verifier | `verify_bundle.py` | Checks file hashes, timeline-to-DB correspondence and every report evidence reference |

The child campaign completed with `ALL_NODES_COMPLETE` and three candidate
decisions; the retained parent and child stores contain 42 durable events in
aggregate. The child report has six test-double provider-call receipts. All six are
`COMPLETED`; the report has zero terminal UNKNOWN attempts. Token input/output
fields remain null where the fixture only recorded total tokens. Those nulls
remain UNKNOWN and are not imputed.

DEV, validation and holdout inputs in this bundle are synthetic fixture values
declared directly in the cited test. `holdout: VERIFIED` here describes only
that local test fixture; it is not HOLDOUT benchmark performance evidence and
must not be merged into any external benchmark result. No causal/scientific
claim is made.

Run the read-only integrity check from the repository root:

```sh
python acceptance/evidence/bl015-test-runner-20261222/verify_bundle.py
```

The generated campaign was created at `2026-12-22T05:38:28Z` from source code
head `aa0171c5bf5c7c5405096dd4509fc1713124cde9`. The later documentation
commit `ce5dae339d70f50a39fb75175c052343c785b761`, base
`8a42b0054c3aa69577ec43047ed689f66c9afb30`, passed the exact tests workflow
[50982972500](https://github.com/ObiVanBanan/BananLoop/actions/runs/50982972500)
and dashboard workflow
[50982972489](https://github.com/ObiVanBanan/BananLoop/actions/runs/50982972489).
Those exact-SHA checks validate the source/test tree and this package commit;
the bundle itself records the earlier fixture run identity without claiming it
was produced by the later commit.
