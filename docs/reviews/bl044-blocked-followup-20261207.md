# BL-044 remaining blocker follow-up · 2026-12-07

## Scope and result

This follow-up is bound to the task's PR source `45c8bd750238d9f87e9975115d50893e2ed8295f`; only this report, its machine-readable evidence, the BL-044 failure matrix, and the BL-044 Obsidian card were updated. It does not modify BL-046 or the shared board. Machine-readable result and artifact digests: [`bl044-blocked-followup-20261207.json`](evidence/bl044-blocked-followup-20261207.json).

The continuation scorer was recovered from Git history, and the exact current public CARPS scorer successfully graded the public eight-cell panel. SOPCC now has digest-bound two-build source/build evidence, a current catalogue-pinned smoke, and a complete public DEV panel (all four draws × 50 instances, four episodes each; 800 episodes); this resolves the old image provenance/rebuild discrepancy and supplies the broader representativeness evidence that the earlier one-instance smoke lacked. The historical CARPS zero-dispatch cause, fresh SOPCC verifier decision, historical SOPCC invalid-output/UNKNOWN event, Newton T2 cause, and availability/configuration of a capped live route remain blocked for the reasons below.

No API key variables were present (presence only was checked; values were not read or printed). No model, Harbor, Validation, private grader, or holdout call occurred. The configured SIWC route stays `OBSERVE_ONLY`; no HOLD was bypassed.

## CARPS continuation scorer and current replay · PASS

The archived `score_known_candidates.py` is a multi-task replay wrapper, not the scorer implementation, so it was not run. Its recorded scorer hash `7f6ac6bbbc235a519999984bec529ee2c9dc0731efb6865a013457addc577a64` matches the `public_dev_cli.py` source at Git commit `c0966ea8daba4d5c0f9a5295c8882fcd14c944ab`. The current checkout contains the public scorer; replaying it avoided dispatching any tasks outside CARPS.

Reproduce the exact-current public run with:

```sh
env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autoresearchexam.public_dev_cli score \
  --task-id carps-star-discrepancy-subset-select \
  --candidate benchmarks/autoresearchexam/solutions/carps/select_subset.py \
  --source-task /home/sonik/bananloop-benchmark-env/sources/AutoResearchExam/carps-star-discrepancy-subset-select \
  --image bananloop-are-carps-public-dev:1.1.0 \
  --image-id sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2 \
  --timeout-seconds 3600
```

Expected and observed: exit 0, `GRADED`, 8 public DEV cells, score `-0.3746940097424377`; stdout/result SHA-256 `7b69a166f85485c63fbc2f211e487233ba5486cc447a9f4b0afb89c8e2ac97f1`, empty stderr. This closes the current-checkout scorer-replay row. It does not recover the cause of the historical zero-dispatch campaign: retained DB SHA `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08` lacks the initiating exception. The saved audit command and expected symptom are in the evidence JSON; rerunning the unknown historical operation would not recreate its initiating exception.

## SOPCC source/build evidence and current smoke · PASS, narrowly

The December 5 evidence already in the repository binds a reviewed retry-runner patch, complete dependency lock, explicit input manifest, public source revision `23c0d92e11af1dea821f972b5f0a739060958002`, and two independent no-cache OCI builds. Both builds match manifest `sha256:bfc289513b7b4da0586a6e2acea4f334e30178c3cf7b186a642fc6b3b2fecb3f`, config `sha256:982e54b58632efd2d910b2b20a9fa108b8204eb89f75a60b1d47e5758f055978`, and all 12 rootfs layers; the catalogue-pinned local image is `sha256:05b5860b99eb49e4d40b3d9053e0a5179793d79e9184bfcddf006f9b247f3f4b`. The evidence explicitly makes no registry-digest or protocol-approval claim. This resolves the prior three-layer/source-image discrepancy as it applies to the current pinned retry build; the old November stock image and unmodified stock recipe are superseded and are not acceptance evidence.

