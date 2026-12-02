# BL-053 Docker lifecycle acceptance

## Integrated HEAD rerun

The integration verification ran against code HEAD `dc002cdde206a8776dea80868c856aa98acb3ef3`. The profile suite passed with:

```sh
uv run --extra test pytest -q tests/test_champion_promotion.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py tests/test_champion_recovery.py tests/test_v2_optimization_cli.py tests/test_v2_optimization_runtime.py tests/test_trusted_evaluator.py tests/test_evaluator_fixture.py
```

The live harness also passed on this HEAD with Docker Engine 29.8.2 and Harbor 0.25.0, using the Oracle diagnostic and reporting `llm_calls=0`. It proved creator shutdown, cleanup within the deadline window, zero running containers within five seconds, image preservation, parallel campaign isolation, and idempotent repeat cleanup. The updated receipt is `docker-lifecycle-live-receipt.json`, SHA-256 `7fa16805521bd00c3d2d47e916c067dc63d479d35019d01861597e4a7b239877`.

**Result: 9/9 criteria PASS on the saved live receipt.** Validation used Docker Engine 29.8.2 and Harbor 0.25.0, with Harbor's built-in Oracle agent and no LLM calls. The reusable harness and machine receipt are saved in this worktree at `benchmarks/autonomous_v01/live/bl053_docker_lifecycle_harness.py` and `docs/reviews/docker-lifecycle-live-receipt.json`.

## Creator shutdown contract

`run_arm_command` starts the arm worker in a new POSIX session. Harbor and its normal Docker Compose subprocesses inherit that session; the live harness records the Compose process's PID, PGID, and SID and verifies that both group IDs equal the watchdog process-group ID. At completion or timeout, the watchdog SIGSTOPs the entire group and requires two stable `/proc` snapshots with identical stopped-member PID sets. It scans that frozen group for active Compose `up`, `create`, or `run` commands, then SIGKILLs it and checks the group with `killpg(pgid, 0)` until the kernel reports `ESRCH`. Freezing before the scan closes the fork-after-scan race. An active resource-mutating command forces `UNKNOWN` because its accepted Docker request may finish after its client is killed. The worker result carries `creator_quiescence=PROVEN` only if the frozen scan found no mutating Compose command and the group is gone. If `/proc` cannot prove the freeze, the process group cannot be proven absent, or the live Compose creator was outside the watchdog group, cleanup returns `UNKNOWN` without touching Docker.

`launch_full_arm` skips Docker cleanup and records `UNKNOWN` if the process group does not disappear. `cleanup_arm_resources` independently requires `creators_quiescent=True`; its default is false and it returns `UNKNOWN` before making Docker calls when proof is absent. Therefore empty resource inventories cannot authorize cleanup while a creator may still run. After creator shutdown is proven, cleanup removes the arm's labeled containers, networks, and volumes, then verifies a final inventory; any timeout, Docker error, stop uncertainty, or residual resource returns `UNKNOWN`. The series runner blocks the next arm on UNKNOWN. The repeated empty-inventory loop was removed: once the creator group is gone, a final Docker inventory verifies cleanup, while the creator-process proof establishes that another Harbor/Compose process cannot repopulate it.

Each arm gets a Compose project prefix `bl-` plus the first 26 hex characters of SHA-256(`arm_id`), used as the task directory basename. Docker labels its containers, networks, and volumes with the resulting Compose project name. Cleanup acts only on project labels beginning with that prefix and `_` or `-`; images and research artifacts are outside its removal operations. The launcher also subtracts watchdog return latency from the cleanup stop budget, so the five-second stop window is measured from the absolute arm deadline.

## Acceptance evidence

