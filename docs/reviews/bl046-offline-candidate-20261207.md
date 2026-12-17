# BL-046 offline candidate integration · 2026-12-07

## Branch and integration map

Prepared a separate stacked branch `ObiVanBanan/bl046-offline-resume-followup` from exact PR #152 head `45c8bd750238d9f87e9975115d50893e2ed8295f`. The existing clean offline candidate `c94159e196f9ebf06ec4bd082f085e3c9bf39eac` is a descendant of that head. In this branch it was integrated by fast-forward, preserving its seven commits and leaving PR #152 untouched:

| Source commit | Decision and scope |
|---|---|
| `bd883df650874bda71b4a2d970d22605034b1792` | Include offline `v2 run` composer for existing Exploration → Optimization entrypoints. |
| `fb7ced8327b0270eb2dd3e26a10fe6e0721d97d7` | Include preflight bounds and parent/child status gates. |
| `c9f4d7ae0d0b6d978a8efab1244854b41c41d4dd` | Include durable child/proposal/attempt lineage verification. |
| `1337e5b9a7003b82a8bcae7da47e9e5b2d560a83` | Include same-parent replay guard; composer does not auto-resume an old active child. |
| `ec33f0c9403592ec5eab182a655e2a42ddc64f95` | Include durable activation and approval proof verification. |
| `22f1b556cdacfca5759b49befeb18e4babf570d1` | Include active-pivot crash replay regression coverage. |
| `c94159e196f9ebf06ec4bd082f085e3c9bf39eac` | Include direct resume bound to the original durable handoff. |

This supplements the source-PR ancestry and exclusion map in `docs/reviews/bl046-integration-map-20261205.md`; it does not rewrite that historical report. There is no cherry-pick or rebase in the prepared branch, and `git diff --check origin/pr-152-head...HEAD` is clean before this report commit.

## Offline proof reviewed

- `test_public_run_creates_and_uses_original_fresh_pivot_handoff` executes public `v2 run` with offline transports and a public evaluator fixture. It creates the actual Core verifier approval and durable saga, then checks the final child spec hash, allocation, protocol approval and original handoff against one another. It explicitly asserts that the draft child spec hash differs from the activated child hash, covering the earlier draft-vs-activation mismatch.
- Public `v2 optimize --resume` tests reject missing handoff, wrong deadline, expired grant, exhausted allowance, budget breach and UNKNOWN dispatched usage before transport; a positive resume inherits the original absolute deadline and remaining shared call allowance. A second invocation after allowance exhaustion adds no provider call or evidence mutation.
- `test_stop_between_claim_and_dispatch` uses the queue's supported claim, owner-control and dispatch APIs. If STOP commits after claim but before dispatch, dispatch is rejected and no `JOB_DISPATCHED` event or call usage is recorded. If the durable dispatch boundary commits first, expiration records UNKNOWN and does not replay the request.
- Existing explicit/manual pivot approval remains on its original call-approval path. Time Only retains an unbounded numeric call allowance while keeping the original absolute deadline.

These are deterministic offline proofs with mocked SIWC transport; they establish lifecycle and binding behavior, not a live campaign outcome or provider-enforced cap.

## Local checks

All commands below ran at `c94159e196f9ebf06ec4bd082f085e3c9bf39eac` in the prepared integration branch. Live API keys and live opt-in variables were removed from the test process.

| Command | Result |
|---|---|
| `env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY -u BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION -u BANANLOOP_LIVE_TRANSPORT_FAULT PYTHONPATH=tests/plugins:tests:src:. uv run --extra test pytest -q -r a tests/test_v2_run_cli.py tests/test_v2_pivot_resume.py tests/test_v2_pivot_saga.py tests/test_v2_campaign_cli.py` | Exit 0 |
| `env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY -u BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION -u BANANLOOP_LIVE_TRANSPORT_FAULT PYTHONPATH=tests/plugins:tests:src:. uv run --extra test pytest -p isolate_home -q` | Exit 0, complete suite reached 100% |
| `uv run ruff check .` | PASS |
| `git diff --check origin/pr-152-head...HEAD` | PASS |

The first full-suite attempt omitted the project's optional `test` extra and exited 2 because `pytest` was not installed in the new worktree environment. It was rerun with `uv run --extra test` and completed successfully; the setup failure is not counted as a test pass.

## Windows CI follow-up

The first exact-SHA GitHub matrix on PR #153 head `9a7b12e0cff43abd10f599327cf72021fa1cd0ef` had Ubuntu 3.11/3.12/3.13 PASS, but Windows 3.12 failed four fake-transport tests (1,577 passed, 74 skipped, 7 subtests, 4 failed; exit 1). The captured failure site was `DurableWorkerQueue._start_lease_reaper`: Windows does not provide the POSIX `systemd-run` user service used by production lease supervision. No live model was called.

