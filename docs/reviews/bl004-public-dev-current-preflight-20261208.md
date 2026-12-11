# BL-004 current public DEV/full preflight · 2026-12-08

## Disposition

**No new live run was launched.** The current integration candidate is
`5327417ec6fffddb9b5378ded9479bf82e406447` on
`codex/bl046-bl006-integrated`, with a clean checkout. The BL-004 card calls
for a bounded public DEV/full E2E to compare the inherited deadline, recovered
Champion Git SHA, and cleanup. The historical 600-second run on `852bb9e`
remains `NOT_PASSED` (`worker_completed=false`, `harbor_completed=false`) and
does not prove those outcomes for this candidate.

## Host and admission checks

- Linux, cgroup v2; the user systemd manager is `running`, while
  `user@1000.service` itself reports `Delegate=no`.
- A separate `systemd-run --user --scope -p Delegate=yes` probe succeeded:
  its scope root was writable; `cgroup.events` was readable; `cgroup.procs`
  and `cgroup.kill` were writable; a temporary empty child cgroup exposing the
  same controls was created and removed. This establishes that an explicit
  delegated scope is available for this host/session; it does not change the
  manager's default delegation or prove universal systemd compatibility.
- Codex reported `Logged in using ChatGPT`, CLI `0.174.0`; `OPENAI_API_KEY` was
  absent. Harbor `0.25.0` and the pinned Newton public DEV image were locally
  available (image ID
  `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`).
- The ordinary offline preflight was run against the existing public DEV
  runtime descriptor root. It returned `PREP_BLOCKED` with two blockers:
  Newton's evaluator fixture bundle runtime sources differ from this checkout
  and require a fixture rebuild; the SOPCC descriptor does not match frozen
  catalogue pins. The other global implementation gates are all true. The
  recorded policy is `OBSERVE_ONLY`, not a provider-side call or spend cap.
- The saved receipt explicitly records `live_models_started=false`,
  `harbor_started=false`, and `ai_judge_started=false`. No model, evaluator,
  Harbor arm, lease job, or grader was invoked during this task.

Exact preflight command (receipt committed alongside this report):

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. \
  /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autonomous_v01.runner preflight \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl054-public-dev-fixture-19d5907-20261130/runtime \
  --out docs/reviews/evidence/bl004-public-dev-preflight-20261208.json \
  --harbor-binary /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor
```

Receipt SHA-256:
`235e74b2c6a96ce44bcca35d1572f298860b574a925133e09dbb9ee6944aa25e`. The
command wrote only this report receipt; it did not alter the benchmark runtime
or launch a live arm.

## What remains

The public DEV/full criterion remains unverified for the current SHA. The
normal launch path must first receive refreshed, exact-catalogue runtime
descriptors and return `READY_NON_RPDI_DIAGNOSTIC`; both the stale Newton
fixture and unrelated SOPCC descriptor currently prevent that. The delegated
scope is available, so it is not the present blocker.

After those admission blockers are fixed, the owner-authorized next action is
exactly one `full` run for `sketched-newton-cov-estimator`, model alias
`gpt-6-luna`, in a `Delegate=yes` scope with `--seconds 600`, normal
`--approve-live`, and no HOLDOUT or automatic retry. Its output must record
worker and Harbor completion, deadline, Champion Git SHA, terminal job
counts/usage, process cleanup and receipt digests. The CLI's current policy is
`OBSERVE_ONLY`; there is no provider-enforced request/cost ceiling established
by that field, so consumption and cost must be reported as observed or
`UNKNOWN`, not described as capped. This is BL-004 lifecycle evidence only; it
does not replace the historical `NOT_PASSED`, prove BL-013, or constitute
independent/release benchmark acceptance.

The BL-004 card remains **В работе**. No shared board, main branch, or PR merge
was changed.
