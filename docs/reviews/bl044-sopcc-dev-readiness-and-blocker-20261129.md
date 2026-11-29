# BL-044 · SOPCC public DEV readiness and controlled-run result

**Prior review snapshot untouched:** `35f5de9c266d26e104f3df001daef9f5afdb1115`.  
**Source fix commit:** `66788621811c952f3332956f509102b60f8d7168`.  
**Evidence file:** [`evidence/bl044-sopcc-readiness-and-run-6678862.json`](evidence/bl044-sopcc-readiness-and-run-6678862.json).  
**Disposition:** public DEV preparation and starter baseline **PASS**; bounded SOPCC live cycle **BLOCKED before provider dispatch**. No review snapshot or previous report was edited.

## Readiness checked before model work

The public fixture is present and hash-pinned at
`/home/sonik/bananloop-benchmark-env/runs/autonomous-v01-p2-prepared-i4fjpx2i/sopcc-online-chance-constrained-policy--bananloop_full/benchmark-public-dev-fixture.json`, SHA-256
`7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`.
It has schema 1, execution backend `autoresearchexam-sopcc-public-v1`, and only a public `dev` tier. Its 15-file public bundle contains the SOPCC DEV entrypoint, runner/optimization support, public MCP contract/client, public grader, task runner/evaluator/policy worker, pinned instruction, Dockerfile, and requirements; the complete path+SHA-256 allowlist is recorded in the evidence JSON. No `are-grader-ctx`, validation tier, or holdout material is in that bundle. The source task's `.dockerignore` excludes `are-grader-ctx`; its contents were not read.

The materialized runtime overlay also contains two extra `__pycache__/*.pyc`
files (their paths and hashes are recorded in the evidence JSON). They are not
required fixture sources and are not covered by the overlay's `task.toml` pin.
Its Dockerfile copies `./app`, while `.dockerignore` only excludes
`are-grader-ctx`, so these extra cache files may enter the build context. The
current preflight accepts the overlay, but this review does not claim a
whole-tree overlay digest or byte-exact build context. The live arm stopped
before Harbor and did not exercise them; retain this as a separate
reproducibility caveat for any future campaign.

The runtime descriptor SHA-256 is `b40e1de723d1539dc581005d9733968a2c4ad07a191eb57fe6e9f3f4602ecd16`; descriptor task SHA and instruction SHA match the public source. Pinned metric binding is `sopcc_score` / `sopcc_score` / `MAXIMIZE` / `MEAN`, entrypoint `policy`, output `/app/solution/policy.py`. The selected runtime overlay passes the normal safety preflight; its pinned task descriptor SHA is `2ed6591862a5ec9d63ad3af03ff3f18335f1df07ef2ab29b32f0abca77bc9423`. Harbor image pin is `bananloop-are-sopcc-public-dev:2026-11-12`, image ID `sha256:5fc63eccd0a3448db1dd9240c3fe7ecb4cef02511bafc77e2c91f294c3d82b8e`.

The fresh 12-task offline preflight at the source-fix SHA returned `READY_NON_RPDI_DIAGNOSTIC`, no blockers, Harbor 0.25.0, Codex CLI 0.172.0, and started neither Harbor nor a live model. SOPCC-focused tests passed: 8 tests in 0.34s on the source-fix SHA. Before the live attempt, the native public DEV scorer graded the checked-in policy: `GRADED`, 4 DEV cells, score `3.3136`; that run used zero provider calls and zero holdout calls. The exact command and observed stdout are in the evidence JSON.

## Why the bounded Full arm did not start

The first explicit `live_e2e --approve-live` attempt at source SHA
`35f5de9c266d26e104f3df001daef9f5afdb1115` stopped at
`READY_FOR_OWNER_APPROVAL`: the outer opt-in was not forwarded to the inner
`v2 explore`, whose default `--approve-up-to-calls` is `0`. It made zero model
turns and no Harbor job. I fixed only that hand-off in my own worktree:
`live_e2e --approve-live` now records and forwards an initial native
`--approve-up-to-calls 1`; the backend's default remains zero. Its regression
checks the explicit one-call approval and safe default. This permission only
crosses the normal CLI approval gate; the 300-second inherited Time Only arm
wall clock remains the execution bound.

With that fix committed, a fresh bounded command was run once:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. \
  /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autonomous_v01.live_e2e run \
  --case full --task sopcc-online-chance-constrained-policy \
  --model gpt-6-luna --reasoning medium \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out /home/sonik/bananloop-benchmark-env/runs/bl044-sopcc-timeonly-6678862-20261129 \
  --seconds 300 --approve-live
