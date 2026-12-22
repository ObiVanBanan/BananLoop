# BananLoop campaign c-05aa7447c3741ca6c0e9461baa62dc37

- Status: `ALL_NODES_COMPLETE`
- Goal: Optimize Researcher hypothesis improve-ranker: Lower THRESHOLD to 1 so ranker(case) classifies value=1 as positive.

## Validation baseline / candidate / delta

| Tier | Metric | Baseline | Candidate | Delta | Directional improvement |
| --- | --- | ---: | ---: | ---: | ---: |
| VALIDATION | quality | 0.6 | 1.0 | +0.4 | +0.4 |

## Trusted HOLDOUT

- Status: `VERIFIED`
- Metric: 1.0
- Cases: 2
- Repeatability runs: 2

## Provider calls

| Role | Request ID | Status | Input tokens | Output tokens | Total tokens |
| --- | --- | --- | ---: | ---: | ---: |
| optimizer | `resp_integrated_optimizer_1` | COMPLETED | None | None | 31 |
| integration_verifier | `resp_integrated_verifier_1` | COMPLETED | None | None | 19 |
| optimizer | `resp_integrated_optimizer_2` | COMPLETED | None | None | 31 |
| integration_verifier | `resp_integrated_verifier_2` | COMPLETED | None | None | 19 |
| optimizer | `resp_integrated_optimizer_3` | COMPLETED | None | None | 31 |
| integration_verifier | `resp_integrated_verifier_3` | COMPLETED | None | None | 19 |

## Limitations

- Exploration evidence remains unverified PUBLIC_DEV evidence.
- This report contains public receipt references and no private evaluator data.
