# BL-044 · Harbor, pivot and evaluator failure matrix

Offline review on PR #146 at `be24a260615179f9437859e87fe8a8b2b5b12377`.
The [historical fault report](../benchmarks/AUTONOMOUS-V01-FAILURE-REPAIR-2026-11-17.md)
describes the original series. The current
[preflight](../../benchmarks/autonomous_v01/OFFLINE-PREFLIGHT-2026-11-22-be24a260.json)
reports `PREP_BLOCKED`.

| Failure | Current evidence | Status |
|---|---|---|
| Missing candidate entrypoints for ACT Tensor, CausalPFN and HiCard | The three solution paths exist in the pinned Git tree. The fake 12×2 backend suite exercises source preparation and final archive creation. | Fixed in source. |
| ZIP handed to the JSON pivot decoder | `test_benchmark_pivot_accepts_opaque_zip_bundle_before_hypothesis_selection` passes a real ZIP through the pivot checks. | Fixed with regression coverage. |
| CARPS stopped before dispatch | The original failure recorded empty stdout/stderr and zero dispatches. A later archive records `PROTOCOL_REJECTED` with two observed model turns. These observations describe separate failures. | BLOCKED. The original setup cause is unresolved. |
| CARPS external final assessment | `python -c 'import numpy'` fails in the BananLoop project venv and succeeds with NumPy 2.1.3 in the Harbor venv. The historical continuation scorer imported in the project interpreter. The later archived launcher invokes the scorer through the Harbor interpreter and its CARPS receipt is GRADED with eight cells. | Interpreter boundary verified in the archived launcher. Current checkout-level replay remains blocked. |
| Label-risk fixture aggregation | Current runtime ZIP declares MEAN while the catalogue pins MEDIAN. The current builder produced a replacement matching the metric ID, field, MINIMIZE direction and MEDIAN aggregation. | Rebuilt offline. The new fixture needs a pinned descriptor and protocol review. |
| Shortest-CI fixture metric | Current runtime ZIP declares `shortest_ci_task_score/task_score/MAXIMIZE`; the catalogue pins `relative_interval_length/metric/MINIMIZE`. The current builder produced a replacement matching all four metric fields. | Rebuilt offline. The new fixture needs a pinned descriptor and protocol review. |
| Newton and SOPCC Full campaigns | Both current runtime overlays fail the DEV-only validator. Newly built overlays pass it. The latest archived Full attempts report `OPTIMIZATION_FAILED`. | Offline overlay preparation passed. The controlled DEV cycle is BLOCKED by Docker socket permission and the failed current preflight. |

At this SHA, 33 tests passed across the fake series, ZIP asset review, CARPS
metric contract, shortest-CI runner, public fixture builder, Newton paired
DEV contract and SOPCC fixture/runner tests. The explicit ZIP pivot test also
passed in the separately verified campaign CLI suite.

## Reproduction

From this checkout, repeat the overlay preparation for each affected task with
a new output directory. The source checkout is pinned at
`23c0d92e11af1dea821f972b5f0a739060958002`.

```sh
.venv/bin/python -m benchmarks.autoresearchexam.prepare_safe_harbor_task \
  --local-public-dev-only --source "$ARE_SOURCE" --task-id "$TASK_ID" --out "$OUTPUT"
```

Use the task's public MCP contract path from its local runtime descriptor with
`build_labelrisk_fixture --contract` or `build_shortest_ci_fixture --mcp-contract`.
For shortest-CI, use the catalogue image name and ID with
`--validation-metric-semantics public_are.validation_score=relative_interval_length.lower_is_better.v1`.
The rebuilt JSON hashes are:

| Fixture | SHA-256 |
|---|---|
| Label-risk | `9f09f819c34c0c719e9a90f4c449f0dc4e0f985f027eb254cf4c8d8db7ee4ee8` |
| Shortest-CI | `d0f921eb8d4d6324de688619409a230bfa8d3f273f465f316a0289d9415fdbf0` |

This verification wrote fixtures and overlays to a new temporary directory.
The controlled DEV cycle and fixture reapproval remain open. No models,
Harbor jobs, containers, or grader calls were started.

## Later archived runtime

The frozen runtime under
`/home/sonik/bananloop-benchmark-env/runs/autonomous-v01-p0-dev-avio_2mq/runtime`
passes all 12 descriptor checks at `be24a260`. A second offline preflight
against that runtime still returned `PREP_BLOCKED` with 12 image probes
denied by the Docker socket. The archived Full launcher and receipts are
from `ada1f18`. Their checksums match the archive index. They include corrected
label-risk and shortest-CI fixture semantics and a completed CARPS final DEV
score. The CARPS campaign itself remains `PROTOCOL_REJECTED`; the earlier
zero-dispatch cause is unresolved.


## CARPS zero-dispatch audit

The preserved arm under `autonomous-v01-live-20261116-c0966ea` has zero-byte
Exploration stdout and stderr. Its audit is bound to campaign database
SHA-256 `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08`
and records zero reservations, worker jobs and worker events. The arm result
is `FAILED_BEFORE_MODEL_DISPATCH`, with zero model turns. A separate
`ModuleNotFoundError` is recorded during final scoring after all 24 arms.
That scorer failure occurred later. The archive lacks an initiating setup
exception, so the original stop remains unresolved.


## Exact-HEAD recheck with archived descriptors

The offline preflight was rerun from a fresh Git archive of
`be24a260615179f9437859e87fe8a8b2b5b12377` with
`--runtime-root /home/sonik/bananloop-benchmark-env/runs/autonomous-v01-p0-dev-avio_2mq/runtime`.
It validated all 12 descriptors and reported `PREP_BLOCKED` for the 24
arms. The 12 image-ID probes could not contact Docker. The CLI auth check
also rejected the login probe.

The descriptors bind label-risk to fixture
`9f09f819c34c0c719e9a90f4c449f0dc4e0f985f027eb254cf4c8d8db7ee4ee8`
and shortest-CI to fixture
`c999f8e4966584cf9ca4887ff326da51ec22192859bf116e3ae23017d887a17d`.
These are the archived descriptor pins. The rebuilt shortest-CI fixture
listed above is a separate candidate for review. The public MCP contracts
and overlay hashes are pinned in each descriptor. A new approval must
bind the fixture actually selected for a fresh campaign.

The Newton/SOPCC preparation can be checked offline. The controlled
public DEV cycle remains blocked at the Docker image probe. Earlier
reports and runtime descriptors were read in place.

## Integrated checkout recheck · 29.11.2026 · `82b84306c3f96afad4a865fc86cd6cb95a79ad89`

