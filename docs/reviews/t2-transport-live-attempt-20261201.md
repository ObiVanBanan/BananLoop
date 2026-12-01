# BL-050 T2 live transport attempt · 2026-12-01

## Disposition

**NOT_PROVEN — preconditions not met; no new live campaign or model request was started.** The reviewed worktree is clean at `e732586cc5f909c8ef8cf274afb5e4678db29002` on `codex/live-e2e-bl049-diagnostics`. Codex reports a ChatGPT subscription login; `OPENAI_API_KEY` is unset. No provider credentials or request contents were read or recorded.

## Evidence checked

The only available public-DEV campaign with a promoted Champion is the earlier BL-004 Newton arm under `/home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/live/`. Its parent is `c-e46229a548efad9f06be5d662d1d4cce`; its child is `c-04d72dd4fb6fd58958f3acc02ffedca0`; the child Champion pointer is revision 2 at snapshot `0c805d482ac3ee6fb9502ee94d7a2be8f555908b`, with two promotion-history entries carrying Integration receipt digests. The child is pinned to source commit `0ada0a9e2a993f24ab6ac343e5de62a43e8ba332` in its arm workspace, whereas this checkout is `e732586cc5f909c8ef8cf274afb5e4678db29002`; its inherited deadline `1796102191.1787846` is earlier than the observed check time `1796120582.7155075`.

The old arm worker result is `DEADLINE_DRAINING`, records 15 model turns, and is outside its deadline. It cannot satisfy the harness's requirements for a fresh parent/child pair, exact current source SHA, and active shared 300–600 second deadline. It was inspected read-only and was not copied, resumed, or used to claim current T2 evidence.

Historical artifact SHA-256 values:

- `live/live-e2e-report.json`: `1af60560549d783813aec55df6c11ae670530d51a1ded44082b4430934c5ba03`
- `live/manifest.json`: `03b3da2c7ac7f5421bb787ad3bb0cdbc1aac2506ff4870f778223d90fe53c8ef`
- `live/arm/started.json`: `372fa672f6aa5f3eccfc3f2057f7f17da850af89669defe310e32a40844fd149`
- `live/arm/result.json`: `4b39b895c94a732387b7e41467b4023396e7e15a83f52781505e14cdfe088810`
- `live/arm/worker-result.json`: `b8f5bf7ef213a2fedb42acdefc06c3568f26bd623ad259f051d167e781e30efc`
- `live/arm/benchmark-public-dev-fixture.json`: `b9e12ea199e29bf6273b0cf2f26eae83e62e2da116cbcfba150ded18806a6320`

## T2 acceptance

No current one-request interruption was attempted: transport attempts `0`, dispatches `0`, durable UNKNOWN increments `0`, and no new Champion observation was made. No campaign Docker resources were created by this check, so cleanup was not applicable. The normal full-arm launcher owns and waits on the inherited deadline, while the reviewed T2 harness requires a live promoted child beforehand; starting that full arm now would not provide a safe sequential point to run T2 before the deadline, and running the harness concurrently could race the optimizer and invalidate the one-request proof. A reviewed launcher/orchestration step that stops normal Optimization after durable promotion and starts the one-request harness within the same inherited deadline is still needed before another live attempt.
