# BL-050 T2 live attempt — NOT_PROVEN

**Disposition:** the single bounded live parent/child attempt ran on public DEV with no HOLDOUT, but it did not produce the required strict improvement. The ordinary Optimization call returned `COMPLETED_INVALID_OUTPUT`; the child campaign result was `NO_IMPROVEMENT`, so the reviewed transport-fault harness correctly returned `T2_NOT_REACHED`. No second campaign or replay was started.

## Run identity

- Source checkout: `codex/live-e2e-bl049-diagnostics`, exact pre-run HEAD `7a7b5f0900bb4bb6d03032bd8c61ca89952e9af4`; checkout was clean before launch.
- Case/task/model: Full arm, `sketched-newton-cov-estimator`, `gpt-6-luna` through the ChatGPT subscription path; `OPENAI_API_KEY` was unset.
- Public-only scope: evaluator metadata says `PUBLIC_DEV_ONLY_DURING_ARM`, included tier `dev`, excluded `validation`; no HOLDOUT tier was run. The previously approved runtime descriptor SHA-256 is `dd818edc9c314e1c5ef453763fee2946952219e3b45c8066ea85002a2b99aa8b`; source fixture SHA-256 `b227b4f99124602ef25a962ee97d15380d0653f9d146f7a4201ec7dfc2889264`; arm-effective DEV fixture SHA-256 `b9e12ea199e29bf6273b0cf2f26eae83e62e2da116cbcfba150ded18806a6320`.
- Parent campaign `c-46b64d0a05961bf1c27807f57f0431f3`; child campaign `c-5b35b8f1d4f5689c2349d55b6c255bc0`.
- Delegated scope `run-p629972-i643826.scope`, invocation ID `73ced1d353ac4f0eb5ce4c5f830e2d52`, launched with `Delegate=yes`.
- Arm budget was 600 seconds: start `2026-12-01T11:18:56.568746Z`, inherited deadline `2026-12-01T11:28:56.568746Z` (epoch `1796124536.5687456`). The run exited early after `NO_IMPROVEMENT`; cleanup completed at `2026-12-01T11:21:33.181274Z`, about 156.6 seconds after arm start and before the deadline. It therefore did not consume the full 300–600 second interval.
- Evidence root: `/home/sonik/bananloop-benchmark-env/runs/bl050-t2-7a7b5f0-20261201-live/live` (outside checkout, private local artifacts).

Exact launch command (logs redirected into the private evidence root):

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. systemd-run --user --scope -p Delegate=yes \
  --working-directory=/home/sonik/orca/workspaces/BananLoop/draft-real-are-live-e2e-and-bl-049-failure-diagn \
  /usr/bin/env -u OPENAI_API_KEY BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT=I_APPROVE_ONE_REAL_REQUEST PYTHONPATH=src:. \
  /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python \
  -m benchmarks.autonomous_v01.live_e2e run --case full \
  --task sketched-newton-cov-estimator --model gpt-6-luna --reasoning medium \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl004-scope-smoke-852bb9e-20261201/runtime \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out /home/sonik/bananloop-benchmark-env/runs/bl050-t2-7a7b5f0-20261201-live/live \
  --seconds 600 --approve-live --t2-transport-interruption
