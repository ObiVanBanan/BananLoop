# BL-043 · CARPS review material and DEV failure semantics · 23 Dec 2026

No benchmark arm, grant, claim, model request, evaluator dispatch, or historical UNKNOWN was repeated in this work.

## Exact Full image review binding

The regular offline pair preflight validates the fixture-bound v2 image comparison, build receipt, and full layer-content audit before it can return READY. It now writes a deterministic `aux_cache_review_material` into its `image_layer_content_audit` section. The material contains the audit SHA-256, path `var/cache/ldconfig/aux-cache`, the changed-field counts (108 records; 24 `ino`, 24 `ctime`, 108 `dev`, and 89 four-byte `struct_padding_hex` differences), all 89 clean/pinned padding byte values keyed by SONAME, and its own canonical SHA-256.

At Full dispatch, the runner verifies that material digest and authority, hashes the exact pair-preflight bytes, and places both digests in the frozen Full campaign goal. Core independently reads and validates the bound comparison/build/audit bytes and includes the same complete 89-record projection in the independent verifier's `public_image_evidence`. The projection is explicitly `operator_generated_local_content_review_not_publisher_authenticated`; no publisher signature or registry provenance is claimed. `review_required_content_difference_count` is still reported from the audit as 1, and the verifier remains the decision-maker.

The local rationale is narrow: the only changed bytes for these 89 records are four-byte alignment fields; parsed SONAME record sets match. The cited Debian glibc 2.36 `elf/cache.c` explains why these alignment bytes are not initialized as fields. That explanation does not establish who built or published either image.

## Task instruction, official score, and public DEV

The pinned task instruction at task source revision `23c0d92e11af1dea821f972b5f0a739060958002` says the objective is mean exact star discrepancy, lower is better; invalid per-cloud returns are evaluated as if no subset were selected, and module import failure receives zero overall. The public DEV evaluator measures the eight public clouds' positive mean exact `d*`; the registered BananLoop adapter negates this once and declares `MAXIMIZE`, so valid DEV scores are non-positive and zero is not the worst result.

The task materials supplied here do not provide the remote grader's executable numeric mapping from “no subset”/“zero overall” credit to raw `validation_score`. That gap is real: treating the phrase “zero overall” as raw DEV score 0 would make an invalid candidate look best, while the official task README describes mean exact discrepancy, not this public DEV transform. This patch does not claim exact numerical parity with the remote grader. For a typed, proven candidate-invalid public case or candidate time-budget expiry, DEV uses the conservative mathematical upper bound `d*=1.0`, then the existing sign transform gives `dev_score=-1.0`; import failure marks every panel cell with the same worst-bound sentinel. Each grade includes an explicit candidate-failure receipt and policy label. Infrastructure failures, image mismatch, startup failure, cleanup uncertainty, malformed trusted-runner output, and other untyped failures still produce no score; UNKNOWN and no-replay rules remain intact.

## Offline checks

`tests/test_autonomous_v01_pair_diagnostic_runner.py` covers generation and digest binding of all 89 records plus tampering refusal. `tests/test_are_carps_metric_contract.py` covers the Full verifier projection, negative worst-case DEV sentinel, proven candidate failure, and unscored infrastructure failure. These run through local pytest only and do not call the remote scorer.