This section records the current integrated checkout result. It does not
rewrite the historical run reports above. A fresh offline preflight against
the twelve-task runtime returned `READY_NON_RPDI_DIAGNOSTIC`, with no
blockers, using Harbor 0.25.0 and the current local Docker images. The
preflight JSON is saved at
[`evidence/bl044-preflight-82b8430.json`](evidence/bl044-preflight-82b8430.json).
Its source-access disclosure still forbids claiming a pristine blind or
independent holdout for ACT Tensor, CausalPFN, or HiCard.

| Historical defect | Integrated-checkout evidence | Status |
|---|---|---|
| Missing candidate entrypoints (ACT Tensor, CausalPFN, HiCard) | `tests/test_autonomous_v01_runner.py::test_all_catalogue_candidates_exist_in_repository` and `tests/test_are_public_task_evaluator.py` pass; the complete focused profile below passes 246 tests. | PASS |
| ZIP bundle decoded as JSON before pivot selection | `tests/test_v2_campaign_cli.py::test_benchmark_pivot_accepts_opaque_zip_bundle_before_hypothesis_selection` passes with a real opaque ZIP bundle. | PASS |
| CARPS setup failure with zero dispatch | The archived zero-dispatch audit remains bound to DB SHA-256 `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08`; it records zero reservations, jobs, events, and model turns but preserves no initiating setup exception. Later `PROTOCOL_REJECTED` evidence is a separate failure. | BLOCKED: original setup cause cannot be recovered or reproduced from retained evidence. |
| CARPS external final assessment imports NumPy in the wrong interpreter | The later archived launcher used the Harbor interpreter; its checksum-verified CARPS receipt is `GRADED` for eight cells. The current Harbor environment has NumPy 2.1.3. The exact archived launcher/receipt and package proof remain the available end-to-end evidence; this checkout has no continuation scorer implementation to replay independently. | PASS for the archived interpreter-bound fix; current-checkout replay BLOCKED because the continuation scorer is outside this checkout. |
| Label-risk aggregation differs from the public metric | The currently selected runtime fixture SHA-256 is `563349e3f3f75607aac21ed2c0f5b8219961bdbdc0635194137a5a1cad8d5f3d`; its aggregate declares `labelrisk_median_relative_squared_error`, field `median_relative_squared_error_ratio`, `MEDIAN`, `MINIMIZE`, matching the pinned backend. Runtime descriptor SHA-256: `e33b63a2fbd3fcd9959403574034b6b5306fe30497dc09fe4bda1a857559fa82`. | PASS for the pinned fixture's metric semantics. |
| Shortest-CI fixture optimizes a different metric | The currently selected runtime fixture SHA-256 is `243fcda802333b9a5b4de2322757a538b9354373705c05d474f3d6dca5d424e2`; its DEV case declares `relative_interval_length`, field `metric`, `MINIMIZE`, and the public validation semantics `public_are.validation_score=relative_interval_length.lower_is_better.v1`. Runtime descriptor SHA-256: `ade2dd7685a45f4a312d092fc6dde2af3ca7b754114ae03bc979e91ace30b927`. | PASS for the pinned fixture's metric semantics. |
| Newton/SOPCC Full optimization fails | Current safe runtime descriptors and overlays pass offline preflight. A fresh public DEV score of the checked-in Newton starter returned `GRADED`, one cell, `dev_score=-1.0`; SOPCC returned `GRADED`, four episodes, `dev_score=3.3136`. The image IDs matched the pins. For Newton, three actual independent-verifier runs were made with bounded live DEV scope. The initial fixture SHA-256 `7571c1e6f2a4b94ae19e499d9686558cb42d33c50ab7515680f1201094fc260` had 18 ZIP entries and omitted `public_dev_cli.py`; the second fixture SHA-256 `733ea5a984678e60eb6a97e4a5de4360547f636d54b200b1159d4f6e597ee633` was rebuilt from the current pinned inputs and includes 19 entries, including that file. Its genuine verifier rejected the proposed `metric`/`MINIMIZE` protocol against backend `task_score`/`MAXIMIZE`; attaching the existing public attestation in a third run did not approve the protocol because the numerical DEV/VALIDATION score mapping and comparison scope remain unestablished. The three attempts used 153,086 live model tokens total and created no Optimization child. | BLOCKED: no human choice can make the incorrect metric acceptable; the fixed two-tier contract requires an exact source-backed score mapping and a reviewed campaign comparison budget. DEV-only would require a new backend/fixture contract and explicit scope change. SOPCC has offline public DEV and overlay evidence only; no controlled model/verifier run or Optimization child was made. See the detailed packet at [`bl044-newton-protocol-decision-20261129.md`](bl044-newton-protocol-decision-20261129.md) and digests in [`evidence/bl044-newton-verifier-82b8430.json`](evidence/bl044-newton-verifier-82b8430.json). |

### Newton native public Time Only follow-up · 29.11.2026

The previous BLOCKED disposition incorrectly treated the standard DEV-only
Time Only arm as requiring a new fixture/backend contract. Source tracing and
the preserved BL-054 run show that `benchmarks/autonomous_v01/runner.py`
generates an arm-scoped DEV-only fixture from the pinned two-tier source,
records both fixture digests and excluded `validation`, and the regular v2
CLI binds its approved one-tier protocol to `dev`. This is the task card's
offline/DEV cycle; it makes no external VALIDATION score-equivalence claim.
Evidence and exact fixture SHA values are in
[`evidence/bl044-newton-timeonly-7398.json`](evidence/bl044-newton-timeonly-7398.json).

The preserved run `bl054-timeonly-600s-sketched-newton-rerun4-20261129`
created three candidate snapshots and four evaluator receipts (baseline plus
three candidates), all against public DEV; each candidate scored
`task_score=-1.0`, `MAXIMIZE`, so no promotion was warranted. It terminated
with a provider `ChatGPTPlanResponseError` (`RUN_FAILED`), no public
submission, and a separate baseline recovery defect: the child was approved
through a validated parent protocol handoff, while recovery only searched
child-local approval rows. `champion_recovery.resolve_champion` now validates
that immutable handoff against the frozen child spec, source snapshot and
copied verifier/metric receipts, recovering the original baseline as
`NO_IMPROVEMENT`; a tampered-handoff regression is included. The replay is
deterministic and read-only against that public DEV campaign database.

**Status: BLOCKED for controlled-cycle completion** because the retained live
campaign ended at the provider error before the worker/deadline finalized;
fixing baseline recovery does not turn that failed run into a completed
campaign. The recovery defect and regression are PASS. Newton DEV baseline
and SOPCC DEV baseline both grade locally (`-1.0` and `3.3136` respectively),
and the current offline preflight was `READY_NON_RPDI_DIAGNOSTIC` with no
blockers. No additional live calls were made during this follow-up (the
preserved run records 9 model turns, 56,766 input and 4,879 output tokens;
the optimization/Harbor bridge records 7 calls and 8,143 tokens). No
VALIDATION or holdout was opened. The distinct two-tier external VALIDATION
score mapping remains BLOCKED because public documentation does not prove
that its returned reward is numerically equivalent to the local DEV
`task_score` transform.

