# BL-043 fresh 600-second pair profile integration — 2026-12-23

## Scope and implementation

Added the explicitly named `BL-043-12x2-600s-v1` profile to the independent pair diagnostic admission and runner path. A pair manifest freezes its profile and seconds-per-arm; each arm receives a fresh 600-second deadline. The existing 3600-second profile remains the default legacy path, and the runner rejects a profile disagreement among the manifest, preflight, grant, admission claim, or CLI selection.

Fresh 600-second admission requires a signed grant naming that exact profile and stable pair identity. It atomically reserves 1,200 arm seconds plus a 60-second cleanup reserve in the durable daily SQLite ledger before dispatch, verifies the reservation again at launch, and refuses duplicate reservations. Preparation, each arm, scoring, and cleanup overage are accounted with stable operation IDs; the cleanup reserve is not charged twice. Preflight checks that the reservation can fit under the 5,400-second daily ceiling. The ledger path must be outside run roots and protected roots.

## Verification

Offline tests cover the daily ledger, short-profile run deadlines and accounting, fresh admission, insufficient remaining daily budget, duplicate reservation, and mixed-profile grants. The implementation uses no live dispatch and does not alter the 24-arm series runner, historical UNKNOWN states, grants, or verifier outcomes.

## Current gate

The profile integration does not make the pair runnable. CARPS pair preflight still blocks because the independent pinned-versus-clean-build layer audit reports three unresolved effective-file content differences and lacks a verified Docker-save-to-DiffID binding. No grant was consumed and no evaluator or model was started.

## Reproduction

Run the focused offline suite from the repository root:

```sh
.venv/bin/python -m pytest -q tests/test_autonomous_v01_daily_budget.py tests/test_autonomous_v01_pair_diagnostic_admission.py tests/test_autonomous_v01_pair_diagnostic_runner.py tests/test_are_image_layer_audit.py tests/test_carps_harbor_public_scorer_e2e.py tests/test_are_carps_metric_contract.py
```
