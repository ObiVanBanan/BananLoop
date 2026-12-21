# BL-033 / BL-047 Studio integration evidence — 2026-12-20

Integration candidate: base PR #154 `cd03494a0cce89cd7773d82c732c351f4614aa17`, Studio PR #142 `a86bbb2aa8a1b62000796965c4db9dd2553e560d`; see this file’s containing merge commit for the tested integration. This is a partial integration, not acceptance of either card.

## Reproduction

On Linux, Node 26.10.0, with Python environment installed via `uv sync --extra test`:

```sh
XDG_DATA_HOME=/tmp/bl-studio-e2e-803252 uv run python -m bananloop.cli serve --studio
cd web-prototype/galaxy-spatial-canvas
npm install
npm run dev
```

Open http://127.0.0.1:5173. The initially empty home and New Campaign opened in the actual Orca browser. With the original proxy all API reads returned HTTP 421; the integrated proxy now sends the backend Host and rewrites only the explicitly allowed local UI origins, while POSTs include the required CSRF header. Verified cross-site origin and missing-CSRF POSTs each return 403. The current backend paginates its campaign index; this UI displays the first page only.

`codex login status` reported `Logged in using ChatGPT`. An actual browser discussion request returned HTTP 503 `unsafe_config`, rendered as a visible error with retry. Independent inspection of the ephemeral app-server effective config found an enabled MCP server; the safety gate stopped before the model turn. Attempting to disable it through the current CLI override resulted in `invalid transport`; that experiment was discarded and the safety check remains intact. No successful authenticated turn, campaign start, run ID, event stream, terminal/API comparison, or success/interrupt acceptance was obtained. No generated evaluator or synthetic success is claimed.

Desktop UI and mobile 390×844 were inspected; mobile error state was visible, but a full mobile workflow was not verified. Orca captured network evidence locally at `/home/sonik/.agent-browser/tmp/har/har-1797708759823.har` and a transient mobile screenshot at `/tmp/orca-browser-screenshots/8f1b6e6e-bd6c-4db4-9805-4e9d4d9ddc53-screenshot.png`; these local artifacts may expire and have not been committed. The HAR can include local session data and must be reviewed before sharing.

Node bridge tests: 19 passed. Frontend build and 19 node tests passed; the five mount tests pass with `NODE_OPTIONS=--no-webstorage` on Node 26 (without it Node 26 exposes incompatible localStorage). The focused Python suite reported 32 passed and one failure: `tests/test_api.py::test_research_knowledge_read_model_is_public_bounded_and_redacted` timed out awaiting an invalid-scope response; a targeted rerun also failed with timeout and a server-side BrokenPipe when trying to return HTTP 400. The Studio-specific Python tests passed on the targeted rerun (14 passed). This failure remains unresolved. Windows smoke (BL-035), cancellation and child-process inventory were not run: this execution host is Linux and no Windows execution environment was provided.

Remaining: safely isolate the real app-server MCP configuration without disabling its verification; obtain a real authenticated turn; provision a real evaluator and supported campaign assets; run success and interrupted UI campaigns with browser trace, run ID, events and API comparison; verify desktop/mobile and exact-SHA Windows cancellation. Studio currently creates an empty workspace and has no evaluator/import workflow, so it cannot establish a completed real benchmark campaign by itself.

## Follow-up — isolated modern app-server

Codex CLI 0.179.0 rejected the old restricted read sandbox on `turn/start` (`workspaceWrite.readOnlyAccess is no longer supported`). A separately configured Codex home with ChatGPT login and the following named permissions profile allowed a real isolated model turn. Do not copy credentials into a repository; create a private Codex home and use `codex login --device-auth` there.

```toml
[permissions.bananloop_studio.filesystem]
":workspace_roots" = "read"
[permissions.bananloop_studio.network]
enabled = false
```

Start Studio with `CODEX_HOME` pointing at that private home. The bridge checks the effective config for the exact workspace-root read-only/no-network policy and disabled MCP/tools, requests the named profile, and verifies the returned profile, roots, and approval mode before starting a turn. Global configuration is untouched. The test instance used an isolated temporary authentication copy, which was deleted after the run.

