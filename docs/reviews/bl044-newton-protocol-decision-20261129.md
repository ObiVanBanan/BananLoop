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

## Correction after tracing the native Time Only path

The previous paragraph and decision table were overbroad: the source fixture does contain both tiers, but the existing production Time Only path deliberately creates an arm-scoped fixture containing only DEV. `benchmarks/autonomous_v01/runner.py` copies the source fixture, selects `tier == "dev"`, writes `arm/benchmark-public-dev-fixture.json`, and records both source and effective fixture digests plus excluded tiers in `arm/evaluator-scope.json`. It launches the ordinary v2 CLI with `--benchmark-auto-pivot --benchmark-time-only`; `src/bananloop/v2_campaign_cli.py` binds `benchmark_integration_tier="dev"` when the approved protocol has the single DEV tier. No evaluator is substituted and no source fixture or VALIDATION contract is edited.

This is within the original BL-044 scope (“offline/DEV preparation ... and one controlled cycle”). The Newton catalogue and Time Only goal both pin `task_score`/`MAXIMIZE`/`MEAN`, and the public DEV runner computes the negative relative-error score locally. The arm excludes VALIDATION; no numerical equivalence between DEV score and external VALIDATION reward is needed or claimed. The existing Time Only profile uses no candidate-iteration cap and inherits its fixed arm deadline, so the previous one-candidate comparison concern does not apply to this standard path.

The official public attestation is available without holdout access and the normal CLI can stage it, but it is not needed to justify a DEV-only arm. It does not establish numeric score equivalence for the separate two-tier full protocol; that protocol remains blocked for VALIDATION claims. No separate LLM-as-a-judge artifact is a BL-044 acceptance requirement; the checks here rely on pinned source, run-scope records, evaluator receipts, regression tests, and explicit provider failure diagnostics.

## Scope disposition

No owner choice is needed to run the card's public DEV cycle. The pinned two-tier fixture remains unchanged at SHA `733ea5a984678e60eb6a97e4a5de4360547f636d54b200b1159d4f6e597ee633`; the arm receives a derived DEV-only view with a separate digest. A claim about external VALIDATION remains out of scope for that arm and remains blocked until a public source proves the score mapping. A user decision would be required only to change BL-044's acceptance scope, not to select a metric or direction.

The previous bounded two-tier protocol review set one candidate and was rejected for comparison scope. In contrast, the native Time Only profile uses the exact inherited deadline with `max_candidate_iterations=None`; the previous Newton run's frozen child confirms `time_only=true`, no candidate cap, and `benchmark_integration_tier=dev`.

## Reproduction and evidence

The earlier two-tier verifier campaigns are distinct evidence and remain `PROTOCOL_REJECTED`; they are not evidence against the native DEV-only Time Only binding. The prior native Newton Time Only run reached real candidate and evaluator work but ended after a provider error; see [`evidence/bl044-newton-timeonly-7398.json`](evidence/bl044-newton-timeonly-7398.json) for its separate fixture scope, candidate receipts, failure status, and deterministic recovery reproduction.

See [`evidence/bl044-newton-verifier-82b8430.json`](evidence/bl044-newton-verifier-82b8430.json) for all three campaign IDs, proposal/verifier IDs, fixture and attestation digests, sanitized decisions, raw-log SHA-256s and token accounting. The fixture variants were: initial SHA `7571c1e6f2a4b94ae19e499d9686558cb42d33c50ab7515680f1201094fc260` (18 ZIP entries, missing `public_dev_cli.py`), then the rebuilt pinned input SHA above (19 entries); the third run reviewed that same rebuilt SHA with the existing attestation.

**Scope note:** the earlier broad diagnostic text search incident is recorded in the preceding BL-044 matrix section. The Time Only recheck used the public arm manifest, public DEV evaluator output and campaign run-state metadata only; it did not open holdout cases, scores, or grader implementation.
