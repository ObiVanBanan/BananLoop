# BL-052 T3 live attempt on `fe17d41` — NOT_PROVEN

## Disposition

One fresh 600-second-ceiling public DEV campaign ran on branch `codex/live-e2e-bl049-diagnostics` at exact source HEAD `fe17d411e462502570ae1d890985716a58c267fe`, in delegated scope `run-p663284-i672957.scope` (invocation `2ce5408a3c274994bf642e137cb5268d`). It stopped normally after about 57.4 seconds with `PROTOCOL_REJECTED`, before Optimization, any child campaign, or any strict Champion promotion; therefore no independent Integration PASS existed to trigger an external SIGKILL, and no Champion Git SHA recovery-after-kill was performed. **T3 remains NOT_PROVEN**; no second campaign, retry, private evaluation, or HOLDOUT was run.

## Campaign and gate evidence

- The run began at the inherited 600-second arm start `2026-12-01T12:18:41.852356Z`, deadline `12:28:41.852356Z`. The arm worker process group was frozen and proven absent at `12:19:39.245953Z`; `creator_quiescence=PROVEN`, `active_compose_mutation_at_termination=false`, and process-group id `663669`.
- Public scope was `sketched-newton-cov-estimator`, model `gpt-6-luna`, and effective evaluator scope `PUBLIC_DEV_ONLY_DURING_ARM` (`dev` included, `validation` excluded). Source fixture digest was `b227b4f99124602ef25a962ee97d15380d0653f9d146f7a4201ec7dfc2889264`; effective DEV fixture digest was `b9e12ea199e29bf6273b0cf2f26eae83e62e2da116cbcfba150ded18806a6320`.
- The sole managed campaign was parent `c-f8fca8debd20a5dd742498a8ed17611b`. Researcher and independent verifier each completed one real provider request (two dispatches, two local HTTP invocations, two completed receipts; 55,420 input and 1,519 output tokens total; no UNKNOWN usage or replay). Its independent protocol-verifier receipt `e6fb4fbc60f56ed703a9a3bef8cb35f36155edfe4c24ec0d35f2e27cb47773a2` decided `REJECT`.
- The verifier's persisted rationale identifies `error_semantics` as unapprovable: candidate exceptions, malformed estimates, and timeouts all become nonzero container exits, while the host collapses them into a generic failed evaluation and cannot distinguish candidate errors from evaluator/container failures. Comparative evidence was also absent, but the rationale says that alone did not invalidate this single-system, non-comparative scope. There were no public diagnostics beyond the receipt; no Optimization child was created.
- The parent DB has no Champion tables; there is no child DB, Promotion history, Integration PASS receipt, or candidate Champion SHA to recover. `harbor_inventory.configs_seen=0`; cleanup was `CLEANED` with no containers found, stopped, or removed, and `docker ps` showed zero running containers. The delegated scope is inactive.

## External watchdog limitation

No T3 SIGKILL was sent. The initial external observer used the system Python, which lacks the project's Pydantic dependency, so it could not verify the promotion checkpoint; the campaign ended at the protocol rejection before any Champion or active promoted worker existed. The host exposes cgroup v2 and the arm launcher proved its own process-group cleanup, but this attempt does not establish that an independent T3 observer can safely target the active worker after promotion. A future separately authorized attempt would need to start that observer with the prepared Harbor virtualenv and independently verify its target selection before live work.

## Artifact hashes

Raw logs and SQLite state remain in the private local run root `/home/sonik/bananloop-benchmark-env/runs/bl050-t3-fe17-20261201-live/`; this report contains no credentials, request bodies, or full model responses.

| Artifact | SHA-256 |
|---|---|
| `live/live-e2e-report.json` | `3b5b62edafb6f59d74072067328343dce1ab7b87c0f9c1f28e057457df9289fb` |
| `live/manifest.json` | `c51b9f6aa5339efebf9fb54d81d1bed3631e8bf5e7959581039371d7984a798d` |
| `live/arm/started.json` | `583bc36755fb3fad9cb473bbe2f4a5fbfd1b53db8e4adda287bcdb6e4ce96061` |
| `live/arm/worker-result.json` | `66a196088d76f3409478ac47ccbd904f4d7ba8bbf89cb0b36e5227c7703013ac` |
| `live/arm/result.json` | `764269c42a29855ec208168a40e0645fd3a8f100f922b9689e4bdc684378938a` |
| `live/arm/evaluator-scope.json` | `4228077270b7cdfaad07da6f6f98c89cb8f0dc6a4ad611f7738b781fde89ec23` |
| Parent campaign registry | `ca342286164fa03078dd513295cfcc4b865093067e3e756a9a228b5777983774` |
| Parent `campaign.sqlite3` | `f0c2a55c7f98d06444368fdcc7c010ba0ae53b69dd4e74fea1edae00a4be6db5` |
| T3 observer result | `ce0797a45337f039d91ea5277766372ae4a1b5551f178ee13f6e7fdcc469a7a0` |
| `live/arm/bananloop-exploration.jsonl` | `fdd857350f5397e24389a78ba875809399107df73b7d4b144e159305e6e4f573` |

No source or runtime code was changed. Only this evidence report is committed; no push was made.
