# BL-044 review: Newton public DEV Time Only run

**Review checkout:** `9a22cd2fa10d7049ae31e9d6fc21af9e467668bf` (BL-044 worktree).  
**Live run source:** `bd1955580a29e8e7bd548bda6e7f3f69d0bcea8e`.  
**BL-044 card criterion:** repeat offline/DEV preparation for Newton/SOPCC and perform one controlled cycle; the card requires each historical fault to be fixed with regression evidence or assigned a reproducible `BLOCKED` status.  
**Decision:** Newton controlled public DEV cycle evidence **PASS, scoped to phase traversal and two verified candidate evaluations**. This does not claim BL-054's 12/12 same-arm deadline/Champion acceptance.

## Primary artifacts and integrity

The new acceptance report is in the separate BL-054 live-proof worktree at
`/home/sonik/orca/workspaces/BananLoop/bl054-live-proof/docs/reviews/time-only-e2e-acceptance.md`
(SHA-256 `0b10c4a565cea2fd6d05bc2984d3ee1125c1ffb0f68e6bf096c7e4fdad97e84d`). Its underlying run is
`/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-validated-dev-20261129T061345Z/`.
The key artifacts hash as follows:

| Artifact | SHA-256 |
|---|---|
| `campaign-analysis.json` | `b6d796ede058303fa23c952452d6ffa28eb941b8435b37187e8f130c40bab2f8` |
| `live-e2e-report.json` | `49d9e6073cae8c63b0466e1a98d52eebd57a04083614f0b1b833fd25dbb98caf` |
| `arm/result.json` | `b5de12a043ff53d49a360fb065210e6b3c92146a49c0b311262964aed1b9c7ea` |
| `arm/worker-result.json` | `a34b7a4cf6367ca37ac8c81ee3644e3dc8314699dbadd9e301e0559c5d596954` |
| Effective public DEV fixture (`arm/benchmark-public-dev-fixture.json`) | `3dcd3055dfdda0435c08024565b160fd354635cbc2c40d78f300ad5429753df6` |
| Baseline DEV evaluator receipt | `410e6a880fb2559348734bf3e116ef12fb6bc27a194367543bd431af9d9ae00a` |
| Preflight JSON | `31ad77c7fc2757738380babe5815eb02487bd37f3690a9d6631477a4ac20e662` |

The run record and receipts agree on parent campaign `c-017f5eab364c8223d8993a8618d2af89`, pivot child `c-459ec4da2b00af04db2ac33588bef691`, common deadline epoch `1795933374.0966008`, and public-only DEV scope. Preflight was `READY_NON_RPDI_DIAGNOSTIC`. The effective fixture includes `dev`; it contains no `validation` tier (source/effective digest are both `3dcd…3df6`; `excluded_tiers=[]` because the input itself is DEV-only). The separate full fixture with DEV+VALIDATION was rebuilt as audit evidence but explicitly marked unused in this campaign.

## What BL-044's Newton cycle proves

- **Production phases occurred:** Exploration created an auto-pivot child; an independent Protocol Verifier approved the exact public DEV protocol (`APPROVE`, receipt `b9ebb9b8d35e55d63accb76cf233511c0eb4ef59727c7948e32841c49f5286fb`); pivot created the child; Optimization generated candidates.
- **At least two real candidates were graded and independently verified:** candidates `8d3e4bb177808e456624967288e2e872a178f274` and `558b7f6e5d85492251e229f0677195ed7cc0e134` each have a public DEV evaluator receipt and independent Integration Verifier `PASS` receipt. Their scores were `-1.0` against baseline `-1.0`; no promotion was warranted.
- **Verified candidate preservation and baseline recovery:** saved campaign analysis records both receipts; exact durable Champion remains baseline `f1b4c6794c971f96ffbd682b1b3fae71a98098a0`, revision 0. Launcher materialized that SHA with a clean Git status and marked `VERIFIED_CHAMPION`.
- **Bounded clean execution, but not a deadline test:** launcher cleanup was `CLEANED`, creator quiescence was proven, process group absent, Docker inventory complete and empty. It exited approximately 5.19 seconds before the shared deadline.
- **A third evaluator job is UNKNOWN:** candidate `172236fe5a1426847a9bd42c0efcb6b3bcf4c1ef` timed out in public DEV evaluation. It has no evaluator/Core/verifier receipt and was not retried. This blocks claims that the campaign completed with every generated candidate evaluated, but does not erase the two independently verified candidate evaluations or the BL-044 cycle evidence above.

