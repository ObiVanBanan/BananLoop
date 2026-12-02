# BL-044 · SOPCC public attestation and diagnostic panel scope · 29.11.2026

**Checkout/source SHA:** `a21be33ad564210c8e71d2420d87a0b86000dc01` (unchanged).  
**Attestation:** `benchmarks/autoresearchexam/public-evaluator-attestations/sopcc-online-chance-constrained-policy.json`, SHA-256 `21a69173f03554f33de51a27093969e36cc484346996b8bde6b91eb2062798aa`.  
**Evidence:** [`evidence/bl044-sopcc-public-attestation-scope-20261129.json`](evidence/bl044-sopcc-public-attestation-scope-20261129.json).

## Findings

A task-specific public evaluator attestation is already checked in. It is bound to AutoResearchExam source revision `23c0d92e11af1dea821f972b5f0a739060958002`, SOPCC v1.1.0, and the exact public instruction digest. It pins the official benchmark README, SOPCC instruction, and official Terminus README by immutable GitHub URL, commit, and source-byte SHA-256. The source hashes were checked against the local clone at the pinned AutoResearchExam commit and against the attested official source records. The attestation states the limit of its claim: public-validation trust boundary only, with no cryptographic proof of server implementation or split enforcement.

The public SOPCC task contract says local DEV uses four public draws of 50 instances each, generated from public seeds; the graded/validation panel is separate (48 instances with 32 episodes each). The preserved baseline smoke and the rejected campaign used one DEV draw, one instance, and four episodes. That is a valid diagnostic smoke of the public runner/episode plumbing under the documented public DEV contract, but is too small to support representativeness, generalization, a benchmark score, or any external-VALIDATION claim. A broader lawful **public DEV** panel exists: the complete four-draw/50-instance public DEV set. Its availability does not make it external validation and does not authorize access to the sealed panel.

The task card asks for offline/DEV preparation and a controlled cycle; it does not require a claim of external validation. A narrowly described public DEV diagnostic cycle is therefore consistent with the card's scope, without changing evaluator or verifier rules. However, the preserved SOPCC protocol was rejected before any pivot, Optimization, or evaluation. That campaign's trusted public review evidence list was empty; the existing task-specific attestation was not staged into it. Offline staging now succeeds through `_stage_protocol_review_attestation` and preserves the exact attestation digest, but no new verifier decision was requested. Consequently, the previous REJECT remains in force for its frozen protocol, and acceptance of a new protocol scoped explicitly as diagnostic smoke is **BLOCKED pending an ordinary verifier decision**. No approval is inferred from provenance alone.

No scorer, fixture, or verifier behavior was changed. No live request, evaluator call, or validation submission occurred. During an earlier broad hash listing, two closed panel files were unintentionally read to compute hashes; their contents were not displayed or otherwise inspected, and no data or derivatives from them were used in inference, tests, or campaigns. This session therefore makes no blind-independence claim. The full public DEV panel was identified from public task documentation; it was not run during this step.

## Reproducible offline check

```sh
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python - <<'PY'
import hashlib, json, tempfile
from pathlib import Path
from bananloop.v2_campaign_cli import _stage_protocol_review_attestation
repo=Path.cwd().resolve()
att=repo/'benchmarks/autoresearchexam/public-evaluator-attestations/sopcc-online-chance-constrained-policy.json'
payload=json.loads(att.read_text())
assert payload['scope']['task_id']=='sopcc-online-chance-constrained-policy'
assert payload['scope']['task_source_revision']=='23c0d92e11af1dea821f972b5f0a739060958002'
with tempfile.TemporaryDirectory() as td:
    digests=_stage_protocol_review_attestation(repo=repo,state_root=Path(td)/'state',spec_hash='a'*64,requested_path=str(att.relative_to(repo)))
    assert digests==(hashlib.sha256(att.read_bytes()).hexdigest(),)
    assert (Path(td)/'state'/'rpdi05'/'published'/digests[0]).read_bytes()==att.read_bytes()
    print(digests[0])
PY
PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m pytest -o addopts='' -q tests/test_v2_campaign_cli.py::test_protocol_review_attestation_is_pinned_and_reused_from_campaign_state tests/test_v2_campaign_cli.py::test_v2_explore_stages_owner_attestation_before_no_model_preflight
```

Result: `PASS_OFFLINE_STAGED`, digest `21a69173f03554f33de51a27093969e36cc484346996b8bde6b91eb2062798aa`; **2 passed in 0.22s**. This verifies staging/integrity wiring, not verifier approval.