```

The new arm/source SHA is `66788621811c952f3332956f509102b60f8d7168`;
campaign `c-598180dc9585c3a56bb7d5b38da6a148`; manifest SHA-256
`c1922d80160bd778fa06865adfd61304b5ab5e9ab06940383847087b9b6f7fae`.
The evaluator scope was the pinned DEV-only fixture `7ef48b…953df6`.
Exploration ended `EXPLORATION_FAILED` with `EvidenceAdapterError` before
protocol approval, pivot, Optimization, evaluator, or Harbor job. The
allowlisted CLI report does not retain the exception message, so the precise
pre-dispatch cause cannot be inferred safely. Its report has
`live_model_called=false`, `request_history=[]`; the database has only the
initial graph mutation and no worker job/provider-call event. The launcher
records zero model turns/input/output tokens, known usage at its worker layer,
cleaned resources and an empty Docker inventory. The CLI-level failed-run
record marks usage UNKNOWN, so provider monetary cost is **not established**;
there is no dispatched request to justify calling this a provider UNKNOWN job.
No retry was made.

**Exact remaining blocker:** current production SOPCC Full preparation raises
`EvidenceAdapterError` before dispatch and omits the exception detail from the
retained report. Consequently there is no campaign-local protocol approval,
pivot child, optimization, or SOPCC candidate receipt; BL-044's controlled
SOPCC cycle is not complete. The second arm's terminal status is not accepted
as a model/evaluator failure and is not used to infer a provider failure.

The change preserves the built-in controls: a per-campaign native call
approval is explicit (`1`); the backend default remains no calls (`0`); the
worker still uses the 300-second inherited deadline and the descriptor's
3600-second evaluator ceiling; no fixture, metric, evaluator, or verification
rule was altered. Time Only has no fixed role/token call cap (`OBSERVE_ONLY`),
so the hard 300-second arm deadline is the bounded live budget. No model
request was observed; cost remains unknown because the failed CLI report did
not produce a provider receipt. No LLM-as-a-judge artifact was requested or
used.

## CARPS historical gap and cheap current-code follow-up

The historical CARPS zero-dispatch audit remains **BLOCKED**: database
`5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08` records
zero reservations/jobs/events/model turns and empty stdout/stderr, but the
initiating setup exception was not retained. The later final-scoring NumPy
`ModuleNotFoundError` and later `PROTOCOL_REJECTED` campaign are separate
failures and do not explain the original stop.

Current public prerequisites do exist: safe runtime descriptor for
`carps-star-discrepancy-subset-select`, public fixture SHA
`bde64c83acd53f348f7074573c22ed2b02ebe70d5bb1cdf60a150c83421743a3`, public
contract source, source task, and pinned local public DEV image ID
`sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2`;
current offline preflight is ready. Cheap follow-up: use a new temporary state,
validate that fixture/contract with the current no-model preflight, and run
only the pinned public `public_dev_cli score` to prove the existing public
scorer/interpreter route. Add a deterministic injected pre-dispatch failure
test at the current Full setup boundary that asserts zero request receipts,
reservations, worker jobs/events and a retained safe error code. This can
verify today's setup and diagnostics at no model cost; it cannot recover the
historical exception or label the new synthetic error as the old cause.
Do not rerun or mutate the archived CARPS campaign.

## Integrity / artifact hashes

The new controlled-attempt artifact hashes are recorded in the evidence JSON;
key SHA-256 values are:

- `live-e2e-report.json`: `ec939b0944a1c2e840ca92818d65b1c3d5d36f7268645d3e893761bb542e3288`
- `arm/result.json`: `01ebe566a827110acb3c384568d2b419d45ebaf7df40c529bdaafb58936ae8a9`
- `arm/worker-result.json`: `73b8a6d546f9bfd1342cc3b64f4a4485e02304119f635211ea4d1f5e7192e2e1`
- `arm/evaluator-scope.json`: `e4d7d982a472e9602dda927cebec33de715c90611a18e0b96b894861e2e467f8`
- `arm/benchmark-public-dev-fixture.json`: `7ef48b7d657ca151437417f3e29d7c1468b2e318b5128ae3d7e59632815fb977`
- `preflight.json`: `f8f37e071723d636a37de88757d6ffb3b79c3ef748f9ec94380b4a4f8ddce48f`