Thus BL-044's bounded Newton public DEV cycle is evidenced as a **partial terminal outcome, not an improvement claim**: Exploration → approval → Pivot → Optimization → two real DEV evaluations + Integration PASS, then a distinct UNKNOWN evaluator timeout. `NO_IMPROVEMENT` is the correct verified result for the two completed candidates. The subsequent timeout explains why the child status is `OPTIMIZATION_FAILED`; it is not grounds to label the already-observed successful candidate evaluations synthetic or invalid.

No cross-tier comparison is needed to make that scoped DEV claim: the verifier approved a one-tier public DEV protocol and no VALIDATION call was made. The distinct two-tier question remains blocked: public documentation/attestation does not prove that external VALIDATION reward is numerically identical to local DEV `task_score=-absolute_relative_variance_error` (`MAXIMIZE`, `MEAN`). Do not carry scores or promotion claims between those tiers.

## Keep BL-054 criteria separate

This evidence does **not** close BL-054's full Time Only acceptance. In the BL-054 rubric, AC-01/02/03/04/09/10/11 are reported PASS for this run; AC-04 means two verified candidates, not improved Champion. AC-05 is `NOT_PROVEN` because both candidates tie the baseline and the third result is UNKNOWN. AC-06/07/08/12 are `NOT_PROVEN` because the run ended before its deadline, so deadline firing, post-deadline no-dispatch, and deadline+5 cleanup were not observed. These statuses do not contradict the narrower BL-044 cycle evidence.

## Remaining BL-044 matrix blockers

| Defect area | Status after this evidence | Exact remaining limitation |
|---|---|---|
| CARPS zero dispatch | **BLOCKED** | Preserved audit database `5709bed76b1c8a54c0eb7e1c1fb68679dcf02285845b9a998088ae4cb8513a08` shows zero reservations, worker jobs/events and model turns; stdout/stderr are empty and the initiating setup exception is absent. A later `PROTOCOL_REJECTED` run is a distinct failure. The original cause cannot be reconstructed or reproduced from retained records. |
| CARPS final assessment / NumPy interpreter boundary | **PASS for archived launcher; current-checkout replay BLOCKED** | The archived checksum-verified receipt graded 8 cells when launched through the Harbor interpreter with NumPy 2.1.3. The continuation scorer implementation is outside this checkout, so this workspace cannot independently reproduce that launcher/receipt path. Do not collapse this with the separate zero-dispatch blocker. |
| SOPCC controlled cycle | **BLOCKED** | Offline prep and pinned public DEV evaluator are valid (`GRADED`, 4 DEV cells, score `3.3136`; evidence `docs/reviews/evidence/bl044-public-dev-results-82b8430.json`). No SOPCC model/verifier Optimization child or controlled campaign has been produced; a starter score is not a campaign. |
| Newton external VALIDATION semantics | **BLOCKED only for two-tier claims** | This campaign used the one-tier DEV fixture and makes no VALIDATION claim. The public attestation's semantics do not establish numeric identity with the local DEV transform. This limitation does not block the scoped public DEV Newton cycle above. |

## Reproduction / review commands

No command below starts a model, evaluator, Harbor job, or modifies campaign state; these were read-only integrity checks:

```sh
sha256sum \
  /home/sonik/orca/workspaces/BananLoop/bl054-live-proof/docs/reviews/time-only-e2e-acceptance.md \
  /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-validated-dev-20261129T061345Z/campaign-analysis.json \
  /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-validated-dev-20261129T061345Z/live-e2e-report.json \
  /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-validated-dev-20261129T061345Z/arm/result.json \
  /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-validated-dev-20261129T061345Z/arm/worker-result.json
```

For the historical CARPS and independent Newton scope/metric evidence, see the preceding sections in
[`harbor-are-failure-matrix.md`](harbor-are-failure-matrix.md), plus the prior Newton protocol review and public evidence linked there. No live rerun was made for this review.