A live browser sent a planning message and received an authenticated Codex answer and draft, then launched Full Auto using the UI: `c-906a27544a120fc19bd49591da609a1e` / request `ui-fb3c99aba84c44e59ef07edde310fd79`. The API campaign index and Mission Control both showed RESERVED while bootstrap was running; no evaluator or data existed in this managed empty workspace. This is a genuine planning turn and bootstrap attempt, not a successful evaluated campaign. A successful and interrupted campaign and final UI/API comparison remain outstanding.

The previously failing research knowledge test passed with a distinct `--basetemp`; the full focused suite passed with the repository `isolate_home` pytest plugin and a unique temp root (33 passed). Concurrent tests sharing the default pytest paths and persistent `~/.bananloop/projects` can collide; the prior timeout's precise cause was not conclusively established, so no production timeout fix is claimed. Bridge tests: 21 passed, including profile and runtime-root checks.

The launch eventually returned `FAILED`, exit 2, from `GET /v1/studio/launch/status`; the browser displayed the same launcher failure. The child log reported that the bootstrap agent repeatedly requested a Python interpreter/path despite detected working runtimes. The campaign index and `/view` remained `RESERVED`, and `/events` returned `campaign_unavailable`: these are different authorities, not a matching terminal Engine outcome. The 60-second campaign budget did not stop bootstrap within two minutes. There is no UI control for interrupting this reserved bootstrap, and no success or interrupted campaign acceptance was obtained. The browser network capture is local at `/home/sonik/.agent-browser/tmp/har/har-1797709251782.har`; review it for sensitive session data before sharing.

