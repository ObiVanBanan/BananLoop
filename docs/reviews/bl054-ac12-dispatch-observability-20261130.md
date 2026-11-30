# BL-054 AC-12 provider dispatch observability

## Historical campaign finding

The exact live campaign in [human-approved acceptance](bl054-human-approved-live-20261130.md) has a pre-deadline optimizer worker dispatch at `13:51:42.413424Z`, and the worker was hard-killed at deadline `13:52:06.381786Z`. Its provider usage receipt is absent because completed-call receipts are written after a response. This proves neither that the model request started nor that it did not start before the kill; therefore AC-12 is **NOT_PROVEN** for that campaign. The evaluator has no post-deadline job dispatch in the durable queue, but that fact does not settle the missing optimizer provider-start interval.

## Minimal implementation for future evidence

`ChatGPTPlanResearcher` now accepts a `dispatch_observer`; the production Exploration researcher, protocol verifier, Optimization optimizer, and integration verifier use it to write `V2_PROVIDER_DISPATCH_STARTED` durably to the campaign SQLite `events` table immediately before `HTTPConnection.request`. Each record contains a fresh dispatch ID, role, provider, model, timeout, campaign deadline, and UTC plus epoch timestamps. The post-response `V2_PROVIDER_CALL` receipt carries the same dispatch ID, so completed usage and dispatch start correlate without replacing or changing the existing terminal receipt.

The event writer opens an immediate SQLite transaction and fences the dispatch against the inherited deadline. If the durable write fails or the deadline has passed, the HTTP request is not invoked. The established `UNKNOWN` semantics, retained reservations/usage accounting, and no-replay behavior are unchanged. A process killed after the durable start event but before a terminal receipt remains UNKNOWN; the start event does not invent a completion or usage value.

The timestamp is the local runtime's fenced HTTP dispatch-admission boundary. It proves when this process authorized/invoked its HTTP request path, not when the provider accepted or began processing it. The historical run cannot be backfilled, and this change requires independent review before a future live campaign.

## Focused evidence

Tests verify that the durable dispatch observer executes before the HTTP request and its ID matches the later completion receipt; observer failure prevents any HTTP request. A separate SQLite test verifies the event payload, timestamp, and deadline rejection with no late event inserted.

Command:

```sh
.venv/bin/pytest -q tests/test_chatgpt_plan.py tests/test_v2_campaign_cli.py tests/test_v2_optimization_cli.py
.venv/bin/ruff check src/bananloop/provider_observability.py src/bananloop/chatgpt_responses.py src/bananloop/v2_campaign_cli.py src/bananloop/v2_optimization_cli.py tests/test_chatgpt_plan.py tests/test_v2_campaign_cli.py
git diff --check
```

All commands passed. The tests use fake provider transport and local temporary SQLite only; no live/model/evaluator call was made. Existing AC findings remain: AC-01 PARTIAL, AC-02/03/04/05/06/08/09/10 PASS, AC-07 PASS for durable research admissions, AC-11 PARTIAL, and historical AC-12 NOT_PROVEN. Overall outcome remains NOT PASSED; the new code is pending independent review.
