# Selector-mode native replacement experiment

This directory records the BL-006 two-run reproducibility selector experiment on a frozen public mini-matcher DEV fixture using native Linux/Bubblewrap. It compares BananLoop's LLM portfolio selector against its deterministic selector under the owner's approved non-historical replacement path. It is not the independent, broader Issue #64 ordinary-Codex-vs-BananLoop release benchmark. See the [permanent report](../../docs/reviews/bl006-native-mini-matcher-selector-replacement-20261208.md) for frozen inputs, per-pair results, call accounting, model-usage unknowns, exact commands, and remaining limits.

The live native receipt tree, extracted source tree, and generated `source-59056c8.tar` are local-only and ignored. The source archive is byte-for-byte reproducible from the reachable source commit using `git archive`. Safe, log-free receipt copies are under `published-evidence/`; they include trial and admission JSON, campaign report summaries, run receipts, the wrapper invocation ledger, and digests. Raw logs, trial SQLite databases, copied trial repositories, and virtual environments are not part of this directory's commits.

Run the evidence checker with standard Python, without authentication or inference:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=benchmarks/selector_ab_v3 \
  python3 benchmarks/selector_ab_v3/verify_published_evidence.py
```

Reconstructing the pinned source tree does not run campaigns:

```bash
git archive --format=tar \
  --output benchmarks/selector_ab_v3/source-59056c8.tar \
  59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca
mkdir -p benchmarks/selector_ab_v3/runtime-source-59056c8
tar -xf benchmarks/selector_ab_v3/source-59056c8.tar \
  -C benchmarks/selector_ab_v3/runtime-source-59056c8
printf '%s\n' 59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca \
  > benchmarks/selector_ab_v3/runtime-source-59056c8/.source_sha
```

`native_runner.py` invokes the frozen live experiment. Do not rerun it without new authorization and a freshly reviewed manifest, because it makes actual Codex calls.
