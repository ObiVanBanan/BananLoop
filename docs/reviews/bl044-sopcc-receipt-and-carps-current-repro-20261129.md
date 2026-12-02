# BL-044 · SOPCC verifier receipt trace and current CARPS public reproduction

**Source SHA for checks and reproductions:** `d10738e22e1167ad48ac8e177aa3a3786aef15bc`.  
**SOPCC campaign inspected read-only:** `c-88a5e810b32b924b86a46de0c8d1ba7c`.  
**CARPS current no-dispatch campaign:** `c-609a00a07d84f99f0d1440868a0510b1`.  
**Evidence:** [`evidence/bl044-sopcc-receipt-and-carps-current-repro-20261129.json`](evidence/bl044-sopcc-receipt-and-carps-current-repro-20261129.json).  
**Code changes:** none; no diagnostic pipeline defect was found.

## SOPCC public diagnostics and REJECT basis

The saved verifier result, receipt, and projected CLI review entry were compared without mutating the prior live campaign or reading provider prompts/responses. `public_diagnostics` is `[]` in the completed verifier job result, in append-only receipt `c81443617e4db6d005dd3adf3065c172931c1794882ffcbf7126a9d727e9497e`, and in `arm/bananloop-exploration.jsonl`; the same 1,120-character rationale digest appears across the durable result, receipt, and CLI projection. Therefore the diagnostics did not disappear in storage/projection: the verifier emitted no diagnostics. The rationale itself is retained and explicitly gives the rejection basis, paraphrased as:

- no independent public attestation/evidence authenticating the external task and score contract was supplied to the protocol review;
- the public DEV panel is one draw, one instance, four episodes, and its representativeness is not established.

The receipt's checks list (`error_semantics`, `evaluator_bundle_review`, `fair_comparison`, `frozen_case_scope`, `metric_contract`, `no_hidden_data_dependency`, `protocol_identity`, `tier_manifests`) lists review dimensions only. It has no boolean/per-check outcome map or public diagnostics pinpointing a narrower failing dimension, so none is inferred here. The verifier's rationale is the product's recorded decision basis; this report does not independently judge the benchmark result.

The candidate protocol was compared with the pinned public source/backend metadata:

| Property | Proposal/receipt | Pinned public artifact | Result |
|---|---|---|---|
| Metric and direction | `sopcc_score`, `sopcc_score`, `MAXIMIZE`, `MEAN` | Same contract in `are-public-sopcc-backend.json` | Match |
| Repeats / evaluator timeout | 4 / 3600 seconds | 4 / 3600 seconds | Match |
| Tier/scope | One `dev` aggregate case; `PUBLIC_DEV_ONLY_DURING_ARM` | Fixture has only `dev`; pinned panel declares one draw, one instance, four episodes | Match in declared scope; representativeness is the verifier's stated concern |
| Evaluator bundle/backend | Bundle `2c341be73c518fb3f8333ce9c868036a14df928a957c9044209083803e926d2e`, `autoresearchexam-sopcc-public-v1` | Fixture SHA `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`; same backend; public image ID `sha256:5fc63eccd0a3448db1dd9240c3fe7ecb4cef02511bafc77e2c91f294c3d82b8e` | Bound |
| Budget | 300-second inherited arm deadline; Time Only resource quotas unbounded; OBSERVE_ONLY | Same campaign policy; evaluator max timeout 3600 seconds | No finite call/token budget mismatch; no evaluator ran |

The arm's trusted public review evidence digest list was empty. The missing external attestation/representativeness evidence is the concrete evidence-sufficiency gap named by the receipt; there is no objective metric, direction, tier, or timeout mismatch in the saved protocol. The REJECT has no approval digest and is not bypassed. No pivot, Optimization or evaluator receipt followed it. A follow-up requires a newly bound public attestation/independent contract source and a defensible public panel justification or corrected public fixture, then a new reviewed protocol/campaign; do not retry this proposal.