| Criterion | Result | Evidence |
| --- | --- | --- |
| AC-01: resources carry the arm identity | PASS | Live Compose project label `bl-71370d0d820d2d549ae160e0bd__kctgytq__env` shared the arm's container, network, and volume; task directory used prefix `bl-71370d0d820d2d549ae160e0bd`. |
| AC-02: active work stops within 5 seconds of deadline | PASS | The real watchdog deadline was `1795890919.7416444`; observed Compose PID `253337` had PGID/SID `251832`, matching watchdog group ID `251832`; the group was frozen, had no in-flight create/up/run, and was proven absent. Watchdog returned at +0.0645 s; an Engine inventory at +3.6213 s showed zero running containers. |
| AC-03: Harbor stopped without final report | PASS | Watchdog result was `TIMED_OUT`, return code `-9`; Harbor left only a partial `result.json` (`finished_at=null`), so no final report existed when cleanup discovered resources through Docker labels. |
| AC-04: concurrent campaign isolation | PASS | Parallel campaign's container, network, and volume IDs and labels matched before and after target cleanup; it was then separately removed. |
| AC-05: repeat cleanup | PASS | Repeat returned `CLEANED`, with `found=[]` and `removed=[]`. |
| AC-06: unavailable daemon | PASS | Controlled `DOCKER_HOST=unix:///tmp/bl053-no-docker-daemon.sock` test returned `UNKNOWN` in 0.0127 seconds; regression test verifies progression is blocked. |
| AC-07: resources absent after cleanup | PASS | Final Docker inventory for target prefix contained zero containers, networks, or volumes. |
| AC-08: image and research artifact preservation | PASS | Docker image ID inventory was identical before and after cleanup; cleanup only invokes container/network/volume operations. |
| AC-09: no post-deadline model or research action | PASS | Zero LLM calls; Oracle's long-running `/solution/solve.sh` operation stopped with the supervised Harbor/Compose process group, and cleanup makes only Docker inventory/removal calls. |

### Target resource IDs

- Arm ID: `bl053-live-harbor-oracle-982390ff626b92b8`
- Compose project: `bl-71370d0d820d2d549ae160e0bd__kctgytq__env`
- Container: `2614645fc59481e917bd32e93b7f92b46ac22d08bebdc5ff4863b50071ca1075`
- Network: `e61041d1d19e4665e5512eb243714332df013dfdaf196ebd5d9754aa5056c784`
- Volume: `bl-71370d0d820d2d549ae160e0bd__kctgytq__env_arm-data`
- The stop budget was 4.9355 seconds from watchdog return; full cleanup returned `CLEANED` in 4.6747 seconds, completing 4.7392 seconds after the actual deadline.
- At deadline +3.6213 seconds, Docker showed zero running containers; final inventory had no containers, networks, or volumes.
- Harbor's partial result file had SHA-256 `192fa90c51f6394ddc938bb42e16ed81e4dc906226090a93a4bb3683ae21f85f`, with `finished_at=null`.
- Partial Harbor `result.json`: `finished_at=null`, SHA-256 `192fa90c51f6394ddc938bb42e16ed81e4dc906226090a93a4bb3683ae21f85f`.
- Parallel campaign project: `bl-50a4ac019265ba72b405def2b0__control__agent`; unchanged during target cleanup.

## Reproduction

```sh
uv run --offline --extra test pytest -q tests/test_autonomous_v01_*.py
uv run --offline python benchmarks/autonomous_v01/live/bl053_docker_lifecycle_harness.py
```

The harness writes a machine-readable receipt to `docs/reviews/docker-lifecycle-live-receipt.json`, including process-group identity, actual deadline epoch, resource IDs, each cleanup Docker command and duration, the deadline-relative observation, and acceptance checks. It can be rerun with `BL053_HARBOR=/path/to/harbor` to select a Harbor executable. No global Docker prune command was used.

### Integrated-head rerun · 2026-11-29

The no-LLM live harness was rerun against integrated HEAD `26ec6ecf4a43148a569c1b272ee91a19107b2940` with Harbor 0.25.0 and Docker Engine 29.8.2. It returned `PASS` / `CLEANED`; the receipt records all lifecycle checks passing, including zero running containers within deadline +5 seconds, watchdog timeout handling, idempotent cleanup, isolation from unrelated resources, and no final Harbor report. `llm_calls=0`.

To preserve the existing tracked receipt, this rerun wrote `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-600s-sketched-newton-rerun4-20261129/bl053-live-receipt.json` (SHA-256 `cf0760cf6109d6904b9afd3d214c023630429d33c2b2cafa6744ce5c080052c7`). This independently proves the Docker harness against integrated code; it does not change BL-054 AC 08, whose production arm itself ended before its hard deadline.