Windows CI was started at source commit `c30d6267c155f854eb9a6146d825dd642a72cf52`: [tests run 50531029636](https://github.com/ObiVanBanan/BananLoop/actions/runs/50531029636), Windows job `155917360232`. It was still executing at report time; no result or native cancellation acceptance is claimed. The dashboard browser workflow for the same SHA completed successfully. The follow-up commit changes only this report and bridge tests.

## Follow-up — primary bootstrap and Windows evidence

The preserved `bootstrap-plan.json` for `c-906a27544a120fc19bd49591da609a1e` contains five attempts. The first explicitly says Python 3.12.15 is available and asks for the missing addition implementation; subsequent attempts likewise say the interpreters work. The reported Python request was a false positive: the summary regex matched Python and an unrelated absence in the same paragraph. The structured `needs_input` items remain checked individually; a regression covers the original wording. This correction leads to a legitimate `NEEDS_INPUT` for the empty Studio workspace, not a successful campaign.

Windows [run 50531029636](https://github.com/ObiVanBanan/BananLoop/actions/runs/50531029636/job/155917360232) finished failed: 3 failed, 1714 passed, 132 skipped. All three login tests used a Unix shebang fake and failed to start it on Windows. The fixture now invokes the fake via the current Python interpreter while asserting the production app-server argv, and the focused Linux tests pass. No Windows run on the modified working tree has been performed.

The previously observed bootstrap deadline and RESERVED-state reconciliation remain unresolved. No new live campaign was dispatched: the empty workspace lacks the requested implementation, and an unbounded bootstrap cannot safely establish success or interruption and cleanup. The successful and interrupted live browser/API E2E and exact-revision Windows CI remain outstanding.

## Follow-up — deadline and conservative bootstrap state

Bootstrap now uses the reservation timestamp for its budget, carries it into the initialized campaign, and applies the existing process cancellation mechanism during agent and readiness subprocesses. Focused offline tests exercise a blocked agent, a blocked readiness subprocess, an already-expired request, and the persisted start time. The deadline still begins at reservation, after the initial repository discovery, and the existing Windows tree cleanup does not independently prove every descendant is gone; this is not yet a full end-to-end deadline or cleanup acceptance.

A durable pre-dispatch bootstrap state now causes an uninitialized campaign with an uncertain result to appear as `UNKNOWN` in status, index, and Studio view, and prevents automatic repeat dispatch. A completed `needs_input` is persisted as `PAUSED_NEEDS_INPUT`; the initialized campaign database remains authoritative when present. This does not reconstruct historical terminal events, distinguish every known pre-dispatch failure, or provide bootstrap cancellation through the Studio UI.

## Follow-up — exact-193c394 live campaigns (2026-12-21)

The following live evidence was produced with the Studio API and Vite frontend launched from source head `193c3941a5c0a8fcdd48b1ed0a11fa77b9bd5872`. A private project workspace was prepared from baseline `c7d56198954a8f6d1cc0ddec540dce046263d478`; its input evaluator had eight cases and returned baseline quality `0.25`. The evaluator SHA-256 before and after the successful campaign was `54edf62595680d88ac2da02d646933e2ef60f2f2d1b345aab966389fcc95ef98`. The isolated Codex home reported an authenticated ChatGPT login. Runtime data and Orca browser evidence remain local in `/home/sonik/.cache/bl033-live-193c394/evidence`; no raw browser trace or screenshots are committed or published.

### Full Auto success

Studio prepared and launched campaign `c-3c8d2e434cfd9ce0f4bd8e6be1899fee` from UI request `ui-d9f927e5fc0d48eb830b392f30d6d220`. Launcher status finished with exit code 0; API snapshot reached `GOAL_MET`, revision 49, with 49 committed events, one accepted experiment, baseline quality `0.25`, and candidate quality `1.0`. The candidate proof records only `src/answer.py` in `changed_paths`; the evaluator hash stayed identical. Same-run browser network entries include launch/status and campaign view, snapshot, and events requests, and Mission Control showed the same campaign ID, terminal state, metric, and event count. Desktop and 390×844 mobile Mission Control were inspected.

### Supervised user interruption

A separate Supervised campaign `c-402cce78d6a69053ab63004b1f1b1fa8` was planned and confirmed through the Studio UI. It reached `RUNNING` / `PROPOSE` with an active hypothesis and one agent call. While the UI showed the same campaign executing, a durable `stop` command was sent using request ID `ui-e2e-stop-20261221-01`; the API acknowledged it, then recorded `STOPPED` with `USER_STOPPED`. The final snapshot and mobile Mission Control both show quality `0.25`, baseline `0.25`, and revision 20. The persisted event sequence includes `ACTION_STARTED`, `OPERATOR_REQUEST_ACCEPTED`, `STOP_REQUESTED`, `ACTION_CANCELLED`, `ATTEMPT_CANCELLED`, `CAMPAIGN_STOPPED`, and `OPERATOR_REQUEST_FINISHED`. This verifies the actual interruption path and same-run terminal parity; it does not demonstrate a successful Supervised candidate evaluation.

### Other observed Supervised outcomes

Campaign `c-d517c121b1a0d0486c118b97d59fa599` used one evaluator check, which the baseline consumed, and stopped as `BUDGET_EXHAUSTED` before any agent call. Campaign `c-e97594f17841925a248746ab097d1229` used sufficient limits and reached `STOPPED` / `NO_HYPOTHESIS` after one agent call. These are retained as failure outcomes, not successful Supervised evaluations or user interruptions.

### Card disposition at source 193c394

- **BL-033: ACCEPTANCE_NOT_MET.** A real evaluated Full Auto success, a controlled interruption, campaign IDs, committed events, terminal API states, and matching UI projections are now evidenced. The separate budget-exhausted outcome is visible in the UI as launch completion but does not expose a detailed refusal reason there; a complete refusal/failure UX gate and a shareable reviewed browser trace are still not established.
- **BL-047: ACCEPTANCE_NOT_MET.** Full Auto success and a real Supervised launch/interruption are evidenced. A successful evaluated Supervised run is missing. The live mobile success and interruption views were inspected, but mobile empty and authentication-error coverage and reproducible browser/API acceptance tests remain unverified. Local screenshots/network metadata are retained for review; they are not published as a raw HAR.

These runs do not transfer older campaign results to source `193c394`; they are distinct runs started against this source head. Existing CI on `193c394` is regression evidence only. The first evidence-only PR head `1ccea39d42bce2e3c7fe2cd3d9da644352c61b2f` also passed the full tests matrix, including Windows Python 3.12, Chromium/integrated acceptance, Studio UI Smoke, the Linux/Windows offline role-benchmark matrix, and critical-rule mutation smoke: runs [50800308727](https://github.com/ObiVanBanan/BananLoop/actions/runs/50800308727), [50800308647](https://github.com/ObiVanBanan/BananLoop/actions/runs/50800308647), [50800308500](https://github.com/ObiVanBanan/BananLoop/actions/runs/50800308500), [50800482511](https://github.com/ObiVanBanan/BananLoop/actions/runs/50800482511), and [50800488042](https://github.com/ObiVanBanan/BananLoop/actions/runs/50800488042). Any subsequent PR head needs its own checks before integration.

## Follow-up — exact-cbc99dd live campaigns (2026-12-21)

The next live validation used the Studio API and Vite frontend from exact source `cbc99dd3cfab1fabc1c42be03743e9cad99e2273`; it is separate from the `193c394` runs above. It used another isolated nonempty workspace at baseline `c7d56198954a8f6d1cc0ddec540dce046263d478` and the same eight-case evaluator SHA-256 `54edf62595680d88ac2da02d646933e2ef60f2f2d1b345aab966389fcc95ef98`, unchanged before and after the Full Auto run. The compact, reviewable run record is [`docs/reviews/evidence/bl033-bl047-live-cbc99dd.json`](../reviews/evidence/bl033-bl047-live-cbc99dd.json); detailed API snapshots, event streams, network/console summaries, and screenshots remain in `/tmp/bl033-047-cbc99dd/evidence`.

Full Auto request `ui-3dccdec0620344bfbc1ce3e6eb2d4d58` launched campaign `c-1d0257d4f80609827c8bbb00701b118a`, exited 0, and reached `GOAL_MET` at revision 49 with 49 committed events, one accepted experiment, and quality rising from `0.25` to `1.0`. The candidate changed only `src/answer.py`; its complete eight-case evaluator passed at `1.0`. The same-run UI and API agreed on terminal status, metric, campaign, and event count, and both desktop and 390×844 mobile Mission Control were inspected.

Supervised request `ui-811d1dadff7142a89d1575e1b9116934` launched `c-76d1e608a7a1d0f82f4b97032c5dc8e8`, was confirmed in the UI, and reached `RUNNING/PROPOSE` at revision 17 with an active attempt. A durable stop request was accepted; the run reached `STOPPED/USER_STOPPED` at revision 32 with 32 events and no active attempt, experiment, or campaign processes. API and Mission Control matched at terminal state, baseline quality `0.25`, and champion quality `0.25`; desktop and mobile views were inspected. This is a real interruption, not successful Supervised optimization.

The CI defect reproduced on the preceding PR head was a one-second lease expiring during slow CI startup between claim and dispatch in `test_abrupt_worker_exit_after_dispatch_remains_unknown_and_is_not_retried`. The fixture lease was raised to ten seconds to tolerate process startup overhead; the focused test passed locally. On `cbc99dd`, final recorded PR checks succeeded: tests run [50862554034](https://github.com/ObiVanBanan/BananLoop/actions/runs/50862554034) (Linux Python 3.11/3.12/3.13 and Windows Python 3.12), dashboard-browser run [50862554644](https://github.com/ObiVanBanan/BananLoop/actions/runs/50862554644), and Studio UI Smoke run [50862554027](https://github.com/ObiVanBanan/BananLoop/actions/runs/50862554027). The superseded overlapping run 50862543634/50862543700 was cancelled and is not the final result.

### Card disposition at source cbc99dd

- **BL-033: PARTIALLY_ACCEPTED.** Exact-source real success, interruption, committed events, metrics, and same-run UI/API parity pass. Detailed refusal/failure UX and independently reviewable published browser trace remain open.
- **BL-047: PARTIALLY_ACCEPTED.** Authenticated Full Auto success, Supervised interruption, and desktop/mobile Mission Control parity pass. Successful Supervised optimization, mobile empty and authentication-error states, and reproducible browser/API acceptance tests remain open.
- Historical `UNKNOWN` campaign records remain preserved and were not retried or reclassified.

## Follow-up — exact Supervised success and mobile failure states (2026-12-22)

An additional authenticated Supervised campaign used the API and Vite frontend from exact backend source `ea47b0c0a109a4e6346d6e1c58bbe75ff15c105c`. It used a fresh clone of nonempty baseline `c7d56198954a8f6d1cc0ddec540dce046263d478`. The separate UI error-state checks below used exact frontend source `cdf4dae044c9ce3238ca446dcf20b555f861610f`, which fixed a reproduced mobile state bug; no live campaign result is attributed to that later SHA. The compact record is [`docs/reviews/evidence/bl033-bl047-live-ea47b0c.json`](../reviews/evidence/bl033-bl047-live-ea47b0c.json), with API snapshots, 45 committed events, browser network/console summaries and screenshots retained under `/tmp/bl033-047-ea47b0c/evidence`.

Supervised request `ui-d4936f4012f9452391055d830529fadb` launched campaign `c-2d3419c51ebb8a5217e289393a76dbbf`. The real Codex turn prepared it for operator confirmation; the operator confirmed in the UI, and it progressed through `PROPOSE`, `IMPLEMENT`, `SNAPSHOT`, and `EVALUATE` to `GOAL_MET`, exit 0, revision/events 45. Its baseline quality was `0.25`; one accepted experiment raised the champion to `1.0` with two agent calls and two evaluator calls. Candidate commit `25cbc8ca4baae7f8277cdb60f1f5a6cf171bef16` changed only `src/answer.py`; the full eight-case evaluator independently returned quality `1.0`, and evaluator SHA-256 stayed `54edf62595680d88ac2da02d646933e2ef60f2f2d1b345aab966389fcc95ef98`. The original input workspace stayed clean. The same-run Mission Control showed campaign `c-2d3419c51ebb8a5217e289393a76dbbf`, `GOAL_MET`, quality `1.0000`, baseline `0.2500`, and all 45 events, on both desktop and 390×844 mobile.

Empty-state validation used a separate fresh workspace and a local test bearer token. A no-token request received real HTTP 401; Studio showed an unavailable-campaign message and the token error. Previously the same response also showed “Пока нет кампаний”, which incorrectly treated an authentication failure as an empty result. The UI now shows the empty state only after a successful campaign-list response. Desktop and mobile both show the true empty state after successful authentication and the sign-in/API-authentication error after failure. Reproducible browser tests cover launch refusal without status polling, desktop/mobile sign-in error, desktop/mobile empty state, and API-authentication failure; launcher tests assert an active-campaign refusal does not spawn a second Engine process. The browser suite passed 4 tests, UI tests passed 6, Studio build succeeded, and the focused Python Studio tests passed 8.

The new live Supervised success and mobile-state checks close the previously missing positive Supervised evidence and mobile empty/auth-error coverage. A separate controlled refusal trace is now published at [`bl033-bl047-refusal-trace-7d6ef0a.json`](../reviews/evidence/bl033-bl047-refusal-trace-7d6ef0a.json): the browser submitted a deliberately invalid request budget to the real local API, which returned HTTP 400, displayed retry guidance, allocated no campaign, and did not dispatch Engine. This is validation-refusal evidence only; it does not demonstrate an active-campaign conflict or an Engine failure. BL-033 therefore remains partially accepted pending normal-path failure/refusal UX coverage; BL-047 still awaits broader reproducible browser/API coverage across actual campaign stages and interruption. Historical `UNKNOWN` records were preserved and not replayed.

## Reviewable browser evidence — exact live Supervised run

The sanitized browser journal [`bl033-bl047-browser-trace-ea47b0c.json`](../reviews/evidence/bl033-bl047-browser-trace-ea47b0c.json) lists the UI actions, same-run API reads, terminal values, source SHA, and screenshot hashes without publishing a HAR or request credentials. Review the [desktop Supervised success](../reviews/evidence/studio-supervised-success-desktop-ea47b0c.png), [mobile Supervised success](../reviews/evidence/studio-supervised-success-mobile-ea47b0c.png), [mobile empty state](../reviews/evidence/studio-home-empty-mobile-cdf4dae.png), and [mobile API-authentication error](../reviews/evidence/studio-home-auth-error-mobile-cdf4dae.png). These screenshots were visually inspected; browser-console errors were zero for the Supervised flow.
