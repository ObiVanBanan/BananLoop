# v0.2 integration merge gate · BL-046

## Local gate · 2026-12-05

- Baseline: `2acd4d10c33877aa03ef861bc8b5634c1bafa11f` (#151 integration branch).
- Local integration includes `f56f41c` (`feat: resume paused v2 optimization campaigns`), restoring #135 commit `a6b0ae44d24de2b77fde2aa1a7fb5e12b8660774`; the final local integration commit also includes the generation-fenced promotion and durable source metric anchor documented below.
- Offline targeted checks: PASS, including RPDI13, Titanic terminal holdout, v2 CLI and champion promotion failure cases. New regressions prove stale-generation rejection after PAUSED→RUNNING and source metric-anchor survival after a promotion transaction failure.
- Full offline pytest: PASS on the final working tree (completed at 100%, no failures). Ruff: `uv run ruff check .` PASS.
- Single opt-in live attempt: failed at the synthetic Exploration protocol gate (`REJECT`); no child Optimization run or retry. Live acceptance is not met. Linux/Windows exact-SHA CI: pending coordinator publication; this worktree does not push or merge.
- Business policy, autonomy scope, evaluator selection, and SIWC transport are inherited unchanged from the baseline; this local change adds pause/resume acceptance, generation-fenced promotion, and the durable source metric anchor.

See [integration map](bl046-integration-map-20261205.md) for foundation/runtime ancestry and source-PR decisions. Keep BL-046 open until exact-SHA platform CI and the coordinator's review are complete.