The label-risk and shortest-CI PASS results establish compatibility of the
selected pinned fixture metrics with their public backend semantics. They do
not themselves grant campaign approval; no campaign was run with a mismatched
fixture, and no new approval was asserted.

### Reproduction at the integrated checkout

The focused profile was run with the Harbor environment interpreter:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_autonomous_v01_harbor_trial_projects.py \
  tests/test_protocol_review_binary_assets.py \
  tests/test_are_carps_metric_contract.py \
  tests/test_shortest_ci_runner.py \
  tests/test_are_public_task_evaluator.py \
  tests/test_are_public_fixture_builder.py \
  tests/test_newton_paired_dev_contract.py \
  tests/test_are_sopcc_runner.py \
  tests/test_are_sopcc_fixture.py \
  tests/test_are_safe_harbor_overlay.py \
  tests/test_prepare_sketched_newton_job.py \
  tests/test_pivot.py tests/test_v2_pivot_saga.py tests/test_v2_campaign_cli.py \
  tests/test_autonomous_v01_runner.py \
  tests/test_autonomous_v01_task_catalogue.py \
  tests/test_autonomous_v01_public_task_runner.py \
  tests/test_autonomous_v01_full_arm_series.py
```

Result: **246 passed in 31.11s**. The focused profile included fake-series
archiving, candidate source pins, ZIP-before-pivot, fixture semantics,
Newton/SOPCC runner and overlay checks. No implementation regression was
reproduced in the integrated checkout, so no source-code fix was needed. The
controlled Newton verifier runs exposed an input-fixture omission and then a
separate rejected protocol; they did not create an Optimization child. The fresh preflight command was:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autonomous_v01.runner preflight \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime \
  --codex-auth-status 'Logged in using ChatGPT' \
  --codex-version 'codex-cli 0.171.0' \
  --out /tmp/bl044-current-preflight-82b8430.json
```

The output was `READY_NON_RPDI_DIAGNOSTIC`, `blockers=[]`,
`harbor_started=false`, `live_models_started=false`.

The public scorer checks, each limited to public DEV and using the pinned
networkless task image, were:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autoresearchexam.public_dev_cli score \
  --task-id sketched-newton-cov-estimator \
  --candidate benchmarks/autoresearchexam/solutions/sketched_newton/estimator.py \
  --source-task /home/sonik/bananloop-benchmark-env/sources/AutoResearchExam/sketched-newton-cov-estimator \
  --image bananloop-are-newton-public-dev:1.1.0 \
  --image-id sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8 \
  --timeout-seconds 120

PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autoresearchexam.public_dev_cli score \
  --task-id sopcc-online-chance-constrained-policy \
  --candidate benchmarks/autoresearchexam/solutions/sopcc/policy.py \
  --source-task /home/sonik/bananloop-benchmark-env/sources/AutoResearchExam/sopcc-online-chance-constrained-policy \
  --image bananloop-are-sopcc-public-dev:2026-11-12 \
  --image-id sha256:5fc63eccd0a3448db1dd9240c3fe7ecb4cef02511bafc77e2c91f294c3d82b8e \
  --timeout-seconds 120
```

### Newton verifier follow-up

The owner-authorized controlled run used the production `bananloop v2 explore`
path with a real independent verifier, a four-call cap per run, and the pinned
public-only Newton fixture. The first 18-entry fixture omitted
`public_dev_cli.py` and was rejected as incomplete evaluator evidence. Rebuilding
from the current source, public task and same observed MCP contract produced the
19-entry fixture; the second verifier then rejected the proposed metric
(`metric`/`MINIMIZE` versus bundled `task_score`/`MAXIMIZE`) and the lack of an
authoritative public VALIDATION attestation. The bundle fix therefore did not
authorize a campaign. No Harbor optimization, VALIDATION submission, or
holdout access followed either rejection. Sanitized raw-output hashes, fixture
and bundle digests, campaign IDs, exact decisions and live token totals are in
[`evidence/bl044-newton-verifier-82b8430.json`](evidence/bl044-newton-verifier-82b8430.json).

To reproduce the fixture correction, run the command below with the pinned
source task and observed MCP contract extracted from the original public
bundle; it writes only to a new output path:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autoresearchexam.build_sketched_newton_fixture \
  --repo . \
  --source-task /home/sonik/bananloop-benchmark-env/sources/AutoResearchExam/sketched-newton-cov-estimator \
  --mcp-contract /home/sonik/bananloop-benchmark-env/runs/bl044-newton-controlled-dev-20261129/rebuilt/public-mcp-contract.json \
  --dev-image bananloop-are-newton-public-dev:1.1.0 \
  --dev-image-id sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8 \
  --out /home/sonik/bananloop-benchmark-env/runs/bl044-newton-controlled-dev-20261129/rebuilt/benchmark-public-dev-fixture.json
```

The following is the bounded production verifier command used with that
rebuilt fixture (the first run used the initial fixture path and its own fresh
state directory/request ID):

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m bananloop.cli v2 explore \
  --repo /home/sonik/bananloop-benchmark-env/runs/bl044-newton-controlled-dev-20261129/repo \
  --state-dir /home/sonik/bananloop-benchmark-env/runs/bl044-newton-controlled-dev-20261129/rebuilt/state \
  --request-id bl044-newton-rebuilt-fixture-20261129 \
  --goal 'Explore the public Newton DEV diagnostic; allow at most one single-file proposal and require the independent verifier before any optimization.' \
  --read-path benchmarks/autoresearchexam/solutions/sketched_newton/estimator.py \
  --read-path .benchmark-task-instruction.md \
  --optimization-write-path benchmarks/autoresearchexam/solutions/sketched_newton/estimator.py \
  --benchmark-auto-pivot \
  --evaluator-fixture /home/sonik/bananloop-benchmark-env/runs/bl044-newton-controlled-dev-20261129/rebuilt/benchmark-public-dev-fixture.json \
  --model gpt-6-luna --max-agent-calls 4 --max-evaluator-calls 16 \
  --max-model-tokens 100000 --max-iterations 1 \
  --max-candidate-iterations 1 --deadline-seconds 300 \
  --approve-up-to-calls 4 --timeout-seconds 120
