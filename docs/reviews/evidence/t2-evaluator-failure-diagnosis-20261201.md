# BL-050 T2 evaluator failure diagnosis — saved attempt only

## Finding

The campaign's first Integration evaluation failed after dispatch, before any strict Champion promotion. The persisted public error is `TrustedEvaluatorError` at `benchmarks.autoresearchexam.public_sketched_newton_dev:run_public_newton_dev:251`; its sanitized wrapper detail is `public ARE DEV evaluation failed; details withheld`. The source at that line raises `PublicNewtonDevError("public Newton DEV container exited without a score")` when the bounded Docker runner reports a nonzero exit. The saved Docker daemon event establishes exit code `2`; no stderr or in-container traceback was retained, so the specific internal reason for exit code 2 cannot be proven from these artifacts.

This is not a Time Only continuation failure and does not indicate a stale source fixture. The fresh child has no Champion state, promotion history, or Integration receipt; the child optimizer job completed, while its sole evaluator job became `UNKNOWN`. The campaign therefore returned `T2_NOT_REACHED` without calling the transport harness.

## Fixture and image binding

- Run source SHA: `544f28c77cdd5815e2b86e4d8a3c69a236a78529`.
- Runtime descriptor SHA-256: `dd818edc9c314e1c5ef453763fee2946952219e3b45c8066ea85002a2b99aa8b`.
- Source fixture SHA-256: `b227b4f99124602ef25a962ee97d15380d0653f9d146f7a4201ec7dfc2889264`; arm-effective DEV-only fixture SHA-256: `b9e12ea199e29bf6273b0cf2f26eae83e62e2da116cbcfba150ded18806a6320`.
- The runtime descriptor's task digest matches the selected public task (`df9b2bacf143f20d139d8cad8112ce8ee5a3902a679cf6c99b28dd77fffae9f8`); instruction, runner, DEV instance, and target hashes match the frozen adapter pins. The arm selected only `dev`, excluding `validation`.
- Docker image inspection returned the configured immutable image ID `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`. No image mismatch was reported. Runtime checks attest the source-task files and image ID, but do not independently hash files copied into the image layer.

## Evaluator event and cleanup evidence

Child `c-87119f90fa6e12704e3e2a5cbf5a1584`'s registry records evaluator job `eval-a93bdf3f13ecbde5fbb99444b3ce4c1d`, action `evaluator:a93bdf3f13ecbde5fbb99444b3ce4c1d`, resource `evaluator_calls`, upper bound 1, state `UNKNOWN`:

| Event | UTC |
|---|---|
| `JOB_ENQUEUED` | 11:57:04.759252 |
| `JOB_LEASED` | 11:57:04.799086 |
| `JOB_DISPATCHED` | 11:57:05.116508 |
| `JOB_UNKNOWN` | 11:57:12.331114 |

The terminal event reason is `TRUSTED_EVALUATOR_FAILURE_AFTER_DISPATCH; score and usage are UNKNOWN at benchmarks.autoresearchexam.public_sketched_newton_dev:run_public_newton_dev:251`.

Read-only Docker event history for the attempt showed one ephemeral public DEV container using `bananloop-are-newton-public-dev:1.1.0`: create at 11:57:09 UTC, start at 11:57:10, die at 11:57:11 with `exitCode=2`, and destroy at 11:57:12. The container used `--rm`; the application also calls `docker kill`/`docker rm -f` and verifies the exact container name is absent. Its Docker CLI process runs in its own session; `_run_bounded_container` verifies that process group is gone before returning `None`. The saved arm-level watchdog separately records process group `652090` frozen then absent at 11:57:33.162523, `active_compose_mutation_at_termination=false`, and `creator_quiescence=PROVEN`; project cleanup found and removed no containers. The delegated systemd scope is inactive.

The evaluator runner intentionally sends Docker stderr to `DEVNULL` and reduces any nonzero process exit to `None`, so neither the exit code nor a sanitized subtype survives into the durable campaign error. Docker's retained event provides exit code 2, but the container was destroyed and there is no saved stdout/stderr traceback. No further run was made to reproduce it.

## Minimal follow-up

The saved evidence does not justify changing scoring or retry behavior. A bounded diagnostics improvement is justified: preserve the numeric evaluator process exit code in the typed public-DEV failure and durable sanitized receipt, while continuing to discard stderr and candidate/request contents. Add a deterministic test that simulates a nonzero runner exit, proves the receipt contains only the exit code/category, and verifies cleanup still confirms both container absence and evaluator process-group absence. This change is not implemented here.

This is read-only diagnosis of the saved attempt. No live, private, HOLDOUT, or retry execution occurred.

## Key artifact hashes

| Artifact | SHA-256 |
|---|---|
| Child campaign database | `ada2c5d2ac886fa746c32086a593017caeb7ccf2ebca47b8431e232ab01f6beb` |
| Child Optimization report | `6073d30033f8d326d4f3cf76cab9cdeee0d0636bc6af92fc3aa3a6dd61c405df` |
| Arm result | `e9f099a32177bcb56cde72a05f1eb007ed45c11458840227f2d1122df65a891c` |
| Arm worker result | `ee0007e35fb4871aa49b0b8828347ba3caaeddf87c94d56b4407aa898091dba8` |
| Source runtime descriptor | `dd818edc9c314e1c5ef453763fee2946952219e3b45c8066ea85002a2b99aa8b` |
| Source fixture | `b227b4f99124602ef25a962ee97d15380d0653f9d146f7a4201ec7dfc2889264` |
| Effective arm fixture | `b9e12ea199e29bf6273b0cf2f26eae83e62e2da116cbcfba150ded18806a6320` |
