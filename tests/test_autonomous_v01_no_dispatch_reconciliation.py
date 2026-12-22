from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from benchmarks.autonomous_v01 import no_dispatch_reconciliation as reconciliation
from benchmarks.autonomous_v01.runner import canonical_sha


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / "prior-run"
    arm = root / "arms/full-exploration"
    claim = {"schema": "bananloop-single-full-exploration-claim-v1",
             "state": "CONSUMED_BEFORE_PROVIDER_DISPATCH_NO_REPLAY",
             "task_id": reconciliation.TASK_ID}
    report = {"status": "UNKNOWN", "usage": "UNKNOWN", "automatic_replay": False,
              "reason": "exploration result missing after dispatch",
              "worker": {"status": "FAILED", "returncode": 1,
                         "process_group_absent": True, "creator_quiescence": "PROVEN",
                         "active_compose_mutation_at_termination": False}}
    command = {"command": ["/usr/bin/python3", "-m", "bananloop.cli", "v2", "explore"]}
    stderr = ("Traceback (most recent call last):\n"
              "  File '/candidate/src/bananloop/cli.py'\n"
              "  File '/candidate/src/bananloop/application.py'\n"
              "  File '/candidate/src/bananloop/contracts.py', line 11, in <module>\n"
              "    from pydantic import (...)\nModuleNotFoundError: No module named 'pydantic'\n")
    artifacts = {}
    for name, value in (("exploration-dispatch-claim.json", claim),
                        ("exploration-report.json", report),
                        ("exploration-command.json", command)):
        artifacts[name] = {"sha256": _write(arm / name, value)}
    (arm / "arm-worker.stderr").write_text(stderr, encoding="utf-8")
    artifacts["arm-worker.stderr"] = {"sha256": hashlib.sha256(stderr.encode()).hexdigest()}
    (arm / "arm-worker.stdout").write_bytes(b"")
    artifacts["arm-worker.stdout"] = {"sha256": hashlib.sha256(b"").hexdigest()}

    runtime_sha, evaluator_sha = "a" * 64, "b" * 64
    manifest = {"schema": reconciliation.MANIFEST_SCHEMA,
                "task_id": reconciliation.TASK_ID,
                "candidate_source_sha": reconciliation.SOURCE_SHA,
                "model": "gpt-6-luna", "reasoning": "medium",
                "seconds_per_arm": 3600, "capacity": 1, "stop_on_unknown": True,
                "task_sha256": reconciliation.TASK_SHA256,
                "image": reconciliation.IMAGE, "image_id": reconciliation.IMAGE_ID,
                "fixture_sha256": reconciliation.FIXTURE_SHA256,
                "runtime_descriptor_sha256": runtime_sha,
                "evaluator_descriptor_sha256": evaluator_sha,
                "arms": [{"arm_id": f"{reconciliation.TASK_ID}--codex_direct", "system": "codex_direct"},
                         {"arm_id": f"{reconciliation.TASK_ID}--bananloop_full", "system": "bananloop_full"}]}
    manifest["manifest_sha256"] = canonical_sha(manifest)
    manifest_path = root / "pair-manifest.json"
    manifest_file_sha = _write(manifest_path, manifest)
    generated_at = datetime(2026, 12, 19, 18, 30, tzinfo=timezone.utc)
    preflight = {"schema": reconciliation.PREFLIGHT_SCHEMA, "status": "READY", "blockers": [],
                 "manifest_sha256": manifest_file_sha,
                 "candidate_source_sha": reconciliation.SOURCE_SHA,
                 "runtime_descriptor_sha256": runtime_sha,
                 "evaluator_descriptor_sha256": evaluator_sha,
                 "generated_at": generated_at.isoformat(),
                 "live_models_started": False, "evaluator_started": False}
    preflight_path = root / "pair-preflight.json"
    preflight_sha = _write(preflight_path, preflight)
    outcome = {"run_root": str(root), "source_sha": reconciliation.SOURCE_SHA,
               "artifacts": artifacts}
    outcome_path = root / "pair-outcome.json"
    outcome_sha = _write(outcome_path, outcome)
    monkeypatch.setattr(reconciliation, "PAIR_OUTCOME_SHA256", outcome_sha)
    monkeypatch.setattr(reconciliation, "CLAIM_SHA256", artifacts["exploration-dispatch-claim.json"]["sha256"])
    monkeypatch.setattr(reconciliation, "UNKNOWN_REPORT_SHA256", artifacts["exploration-report.json"]["sha256"])
    monkeypatch.setattr(reconciliation, "COMMAND_SHA256", artifacts["exploration-command.json"]["sha256"])
    monkeypatch.setattr(reconciliation, "STDERR_SHA256", artifacts["arm-worker.stderr"]["sha256"])
    now = datetime(2026, 12, 19, 18, 31, tzinfo=timezone.utc)
    kwargs = {"evidence_root": root, "pair_outcome_path": outcome_path,
              "manifest_path": manifest_path, "preflight_path": preflight_path,
              "next_state_root": tmp_path / "fresh-state",
              "next_output_root": tmp_path / "fresh-output",
              "next_work_root": tmp_path / "fresh-work",
              "recovery_receipt_path": root / "evidence/no-dispatch-reconciliation.json",
              "claim_ledger_root": tmp_path / "global-ledger",
              "authorization_task_id": "task_5398dbe04785",
              "dispatch_id": "ctx_82e22fbeeb38", "now": now,
              "process_probe": lambda: [], "container_probe": lambda: []}
    return kwargs, artifacts, root, outcome_path, manifest_path, preflight_path


