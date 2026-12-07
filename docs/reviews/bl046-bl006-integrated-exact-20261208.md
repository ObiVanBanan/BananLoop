# BL-046 / BL-004 / BL-006 integrated candidate · 2026-12-08

## Branch ancestry and merge map

Published as a separate review branch from the current target of PR #152, without changing or merging either source PR:

| Source | Exact head | Decision in this candidate |
|---|---|---|
| Base branch `codex/live-e2e-bl049-diagnostics` | `2acd4d10c33877aa03ef861bc8b5634c1bafa11f` | Exact PR #152 base; kept as the first parent. |
| PR #152 `codex/bl044-bl046-acceptance` | `45c8bd750238d9f87e9975115d50893e2ed8295f` | Included unchanged as the integration baseline; PR remains Draft. |
| PR #153 `ObiVanBanan/bl046-offline-resume-followup` | `8ebeb75efa312aa30a4c21b17f1e5ecc130e7e5a` | Included unchanged; it is already a descendant of #152 and carries the offline multi-epoch resume acceptance; PR remains Draft. |
| BL-004 follow-up | `59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca` | Included as the commit atop #153: remove the reaper's 1-second SQLite `busy_timeout` override and add two lock-contention lifecycle regressions. It preserves UNKNOWN/no-retry and transition behavior. This is deterministic offline evidence, not a new live lease acceptance. |
| BL-006 replacement series | `1316e08`, `f73c82b`, `3b64669` | Included as safe, non-historical experiment code/receipts. Report scope corrected below; raw private logs, venvs, SQLite state and unrelated dirty worktree content are excluded. |

The candidate was formed by a no-fast-forward integration merge of `3b6466937f688c3dbf1cea2619426b4aabcde249` onto exact #152 base `2acd4d10c33877aa03ef861bc8b5634c1bafa11f`. Since `3b64669` descends from #153 head `8ebeb75`, #152 head `45c8bd7`, and includes `59056c8`, there were no content conflicts. Source PRs #152 and #153 were not rewritten, force-pushed, or merged; this branch is a review candidate only. A separate PR #154 is open and marked ready for review solely to obtain platform CI; it remains unmerged.

## BL-006 evidence interpretation

The corrected [BL-006 experiment report](bl006-native-mini-matcher-selector-replacement-20261208.md) treats BL-006 according to its narrow card criteria: two clean runs with the same manifest and pins, with pin substitution rejected before any real dispatch. The original historical `cd753c9` is unavailable and is not replayed; the owner-authorized non-historical replacement and `gpt-6-luna` alias exception are explicit in the manifest. The independent Issue #64 ordinary-Codex-vs-BananLoop release benchmark remains unaccepted and is not claimed by this selector experiment.

Independent receipt verification on this branch:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=benchmarks/selector_ab_v3 \
  python3 benchmarks/selector_ab_v3/verify_published_evidence.py
```

It verifies both run roots against manifest `828fc619bdf1c45e9ba70159a6a1717e7748fbe1cd6ba9397576ad02c14f54da`, all 20 trial receipts and sanitized reports, 25 denied negative gates with zero real dispatches, count reconciliation, and receipt-index digests. Outcomes are 19 `GOAL_MET` and one `PAUSED_NEEDS_INPUT`; the latter is retained as a campaign outcome and does not invalidate either technically complete clean run. Subscription token use, attributable subscription cost, and immutable model build remain `UNKNOWN`.

## BL-004 and BL-046 remaining acceptance

- BL-004's reaper busy-timeout defect has a deterministic regression and fix on `59056c8`; the prior bounded live run on `852bb9e` remains `NOT_PASSED` for its full scenario and is not replaced by these unit/integration tests. The owner accepted the Linux-only trusted process recovery boundary; the remaining BL-004 normative choice is the recovery availability limit after manager loss/reboot (next application startup with no maximum delay versus an always-on external supervisor). See the gate-by-gate evidence and exact alternatives in [the BL-004/011/012/013 map](bl004-011-012-013-exact-gates-20261208.md). Windows trusted process scopes remain unsupported by this contract.
- BL-046 needs the merge map and source-PR dispositions above, plus the remaining BL-004 recovery availability decision; BL-011/012/013 offline criteria have exact-SHA evidence on this branch and remain dependent on BL-004. The owner-approved narrow BL-006 replacement satisfies its card; independent Issue #64 remains unaccepted. Existing CI from #152 or #153 does not transfer to this new SHA.
- The BL-006 wrapper suite is explicitly native-Linux-only because the pinned adapter uses `fcntl` and a Linux Bubblewrap profile; the integrated BL-011 CLI negative path is Linux-only because the real trusted lease path requires cgroup v2. Their Windows skips are test-scope declarations, not sandbox fallbacks. Windows CI continues to run the supported platform tests.
- Existing PR #152 and #153 remain Draft and unmerged by this task; BL-046 and related Obsidian statuses/shared board were not changed.

## Exact-SHA CI

Because a commit cannot include its own SHA or post-commit run IDs without changing that SHA, the final branch head and exact-SHA run receipts are recorded in the [separate integration PR #154](https://github.com/ObiVanBanan/BananLoop/pull/154). Treat only its current head and checks as authoritative; earlier/cancelled duplicate events are not CI evidence.

- Required workflows: `tests` (Ubuntu Python 3.11/3.12/3.13 and Windows 3.12), `dashboard-browser`, `role-benchmark-offline` (Ubuntu/Windows matrix), and `critical-rule-mutation-smoke`.
- Local checks on the integration tree: focused lease/pivot/RPDI-13/BL-006 tests exited 0; full `pytest -p isolate_home` exited 0 with 1,704 passed, 2 skipped, and 7 subtests passed; Ruff and `git diff --check` passed. No provider/live credentials were set.
- The repository did not create push/PR check-runs for the new integration branch. Added additive `workflow_dispatch` triggers to the existing `tests` and `dashboard-browser` workflows on this branch so all required jobs can be run and reconciled against the same final head.
- Workflow checks on superseded heads or cancelled duplicate push events do not satisfy the exact-SHA gate; use the PR #154-linked run IDs for the current final head.