Relevant production path checked: `ProtocolVerifierOutputV1.public_diagnostics` defaults empty; `EvaluatorProtocolAuthority.record_completed_verifier_job` validates and forwards output to `make_verifier_receipt`; that function copies diagnostics and rationale into the content-addressed receipt; `_complete_pending_protocol_reviews` projects `receipt.public_diagnostics` and rationale into the CLI result. Existing regression `tests/test_evaluator_verification.py::test_rejection_is_durable_but_never_yields_an_approval_digest` covers the empty-diagnostic receipt round trip. No code change is justified.

SOPCC evidence is bound to campaign DB SHA-256 `30152ecdf951c2fd56b3c3e3252da2624b9676aa8175b0226c47c33659c31c08`, registry DB SHA-256 `907ca1a3c8ccc3bc75ea2df749a9d762b720a5831df06a45bfd18bdf9c924131`, and worker exploration report SHA-256 `667d66eb4c7d641d57c2d90a099db62aed2a8c75da98d9f309a9d137509b53d6`. Full artifact hashes are in the evidence JSON.

## CARPS independent current public reproduction

CARPS prerequisites were present: runtime descriptor `5b1f185fbc2d406f7fcc9d812219713c6bcd4e80d1c27c33f89ab66ae9754f2c`, fixture `bde64c83acd53f348f7074573c22ed2b02ebe70d5bb1cdf60a150c83421743a3`, public MCP contract `b3555ab83d45f8edacf403ec78e172d1457097ada781670d367e31058f186fe0`, overlay task `af17a9ba9599f06f295ab4fb453c4f0468de0febab2b76043b4670d726912b5b`, and public image ID `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2`.

Fresh exact-source offline preflight returned `READY_NON_RPDI_DIAGNOSTIC`, zero blockers, `live_models_started=false`, and `harbor_started=false`; preflight SHA-256 is `a215ea4de19054abc6f561907ac0148075052bd7fbc68891be461229eee53b6b`.

The current standard zero-call route used this command (no unlimited approval flag and no provider credentials):

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m bananloop.cli v2 explore --repo /home/sonik/orca/workspaces/BananLoop/bl044-harbor --state-dir /home/sonik/bananloop-benchmark-env/runs/bl044-carps-zero-dispatch-current-20261129/state --request-id bl044-carps-zero-dispatch-current-20261129 --goal 'Reproduce the current public CARPS setup with zero dispatch; stop at the ordinary owner-approval gate without a provider call.' --read-path benchmarks/autoresearchexam/solutions/carps/select_subset.py --optimization-write-path benchmarks/autoresearchexam/solutions/carps/select_subset.py --benchmark-auto-pivot --benchmark-time-only --evaluator-fixture /home/sonik/bananloop-benchmark-env/runs/autonomous-v01-p2-prepared-i4fjpx2i/carps-star-discrepancy-subset-select--bananloop_full/benchmark-public-dev-fixture.json --model gpt-6-luna --deadline-seconds 300 --approve-up-to-calls 0 --timeout-seconds 120
```

Result: `READY_FOR_OWNER_APPROVAL`, `live_model_called=false`, campaign `c-609a00a07d84f99f0d1440868a0510b1`, base commit `d10738e22e1167ad48ac8e177aa3a3786aef15bc`. The campaign DB contains one `GRAPH_MUTATED` event and zero `V2_PROVIDER_CALL` events; the registry contains zero worker jobs/events/results/reservations and all resource accounts remain zero-spent. This reproduces the current expected no-consent gate, not the historical failing setup.

The same pinned public scorer route, with no provider credentials, returned:

```json
{"dev_cells": 8, "dev_score": -0.3746940097424377, "status": "GRADED", "task_id": "carps-star-discrepancy-subset-select"}
```

This is current public DEV scorer evidence only. It does not recover the initiating exception in historical CARPS audit database SHA-256 `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08`; the historical cause remains **BLOCKED** and the archived campaign was untouched.

Profile tests at exact source SHA:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q tests/test_are_carps_metric_contract.py tests/test_evaluator_verification.py tests/test_v2_campaign_cli.py
```

Result: **100 passed in 5.80s**. No model call, holdout access, private grader access, validation submission, or SOPCC retry occurred. The CARPS public DEV scorer ran eight public DEV cells; it did not invoke the private/hidden grader.