```

The first verifier attempts lacked the review attestation because the supported
CLI option was not supplied; the pinned public attestation already exists. It was
passed in the third run, but does not prove numeric identity between validation
reward and the DEV negative-error score, and the verifier still rejected the
comparison scope. The fixed two-tier fixture cannot be converted to DEV-only by
choice alone; that requires a new backend/fixture contract and updated approval. No
approved BL-054 child can be reused for Newton or SOPCC: the available children
are frozen to `shortest-valid-ci-l2-ece`, fixture
`243fcda802333b9a5b4de2322757a538b9354373705c05d474f3d6dca5d424e2`, and the
write path `benchmarks/autoresearchexam/solutions/shortest_valid_ci/interval.py`.
The normal v2 path needs no external child; it creates a child only after
protocol approval. SOPCC's public DEV scorer and overlay were prepared in
parallel offline, but no live verifier run was attempted for SOPCC. If a
separately approved child is used with the Newton job-preparation helper, its
contract requires `state/campaigns/<newton-child-id>/campaign.sqlite3`, the
matching `role-registry.json` and digest, an approved
`evaluation.approval_digest`, and the pinned task source, evaluator fixture,
and overlay index; the rejected Newton parents above do not satisfy this
contract. Newton and SOPCC offline preparation can proceed independently.

Both standalone public DEV scorer commands returned `GRADED`; those scorer
calls used no model and no public VALIDATION submission. Three production
verifier runs used **6 live model calls and 153,086 tokens** total; all returned
`PROTOCOL_REJECTED` before any Harbor Optimization or public VALIDATION
submission. No holdout cases or scores were accessed, and no campaign fixture
was approved. A broad diagnostic text search did match local `are-grader-ctx`
source files; it returned implementation text only, which was excluded from the
metric analysis and evidence. The access-boundary incident and scope limit are
documented in [`bl044-newton-protocol-decision-20261129.md`](bl044-newton-protocol-decision-20261129.md).


### BL-044 Newton evidence update · Time Only run `c-017f5eab364c8223d8993a8618d2af89`

A subsequent native public DEV-only Time Only run supersedes the prior
Newton-specific BLOCKED statement for the narrow BL-044 controlled-cycle
criterion. The production path traversed Exploration, independently approved
the DEV-only protocol, auto-pivoted, optimized, and produced two candidates
with real public DEV evaluator receipts and independent Integration Verifier
PASS receipts; a third evaluation timed out and remains UNKNOWN without retry.
Both completed candidates tied the baseline (`task_score=-1.0`,
`MAXIMIZE`), so verified result is `NO_IMPROVEMENT`, not promotion. The run
proves the controlled Newton public DEV cycle through two verified candidate
evaluations; it does not satisfy BL-054's full deadline/Champion rubric or
prove external VALIDATION score equivalence. See the exact artifacts,
checksums and AC separation in
[`bl044-newton-timeonly-validated-dev-20261129.md`](bl044-newton-timeonly-validated-dev-20261129.md).

The remaining BL-044 blockers are unchanged in kind: CARPS zero-dispatch has
no retained initiating exception; CARPS's archived NumPy interpreter fix is
verified only through its external archived launcher/receipt because this
checkout lacks the continuation scorer; SOPCC has a valid offline public DEV
score and overlay, but no controlled model/verifier child. Those statuses are
not transferred from Newton's run.

### SOPCC Time Only unlimited-budget diagnosis · 29.11.2026 · `e12fcb14bbdbb6d1cb2650ed6447141e22a8449a`

The pre-dispatch SOPCC failure from campaign `c-598180dc9585c3a56bb7d5b38da6a148`
was reproduced without touching its SQLite files: a read-only SQLite backup of
both campaign and registry databases was passed to the standard
`EvidenceOnlyAttemptAdapter.enqueue` path in a temporary directory. The exact
cause was Pydantic `ValidationError` in `RoleContextV1`: five unbounded resource
values (`agent_calls`, `attempts`, `evaluator_calls`, `experiments`,
`model_tokens`) were serialized as `None` although the model accepted only
integers. `EvidenceAdapterError` wrapped it at `exploration.py:345`; the copied
queue remained empty. This is a confirmed product defect, not an external
provider blocker.

The fix preserves `None` in the role context as an explicit unlimited value and
converts `None` to the durable queue's existing `0` unlimited sentinel only at
the role-allocation storage boundary; missing per-call token bounds now use the
queue's minimum valid bound of `1`. Regression
`test_time_only_unlimited_budget_survives_evidence_enqueue_and_queue` checks the
Time Only spec, all unlimited ledger resources, role context, and READY queue
job. This matches the independently inspected BL-054 change
`7d8af03872759767b6cd52a94e64ec6b71718cb4` for context semantics and
`38a5e93`/`42d3f3b` for queue sentinel handling; the actual SOPCC enqueue was
reproduced before porting. Existing live approval propagation is retained from
`66788621811c952f3332956f509102b60f8d7168` (explicit one-call approval; backend
default stays zero).

After the fix, the same public fixture (DEV-only SHA
`7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`) passed a
fresh offline preflight (`READY_NON_RPDI_DIAGNOSTIC`, no blockers; no Harbor or
model started); 37 focused tests passed. One fresh production Full arm was
started at source SHA `e12fcb14bbdbb6d1cb2650ed6447141e22a8449a`, with a 300-second
wall deadline, `gpt-6-luna`, and the normal `--approve-live` route. It dispatched
one completed model call (5,175 input + 918 output = 6,093 tokens; usage known,
USD cost not reported) and then returned `EXPLORATION_FAILED` / `TypeError`.
There is no retained safe traceback or exception detail (`failure_diagnostics`
empty), so the TypeError's source is **BLOCKED / undiagnosed**. The campaign has
one initial graph mutation and one provider-call event; no protocol approval,
pivot, Optimization, evaluator/Harbor receipt or candidate evaluation followed.
No holdout or private grader was accessed; no retry was made. The baseline policy
was captured unchanged. See
[`bl044-sopcc-unlimited-budget-and-dev-run-20261129.md`](bl044-sopcc-unlimited-budget-and-dev-run-20261129.md)
and its evidence JSON for commands, hashes, and reproduction details.

### SOPCC post-dispatch completion follow-up · 29.11.2026 · source `7154c32c834f4217871dfa74ab3c2dc4238290b3`

A no-provider end-to-end reproduction using the standard SOPCC-shaped Time Only
spec, role registry, `EvidenceOnlyAttemptAdapter.enqueue`, a synthetic successful
pinned role response, and `EvidenceOnlyAttemptAdapter.run_one` reproduced the
post-dispatch failure from run `c-50c1a2cbeeba77a96ce58baa18cbd7c8`. The trace was
`TypeError: '>' not supported between instances of 'int' and 'NoneType'`, through
`exploration.py:run_one:554` to `worker_queue.py:complete:619`: the queue compared
spent+reserved+unknown to a `None` campaign cap. The live response in that prior
run was COMPLETED with 6,093 known tokens; no protocol approval, pivot,
Optimization, evaluator, or Harbor receipt followed. The synthetic regression
now settles the same queue job as COMPLETED with a null cap and records one unit
spent.

The integrated BL-054 branch at `46f1f480767eb29b2d8c8992cad47c51b1473c92`
shares merge base `82b84306c3f96afad4a865fc86cd6cb95a79ad89` with this branch. It
already includes the equivalent source fixes in `7d8af03` (RoleContext null for
unlimited), `38a5e93`/`42d3f3b` (queue sentinel handling), and `28d6dd2` (nullable
cap completion plus sanitized relative traceback frames). This branch's source
commit `7154c32c834f4217871dfa74ab3c2dc4238290b3` ports the latter guard and
sanitized diagnostics, and adds both a direct queue regression and a full
synthetic SOPCC adapter-to-queue regression. Do not replay `e12fcb1`'s RoleContext
or sentinel hunks onto that BL-054 head. For integrating BL-044 behavior into
BL-054, retain the already-present `7d8af03`, `38a5e93`, `42d3f3b`, `28d6dd2`;
port/cherry-pick the still-absent `6678862` explicit approval propagation for
`live_e2e --approve-live`, then bring the full adapter regression from
`7154c32` (the direct queue and sanitized diagnostics tests already exist there).
No BL-054 files were changed in this task.

Offline checks at source `7154c32`:

- `PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q tests/test_are_sopcc_runner.py tests/test_are_sopcc_fixture.py tests/test_exploration_adapter.py tests/test_worker_queue.py tests/test_roles.py tests/test_v2_campaign_cli.py` — **123 passed**.
- Normal autonomous preflight — **READY_NON_RPDI_DIAGNOSTIC**, no blockers, Harbor 0.25.0; no Harbor process or live model started. Preflight SHA-256: `25622e712a9a09c8ba6228eedd8608386bfeeea7910c0c9d9d5d05f95a03c274`.

**SOPCC controlled-cycle status remains BLOCKED/incomplete:** the previous single live response got past dispatch but its campaign had no durable success because nullable-cap completion raised; this source fix is now covered offline but no new live attempt was made. A fresh bounded run can now use the previously approved one-call DEV path; its exact command and merge sequence are in
[`bl044-sopcc-completion-diagnostic-20261129.md`](bl044-sopcc-completion-diagnostic-20261129.md).

### SOPCC bounded DEV arm on reconciled BL-054 base · 29.11.2026 · `3691aed301025745baf2ed43a02f654b9afb5047`

The BL-044 worktree was reconciled with BL-054 `46f1f480767eb29b2d8c8992cad47c51b1473c92` (merge base `82b84306c3f96afad4a865fc86cd6cb95a79ad89`); the active BL-054 worktree was not changed. The merged source retains upstream queue/RoleContext/pivot/optimizer fixes and the BL-044 approval hand-off. In Time Only mode this passes both the native explicit-unlimited authorization and initial gate; runtime `remaining_calls` stays `None`, campaign resource caps are unlimited sentinels, and OBSERVE_ONLY plus the 300-second wall deadline remains the actual bound.

At the merged source SHA, 318 focused tests passed and fresh preflight returned `READY_NON_RPDI_DIAGNOSTIC` with no blockers, Harbor 0.25.0, and no model or Harbor started. The single fresh public DEV Full arm passed runtime preflight, committed Exploration through the durable queue, and completed both researcher and protocol-verifier queue jobs. It ended **`PROTOCOL_REJECTED`** on verifier receipt `c81443617e4db6d005dd3adf3065c172931c1794882ffcbf7126a9d727e9497e`; public diagnostics were empty. Therefore protocol approval, pivot, Optimization and Harbor/evaluator receipts are absent, so the SOPCC controlled-cycle criterion remains **BLOCKED**. No retry was made.

The run used 2 completed provider turns (researcher 6,178 tokens; independent protocol verifier 47,423; total 53,601 known tokens; no USD cost field), with cleanup status `CLEANED`. Scope was `PUBLIC_DEV_ONLY_DURING_ARM`, fixture `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`, and only the `dev` tier was included. No holdout/private grader was opened or called. Artifacts, receipts, exact command and hashes are in
[`bl044-sopcc-reconciled-live-arm-20261129.md`](bl044-sopcc-reconciled-live-arm-20261129.md)
and its evidence JSON.

The BL-054 worktree's HEAD later advanced independently to `f49a88f8741c7382baad90edb1db7cb4e210df27` while final evidence was being recorded; the B044 merge/run source remains bound to requested `46f1f48`, and this worker made no change to BL-054.

### SOPCC protocol receipt diagnosis and current CARPS no-model reproduction · 29.11.2026 · source `d10738e22e1167ad48ac8e177aa3a3786aef15bc`

The SOPCC REJECT receipt was traced read-only through the durable verifier result, append-only receipt and CLI `protocol_reviews`. `public_diagnostics` is empty at all three layers; the verifier output itself contains `[]`, so diagnostics were not dropped by receipt persistence or report projection. The saved 1,120-character rationale is preserved and its digest is recorded in evidence. It states that an external/public attestation or other independent evidence for the task/score contract is missing and that the one-draw/one-instance/four-episode DEV panel's representativeness is unestablished. The receipt's `checks` array identifies dimensions reviewed, not per-check outcomes; no more specific machine-verifiable failed bit is present.

The proposal itself matches the pinned public backend contract for `sopcc_score` / `MAXIMIZE` / `MEAN`, four repeats, 3600-second evaluator timeout, public DEV backend and image. Its fixture and arm scope are DEV-only; the proposal has one DEV aggregate case corresponding to the pinned public panel. The 300-second wall deadline and Time Only unlimited call/token/evaluation budgets are separate; the arm ended at protocol rejection, before pivot, Optimization or any evaluator receipt. The evidence gap is therefore an independent-attestation/representativeness requirement from the recorded verifier rationale, not a metric/direction/scope mismatch. No safe-diagnostic code defect is established and no diagnostic code was changed.

CARPS public prerequisites were usable at the same source SHA. A fresh no-approval public CARPS `v2 explore` returned `READY_FOR_OWNER_APPROVAL`, `live_model_called=false`; its fresh registry had zero jobs, worker events, results and reservations, and the campaign DB had one initial graph event and zero provider-call events. The pinned public DEV scorer independently returned `GRADED`, eight DEV cells, score `-0.3746940097424377`, with no provider or holdout call. This reproduces the current clean zero-dispatch gate and public scorer path; it does not recover the initiating exception absent from historical DB SHA `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08`. Historical CARPS zero-dispatch cause remains **BLOCKED**.

Commands, status, checks, digests and evidence hashes are in
[`bl044-sopcc-receipt-and-carps-current-repro-20261129.md`](bl044-sopcc-receipt-and-carps-current-repro-20261129.md)
and its evidence JSON. No SOPCC retry, new live model call, holdout/private grader access, or validation submission occurred.

### SOPCC public attestation and diagnostic scope check · 29.11.2026 · checkout `a21be33ad564210c8e71d2420d87a0b86000dc01`

Found the task-specific, digest-pinned public attestation already in the repository. It names SOPCC v1.1.0 and pins the official AutoResearchExam task instruction, benchmark README, and Terminus README to immutable upstream commits and byte hashes. Standard campaign staging succeeds offline and the artifact digest is `21a69173f03554f33de51a27093969e36cc484346996b8bde6b91eb2062798aa`; this proves evidence wiring, not verifier approval.

The official task contract allows public DEV runs over four public draws of 50 instances. The saved one-draw/one-instance/four-episode run is fit only as a diagnostic smoke; it establishes no representativeness, generalization, benchmark score, or external VALIDATION. The complete public DEV panel is the lawful broader set if stronger public evidence is needed; it was not run here. The BL-044 controlled-cycle wording can be scoped as a diagnostic DEV cycle without changing verifier rules, but the frozen earlier protocol remains REJECT and a new cycle remains **BLOCKED pending an ordinary verifier decision** on a newly staged, explicitly bounded diagnostic protocol. No live request was made. See [`bl044-sopcc-public-attestation-scope-20261129.md`](bl044-sopcc-public-attestation-scope-20261129.md) and its evidence JSON.

**Access-boundary note for this follow-up:** a broad hash listing unintentionally read two closed panel files to compute hashes. Their contents were not displayed or inspected, and no data or derivatives were used in inference, tests, or campaigns. This session does not claim blind independence. No live calls occurred; see the linked evidence JSON for the public-only attestation checks.

### Final BL-044 reconciliation · `764ce1ffb804f8212a670cbca080a83201b77476` · 29.11.2026

This reconciliation uses `ObiVanBanan/bl044-sopcc-recovery-diagn` as the
checkout base. `ObiVanBanan/bl044-sopcc-reserve` is its ancestor at
`a9436c227ac88c7839dcc0d049f887cc2ebcdecd`. Its history already contains
`a2c88c4` (one SOPCC cleanup-reserve owner), `c9166e8` (shared 25-second
reserve), and `b420891` (absolute public DEV launch deadline), plus their
regression coverage and bounded-arm evidence. The recovery-diagn branch adds
only commit `764ce1f` after the reserve tip: validated uninitialized-Champion
recovery, its regression tests, and the terminal reconciliation report. No
commits were cherry-picked or merged from another branch, and no other
worktree was changed.

The reserve evidence and recovery-diagn report describe different campaigns:
the older `3691aed` arm completed Exploration and protocol review but was
`PROTOCOL_REJECTED` before pivot or evaluation. The later `b420891` arm passed
protocol review and reached Optimization, but received invalid model JSON; it
has no public candidate score receipt, records two Integration `FAIL` outcomes
with comparison `INCOMPLETE`, and has one unknown usage event. The still older
`d0649a2` campaign has three real public DEV scores and three independent
Integration `FAIL` receipts. Keep those outcomes separate. Receipt lineage
is campaign-scoped: for `d0649a2`, the report maps each run receipt to its
candidate snapshot, score and Integration receipt, with approval/protocol,
bundle and baseline bindings. Newton evidence likewise names its candidate
snapshots, public DEV receipts and Integration decisions. No score, approval or
verdict is transferred between campaigns or tiers.

| BL-044 acceptance item | Status | Evidence and limit |
|---|---|---|
| Candidate entrypoints and binary ZIP handoff | **PASS** | A relevant profile was rerun at exact current source `764ce1ffb804f8212a670cbca080a83201b77476`: 255 passed, including `test_all_catalogue_candidates_exist_in_repository` and `test_benchmark_pivot_accepts_opaque_zip_bundle_before_hypothesis_selection`. This source differs from `82b8430` across 70 files; see the exact current-source command below. |
| CARPS historical zero-dispatch cause | **BLOCKED** | Historical DB SHA-256 `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08` has no initiating exception, with empty stdout/stderr and zero jobs, reservations, events, and model turns. Later scoring/import and `PROTOCOL_REJECTED` failures are separate. Do not infer the old setup cause. |
| CARPS current public route | **PASS** | At current source `764ce1ffb804f8212a670cbca080a83201b77476`, fresh campaign `c-32ae9bdd3bda7d47d642aebf3ca1cad4` stopped at `READY_FOR_OWNER_APPROVAL`, `live_model_called=false`, `--approve-up-to-calls 0`. The pinned local public DEV scorer returned `GRADED`, 8 cells, score `-0.3746940097424377`, image `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2`. This verifies the present public path, not the historical exception. |
| CARPS final scorer / NumPy interpreter boundary | **PASS** for the archived launcher; current continuation-scorer replay **BLOCKED** | Checksum-verified archived CARPS receipt graded eight cells through the Harbor interpreter with NumPy 2.1.3. The continuation scorer is outside this checkout. The current public DEV route above also grades eight public cells, but does not replace that archived boundary evidence. |
| Label-risk and shortest-CI metric semantics | **PASS** | Selected public fixtures match pinned backend/catalogue metric, field, direction and aggregation. The exact current-source 255-test profile below includes fixture-builder, CARPS and shortest-CI coverage; fixture/descriptor SHA values remain in the 82b8430 record above. This does not imply campaign approval. |
| Newton controlled public DEV cycle | **PASS**, narrowly | Run source `bd1955580a29e8e7bd548bda6e7f3f69d0bcea8e`, campaign `c-017f5eab364c8223d8993a8618d2af89`: Exploration → approved public DEV protocol → Pivot → Optimization → two real public DEV evaluations with Integration `PASS`. Both scored `-1.0` against baseline `-1.0`; result is `NO_IMPROVEMENT`. A third evaluator timeout remains **UNKNOWN**, with no receipt and no retry. The campaign is partial evidence, not a full completion or promotion claim. See [`bl044-newton-timeonly-validated-dev-20261129.md`](bl044-newton-timeonly-validated-dev-20261129.md) for artifact hashes and run command. |
| SOPCC public DEV evaluation and Integration decisions | **PASS**, narrowly, for the historical diagnostic cycle | Source `d0649a2dd845a0c77f0d28c75ee74af3493bb2ca`, campaign `c-000d2290286f95416737335fd15bcd70`: three candidate evaluator receipts, each score `0.0` versus baseline `3.3136`, each with an independent Integration `FAIL` receipt. A fresh read-only audit of the primary campaign DB (SHA-256 `707832e2697396008cedb435f28ec73a817c078830d0096e261266f78578f92f`) confirmed that all three run/integration/evidence records share campaign, spec, approval, protocol and candidate snapshot bindings and tier `dev`; all receipt pairs and Core Evidence digests are listed in the machine-readable evidence JSON. This proves actual public DEV evaluation and negative verification only; no passing candidate or promotion. Full receipt table is in [`bl044-sopcc-terminal-reconciliation-20261129.md`](bl044-sopcc-terminal-reconciliation-20261129.md). |
| SOPCC earlier verifier rejection (`3691aed`) | **BLOCKED** | Campaign `c-88a5e810b32b924b86a46de0c8d1ba7c` ended `PROTOCOL_REJECTED` on receipt `c81443617e4db6d005dd3adf3065c172931c1794882ffcbf7126a9d727e9497e` before pivot or evaluator dispatch. The recorded rationale cites missing independent public contract evidence and unestablished representativeness; diagnostics are empty. This is a product decision, not an infrastructure error or UNKNOWN. |
| SOPCC latest arm / post-fix terminal completion | **BLOCKED / UNKNOWN**, separated by campaign | Later arm source `b420891c713c0b5ba386b07f603396b7815a1d50`, campaign `c-93ef9c45563ed201f64bc8563b397e8f`, started at `2026-11-29T10:46:17Z` (`15:46:17` Yekaterinburg). A completed optimizer response had invalid JSON; the worker ended `CHAMPION_RECOVERY_FAILED`, with public score receipt `ABSENT`, zero public submissions, and no public DEV evaluator dispatch. The saved integration summary records two `FAIL` outcomes but `comparison=INCOMPLETE`; these are not scored candidate comparisons. One usage event is UNKNOWN, and the invalid-output cause remains unclassified. No retry/replay occurred. The `764ce1f` Champion recovery change resolves the missing pointer from the validated parent handoff read-only and is covered by current tests; no post-fix live arm was made. |
| Uninitialized Champion recovery | **PASS** | Current fix at `764ce1ffb804f8212a670cbca080a83201b77476` recovers only the exact baseline bound by validated parent handoff; missing/corrupt bindings or promotion history without a pointer remain fail-closed. Current focused tests below passed. |

### Exact current checks and public CARPS commands

At source `764ce1ffb804f8212a670cbca080a83201b77476`, this current-card regression
profile passed **255 tests**:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_autonomous_v01_harbor_trial_projects.py \
  tests/test_protocol_review_binary_assets.py tests/test_are_carps_metric_contract.py \
  tests/test_shortest_ci_runner.py tests/test_are_public_task_evaluator.py \
  tests/test_are_public_fixture_builder.py tests/test_newton_paired_dev_contract.py \
  tests/test_are_sopcc_runner.py tests/test_are_sopcc_fixture.py \
  tests/test_are_safe_harbor_overlay.py tests/test_prepare_sketched_newton_job.py \
  tests/test_pivot.py tests/test_v2_pivot_saga.py tests/test_v2_campaign_cli.py \
  tests/test_autonomous_v01_runner.py tests/test_autonomous_v01_task_catalogue.py \
  tests/test_autonomous_v01_public_task_runner.py \
  tests/test_autonomous_v01_full_arm_series.py
```