def test_reconciliation_adds_new_one_use_claim_without_mutating_unknown(case):
    kwargs, artifacts, root, outcome_path, *_ = case
    before = {name: (root / "arms/full-exploration" / name).read_bytes()
              for name in artifacts}
    result = reconciliation.reconcile_no_dispatch(**kwargs)
    assert result["status"] == "RECONCILED_NO_DISPATCH_ONE_USE_AVAILABLE"
    receipt = json.loads((root / "evidence/no-dispatch-reconciliation.json").read_text())
    claim = json.loads((kwargs["claim_ledger_root"] / "carps-reconciled-pair-claim.json").read_text())
    assert receipt["status"] == "NO_EXTERNAL_DISPATCH_PROVEN"
    assert receipt["historical_unknown_mutated"] is False
    assert claim["allowed_exploration_attempts"] == 1
    assert claim["manifest_sha256"] == receipt["manifest_sha256"]
    assert outcome_path.read_bytes()
    assert before == {name: (root / "arms/full-exploration" / name).read_bytes()
                      for name in artifacts}
    with pytest.raises(reconciliation.ReconciliationError, match="already consumed"):
        reconciliation.reconcile_no_dispatch(**kwargs)


@pytest.mark.parametrize("mutation", ["unknown", "usage", "stderr", "stdout", "claim", "command"])
def test_ambiguous_or_different_failure_cannot_be_reconciled(case, mutation):
    kwargs, artifacts, root, *_ = case
    arm = root / "arms/full-exploration"
    if mutation == "unknown":
        data = json.loads((arm / "exploration-report.json").read_text())
        data["status"] = "COMPLETED"
        _write(arm / "exploration-report.json", data)
    elif mutation == "usage":
        data = json.loads((arm / "exploration-report.json").read_text())
        data["usage"] = {"tokens": 0}
        _write(arm / "exploration-report.json", data)
    elif mutation == "stderr":
        (arm / "arm-worker.stderr").write_text("network timeout", encoding="utf-8")
    elif mutation == "stdout":
        (arm / "arm-worker.stdout").write_text("provider response", encoding="utf-8")
    elif mutation == "claim":
        data = json.loads((arm / "exploration-dispatch-claim.json").read_text())
        data["state"] = "NOT_CONSUMED"
        _write(arm / "exploration-dispatch-claim.json", data)
    else:
        data = json.loads((arm / "exploration-command.json").read_text())
        data["command"][1] = "-c"
        _write(arm / "exploration-command.json", data)
    with pytest.raises(reconciliation.ReconciliationError):
        reconciliation.reconcile_no_dispatch(**kwargs)
    assert not kwargs["claim_ledger_root"].exists()


@pytest.mark.parametrize("probe", ["process", "container"])
def test_active_work_blocks_reconciliation_before_claim(case, probe):
    kwargs, *_ = case
    if probe == "process":
        kwargs["process_probe"] = lambda: ["codex exec active"]
    else:
        kwargs["container_probe"] = lambda: ["bananloop active"]
    with pytest.raises(reconciliation.ReconciliationError, match="active benchmark"):
        reconciliation.reconcile_no_dispatch(**kwargs)
    assert not kwargs["claim_ledger_root"].exists()


@pytest.mark.parametrize("mutation", ["stale_preflight", "bad_dispatch", "ledger", "overlap"])
def test_invalid_scope_or_state_cannot_issue_reconciliation_claim(case, mutation):
    kwargs, _, root, _, _, preflight_path = case
    if mutation == "stale_preflight":
        data = json.loads(preflight_path.read_text())
        data["generated_at"] = "2026-12-19T16:00:00+00:00"
        _write(preflight_path, data)
    elif mutation == "bad_dispatch":
        kwargs["dispatch_id"] = "ctx_old"
    elif mutation == "ledger":
        (root / "state/arbitrary-provider-ledger.json").parent.mkdir(parents=True, exist_ok=True)
        (root / "state/arbitrary-provider-ledger.json").write_text("{}")
    else:
        kwargs["next_state_root"] = root / "new-state"
    with pytest.raises(reconciliation.ReconciliationError):
        reconciliation.reconcile_no_dispatch(**kwargs)
    assert not kwargs["claim_ledger_root"].exists()
