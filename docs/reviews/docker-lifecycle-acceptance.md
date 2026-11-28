# BL-053 Docker lifecycle acceptance

**Result: PASS, 9/9 acceptance criteria.** Implementation was validated on Docker Engine 29.8.2 and Harbor 0.25.0. No LLM calls were made. The live test used Harbor's built-in Oracle agent and a long-running `sleep 900` solution process.

## Ownership and cleanup contract

The launcher derives a stable Docker project prefix as `bl-` plus the first 26 hex characters of SHA-256(`arm_id`). It copies the pinned Harbor task into a fresh task directory with that prefix as its basename. Harbor derives Compose project names from the task directory, and Docker applies `com.docker.compose.project` labels to containers, networks, and volumes when it creates them. Cleanup inventories and inspects those labels and acts only on projects beginning with that prefix plus `_` or `-`; it does not infer ownership from Harbor result files. The 104-bit digest keeps names short enough for Harbor/Compose and makes independent campaign collisions negligible.

Cleanup has a 5-second stop-and-confirm budget and a 15-second total budget. Each Docker subprocess receives the remaining budget as its timeout. A failed inspection, command timeout, stop that cannot be confirmed, or non-empty final inventory returns `UNKNOWN`; the series runner prevents the next arm from starting on an unknown result. Three empty inventories separated by short waits account for delayed Compose resource creation. Cleanup removes only containers, networks, and volumes; it never removes images, Git snapshots, or research artifacts. Repeating cleanup after success returns `CLEANED` with empty `found` and `removed` lists.

## Acceptance evidence

| Criterion | Result | Evidence |
| --- | --- | --- |
| AC-01: arm ownership at creation | PASS | Live Compose labels for the arm's container, network, and volume all used project `bl-350ad323093e97c70cfe705c44__mbokj3s__env`; the task directory basename was the matching arm prefix. |
| AC-02: active work stopped by 5 seconds | PASS | The Oracle `/solution/solve.sh` process was active before Harbor was killed; cleanup confirmed stop and removed all resources in 4.4727 seconds. |
| AC-03: Harbor killed without final report | PASS | Harbor was SIGKILLed (`returncode=-9`) while the Oracle command was running; label discovery found the resources without relying on a Harbor final report. |
| AC-04: concurrent campaign isolation | PASS | A second live Compose campaign's container, network, and volume IDs and labels were identical immediately before and after the target arm cleanup. |
| AC-05: idempotent repeat | PASS | Repeating cleanup for the same arm returned `CLEANED`, with no resources found or removed, in 1.3359 seconds. |
| AC-06: unavailable daemon | PASS | With `DOCKER_HOST=unix:///tmp/bl053-no-docker-daemon.sock`, cleanup returned `UNKNOWN` in 0.0113 seconds. Series tests verify UNKNOWN blocks progression. |
| AC-07: no target resources remain | PASS | Post-cleanup Docker Engine inventory returned empty container, network, and volume lists for the arm prefix. |
| AC-08: images and research data preserved | PASS | The full image ID inventory was unchanged across cleanup; only Docker resources bearing the target Compose project label were removed. |
| AC-09: no post-deadline model/research calls | PASS | The test used Harbor Oracle, not an LLM. The process performing the Oracle command was terminated with the container; cleanup performs only Docker inventory and removal commands. |

### Live IDs and receipt

- Arm ID: `bl053-live-harbor-oracle-5a19b0062ec706ce`
- Compose project: `bl-350ad323093e97c70cfe705c44__mbokj3s__env`
- Container: `bc90e01dc17c63768d9ec7b69bd28b3e1163e62d138e1cd2bd6d8904c2c5bb64`
- Network: `ae2ce88ab44274b5fb7d4d3b15512154089fe9bf393717d49a5074481ab785ac`
- Volume: `bl-350ad323093e97c70cfe705c44__mbokj3s__env_arm-data`
- Cleanup receipt: found all three; stopped the container; removed container, network, and volume; `CLEANED` in 4.4727 seconds; residual inventory empty.
- Concurrent campaign: `bl-49361ab4343b419659856df600__control__agent`; all three resource records were unchanged by target cleanup and then separately cleaned.
- Image inventory: unchanged during cleanup; pre-existing images preserved.

## Commands run

```sh
uv run --offline --extra test pytest -q tests/test_autonomous_v01_*.py
python /tmp/bl053_harbor_live.py
uv run --offline python - <<'PY'
from benchmarks.autonomous_v01.harbor_cleanup import cleanup_arm_resources
print(cleanup_arm_resources('bl053-live-harbor-oracle-5a19b0062ec706ce'))
PY
DOCKER_HOST=unix:///tmp/bl053-no-docker-daemon.sock uv run --offline python - <<'PY'
from benchmarks.autonomous_v01.harbor_cleanup import cleanup_arm_resources
print(cleanup_arm_resources('bl053-controlled-daemon-unavailable'))
PY
```

The regression command passed all tests in `tests/test_autonomous_v01_*.py`. The live test script was a temporary local harness at `/tmp/bl053_harbor_live.py`; it is not part of the repository. A previous diagnostic attempt observed a late Compose resource-creation race after the initial cleanup inventory. The cleanup loop was extended to retry attached network/volume removals and require three empty inventories; the subsequent complete live run passed with no residual resources.

No global Docker prune command was used.