The Champion/CARPS recovery profile passed **149 tests**:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_champion_recovery.py tests/test_autonomous_v01_runner.py \
  tests/test_are_carps_metric_contract.py tests/test_evaluator_verification.py \
  tests/test_v2_campaign_cli.py
```

The no-model CARPS setup reproduction was:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m bananloop.cli v2 explore \
  --repo /home/sonik/orca/workspaces/BananLoop/finish-bl044 \
  --state-dir /home/sonik/bananloop-benchmark-env/runs/bl044-carps-current-764ce1f-20261129/state \
  --request-id bl044-carps-current-764ce1f-20261129 \
  --goal 'Reproduce the current public CARPS setup with zero dispatch; stop at the ordinary owner-approval gate without a provider call.' \
  --read-path benchmarks/autoresearchexam/solutions/carps/select_subset.py \
  --optimization-write-path benchmarks/autoresearchexam/solutions/carps/select_subset.py \
  --benchmark-auto-pivot --benchmark-time-only \
  --evaluator-fixture /home/sonik/bananloop-benchmark-env/runs/autonomous-v01-p2-prepared-i4fjpx2i/carps-star-discrepancy-subset-select--bananloop_full/benchmark-public-dev-fixture.json \
  --model gpt-6-luna --deadline-seconds 300 --approve-up-to-calls 0 --timeout-seconds 120
```

