# BL-054 completed invalid optimizer response diagnosis

## Finding

The report at `docs/reviews/bl054-reviewed-fixture-live-20261130.md` describes one optimizer request as having UNKNOWN usage and says the arm stopped after invalid JSON. The immutable campaign trace shows a more specific result: the provider response completed, its JSON decoding failed, and provider usage is fully present. The UNKNOWN usage label came from aggregation, not from an uncertain provider dispatch or an UNKNOWN queue reservation.

Evidence is from campaign `c-853bdea64f0e688a1c961c3730e88ade` in the archived 2026-11-30 BL-054 run. Provider request `resp_05eeaf2197cc265c016b0d424f584087d2affdcd1e1203ebeb` was recorded at event sequence 49 with status `COMPLETED_INVALID_OUTPUT`, response digest `bb237db8983be0269de256e050e7d9b4a630a1ff6271e61cb66f22e3e173bc24`, and usage of 2,079 input, 880 output, and 2,959 total tokens. Its durable worker job `opt-61c4103a33d31d5af7cd29f45e97761c42be0160` reached `COMPLETED` with one matching dispatch and one `JOB_COMPLETED` event; all its call, experiment, and attempt reservations were settled as actual. No evaluator UNKNOWN occurred.

`src/bananloop/v2_optimization_cli.py::_request_usage_summary` accepted only `COMPLETED` and `FAILED`, so it discarded the complete usage for `COMPLETED_INVALID_OUTPUT` and reported one unknown usage request. The full arm summary then propagated this as campaign `usage=UNKNOWN`. The original campaign still stopped early: `run_one` persisted the completed-invalid terminal result and raised an error to avoid replay, and the CLI aborted the optimization loop. No additional call was made. This change does not revise that historical campaign result or claim it continued.

## Safety decision

The runtime did not previously support safe continuation after this completed-invalid result. It now permits continuation only in Time Only when all of these conditions are proven from durable state: exactly one dispatched and completed fence for the optimizer job; terminal status `COMPLETED_INVALID_MODEL_RESPONSE`; matching node, request identity, output digest, provider request ID and response digest; complete input/output/total usage; and all reservations settled with actual usage. The job remains completed and failed; it is never resubmitted. `make_optimizer_invoke` obtains and parses the complete provider response before any `ToolGateway.write_file` call, so this typed invalid-JSON path has no candidate write side effect. A transport exception, missing/ambiguous receipt, incomplete usage, or UNKNOWN reservation is not eligible for continuation and retains the existing fail-closed behavior.

The runtime pins the current verified Champion and confirms its Git object before persisting an immutable follow-up intent. The follow-up has a deterministic ID distinct from the failed job, carries the prior malformed-response reference as non-scoring evidence, and is sourced from that Champion. A durable intent supports restart between intent persistence and graph mutation; graph command idempotency supports restart after mutation. The retired task is excluded from future scheduler plans, preventing the completed job from being selected again. Both the queue intent admission and graph `AddNode` mutation enforce the inherited deadline; queue dispatch admission remains independently fenced. If the deadline crosses before graph mutation, the graph authority rejects it and no new candidate or evaluator dispatch is admitted.

Non-Time-Only runs retain the previous terminal failure behavior. Iteration-limit exhaustion, Champion mismatch, Git mismatch, and corrupt trace also fail closed. No live, model, or evaluator calls were made while implementing or validating this change.

## Validation

Focused deterministic tests cover known usage accounting for completed-invalid responses, incomplete usage remaining unknown, terminal queue settlement and non-replay, zero candidate writes before malformed JSON validation, new Champion follow-up intent creation, restart idempotency, deadline crossing at graph admission, and Time Only continuation without retrying the original dispatch. Validation commands and results:

```text
.venv/bin/ruff check src/bananloop/v2_optimization_runtime.py src/bananloop/v2_optimization_cli.py src/bananloop/worker_queue.py tests/test_v2_optimization_runtime.py tests/test_v2_optimization_cli.py tests/test_worker_queue.py
All checks passed!

.venv/bin/pytest -q tests/test_v2_optimization_runtime.py tests/test_v2_optimization_cli.py tests/test_worker_queue.py tests/test_graph_store.py tests/test_chatgpt_plan.py
114 passed

git diff --check
passed
```

The original evidence remains at `/home/sonik/bananloop-benchmark-env/runs/bl054-authority-fence-live-reviewed-600s-bb18fa0-20261130T0924Z`; its immutable report listed campaign DB SHA-256 `efe2b3c44112678d8e8c6671586a45c37955eddb5e7f6c7e735fdf2e3fda80db` and live report SHA-256 `6c98b1b440fa3db20bf54920dbb9f75dffc12a0a6d84661882735f0ac0044e76`. The exact receipt and queue trace are in those artifacts; they were read only.

## Review boundary

This commit is ready for independent review. Do not run another live campaign until the new terminal classification, durable follow-up intent, scheduler retirement, and deadline fences receive that review.
