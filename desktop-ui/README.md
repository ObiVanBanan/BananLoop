# BananLoop Desktop — connected Orca-style UI

Experimental additive client of the existing BananLoop Studio and campaign API; based on PR #156 head c710036e22bca903740e7e7d59e89b2907cbe4be. No backend changes, no mock fallback, no credential changes. The previous Studio UI remains intact.

## Quick start (Windows / Linux)

Use an isolated checkout of this branch; do not switch a worktree with active campaigns. Prepare the checkout using the repository's existing Python installation instructions.

Terminal 1 (repository root):
```sh
uv sync
uv run bananloop serve --studio
```
If a compatible local Studio service already runs, reuse it instead of launching a second instance. For read-only observation of another research project use the existing `bananloop serve --repo PATH` mode.

Terminal 2:
```sh
cd desktop-ui
node server.cjs
```
Open http://127.0.0.1:5173 (Node.js 18+). No npm install is needed for the prebuilt browser renderer. If the port is occupied by the old UI, stop only that frontend server or choose a free port with BANANLOOP_UI_PORT. BANANLOOP_API_URL must be a fixed http://127.0.0.1:PORT. Optional local API bearer token can be entered in Settings and stays in memory.

## Optional native window
```sh
npm install
npm start
```
This builds the editable React 19 renderer with Vite and opens Electron. Native build not tested in this environment. The browser preview is the previously tested self-contained React 16 build (license embedded). The editable JS and CSS are extracted from that build; editing them does not automatically regenerate preview.html. To serve a fresh production build, run npm run build followed by npm run serve:built.

## Real API connections

- Registry, snapshots, graph views, committed events, provider status and Studio info.
- Codex planning turns via /v1/studio/discuss; no fabricated assistant reply.
- Full Auto and Supervised launch via the existing /v1/studio/launch; explicit review/confirmation and a separate supervised execution gate. Uncertain launch outcomes are reconciled via status polling, not automatic resubmission.
- Campaign stop via existing durable command API, with explicit confirmation; accepted receipt is not a terminal status.
- Polls campaign data every 3 seconds. Events appear in the conversation; graph edges only come from authoritative data. No synthetic data if API is unavailable.
- The terminal is a read-only event console. This API does not expose a live raw Codex command stream or post-launch conversational control. Quota counters are unavailable. Existing Codex authentication is reused, not modified.

The local proxy binds only to loopback, validates Host/Origin/CSRF, forwards only allowlisted endpoints and keeps the configured API upstream fixed. Do not expose it publicly. Chat history/plan and request receipts are local browser data, not a durable agent transcript.

## Verification and acceptance boundary

The exact prebuilt renderer (Git blob 1470c91a652badb31850083aab27afc1c397beb7) passed the prior Chromium test against a real local proxy and a synthetic HTTP contract fixture; that smoke was repeated during branch preparation. This does not establish real engine/Codex execution on this new branch. Check API connectivity, actual authenticated planning turn, plan review and explicit launch, real campaign ID, event/graph parity and stop receipt, and actual terminal state using a separately approved bounded research task with a valid evaluator. Missing evaluator must stay NEEDS_INPUT; don't infer success. Do not auto-launch a campaign or device authentication during smoke. No BL-033/BL-047 acceptance claim, no merge to main, no new credential flow.
