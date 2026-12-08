# ARE v0.1 production-series authorization

## Contract

`benchmarks.autonomous_v01.series_authorization` implements a fail-closed,
manifest-bound authorization verifier for a future 12-pair production command.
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
launch configuration/command digest, protected trust-policy digest, expiry,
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

To provision the gate, the owner must establish the signer identity out of
band, add only that public key and role to the existing protected trust policy,
and retain the private signing key outside the repository and benchmark
workspace (preferably in an HSM or owner-controlled signing service). The
operator must not generate the trust anchor or signer key on behalf of the
owner. No ARE-specific trust policy or owner receipt was found in the
configured project/workspace paths during this task.

## Current limitation

This verifier is an offline gate component, not a production launcher. The
`runner` CLI still has only `preflight`, `dry-run`, and `prepare`; the existing
`full_arm_series` launches only BananLoop Full and the paired 12×2 dispatcher
and scoring barrier are not wired to this gate. Therefore no `execute` command
is currently safe to run, even if a receipt is supplied. Do not start arms
until a paired dispatcher calls `verify_owner_authorization()` before any
provider, Harbor, or public DEV side effect and consumes the launch ID before
the first dispatch.

When a clean candidate, fresh READY preflight, and paired dispatcher are
available, prepare the request with `build_authorization_request()` for an
exact command/configuration; share the request with the owner for a separately
signed `SPEND_AUTHORIZATION` receipt. A broad statement that live runs are
permitted does not sign or bind that request. This diagnostic authorization
also does not imply any RPDI-14 eligibility.
