# BL-004 live smoke under delegated systemd scope

**Result: delegated-scope launch satisfied the host boundary and completed one
bounded public Newton DEV arm.** Source was the requested
`852bb9e03a3f3690984cc492ff7b4651f66ce9bf`; the run used genuine
`gpt-6-luna` subscription calls, the production launcher/Harbor path, and no
HOLDOUT or automatic retry. The arm naturally finalized at its 600-second
deadline. It produced a verified DEV comparison and recovered a durable
Champion, but the overall `full` scenario remains `NOT_PASSED`; this report does
not claim full acceptance.

## Why the delegated scope meets the BL-004 boundary

The host user manager is systemd `261.3-1-manjaro`, cgroup v2. An
`systemd-run --user --scope -p Delegate=yes` probe confirmed the scope root was
owned by uid 1000, writable, and exposed readable `cgroup.events` plus writable
`cgroup.procs` and `cgroup.kill`; it created and removed a child cgroup with
those same controls. A second probe launched a separate transient user service
and called the source `configure_service_delegated_root()` and
`create_process_scope()` functions against the parent scope path; it created
and removed a `bananloop-worker-*` child successfully.

The actual live scope was `run-p432168-i419417.scope`, invocation ID
`60ffeb8623f84d8d8634f71668898711`, with
`Delegate=yes` and cgroup path
`/user.slice/user-1000.slice/user@1000.service/app.slice/run-p432168-i419417.scope`.
During dispatch the registry persisted worker scope paths directly beneath
that cgroup. The separately managed `bananloop-lease-*.service` ran in
`app.slice` and received
`BANANLOOP_CGROUP_ROOT=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/run-p432168-i419417.scope`;
its child scopes were therefore fenced and cleaned inside the delegated
launcher scope. The scope was removed at exit, and production finalization
reported `cleanup=CLEANED`, process group absent, and no remaining active
Harbor projects.

## Run identity and command

- Start/deadline: `2026-12-01T05:06:31.178784Z` to
  `2026-12-01T05:16:31.178784Z` (600 seconds).
- New public fixture: `/home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/sketched-newton-fixture.json`,
  SHA-256 `b227b4f99124602ef25a962ee97d15380d0653f9d146f7a4201ec7dfc2889264`.
  The fixture builder recorded `private_grader_accessed=false`; its only
  evaluated tier was public DEV. The pinned image was
  `bananloop-are-newton-public-dev:1.1.0`, ID
  `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`.
- Manifest SHA-256:
  `03b3da2c7ac7f5421bb787ad3bb0cdbc1aac2506ff4870f778223d90fe53c8ef`.
- Bound preflight SHA-256:
  `7910e6e555d5cf0fbb6aed53b17cf1daf0422e87ef0e33f972de9a056b64eeb8`;
  result `READY_NON_RPDI_DIAGNOSTIC`, blockers empty.
- Final report SHA-256:
  `1af60560549d783813aec55df6c11ae670530d51a1ded44082b4430934c5ba03`.
- Evidence root:
  `/home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/live`.

Exact launch command (working directory `/tmp/bananloop-live-852bb9e`, a clean
detached worktree at the requested source SHA):

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. systemd-run --user --scope -p Delegate=yes \
  --working-directory=/tmp/bananloop-live-852bb9e \
  /usr/bin/env -u OPENAI_API_KEY PYTHONPATH=src:. \
  /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autonomous_v01.live_e2e run --case full \
  --task sketched-newton-cov-estimator --model gpt-6-luna --reasoning medium \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/runtime \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out /home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/live \
  --seconds 600 --approve-live
```

## Outcomes and limits

- The real researcher and independent protocol verifier completed; exploration
  auto-pivoted into optimization. Seven optimizer requests and six integration
  verifier requests completed. Six durable integration decisions were recorded
  (five PASS, one natural FAIL); the failure was not forced or replayed.
- The verified public DEV comparison was baseline `-1.0` versus candidate
  `-0.22152150487921193`, directional improvement `0.778478495120788`.
  Champion snapshot `0c805d482ac3ee6fb9502ee94d7a2be8f555908b`, revision 2, was
  recovered from durable evidence; final artifact source was
  `VERIFIED_CHAMPION`, artifact hashes matched, and cleanup was verified.
- Registry totals: 23 unique jobs and enqueue keys, all at fence 1; 22 jobs
  have one `JOB_DISPATCHED` and one `JOB_COMPLETED` terminal event. The single
  remaining job was leased, then cancelled with
  `EVALUATOR_REFUSED_BEFORE_DISPATCH`; its event records no evaluator call or
  usage. There were no `UNKNOWN` jobs, unresolved jobs, unknown usage, or
  automatic replays.
- The reaper table has 21 `STOPPED` rows and one `FAILED` row for optimizer job
  `opt-f8b3d38cb8c90f476b495862e4a22bc543677605`, with
  `OperationalError: database is locked`. That job itself later completed and
  the arm ended with no unresolved or UNKNOWN work; this transient database
  lock is retained as a qualification finding, not treated as a clean reaper
  restart test.
- Launcher outcome was `DEADLINE_FINALIZED` / `DEADLINE_REACHED`, with
  `CHAMPION_RECOVERED`, process group absent, cleanup `CLEANED`, and deadline
  scenario `PASS`. The overall full scenario is `NOT_PASSED` because the arm
  stopped at its bounded deadline, and the natural integration failure still
  needs trace review. No HOLDOUT was run.

This establishes that a user `Delegate=yes` scope can satisfy this BL-004
implementation's real cgroup and nested user-service path on this host. It does
not claim the standalone `Delegate=no` host path works, universal systemd
compatibility, or complete BL-004 acceptance.
