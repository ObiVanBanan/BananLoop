# BL-054 live evidence: independent root-cause review

This review uses the retained live report, `arm/result.json`, child campaign SQLite, campaign registry SQLite, and digest-named private evaluator result blobs. It is read-only; no campaign, model, evaluator, or provider was run. Source under review remains `3c1bbdf887acb61324427b2b17b30592f0c235e0`; evidence root is `/home/sonik/bananloop-benchmark-env/runs/bl054-human-policy-continued-600s-3c1bbdf-20261130T134123Z/live`.

## Findings

### Evaluator `UNKNOWN`

Registry row `eval-8000d187d2859988fff564f2585b3279` has one `JOB_DISPATCHED` at `13:51:38.750455Z`, followed by `JOB_UNKNOWN` at `13:51:39.911016Z`. The terminal event at `13:51:40.088094Z` records `EVALUATOR_ATTEMPT_TERMINAL_UNKNOWN`, `scoring=false`, and cleanup `VERIFIED_STOPPED`. Sanitized reason is `PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH` from `_run_bounded_container`; it is an evaluator timeout after the external-dispatch fence, not preflight refusal, malformed output, or a synthetic verifier FAIL. Score and usage therefore correctly remain UNKNOWN and the reservation remains charged/held; no replay occurred.

The pinned protocol proposal records `timeout_seconds=120`, and the prepared Newton config also has 120s. The adapter caps the evaluator at 90s and the public grader further caps it to the remaining shared deadline; at external dispatch there were about 27 seconds left. The exact effective timeout passed to the runner and its monotonic elapsed time are not retained in the sanitized queue event. SQLite wall-clock event stamps put dispatch-to-UNKNOWN at about 1.16s; that discrepancy cannot be reconciled from the retained trace and means we cannot assert the candidate actually ran for the full remaining budget or diagnose why it timed out so quickly. Existing classification is appropriately fail-closed; the missing evidence is timeout-budget/elapsed diagnostics, not proof of an unsafe result.

### Optimizer job remains `DISPATCHED`

After the evaluator UNKNOWN, policy-authorized recovery created a non-scoring iteration-9 node sourced from verified Champion `47ed4865ca9a53f8aebee0da24c58918fc9a9bae`. The node's payload points to the UNKNOWN evaluator attempt and says `scoring=false`; this is consistent with the user-approved policy. The worker queue recorded the optimizer job as dispatched at `13:51:42.413424Z`, about 23.97 seconds before the shared deadline. The parent watchdog hard-stopped the campaign at the deadline while that work was in flight.

That `JOB_DISPATCHED` is the durable BananLoop worker-job state; it is not a provider receipt. There is no corresponding `V2_PROVIDER_CALL` receipt or settled usage for this job, and the job row retains its agent-call reservation. The trace cannot prove whether the provider request reached the remote service before the kill. Leaving it unresolved and not replaying is the correct safety behavior; this is an indeterminate consequence of deadline interruption, not evidence of a failed dispatch fence or usage-accounting defect. Queue lease expiry (`1796047002.2519193`) is about 276 seconds after the campaign deadline, so it cannot settle this job within the campaign.

### Baseline improvement was present; automated report omitted it

The live diagnostic's `comparison={}` / `dev_comparison_verified=false` reflects missing final optimization-report output after the watchdog killed the worker. It does not mean the durable evaluator result was absent. Read-only SQLite inspection finds a baseline DEV receipt for snapshot `42ab2c2d4c6605094fb7c48dd48d6a95bc8c68a1`, result digest `1993e23586b4eb6762bdd9735e98048d196629187cae6852c0bf166200f80f64`; the Champion DEV receipt is result digest `4097cdf1a000883a1bdd41e243c5f13ca90b107a02ba3799c5515ef3957238ad`. The corresponding private files in `campaigns/c-46f76547a3194c0941cb428148441db2/rpdi11/private-artifacts/` hash to their digest-names and decode to status `ok`, metric `task_score`, `n=1`, unit `task_score`.

Both receipts have the same campaign, spec, approval, protocol, DEV tier, tier manifest, one case and one repetition. The baseline metric is `-1.0` (receipt digest `69705d154482e7859bd95e4ebe469521e992659011d30065dc4bc67db0ce9e22`); Champion `47ed4865ca9a53f8aebee0da24c58918fc9a9bae` has `-0.22152150492194145` (receipt digest `60225174a376376d18c743e76d74111420d602a512ca404d755f7b8e58204936`) and an integration `PASS` receipt. Both receipt digests recompute correctly, as do both result-blob hashes; scope pins match. Since the metric direction is MAXIMIZE, delta is `+0.7784784950780586` (+77.8478495%). This establishes AC-05 from immutable evidence. No evaluator was rerun. The earlier “NOT_PROVEN” annotation in the live report was a diagnostic extraction gap and has been corrected; aggregate campaign acceptance remains NOT PASSED because the run was incomplete.

The code has `_recover_failed_dev_comparison()` in the normal handled-exception path, but SIGKILL bypasses that handler. The launcher still recovered the Champion safely from SQLite, while `live_e2e` did not independently reconstruct the metric comparison from the immutable results. This gap affected the report field, not the underlying durable scores.

### Cleanup `+5.332s`

The watchdog stopped the worker process group at `13:52:06.458446Z` (+0.077s). Cleanup began at `13:52:06.459904Z`; it confirmed the two containers stopped at `13:52:07.451412Z` (+1.070s) and `13:52:10.409242Z` (+4.027s), inside the five-second process/container stop window. Cleanup removed the two containers, network and volume and returned `CLEANED` at `13:52:11.713713Z` (+5.332s).

The 5-second cleanup deadline in `harbor_cleanup.cleanup_arm_resources` limits inventory and stopping running containers. Full cleanup has a separate 15-second bound; after containers have stopped, removal of network/volume and final inventory can finish after +5 seconds. Consequently +5.332s is not an AC-08 failure: the measured process and container stop conditions were satisfied before +5s. It is a later resource-removal completion timestamp, recorded with microsecond precision; no timestamp-rounding explanation is needed.

## Bounded follow-up plan

1. Preserve the current fail-closed UNKNOWN semantics, reservations and no-replay rule. Do not resolve the optimizer job from absence of a provider receipt.
2. Before another live run, add offline deterministic coverage for the evidence producer: record effective evaluator timeout plus monotonic dispatch/start/stop duration in the sanitized evaluator terminal receipt, and make the live report derive comparison from hash-verified private artifacts when a worker was hard-killed. Never expose evaluator case data or provider content.
3. Recompute the comparison offline against the frozen baseline/Champion receipts (already proven here), and require independent review of any code changes. Only then consider another bounded live acceptance; there is no reason for a blind replay of either unresolved job.

No code change or test run was made in this review because the UNKNOWN and DISPATCHED states are correct safety-preserving outcomes, the missing baseline comparison is recoverable from retained immutable evidence, and +5.332s concerns full resource cleanup rather than process/container stop. The exact reason for the unexpectedly short evaluator timeout remains unproven; improving its sanitized timing evidence is the bounded diagnostic action before a future live run.
