# BL-054 AC-12 provider dispatch observability

## Historical campaign finding

The exact live campaign in [human-approved acceptance](bl054-human-approved-live-20261130.md) has a pre-deadline optimizer worker dispatch at `13:51:42.413424Z`, and the worker was hard-killed at deadline `13:52:06.381786Z`. Its provider usage receipt is absent because completed-call receipts are written after a response. This proves neither that the model request started nor that it did not start before the kill; therefore AC-12 is **NOT_PROVEN** for that campaign. The evaluator has no post-deadline job dispatch in the durable queue, but that fact does not settle the missing optimizer provider-start interval.

## Admission and just-in-time HTTP gate

The durable event is now named `V2_PROVIDER_DISPATCH_ADMITTED`: the production Exploration researcher, protocol verifier, Optimization optimizer, and integration verifier record a unique dispatch ID, role, provider, model, timeout, deadline, and UTC/epoch admission time before the HTTP call. After that SQLite transaction returns, `ChatGPTPlanResearcher` runs a separate deadline check immediately before `HTTPConnection.request`. The completed `V2_PROVIDER_CALL` receipt carries the dispatch ID; it records completion/usage separately from admission.

SQLite admission is fenced against the inherited deadline; the just-in-time check catches transaction latency or an adversarial pause between commit and HTTP invocation. If persistence fails or the deadline has passed at either check, the HTTP request is not invoked. A gated request records `dispatched=false`; queue-level uncertainty and reservations remain conservative. UNKNOWN semantics, retained usage/reservations, and no-replay behavior are unchanged.

This does **not** provide strict atomicity between the final local wall-clock check and entering the HTTP library: the process could be suspended in that tiny interval, and no local event proves when a remote provider accepted or began processing bytes. The evidence semantics are therefore explicit: `V2_PROVIDER_DISPATCH_ADMITTED` proves a pre-request admission attempt; the in-memory just-in-time gate refuses a call if its check observes an expired deadline; a completed receipt proves a response was observed; absence of a completion receipt remains UNKNOWN. Strict proof of no remote acceptance after deadline requires a provider-side timestamp/fence or a transport/runtime with an atomic deadline-enforced start primitive, neither of which is supplied here. The historical run cannot be backfilled, and this code still requires independent review before another live campaign.

## Focused evidence

Tests verify ordering and dispatch-ID correlation, fail-closed persistence failure, SQLite deadline rejection, and an adversarial clock crossing after durable commit but before the HTTP gate; the late case records an admission event but invokes no HTTP request.

Command:

```sh
.venv/bin/pytest -q tests/test_chatgpt_plan.py tests/test_v2_campaign_cli.py tests/test_v2_optimization_cli.py
.venv/bin/ruff check src/bananloop/provider_observability.py src/bananloop/chatgpt_responses.py src/bananloop/v2_campaign_cli.py src/bananloop/v2_optimization_cli.py tests/test_chatgpt_plan.py tests/test_v2_campaign_cli.py
git diff --check
```

All commands passed. The tests use fake provider transport and local temporary SQLite only; no live/model/evaluator call was made. Existing AC findings remain: AC-01 PARTIAL, AC-02/03/04/05/06/08/09/10 PASS, AC-07 PASS for durable research admissions, AC-11 PARTIAL, and historical AC-12 NOT_PROVEN. Overall outcome remains NOT PASSED; the new code is pending independent review.