It returned `READY_FOR_OWNER_APPROVAL`, campaign
`c-32ae9bdd3bda7d47d642aebf3ca1cad4`, and `live_model_called=false`. The
pinned local public DEV score command was:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autoresearchexam.public_dev_cli score \
  --task-id carps-star-discrepancy-subset-select \
  --candidate benchmarks/autoresearchexam/solutions/carps/select_subset.py \
  --source-task /home/sonik/bananloop-benchmark-env/sources/AutoResearchExam/carps-star-discrepancy-subset-select \
  --image bananloop-are-carps-public-dev:1.1.0 \
  --image-id sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2 \
  --timeout-seconds 3600
```

It returned `GRADED`, eight public DEV cells, score `-0.3746940097424377`;
stdout artifact SHA-256 `7b69a166f85485c63fbc2f211e487233ba5486cc447a9f4b0afb89c8e2ac97f1`.
No private grader, holdout, VALIDATION submission, replay, LLM-as-judge, or
additional SOPCC run was used in this reconciliation. The historical CARPS
cause remains BLOCKED because its initiating data is absent. SOPCC keeps the
`3691aed` protocol `REJECT`, the `b420891` invalid-output and usage UNKNOWNs,
the two unscored Integration `FAIL` summaries from `b420891`, and the three
score-bound Integration `FAIL` receipts from `d0649a2` distinct and
campaign-bound.

### SOPCC evaluator deadline and reserve boundary in the recovery base

The reserve branch ancestry also includes the validated public evaluator changes:
`a2c88c49e78301994231909458cf41e70726feae` fixes duplicate cleanup reserve,
`c9166e83cc89b2629d22d73c54cca7e95656caa` makes the shared evaluator runner
own the 25-second cleanup reserve, and
`b420891c713c0b5ba386b07f603396b7815a1d50` carries the absolute monotonic
execution deadline through SOPCC image verification and container dispatch.
They are already ancestors of this recovery base, so I did not replay or port
those hunks. `AREPublicEvaluatorRunner` gives each DEV adapter the remaining
campaign time minus the shared reserve. The SOPCC adapter passes
`cleanup_reserve_seconds=0`, avoiding a second reserve, and
`_run_bounded_container` checks the original absolute deadline immediately
before `Popen`. The validation path is separate and does not inherit the DEV
reserve change.

At current source `764ce1ffb804f8212a670cbca080a83201b77476`, the focused
runner/deadline regression profile passed **36 tests**:

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q \
  tests/test_are_optimization_runner.py tests/test_are_public_devkit.py \
  tests/test_are_public_sopcc.py tests/test_are_sopcc_runner.py
```