The test helper now stubs only `_start_lease_reaper` under `os.name == "nt"` for fake-transport queue tests. Windows then exposed a distinct platform boundary in three higher-level tests: optimization's trusted lease worker correctly refuses to start without Linux cgroup v2 process scopes (`ProcessError: lease worker has no crash-survivable cgroup v2 process scope`). This is an actual production security invariant, not a transport problem, so the runtime is not weakened to make those tests execute on Windows. The three tests requiring that Linux process scope are now explicitly skipped on Windows with the reason recorded; they remain active on Linux. Queue claim, owner-control, durable dispatch, allowance and STOP-before-dispatch tests stay active on both platforms. The whole-suite Windows run at `e934adc` had 1,578 passed, 74 skipped and 3 failed; it is historical failure evidence, not a pass.

At that same `e934adc` SHA, the independent workflows passed: [dashboard Chromium run 47793413548](https://github.com/ObiVanBanan/BananLoop/actions/runs/47793413548), [offline role matrix 47793419383](https://github.com/ObiVanBanan/BananLoop/actions/runs/47793419383), and [mutation smoke 47793425252](https://github.com/ObiVanBanan/BananLoop/actions/runs/47793425252). The main test matrix 47793413641 passed Ubuntu 3.11/3.12/3.13 but failed Windows 3.12 for the cgroup limitation described above. A new exact-SHA matrix is required after the explicit skip; neither prior Windows failure is a pass.

## Acceptance status

This prepares a technical integration candidate; it does not close BL-046 or BL-011/012/013. Exact Linux/Windows GitHub CI is still required on the resulting branch SHA after the platform-specific skips. The remaining multi-epoch/stop-resume acceptance criteria and BL-004/006 dependency decisions remain open in their cards. No live/provider call was made: BL-013 explicitly prohibits one for this offline follow-up, and the historical `e417d8d` live result does not transfer to this candidate. PR #152 and the shared kanban board were not modified; BL-044 remains HOLD.

## Offline multi-epoch resume proof · 2026-12-07

The public `v2 run` → frozen Full Auto pivot path now has a deterministic three-epoch stop/resume regression in `tests/test_v2_pivot_resume.py::test_public_run_creates_and_uses_original_fresh_pivot_handoff`. It pauses after the third candidate is committed but before its DEV receipt. The first direct `v2 optimize --resume` persists exactly one third-candidate DEV receipt without a provider dispatch; the second resume dispatches one integration-verifier call, records PASS, reaches `ALL_NODES_COMPLETE`/`GOAL_MET`, and closes the original allocation. The two preceding candidates produce independent FAIL decisions. Assertions compare all three candidate snapshot IDs, unique evaluator receipt digests, original allocation/handoff lineage, cumulative budget deltas, and model-call counts to show no candidate, evaluator receipt, or model dispatch was duplicated.

The test exposed a finalization defect: Full Auto completion was recognized only when `benchmark_integration_tier == "dev"`, even though the frozen authorization is the saga lineage and public protocols may use other tiers. `_mark_parent_campaign_complete` now branches on the `auto:<proposal digest>` decision plus absent owner approval, then validates the same frozen Full Auto proposal/saga authorization before allowing completion. It does not relax validation of proposal, campaign mode, child spec, allocation, or protocol handoff.

RPDI-13 offline acceptance now includes three deterministic candidate epochs as well: candidate thresholds 98 and 99 fail, threshold 1 passes; optimizer and integration-verifier receipts have per-epoch unique request IDs. The child budget fixture covers three experiments, repeatability 2, all three evaluation tiers, and six model calls. This is a local synthetic runner/API test, not a provider/live acceptance.

Commands run with live credentials and opt-in variables removed:

```sh
env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY -u BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION -u BANANLOOP_LIVE_TRANSPORT_FAULT -u BANANLOOP_BROWSER_LIVE_E2E PYTHONPATH=tests/plugins:tests:src:. uv run --extra test pytest -p isolate_home -q tests/test_v2_pivot_resume.py tests/test_rpdi13_integrated_acceptance.py tests/test_v2_campaign_cli.py
```

Result: exit 0. The full command `env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY -u BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION -u BANANLOOP_LIVE_TRANSPORT_FAULT -u BANANLOOP_BROWSER_LIVE_E2E PYTHONPATH=tests/plugins:tests:src:. uv run --extra test pytest -p isolate_home -q` reached 100% and exited 0. `uv run ruff check .` and `git diff --check` pass.

The new pivot test is explicitly skipped on Windows because it requires the production trusted lease worker's crash-survivable Linux cgroup v2 process scope. The RPDI-13 `real-bwrap` parameter is also Linux-only because bubblewrap is the production evaluator isolation contract. These skips describe unavailable platform contracts; the runtime was not weakened. Windows CI still runs fake-transport control/queue tests that do not require those Linux process scopes, while Linux runs the skipped real-process cases.

This provides offline workflow and exactly-once evidence only. No live/provider call was made under BL-013. The new source SHA needs exact-SHA PR #153 CI before this evidence can be called integrated; BL-046 remains open pending PR integration map/review and BL-011/012/013 owner acceptance. Do not close the card from this report.

## Final SHA and CI · `b760ec76ff560a46793ac585f53d40d5be528ec7`

The follow-up commit is pushed to Draft PR #153. All four requested CI workflows passed on this exact SHA:

- [tests matrix 47807018873](https://github.com/ObiVanBanan/BananLoop/actions/runs/47807018873): Ubuntu Python 3.11/3.12/3.13 and Windows Python 3.12 PASS; Windows logged 1,578 passed, 77 skipped, 7 subtests passed. The added public pivot-resume test is skipped on Windows because trusted lease workers require Linux cgroup v2 process scopes; the RPDI-13 real-bwrap case is likewise Linux-only by contract. Fake transport, budget, queue-control and STOP/dispatch coverage remains active on Windows. The skipped cases execute on Linux.
- [dashboard browser 47807018615](https://github.com/ObiVanBanan/BananLoop/actions/runs/47807018615) PASS.
- [offline role matrix 47807130778](https://github.com/ObiVanBanan/BananLoop/actions/runs/47807130778) PASS.
- [critical rule mutation smoke 47807136417](https://github.com/ObiVanBanan/BananLoop/actions/runs/47807136417) PASS.

This completes exact-SHA offline CI and the requested offline multi-epoch proof. PR #153 stays Draft and BL-046 stays «В работе»: BL-013's live/provider gate and remaining BL-011/012/013/BL-004/006 review/owner decisions are not inferred from offline tests. No live call was made and the card was not closed.

## Independent-review evidence gap closure · 2026-12-07

The independent ChatGPT review correctly called out that unique IDs alone were weaker than logical-operation/idempotency evidence and that BL-013 expects comparison with an uninterrupted control. The multi-epoch E2E now compares the resumed run with a fresh uninterrupted public `v2 run`, normalizing campaign-specific IDs while comparing the full status sequence, candidate iteration/rationale/changed-path history, FAIL/FAIL/PASS integration decisions, three distinct DEV-evaluated candidates, and equal agent/evaluator ledger spend. It also checks durable queue `job_id`/`action_id` uniqueness, six role-call job IDs for the six child model dispatches, no duplicated `(action_id, resource)` reservations, and that all reservations are dispatched and settled exactly once with zero reserved/unknown agent-call balance.

Full Auto finalization regression coverage now exercises a valid frozen saga with `benchmark_integration_tier="validation"` plus negative stale-saga and mismatched-proposal cases. The negative cases assert rejection before the parent terminal event/status is written. This directly covers the branch condition changed for production finalization.

The comparison and settlement assertions described above were first published in `f0264713ba0a78ea5c53df23d8a5a923cd373132`; exact-SHA CI for that commit is recorded below. Commit `3210afe75f81e6a8e12378f91f9fc062c94820a8` adds a follow-up assertion that each subsequent optimizer input cites the preceding candidate's durable integration receipt, including a failed decision; all four workflows passed on that code-bearing commit.

## Exact-SHA CI for epoch evidence handoff · `3210afe75f81e6a8e12378f91f9fc062c94820a8`

- [tests matrix 47814132551](https://github.com/ObiVanBanan/BananLoop/actions/runs/47814132551): Ubuntu Python 3.11/3.12/3.13 and Windows Python 3.12 PASS. Windows: 1,580 passed, 77 skipped, 7 subtests passed. The added public pivot-resume test is Linux-only because it needs trusted lease workers with crash-survivable cgroup v2 process scopes; Linux runs it. The RPDI-13 real-bwrap parameter and three existing cgroup-dependent lease-worker cases are also skipped on Windows under their Linux-only runtime contracts.
- [dashboard browser 47814132509](https://github.com/ObiVanBanan/BananLoop/actions/runs/47814132509) PASS.
- [offline role matrix 47814201724](https://github.com/ObiVanBanan/BananLoop/actions/runs/47814201724) PASS.
- [critical rule mutation smoke 47814207545](https://github.com/ObiVanBanan/BananLoop/actions/runs/47814207545) PASS.

The optimizer-context assertion checks that the two later epoch inputs contain the matching previous candidate's durable integration-receipt URI, for both prior FAIL decisions. In the successful path the frozen `dev_summary` records the public DEV receipt; the failed-candidate path instead carries the independent integration decision that explains why the next epoch runs. No live/provider call was made. This does not close BL-046 or BL-011/012/013; BL-013's live boundary and BL-011/012's dependency decisions remain outside offline evidence.
