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
