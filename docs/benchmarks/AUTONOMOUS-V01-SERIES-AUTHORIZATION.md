# ARE v0.1 production-series authorization

## Contract

`benchmarks.autonomous_v01.series_authorization` implements a fail-closed,
manifest-bound authorization verifier for the 12-pair production command.
It accepts only the existing `benchmarks.v02_full.evidence` Ed25519 evidence
format and its protected public trust policy. It does not create, discover, or
trust a key passed on the command line. The selected key must be configured in
an externally provisioned, protected trust-policy file with the exact role
`ARE_AUTONOMOUS_V01_AUTHORIZER`; its `permitted_roles` must contain only that
role, and the request is signable only when exactly one such non-revoked signer
is configured. The receipt binds that signer key ID. The existing policy
loader enforces canonical JSON, no-follow paths and trusted
ownership/permissions.

The authorization request binds the canonical frozen manifest digest, the
byte digest of the READY preflight, candidate Git SHA, unique launch ID, exact
launch command, protected trust-policy path and digest, and the state/result/
archive roots. It also binds expiry,
12×2 arm count, 3600-second
per-arm deadline, `OBSERVE_ONLY`, no paid API or fallback, and post-run-only
scoring. Its signed receipt is `SPEND_AUTHORIZATION` / `ACCEPTED` with issuer
role `ARE_AUTONOMOUS_V01_AUTHORIZER`, subject equal to the canonical request
payload digest, and the exact payload exposed in `receipt_payload` by the
request builder. A preflight that is not READY, is stale, or is not bound to all
12 task IDs creates a
`REVIEW_ONLY_BLOCKED_PREFLIGHT` request without a signable payload. The verifier
rechecks the preflight, manifest, clean source checkout and signature at use
time. `consume_launch_id()` creates an exclusive durable receipt to reject
replay.

The immutable candidate checkout is not the trusted runner checkout. Each
launch configuration pins the trusted runner's separate Git checkout, commit
SHA, complete tracked-file tree digest, and working directory alongside the
candidate path and source SHA. The executable verifies those runner pins and
its actual working directory before admission; candidate code cannot select or
replace the orchestration runtime. `runner execute --pre-dispatch-check`
performs the same manifest, preflight, candidate, runner, and owner-receipt
checks, then returns before creating a dispatcher, evaluator, launch
reservation, or provider call.

Preflight freshness (maximum age 3600 seconds) is required exactly when the
series first enters admission. The 24 arms are sequential and can take up to 24
hours, so freshness is not restarted or required at every arm boundary. After
the launch ID has been durably consumed, each launcher boundary must revalidate
the exact manifest/preflight bytes, canonical launch configuration, complete
runtime-tree digest, clean source SHA, current protected trust-policy digest,
owner signature, authorization expiry, and current Codex/Harbor/DEV-image
pins, and must match the durable consumed-admission receipt. A stale preflight
cannot admit a new launch; changed or expired inputs cannot continue an admitted
one. Failure stops dispatch, persists UNKNOWN/unlaunched records, and the
single-use authorization cannot be replayed.

Codex Direct stdout event logs are capped at 8 MiB per arm and stderr logs at
1 MiB per arm. The launcher drains both pipes while retaining no more than those
limits; exceeding either limit stops the child and marks token usage unknown.
If the isolated child process group is proven quiescent the arm is a terminal
`FAILED_OUTPUT_LIMIT`; if not, it is `INTERRUPTED_UNKNOWN` and the series stops
before another arm or scoring. The archive index covers the bounded log bytes
and records the per-stream byte counts and truncation flags in the arm receipt.

To provision the gate, the owner must establish the signer identity out of
band, add only that public key and role to the existing protected trust policy,
and retain the private signing key outside the repository and benchmark
workspace (preferably in an HSM or owner-controlled signing service). The
operator must not generate the trust anchor or signer key on behalf of the
owner. No ARE-specific trust policy or owner receipt was found in the
configured project/workspace paths during this task.

## Current limitation

The `runner execute` command is wired to `production_series.run_authorized_series`.
It reserves the launch ID before side effects, takes a clean candidate Git
snapshot, uses immutable copies of the approved manifest and preflight, and
rechecks the signed receipt and pinned inputs immediately before each real Codex
or Full launcher. Freshness is checked only at initial admission; the durable
consumed receipt is required for subsequent non-fresh revalidation.
It persists a result receipt for every planned arm if an unknown outcome stops
dispatch. Scoring cannot start until 24 terminal arms are recorded and the
global freeze receipt binds every per-arm file; public DEV scorers then consume
only the SHA-indexed archive. The archive is reindexed after score receipts and
the original frozen arm-file hashes are rechecked before and after each score.

No ARE-specific trusted owner policy or receipt is provisioned in this
workspace, so the exact launch request remains
`REVIEW_ONLY_TRUST_ANCHOR_UNAVAILABLE`; no live arms were started. The
production entry point is not live-ready until an owner provisions the
protected public trust policy outside the repository and signs the exact
request. A general statement that live runs are permitted does not sign or bind
that request. This internal diagnostic does not imply any RPDI-14 eligibility.