Reproduce the current pinned smoke with:

```sh
env -u OPENAI_API_KEY -u AZURE_OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autoresearchexam.public_dev_cli score \
  --task-id sopcc-online-chance-constrained-policy \
  --candidate benchmarks/autoresearchexam/solutions/sopcc/policy.py \
  --source-task /home/sonik/bananloop-benchmark-env/sources/AutoResearchExam/sopcc-online-chance-constrained-policy \
  --image bananloop-are-sopcc-public-dev:2026-12-05-retry \
  --image-id sha256:05b5860b99eb49e4d40b3d9053e0a5179793d79e9184bfcddf006f9b247f3f4b \
  --timeout-seconds 300
```

Expected and observed: exit 0, `GRADED`, 4 public DEV cells, `dev_score=3.3136`, stdout/result SHA-256 `c7ed3793cf3b0eaf3a8ddee7366fd298a93b95b0951cbcecf7b50879ebeb8534`, empty stderr. This remains a diagnostic smoke, not protocol approval, a successful Optimization campaign, or external acceptance. The larger public panel described below now covers all four public draws and 50 public instances in each draw.

For a negative check of the superseded tag, run the same command with `--image bananloop-are-sopcc-public-dev:2026-11-12 --image-id sha256:5fc63eccd0a3448db1dd9240c3fe7ecb4cef02511bafc77e2c91f294c3d82b8e`; expected symptom is exit 2 with `ValueError`/`FAILED` because the current catalogue pin differs. That is a stale-pin symptom, not a current SOPCC evaluator defect. The separately built unmodified stock recipe produced ID `sha256:e28473dc6865c330ae0974c9f3662408175b12f86a5d73b4b89ee2f646275434`, unequal to the current pinned image, and is likewise not provenance/acceptance evidence.

## Remaining BLOCKED rows: exact retained symptom and limit

| Item | Reproducible command and expected symptom | What remains missing |
|---|---|---|
| CARPS historical zero-dispatch | `python -c 'import json; d=json.load(open("docs/reviews/evidence/bl044-carps-sopcc-followup-20261202.json"))["carps"]["historical_zero_dispatch"]; print(d["status"], d["basis_from_saved_read_only_audit"])'` prints `BLOCKED`, no initiating exception, empty stdout/stderr, and zero reservations/jobs/events/model turns. | The original exception is absent from the archived DB; code changes cannot reconstruct it. Keep this historical cause BLOCKED and separate from the now-PASS scorer replay. |
| SOPCC prior verifier rejection / fresh decision | `python -c 'import json; d=json.load(open("docs/reviews/evidence/bl044-sopcc-public-dev-full-panel-20261207.json")); print(d["result"]["status"], d["panel"], d["result"]["metric"], d["result"]["failure_rate"])'` prints `GRADED`, 4 draws × 50 instances × 4 episodes (800), score `4.8903`, failure rate `0.0963`; the historical receipt remains `REJECT` and no new decision has been requested. | Fresh ordinary verifier decision on a newly scoped proposal; the broad public panel supplies evidence but cannot override the frozen prior REJECT or establish external validation. |
| SOPCC historical invalid optimizer JSON and UNKNOWN usage | `python -c 'import json; d=json.load(open("docs/reviews/evidence/bl044-sopcc-b420891-bounded-arm-20261129.json")); print(d["arm"]["provider_response_status"], d["arm"]["public_score_receipt"], d["arm"]["usage"]["unknown_usage_events"], d["arm"]["integration_verdict"]["comparison_status"])'` prints `COMPLETED_INVALID_OUTPUT ABSENT 1 INCOMPLETE`. | Historical response and unknown-settlement evidence cannot be safely recreated without another live call. Do not retry/replay; preserve the historical status. |
| Newton historical T2 exit 2 | `rg -n '544f28c|UNKNOWN|initiating' docs/reviews/bl044-current-checkout-recheck-45c8bd7-20261207.md docs/reviews/harbor-are-failure-matrix.md` locates the retained record: exit 2/UNKNOWN and no initiating exception. | Current candidate-error classifier tests do not establish the lost old failure type. Keep cause UNKNOWN. |
| Provider-enforced cap for current live route | `rg -n 'currently rejects max_output_tokens|--approve-up-to-calls|--seconds' src/bananloop/chatgpt_responses.py src/bananloop/cli.py benchmarks/autonomous_v01/runner.py; rg -n 'max_output_tokens|owner_approves_separate_api_billing|max_calls|max_spend_microusd' src/bananloop/benchmark_metered_api.py` shows the SIWC rejection, campaign flags, and distinct API adapter's per-call token and signed local call/spend limits; that separate API authorization is not configured for this task. | No suitable API key/configuration is present. Current `OBSERVE_ONLY`/HOLD remains. See the safe alternatives below. |