```

The first setup invocation used a new, empty task-runtime directory and stopped at `BLOCKED_PREFLIGHT`; it started no arm and made no model requests. The single actual arm used the previously approved public runtime descriptors and passed preflight. This setup-only preflight did not create or resume a campaign. The actual live CLI returned exit code `1` because T2 did not reach its transport phase.

## What the campaign proved

The parent had two provider dispatches, two local HTTP invocations, and two terminal provider receipts (one researcher and one independent verifier). The child had one optimizer dispatch, one local HTTP invocation, and one terminal provider receipt with status `COMPLETED_INVALID_OUTPUT`; there was no second optimizer dispatch. Overall the campaign observed three model turns/requests, and no automatic replay was observed.

No new strict Champion promotion or Integration receipt was recorded. Recovery selected only the validated baseline Champion snapshot `eadd6f5affa022b58fabaf0f3452b9e57940f1a3` at revision 0; the result was `NO_IMPROVEMENT`, and the final artifact source was `VERIFIED_CHAMPION`. This does not establish a before/after Champion comparison across a T2 interruption because no interruption occurred.

The T2 wrapper durably armed its one-shot evidence-root fence. It stopped before the transport phase: transport attempts `0`, request sends `0`, no `transport-boundary.json`, and no `t2-report.json`. Thus this run proves neither a post-send boundary nor T2 UNKNOWN behavior; no T2 request was issued.

Accounting distinguishes the outer usage summary from durable reservations: the Full-arm summary reports the single Optimization event as `UNKNOWN` (`unknown_usage_events=1`), while the registry has one completed child `agent_calls` job and one settled reservation (`upper_bound=1`, `actual=1`). Parent reservations are settled (`2/2`); child `attempts` and `experiments` are each settled (`1/1`); there are zero registry jobs in `UNKNOWN` and no remaining reserved usage. The unknown summary belongs to the ordinary invalid-output Optimization call, not to the T2 transport fault.

## Cleanup and limits

The arm result records cleanup `CLEANED`, creator quiescence `PROVEN`, and no campaign containers found or removed; the delegated scope is inactive. There are zero running containers and zero containers, networks, or volumes matching the campaign project prefix `bl-b687a7420d3358a6b0eebfbb98`. Four stopped Docker containers remain globally from unrelated runs dated November 21 and 24; none match this campaign.

The power-loss durability qualification from independent review remains: the authority marker file and evidence-root directory are fsynced, but the root's parent directory is not. No additional code change was made for that reviewed minor caveat.

No credentials or raw model request contents are included here. The evidence root is mode `0700`; the checked campaign DB and model-turn log are mode `0600`. Exact local logs and state databases remain there; this report records their hashes only. The run is not being retried.

## Evidence hashes

All paths below are relative to the evidence root above; hashes are SHA-256. Raw logs and SQLite state are intentionally not committed.

| Artifact | SHA-256 |
|---|---|
| `launch-provenance.txt` | `3004c21c9cf8a98d7f959399548c524e4a7d0b663d019b978d97b096c5c4cd98` |
| `launcher.stdout.log` | `e6b67f601f53bbfbdef83be30a3e58c2c86d9555b057b1587dc02b88a4f12a15` |
| `launcher.stderr.log` | `5df9e285d92c8b2c16a031ff2a591b7a6aea77c31f980dd4733791d5aad7d2fc` |
| `live/selection.json` | `c1d74a41ffa9b378d20dbad34d33fc5d2fa3f9de8dc788431d404203073d8af1` |
| `live/manifest.json` | `f631c9a166302ad95e77072d8a936be3cc4152f162102810ddc70f97288dec35` |
| `live/preflight.json` | `17c3aeae684fa688d5fc42dfe23dca00d73c68bd72baf66d950e22e8e9afaa32` |
| `live/preflight-diagnostics.json` | `f33d89dac43b4320356b7585b3c91cb63187ada32b21d41cb5bfb9fa1ba5a2fe` |
| `live/live-e2e-report.json` | `5577cba0a70b1f83f9daaeb0bb9f63b7c7c7c669da967d6e7188f173e93d1c5c` |
| `live/arm/started.json` | `5c8b647592d7633f4132f6b212c1b206899dd0350d7dd34aac82ee076013bd2d` |
| `live/arm/result.json` | `1aa11506fa700341eb1939c32337e58d02d844378a2308121bc3d0f3772ae1b9` |
| `live/arm/worker-result.json` | `84674494582c5be2994d8530a0292ca375b37a86e927d7797356fb30b45f9870` |
| `live/arm/bananloop-exploration.jsonl` | `96ca12acde1317624e254f400f8bdc1b8cb3d88b8ef1e80a4b1990848bf9d0f7` |
| `live/arm/bananloop-optimization.stdout` | `aea7845233eb554b69ed7ec50f473c3c64ffb10a8f792bf0a114d8a68c72c5ef` |
| `live/arm/bananloop-optimization.stderr` | `713f06855fd61d1df09972c5de742d1a4d73070ee32e8dd96484dd2100fd9ece` |
| `live/arm/observed-usage.sqlite3` | `942eb0c2f03aaa017c8c0b1ab82629e2fe99a145eaf1354adab73084c8503d82` |
| `live/state/are-08-bananloop_full/campaign-registry.sqlite3` | `737b48cc6dcb3b2fb7dca8b31396d566a8943aff4a4a1f532406fcb5db1470f3` |
| `live/state/are-08-bananloop_full/campaigns/c-46b64d0a05961bf1c27807f57f0431f3/campaign.sqlite3` | `57839357ab95bc50d87d4141eb63aa8d41e3093c954f67c7aa5b4269116a8026` |
| `live/state/are-08-bananloop_full/campaigns/c-5b35b8f1d4f5689c2349d55b6c255bc0/campaign.sqlite3` | `46b337c658f04033b59178cb54c8e78ae736da8fbb9d4f0238c0b4e55cddea90` |
| `t2-transport-evidence/.t2-authority.json` | `2aa248829a0a680a7fb751484ee07ad123fc9914ee989b07ca5f0995eac623ae` |

The report is committed separately from the live source snapshot; no push was made.