It covers the shared 25-second reserve, SOPCC zero-additional-reserve wiring,
absolute deadline propagation, and refusal to spawn after the execution cutoff.

### Existing independent review records

The Obsidian card records two independent reports without findings and a prior
formal ai-review disposition of `INCONCLUSIVE` (record
`b43090adf98c4907b3b1bd84dcf4c55c`) because auto-approval was disabled. That
prior disposition is not approval. This reconciliation has its own fresh review
snapshot and bound reports under the ignored `.ai-review/` directory.

## Exact-head BL-044 offline recheck · 2026-12-07 · `45c8bd750238d9f87e9975115d50893e2ed8295f`

The live PR #152 ref was checked and still points to this exact SHA. The
isolated BL-044 child worktree passed the current offline regressions: the
matrix/pivot/runner profile passed 285 tests, the recovery/evaluator-verification
profile passed 167, the public-evaluator deadline profile passed 62, and the
trusted-evaluator profile passed 15. Test profiles overlap; counts are not
unique-test totals. No live model or Harbor dispatch was started.

The saved exact-head preflight remains bound by SHA-256
`b1b10d5aecc17141547c5b815ec615186427579d3a0dc45bc156b61d96fea173` and reports
`READY_NON_RPDI_DIAGNOSTIC`, 12 eligible tasks, no blockers, `OBSERVE_ONLY`, and
`live_models_started=false`. It is offline preparation evidence, not live
acceptance. The provider-cap HOLD remains BLOCKED: current SIWC does not support
`max_output_tokens`; historical CARPS zero-dispatch lacks its initiating
exception; current-checkout continuation-scorer replay and SOPCC evidence /
approval gaps also remain BLOCKED. No further production defect reproduced, so
no additional code patch was justified.

