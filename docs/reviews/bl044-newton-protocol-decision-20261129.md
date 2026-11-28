# BL-044 Newton protocol: review brief

**Review base:** `82b84306c3f96afad4a865fc86cd6cb95a79ad89`
**Task card:** BL-044, `Повторить offline/DEV подготовку Newton/SOPCC и один контролируемый цикл после всех исправлений.`
**Pinned fixture:** public Newton DEV + public VALIDATION; rebuilt fixture SHA-256 `733ea5a984678e60eb6a97e4a5de4360547f636d54b200b1159d4f6e597ee633`, evaluator bundle SHA-256 `4133214a9fd67f2c98fece31359d77fe49c157a61b7fa200789a1330707d0611`.

## What the source fixes, and what it does not

The local pinned task instruction (`benchmarks/autoresearchexam/public-task-material/selected/sketched-newton-cov-estimator/instruction.md`, SHA-256 `1e843187ae1ca642747afec357b4f931b0fb8eeaf077e15b9545a157a2b4a2da`) defines mean absolute relative error as lower-is-better and says every lower metric earns more reward. The current public backend (`benchmarks/autoresearchexam/sketched_newton_runner.py`, SHA-256 `f8afc7041f5d89cbf7c780cb6c9c778c3ce22708acfcaf4c93fd2486c0ad6509`) maps DEV to `task_score = -absolute_relative_variance_error`, `MAXIMIZE`, `MEAN`. This makes `task_score`/`MAXIMIZE` the fixed local contract. The earlier verifier proposal's `metric`/`MINIMIZE` was inconsistent with the pinned backend and is not a human-selectable alternative; protocol generation must be corrected to match the implementation.

The official public docs are pinned in `benchmarks/autoresearchexam/public-evaluator-attestations/sketched-newton-cov-estimator.json`, SHA-256 `00bf1d2b819a86e271fec6b70ae43c76b8fe69d62d260f61778880101db2058f`. The docs establish that the public grader returns a public validation score and keeps private test scores from agents. The attestation explicitly disclaims cryptographic proof of server implementation or split enforcement. It and the task instruction establish reward ordering, but do not establish that the endpoint's returned reward is numerically identical to the local DEV transform `-absolute_relative_variance_error`.

The attestation is available without holdout access through the normal production option:

```sh
--protocol-review-attestation benchmarks/autoresearchexam/public-evaluator-attestations/sketched-newton-cov-estimator.json
```

That path was exercised in production campaign `c-97cd1910a6a7dddc8d204d251012efce`; the stored review evidence digest is exactly `00bf1d2b819a86e271fec6b70ae43c76b8fe69d62d260f61778880101db2058f`. The verifier still returned `REJECT`: it could not equate the public validation reward with the DEV negative-error metric, and it also flagged the one-candidate cap in the review goal against its stated comparison expectation. This establishes that attaching the existing attestation is supported, not that it approves the current two-tier evaluator.

## Why the two earlier “choices” are not plug-in choices

The BL-044 card asks for a controlled cycle but does not choose an evaluator tier or waive protocol review. The current fixture digest pins both DEV and VALIDATION. The fixture builder (`benchmarks/autoresearchexam/build_sketched_newton_fixture.py`, SHA-256 `fbcdf7b624de944fe15e60b2b10a25be742d6057cb5ff6ce11d4abb47142d854`) emits both tiers, and the current backend binds both. Thus DEV-only is not selected by changing a CLI flag: it would require a changed builder/backend contract, a new fixture and campaign-spec digest, and explicit acceptance that the validation tier is dropped.

Attestation is not unavailable: the public attestation already exists and is stageable. What is not established by it is the numeric mapping needed for the pinned two-tier protocol. Simply adding it has now been tried and rejected. Nor is it acceptable to replace the protocol metric with the verifier's incorrect proposal; the source-bound `task_score`/`MAXIMIZE` contract must be preserved.

## Human decision, if the card owner wants to change scope

| Option | Exact action | Consequence |
|---|---|---|
| Keep the pinned DEV + VALIDATION scope | Obtain an official public source that states the numeric conversion from the Newton validation reward to the backend's `task_score`, without opening holdout material; update the adapter/manifest and builder only if that source proves a precise mapping. Resolve the verifier's campaign-comparison concern by using a reviewed candidate cap/budget. Rebuild the fixture, hash it, and rerun the production verifier. | Preserves both tiers, but there is no approved fixture until the exact mapping and comparison scope pass verification. The current attestation alone is insufficient. |
| Re-scope the campaign as DEV-only | The card owner explicitly amends acceptance to allow a public DEV diagnostic without VALIDATION; engineering changes the builder and runner to one tier, creates and pins a new fixture/spec, then runs the real verifier. | Drops external VALIDATION evidence and is a materially narrower result. New fixture/spec hashes are not yet available; they must be produced after approval and implementation, never guessed. |
| Preserve the current card and evidence standard | Leave the Newton campaign `BLOCKED`; do not launch Harbor Optimization until one of the above contracts is supplied and approved. | No weakened claim or unreviewed scoring semantics; BL-044 remains incomplete for Newton/SOPCC live cycles. |

The reviewer also flagged that the bounded review goal allowed one candidate while its comparison context allowed more; this is a separate campaign-scope issue, not a reason to change the metric or direction. A decision to widen that cap would require matching call/evaluator budgets before any new run.

## Reproduction and evidence

The corrected-bundle verifier run without an attestation used `--request-id bl044-newton-rebuilt-fixture-20261129` and returned `PROTOCOL_REJECTED` (campaign `c-15bb509ce46d8b19e60d697c4c948eed`). The follow-up with the attestation used `--request-id bl044-newton-attested-review-20261129`, the same fixture, `--protocol-review-attestation` as above, and a four-model-call cap; it returned `PROTOCOL_REJECTED` before any Optimization or public VALIDATION submission. Across three controlled verifier attempts the observed spend was six calls and 153,086 model tokens. No holdout cases or scores were used in these protocol findings.

See [`evidence/bl044-newton-verifier-82b8430.json`](evidence/bl044-newton-verifier-82b8430.json) for all three campaign IDs, proposal/verifier IDs, fixture and attestation digests, sanitized decisions, raw-log SHA-256s and token accounting. The fixture variants were: initial SHA `7571c1e6f2a4b94ae19e499d9686558cb42d33c50ab7515680f1201094fc260` (18 ZIP entries, missing `public_dev_cli.py`), then the rebuilt pinned input SHA above (19 entries); the third run reviewed that same rebuilt SHA with the existing attestation.

**Scope note:** a broad diagnostic text search during this follow-up also matched source files under the local `are-grader-ctx` tree. It returned grader implementation text, not holdout cases or scores; that text was not used in the metric analysis or evidence above. Treat this as an access-boundary incident and keep the cited evidence limited to pinned public instructions, the current local backend and the public-attestation artifact.