## Provider cap alternatives checked

The selected SIWC path is still a non-option for hard output tokens: its official preview limitations state that `max_output_tokens` is unsupported through ChatGPT plan use, including direct Responses HTTP and Codex app-server. The current adapter has a matching comment and deliberately omits the field. Its `--approve-up-to-calls`/`--seconds` campaign flags are not provider-enforced total output bounds.

A technically viable *separate API-billing* route is present in `src/bananloop/benchmark_metered_api.py`: it submits Responses `max_output_tokens` for each call and locally bounds the diagnostic by signed `max_calls`, `max_spend_microusd`, and per-call wall/input/output limits. OpenAI's current Responses reference documents `max_output_tokens` as an upper bound including reasoning tokens. Separately, current OpenAI API project/key controls can enforce a monthly hard spend limit; official documentation warns enforcement is not instantaneous and spend can slightly exceed the configured amount. This could be configured as a dedicated isolated project/key backstop, with the per-request token limit and local call/spend bound. It is not a turnkey exact per-run aggregate-token cap: the aggregate call/spend limits in the local meter are local policy, and monthly provider spend enforcement can overshoot. No key was present, no billing configuration was inspected or changed, and the route was not run. Its separate billing mode also needs explicit owner authorization and cannot be substituted silently for the current Full/Direct diagnostic protocol.

Useful primary sources, checked 2026-12-07:

- [SIWC preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations): excludes `max_output_tokens`.
- [Responses API create reference](https://developers.openai.com/api/reference/resources/responses/methods/create): documents provider-side per-response `max_output_tokens` ceiling.
- [OpenAI project limits](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform): hard project/key spend controls are available where configured, but enforcement can lag and allow slight overspend.

## Acceptance and decisions

Objectively completed: current CARPS continuation scorer recovered and replayed; current SOPCC pinned source/build provenance and public smoke verified; all four public SOPCC DEV draws and all 50 instances per draw were evaluated at four episodes each; and each remaining BLOCKED/UNKNOWN row now has a read-only command plus expected symptom. This satisfies the failure-matrix evidence criterion (PASS or reproducible BLOCKED) for the audited rows. It does not satisfy live/full acceptance. Still blocked: CARPS historical setup cause, SOPCC historical unknown, Newton historical cause, a fresh SOPCC verifier decision (broad public panel evidence now exists), and live provider-capped acceptance. A human decision is objectively required only to accept a new SOPCC protocol and to authorize/configure a separate billed provider route/cap before live work; accepting the unrecoverable historical gaps is an owner status choice, not a way to recover evidence or a prerequisite for their documented BLOCKED disposition.

Human/owner action is objectively needed only for normative/external gates: (1) ordinary verifier decision on the intended SOPCC diagnostic scope; (2) owner authorization/configuration of a separately billed API project/key and the acceptable hard cap/budget policy if live work is desired; and (3) acceptance of the irrecoverable CARPS/Newton historical evidence gaps as documented residual limitations. No human decision can recover the missing historical exceptions, and the current HOLD stays in force until the applicable cap/configuration is actually demonstrated.
