# BL-046 RPDI-13 fixture binding: offline proof and retest proposal

Code patch: `c129cc40e362dd4fc82c76e31d73a89b7a2a57d9` (based on exact c5 `c5c4f93185fc25d49ec56928942be039f8c4e172`). No production code, provider, browser, private grader, or real HOLDOUT was used; the fixture tier named `holdout` contains only synthetic test cases.

## Before and after

Before the patch, the acceptance test built a complete protocol and tier manifests itself, omitted `evaluator_fixture_digest` from its campaign spec, and returned `protocol_draft` without `protocol_intent`. Core therefore had no typed fixture intent to bind and the verifier projection correctly showed `researcher_protocol_intent=null` and `researcher_intent_bound_by_core=false`. The offline verifier stub hardcoded APPROVE on the happy path, so its prior pass did not exercise this contract.

The happy path now writes a synthetic `EvaluatorFixtureV1`, passes its digest through the campaign spec and CLI, and has the deterministic Researcher return a typed `EvaluatorProtocolIntentV1`. The existing `make_researcher_invoke` and `EvaluatorFixtureV1.bind` path creates the protocol, bundle and manifests before `EvaluatorProtocolAuthority.record_completed_proposal`; the offline review assertions verify the exact intent and semantic digest `270cd65b541122f8de049150635c28ae008885bfb519aac1062703d45014839c`, `researcher_intent_bound_by_core=true`, and exclusion of synthetic case IDs, bytes and input digests.

Deterministic negative cases omit the required first intent or corrupt the bound protocol direction after fixture binding. Both fail closed before independent-verifier dispatch, pivot proposal or child creation; the existing forced REJECT scenario remains. The independent verification gate is unchanged. With a fixture-backed protocol proposal, Core stops the Exploration lane for review after the first Researcher turn, so the corrected offline happy path makes one synthetic Researcher turn before verifier review; it does not force additional Researcher turns past that gate.

## Offline verification

- `uv run --extra test pytest -o addopts= -q --tb=short tests/test_rpdi13_integrated_acceptance.py` — **7 passed** (including test-runner, real-bwrap, forced REJECT and both fail-closed cases).
- `uv run --extra test pytest -o addopts= -q --tb=short tests/test_rpdi13_integrated_acceptance.py -k 'real-bwrap or test-runner'` — **5 passed, 2 deselected**.
- `uv run --extra test pytest -o addopts= -q --tb=short tests/test_evaluator_fixture.py tests/test_evaluator_verification.py` — **45 passed**.
- `uv run --extra test pytest -o addopts= -q --tb=short tests/test_v2_research_runtime.py` — **30 passed**.
- `uv run --extra test pytest -o addopts= -q --tb=short tests/test_chatgpt_plan.py -k 'fixture_protocol_intent'` — **2 passed, 29 deselected**.
- `uv run --extra test ruff check tests/test_rpdi13_integrated_acceptance.py` and `git diff --check` — passed.

The full RPDI-13 positive path still verifies pause/resume, synthetic evaluation, finalization, cleanup and child lifecycle using both evaluator harnesses. The patch changes only the acceptance test and this note; there are no production policy changes.

## Local patch files

- `tests/test_rpdi13_integrated_acceptance.py`: 206 insertions and 183 deletions; most deletions are the previous hand-built fixture/protocol construction moved behind the normal fixture-binding path.
- This sanitized reproduction note: 51 lines.
- Test/code commit: `c129cc40e362dd4fc82c76e31d73a89b7a2a57d9`.

## Proposed owner checks for one bounded live acceptance

This is a proposal for a separate, explicit owner approval; no live run is authorized by this note. Before dispatch, on a fresh isolated clean checkout of the exact code commit above:

1. Confirm all CI workflows are green and the local offline commands above pass; verify collection of `tests/test_rpdi13_integrated_acceptance.py -k real-bwrap` selects exactly one test.
2. Recheck host and nested bubblewrap probes, Linux cgroup v2 process supervision, and current SIWC status. If the access token is near expiry, use ordinary ChatGPTPlanAuth OAuth refresh only, perform no generation during refresh, and confirm a valid token with more than 90 seconds remaining.
3. Confirm `/tmp/bananloop-bl046-live-c129cc4-20261206` does not exist and contains no in-flight or prior result, then atomically create it with mode 700 for this run. Keep the log private and mode 600.
4. Keep the existing finite approvals: parent maximum 4 calls and child maximum 2; 60 seconds per invocation; outer limit 600 seconds. Keep the approved parent allowance at 4 calls and child allowance at 2; the corrected fixture-backed flow stops after its first protocol proposal, then reaches the independent verifier, so it will use fewer than the parent ceiling. These allowances are application/test accounting, not a provider-enforced output-token limit. Use SIWC subscription authentication only, leave browser live unset, and unset `OPENAI_API_KEY`.
5. Use synthetic evaluator inputs only, including the synthetic tier named `holdout`; do not use a real private grader or HOLDOUT. Run exactly once, with no retries, and stop on REJECT, any prerequisite failure, or any actual agreed guard failure. Do not bypass independent verification.

If the owner separately approves after those checks, the bounded command is:

```sh
env -u OPENAI_API_KEY -u BANANLOOP_BROWSER_LIVE_E2E \
  BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION=1 \
  BANANLOOP_RPDI13_EVIDENCE_EXPORT=/tmp/bananloop-bl046-live-c129cc4-20261206/evidence.json \
  timeout --signal=INT --kill-after=30s 600s \
  uv run --extra test pytest -o addopts= -q --tb=line \
  tests/test_rpdi13_integrated_acceptance.py -k real-bwrap
```

Any REJECT remains a recorded failed acceptance; there is no replay or gate bypass. BL-044 remains HOLD.
