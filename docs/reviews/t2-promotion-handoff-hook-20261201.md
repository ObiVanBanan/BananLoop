# T2 promotion handoff hook: implementation review

## Scope

This change adds an explicit, opt-in T2 path that runs the normal parent/child Optimization campaign until it observes a newly receipt-verified strict Champion promotion. At the next Optimization loop boundary, before any repair, scheduler, or provider step, it records a minimal promotion checkpoint and returns control to the existing one-request transport interruption harness. The regular production path has no enabled hook by default.

## Safety and evidence properties

- The hook requires the explicit `BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT=I_APPROVE_ONE_REAL_REQUEST` opt-in, the existing explicit approval flag, Time Only, DEV tier, an Optimization child campaign, and the inherited bounded deadline; it rejects `OPENAI_API_KEY` in this explicit path.
- It verifies the durable Integration PASS receipt and Core evidence bindings to campaign spec/source/candidate, strict metric improvement, Champion pointer/history consistency, and successful exact-snapshot recovery before emitting a checkpoint. Only identifiers, revision, snapshot ID, receipt digest, and deadline metadata are persisted; request content and credentials are not included.
- An armed event is durable before live work starts. A resumed campaign can recover a promotion at the next loop boundary; pre-arm promotions fail closed. No pause/stop mutation is made at handoff, preserving ordinary campaign resume semantics.
- The transport harness is called only after the explicit handoff status, with one request and the same inherited deadline. Failure, cancellation, deadline expiry, unexpected status, and reused report root do not trigger replay or an additional optimizer/transport invocation.
- This commit contains no live run or fabricated evaluator result. Live execution remains pending independent review.

## Verification

Source HEAD before this implementation: `659cc9bb693b862a4dcece93c84510ebbc101e88` on `codex/live-e2e-bl049-diagnostics`.

Passed:

- `uv run --offline pytest -q tests/test_t2_transport_interruption.py tests/test_v2_optimization_runtime.py tests/test_v2_campaign_cli.py tests/test_are_series_runner.py tests/test_autonomous_v01_runner.py --tb=short` (160 tests passed).
- `uv run --offline ruff check` over all 11 changed Python files.
- `git diff --check`.

Tests exercise no handoff before a confirmed receipt-backed promotion, no intervening Optimization step, strict evidence checks, one transport handoff, no retry after failures, cancellation/deadline handling, resume fencing, and explicit opt-in/default-off behavior.

## Review request

Please independently review the evidence validation and all cross-layer deadline/approval propagation before any live run. No branch was created and no push or live request was made.

## Follow-up: concurrent authority fence

Review record `cb73633977eb4399a8acade13ac7816b` identified a check-then-act race: two callers could both pass the evidence-root existence check and enter Optimization. The handoff now atomically creates the evidence root with exclusive `mkdir` and writes/fsyncs a private one-shot authority marker before invoking Optimization. An existing root, an interrupted marker write, or any optimizer failure leaves a permanent fail-closed fence; no automatic recovery deletes it. Only the in-process holder of the matching marker capability can hand the claimed root to the transport phase.

A two-thread barrier regression starts both callers together, blocks the sole optimizer entrant, and verifies the other returns `T2_RESUME_BLOCKED` with no optimizer or transport dispatch; failure coverage verifies the durable root blocks a retry. The targeted 161-test suite, Ruff, and `git diff --check` passed; no live request was made.