See the exact commands and per-row dispositions in
[`bl044-current-checkout-recheck-45c8bd7-20261207.md`](bl044-current-checkout-recheck-45c8bd7-20261207.md).

## BL-044 remaining blocker audit and recovered evidence · 2026-12-07 · source `45c8bd750238d9f87e9975115d50893e2ed8295f`

This additive follow-up does not rewrite preceding campaign reports. The exact-current CARPS public scorer replay is now **PASS**: the archived scorer implementation was recovered by SHA match in Git history (`c0966ea8daba4d5c0f9a5295c8882fcd14c944ab`; SHA-256 `7f6ac6bbbc235a519999984bec529ee2c9dc0731efb6865a013457addc577a64`), and the current public command graded 8 cells at `-0.3746940097424377`. The archived multi-task wrapper was not executed. SOPCC source/build provenance is also **PASS for the current pin**: two independent no-cache builds matched 12 rootfs layers, OCI manifest `sha256:bfc289513b7b4da0586a6e2acea4f334e30178c3cf7b186a642fc6b3b2fecb3f`, and pinned local image `sha256:05b5860b99eb49e4d40b3d9053e0a5179793d79e9184bfcddf006f9b247f3f4b`; its current catalogue-pinned public smoke graded 4 cells at `3.3136`. The smoke alone is not representativeness evidence; the separate full public DEV panel is recorded below. Neither establishes protocol approval.

Every remaining BLOCKED/UNKNOWN item now has a read-only reproduction command and expected retained symptom in [`bl044-blocked-followup-20261207.md`](bl044-blocked-followup-20261207.md) and its digest-bound [evidence JSON](evidence/bl044-blocked-followup-20261207.json): CARPS historical zero-dispatch (missing initiating exception; zero dispatch), SOPCC prior verifier rejection (full public DEV panel now covers all 4 draws × 50 instances × 4 episodes; no new decision), SOPCC invalid optimizer response/usage (invalid completed response, no score receipt, one UNKNOWN, incomplete comparison), Newton T2 (old exit 2 remains UNKNOWN), and provider-cap HOLD (SIWC does not accept `max_output_tokens`; no current API key/config). The SOPCC three-layer/source-image discrepancy is **resolved for the current pinned retry build**; old November image and unmodified stock image are superseded and explicitly not acceptance evidence.

The separate `benchmark_metered_api.py` route submits provider-side per-response `max_output_tokens` and locally bounds diagnostic calls/spend; a dedicated API project/key can also have an enforced monthly hard spend limit. It is not configured in this environment, requires explicit separate-billing owner authorization, and monthly enforcement may lag/slightly overshoot; it does not supply an exact provider-enforced aggregate per-run token/call ceiling. No key was present, no billing setting was inspected or modified, and no live request occurred. `OBSERVE_ONLY` and HOLD remain. Official current references: [SIWC limits](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations), [Responses `max_output_tokens`](https://developers.openai.com/api/reference/resources/responses/methods/create), and [API project limits](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform).

The earlier smoke-only representativeness gap has been addressed with a full public DEV draw/instance panel (4 draws × 50 instances × 4 episodes; 800 episodes, score 4.8903, failure rate 0.0963, reward SD 2.711); result and pins are in [`bl044-sopcc-public-dev-full-panel-20261207.json`](evidence/bl044-sopcc-public-dev-full-panel-20261207.json), SHA-256 `c837903057d1aa18b19b623bca1270615cd0170019383e37f2996ba162ea5638`. The old REJECT remains historical; the remaining SOPCC gate is a fresh ordinary verifier decision on the newly evidenced proposal. Human/owner action is also needed for configuring/authorizing a separately billed provider route and acceptable capped budget if live work is desired, and for accepting the irrecoverable historical CARPS/Newton evidence gaps as residual limitations. No human action can reconstruct the missing historical exceptions. Offline scorer/image criteria are now satisfied narrowly; full live/provider-capped acceptance criteria remain incomplete.

## SOPCC ordinary protocol-verifier route check · 2026-12-07

The full public DEV panel from [`bl044-sopcc-public-dev-full-panel-20261207.json`](evidence/bl044-sopcc-public-dev-full-panel-20261207.json) is now available, but a normal BananLoop independent-verifier receipt cannot be generated under the current HOLD. The normal flow needs a completed research draft and invokes a distinct `ChatGPTPlanProtocolVerifier` model request through SIWC; the request omits provider-enforced `max_output_tokens`. The sole configured alternative with this field is the separately billed `benchmark_metered_api.py` diagnostic; it has no API-key/signed authorization configuration here and is not wired to persist the v2 protocol-verifier receipt. No model or verifier dispatch was made, and no receipt was produced. Exact source/credential audit commands and the staging limitation for the new panel digest are recorded in [`bl044-sopcc-verifier-route-20261207.md`](bl044-sopcc-verifier-route-20261207.md). Keep this row **BLOCKED** pending a compliant capped route and fresh proposal; existing verifier REJECT remains unchanged.
