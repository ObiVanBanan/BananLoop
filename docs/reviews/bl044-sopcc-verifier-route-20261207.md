# BL-044 SOPCC verifier route check · 2026-12-07

## Decision

A fresh ordinary SOPCC protocol-verifier receipt cannot be obtained in this checkout under the recorded HOLD without a provider route that enforces a response-token limit. No verifier call was made and no receipt is claimed. The required result is not a human review: BananLoop's normal path assigns an `independent_verifier` role to a distinct model-backed job and persists its output only after the proposal/job/context digests validate.

## Evidence available to a future review

The new public DEV panel is saved at [`bl044-sopcc-public-dev-full-panel-20261207.json`](evidence/bl044-sopcc-public-dev-full-panel-20261207.json), SHA-256 `c837903057d1aa18b19b623bca1270615cd0170019383e37f2996ba162ea5638`. It covers draws 0–3 and all 50 public instances in each draw, four episodes each (800 total), `GRADED`, score `4.8903`, failure rate `0.0963`, delivered-reward SD `2.711`; the catalogue-pinned image and two-build provenance are linked by the earlier follow-up evidence. It is local public DEV evidence only; it is not itself a verifier receipt and is not VALIDATION/holdout evidence.

The file exists in the checkout but has not been published into a new BananLoop campaign's Core artifact store or bound to a new `MetricDiscoveryProposalV1`. The CLI's `--protocol-review-attestation` accepts one small `public-evaluator-attestation-v1` source attestation and pins its digest; the newly generated panel JSON is a different evidence type. A future ordinary review must explicitly stage/bind this panel result (for example, through a reviewed public-attestation summary with the panel-result digest, or as a campaign-published artifact referenced by the proposal), then create a fresh proposal and review-material digest. The previous `3691aed` REJECT remains a historical decision and cannot be changed by adding a report.

## Exact technical HOLD

1. `src/bananloop/v2_campaign_cli.py::_complete_pending_protocol_reviews` obtains actual drafts from completed `researcher` jobs, creates/queues an independent verifier job, and invokes `ChatGPTPlanProtocolVerifier` only when there is approved call allowance. `EvaluatorProtocolAuthority.record_completed_verifier_job` accepts a result only when the distinct verifier-role binding, proposal digest, protocol digest, and exact review-material digest validate. It is not a local deterministic check or a human-review slot. The verifier route therefore requires a model request and a fresh BananLoop proposal/job; neither exists for the new panel result.
2. `ChatGPTPlanProtocolVerifier` in `src/bananloop/chatgpt_responses.py` subclasses the SIWC `ChatGPTPlanResearcher`. Its HTTP client sends a `POST /v1/responses` to `api.openai.com` using ChatGPT-plan OAuth, and the request body deliberately omits `max_output_tokens`; the source comment says the ChatGPT-plan route rejects that parameter and that a local pinned allowance is not a provider-enforced cap. The CLI help likewise says `--max-model-tokens` may not be provider-enforced. So even a one-call verifier-only attempt would dispatch an unbounded response under the precise HOLD recorded on the BL-044 card (`OBSERVE_ONLY` until the provider-enforced cap is demonstrated).
3. The only code path here that supplies a Responses `max_output_tokens` parameter is `src/bananloop/benchmark_metered_api.py`. It requires an `OPENAI_API_KEY` (`sk-`) plus an exact signed, separately billed API-diagnostic authorization and operator signing key. It is a standalone role-reply metering diagnostic; it does not dispatch the v2 protocol-verifier job or produce `EvaluatorProtocolAuthority`'s bound verifier receipt. Presence-only checks for `OPENAI_API_KEY`, `AZURE_OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` all returned false; no credential values were read. No such paid route was used or configured.

Reproduce the read-only code/environment audit:

```sh
rg -n 'class ChatGPTPlanProtocolVerifier|currently rejects max_output_tokens|provider-enforced hard cap|POST.*v1/responses' \
  src/bananloop/chatgpt_responses.py
rg -n '_complete_pending_protocol_reviews|ChatGPTPlanProtocolVerifier|AWAITING_OWNER_CALL_APPROVAL' \
  src/bananloop/v2_campaign_cli.py
rg -n 'record_completed_verifier_job|review_material_digest|distinct self-authored|proposal_digest' \
  src/bananloop/evaluator_verification.py | head -40
rg -n 'protocol-review-attestation|--max-model-tokens' src/bananloop/cli.py
rg -n 'OPENAI_API_KEY missing|OPENAI_API_SEPARATELY_BILLED_DIAGNOSTIC|max_output_tokens' \
  src/bananloop/benchmark_metered_api.py
python - <<'PY'
import os
for name in ('OPENAI_API_KEY', 'AZURE_OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY'):
    print(f'{name}_present={bool(os.environ.get(name))}')
PY
```

Expected: the protocol verifier is the live SIWC model adapter without a provider-side token parameter; normal receipts require a completed distinct verifier job bound to the exact proposal/context; the CLI stages only an official public evaluator attestation; the metered route is separately authorized and API-key-backed; all four API-key presence results are false. This proves why no compliant path is configured; it does not imply a reviewer decision.

The current official SIWC restrictions explicitly exclude `max_output_tokens` for ChatGPT-plan Responses through Codex app-server and HTTP ([SIWC preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)). The standard separately billed Responses API supports `max_output_tokens` per request ([Responses API reference](https://developers.openai.com/api/reference/resources/responses/methods/create)), but that separate route is unavailable here and does not by itself generate the ordinary bound v2 verifier receipt.

## Acceptance and handoff

Failure-matrix acceptance remains **PASS for the requirement that each audited row be either regression-PASS or reproducible BLOCKED**, with commands and symptoms already recorded in the previous follow-up. The additional BL-044 live-cycle condition is **not met**: the recorded card requires a demonstrated provider cap, an ordinary verifier receipt, public DEV evaluator receipt, and cleanup, and its explicit HOLD prohibits proceeding with the current uncapped SIWC path. Keep BL-044 **В работе**; do not mark it Done. To resume, either wait for supported provider-enforced output limits on SIWC or have the owner provision and explicitly authorize a separate metered route plus a receipt-compatible verifier adapter, then bind the full-panel evidence to a fresh proposal before review. No human verifier decision is being inferred or substituted.
