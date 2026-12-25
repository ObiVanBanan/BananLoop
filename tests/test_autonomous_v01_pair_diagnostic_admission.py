import hashlib
import json
import base64
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import pair_diagnostic_admission as admission
from benchmarks.autonomous_v01 import no_dispatch_reconciliation as reconciliation_contract
from benchmarks.autonomous_v01.runner import canonical_sha
from bananloop.evaluator_fixture import (
    EvaluatorFixtureCaseV1, EvaluatorFixtureTierV1, EvaluatorFixtureV1,
)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(admission, "GLOBAL_LEDGER", tmp_path / "ledger")
    monkeypatch.setattr(admission, "_source", lambda path: None)
    now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
    evaluator_io = io.BytesIO()
    with zipfile.ZipFile(evaluator_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", "# public DEV evaluator\n")
    fixture = EvaluatorFixtureV1(
        evaluator_bundle_base64=base64.b64encode(evaluator_io.getvalue()).decode("ascii"),
        execution_backend_id="public-evaluator", entrypoint=("python", "{evaluator}/evaluate.py"),
        tiers=(EvaluatorFixtureTierV1(tier="dev", cases=(EvaluatorFixtureCaseV1(
            case_id="dev-1", input_base64=base64.b64encode(b"public input").decode("ascii"),
        ),)),),
    )
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    evaluator_sha = hashlib.sha256(evaluator_io.getvalue()).hexdigest()
    manifest = {"schema": admission.MANIFEST_SCHEMA, "task_id": admission.TASK_ID,
                "candidate_source_sha": admission.SOURCE_SHA, "model": "gpt-6-luna", "reasoning": "medium",
                "seconds_per_arm": 3600, "capacity": 1, "stop_on_unknown": True,
                "arms": [{"arm_id": admission.ARM_IDS[0], "system": "codex_direct"},
                         {"arm_id": admission.ARM_IDS[1], "system": "bananloop_full"}],
                "task_sha256": admission.TASK_SHA256, "image": admission.IMAGE, "image_id": admission.IMAGE_ID,
                "fixture_sha256": fixture.content_digest()}
    manifest["manifest_sha256"] = canonical_sha(manifest)
    paths = {name: tmp_path / f"{name}.json" for name in ("manifest", "preflight", "runtime", "evaluator", "grant")}
    parent_root = tmp_path / "parent"
    parent_path = parent_root / "state.json"
    hashes = {"manifest_sha256": write(paths["manifest"], manifest),
              "runtime_descriptor_sha256": write(paths["runtime"], {
                  "task_id": admission.TASK_ID, "task_sha256": admission.TASK_SHA256,
                  "public_dev_image_id": admission.IMAGE_ID, "fixture_sha256": fixture.content_digest(),
                  "fixture_path": str(fixture_path),
              }),
              "evaluator_descriptor_sha256": write(paths["evaluator"], {
                  "task_id": admission.TASK_ID, "tier": "DEV",
                  "fixture_sha256": fixture.content_digest(), "evaluator_sha256": evaluator_sha,
              }),
              "parent_state_sha256": write(parent_path, {"status": "STOPPED_UNKNOWN"})}
    preflight = {"schema": admission.PREFLIGHT_SCHEMA, "status": "READY", "blockers": [], "arm_ids": admission.ARM_IDS,
                "manifest_sha256": hashes["manifest_sha256"], "candidate_source_sha": admission.SOURCE_SHA,
                 "runtime_descriptor_sha256": hashes["runtime_descriptor_sha256"], "evaluator_descriptor_sha256": hashes["evaluator_descriptor_sha256"],
                 "generated_at": now.isoformat(), "live_models_started": False, "evaluator_started": False}
    hashes["preflight_sha256"] = write(paths["preflight"], preflight)
    reconciliation = {
        "schema": "bananloop-autonomous-v01-no-dispatch-reconciliation-v1",
        "status": "NO_EXTERNAL_DISPATCH_PROVEN",
        "manifest_sha256": json.loads(paths["manifest"].read_text())["manifest_sha256"],
        "preflight_file_sha256": hashes["preflight_sha256"],
        "parent_outcome_sha256": reconciliation_contract.PAIR_OUTCOME_SHA256,
        "original_claim_sha256": reconciliation_contract.CLAIM_SHA256,
        "original_unknown_report_sha256": reconciliation_contract.UNKNOWN_REPORT_SHA256,
        "historical_unknown_mutated": False,
    }
    paths["reconciliation"] = tmp_path / "reconciliation.json"
    hashes["reconciliation_sha256"] = write(paths["reconciliation"], reconciliation)
    recovery_claim_path = tmp_path / "ledger" / "carps-reconciled-pair-claim.json"
    recovery_claim = {
        "schema": "bananloop-autonomous-v01-carps-reconciled-pair-claim-v1",
        "reconciliation_sha256": hashes["reconciliation_sha256"],
        "manifest_sha256": reconciliation["manifest_sha256"],
        "authorization_task_id": "task_new", "dispatch_id": "ctx_new",
        "allowed_exploration_attempts": 1, "state": "ONE_USE_RECOVERY_AVAILABLE",
    }
    hashes["recovery_claim_sha256"] = write(recovery_claim_path, recovery_claim)
    roots = {"state": str(tmp_path / "state"), "output": str(tmp_path / "output"), "work": str(tmp_path / "work"),
             "archive": str(tmp_path / "archive"),
             "parent": str(parent_root), "old_supplemental": [str(tmp_path / "old")]}
    grant = {"schema": admission.GRANT_SCHEMA, "approved": True, "authorization_task_id": "task_new",
             "dispatch_id": "ctx_new", "parent_mutation": "PROHIBITED",
             "scope": "CARPS_ONE_DIAGNOSTIC_PAIR", "max_pairs": 1, "max_arms": 2,
             "created_at": "2026-12-19T11:59:00+00:00", "expires_at": "2026-12-19T12:59:00+00:00",
             "roots": roots, **hashes}
    kwargs = dict(grant_path=paths["grant"], expected_grant_sha256=write(paths["grant"], grant),
                  authorization_task_id="task_new", dispatch_id="ctx_new", manifest_path=paths["manifest"],
                  preflight_path=paths["preflight"], runtime_descriptor_path=paths["runtime"],
                  evaluator_descriptor_path=paths["evaluator"], reconciliation_path=paths["reconciliation"],
                  recovery_claim_path=recovery_claim_path, parent_state_path=parent_path,
                  parent_root=parent_root, old_supplemental_roots=[tmp_path / "old"],
                  state_root=tmp_path / "state", output_root=tmp_path / "output", work_root=tmp_path / "work",
                  archive_root=tmp_path / "archive",
                  candidate_checkout=tmp_path / "checkout", now=now)
    return kwargs, paths, grant, manifest, preflight


def test_success_and_global_replay(case):
    kwargs, *_ = case
    assert admission.admit_pair(**kwargs)["status"] == "PAIR_ADMITTED_ONCE"
    assert (kwargs["recovery_claim_path"].parent / "carps-reconciled-pair-claim-consumed.json").is_file()
    with pytest.raises(admission.PairAdmissionError, match="already consumed|replay"):
        admission.admit_pair(**kwargs)


def test_same_consumed_admission_can_resume_only_before_execution_claim(case, monkeypatch):
    kwargs, *_ = case
    from benchmarks.autonomous_v01 import no_dispatch_reconciliation as proof
    monkeypatch.setattr(proof, "_active_processes", lambda: [])
    monkeypatch.setattr(proof, "_active_containers", lambda: [])
    admitted = admission.admit_pair(**kwargs)
    resumed = admission.load_unstarted_consumed_pair(**kwargs)
    assert resumed["status"] == "PAIR_ADMITTED_ONCE"
    assert resumed["claim_path"] == admitted["claim_path"]
    execution_claim = admission.GLOBAL_LEDGER / "carps-pair-execution.json"
    execution_claim.write_text("{}\n")
    with pytest.raises(admission.PairAdmissionError, match="execution has started"):
        admission.load_unstarted_consumed_pair(**kwargs)


def test_preconsumed_recovery_claim_denied(case):
    kwargs, *_ = case
    consumed = kwargs["recovery_claim_path"].with_name("carps-reconciled-pair-claim-consumed.json")
    write(consumed, {"state": "CONSUMED_NO_REPLAY"})
    with pytest.raises(admission.PairAdmissionError, match="already consumed"):
        admission.admit_pair(**kwargs)


@pytest.mark.parametrize("arms", [[], ["direct"], ["direct", "full", "third"], ["wrong", "full"]])
def test_wrong_missing_extra_arms(case, arms):
    kwargs, paths, grant, manifest, preflight = case
    manifest["arms"] = arms
    grant["manifest_sha256"] = write(paths["manifest"], manifest)
    preflight["manifest_sha256"] = grant["manifest_sha256"]
    grant["preflight_sha256"] = write(paths["preflight"], preflight)
    kwargs["expected_grant_sha256"] = write(paths["grant"], grant)
    with pytest.raises(admission.PairAdmissionError, match="two-arm|reconciliation"):
        admission.admit_pair(**kwargs)


def test_stale_preflight(case):
    kwargs, paths, grant, _, preflight = case
    preflight["generated_at"] = "2026-12-19T10:00:00+00:00"
    grant["preflight_sha256"] = write(paths["preflight"], preflight)
    reconciliation = json.loads(paths["reconciliation"].read_text())
    reconciliation["preflight_file_sha256"] = grant["preflight_sha256"]
    grant["reconciliation_sha256"] = write(paths["reconciliation"], reconciliation)
    recovery_claim = json.loads(kwargs["recovery_claim_path"].read_text())
    recovery_claim["reconciliation_sha256"] = grant["reconciliation_sha256"]
    grant["recovery_claim_sha256"] = write(kwargs["recovery_claim_path"], recovery_claim)
    kwargs["expected_grant_sha256"] = write(paths["grant"], grant)
    with pytest.raises(admission.PairAdmissionError, match="stale"):
        admission.admit_pair(**kwargs)


def test_changed_runtime_pin(case):
    kwargs, paths, *_ = case
    write(paths["runtime"], {"bad": True})
    with pytest.raises(admission.PairAdmissionError, match="bytes"):
        admission.admit_pair(**kwargs)


def test_evaluator_fixture_bytes_must_match_pinned_public_dev_descriptor(case):
    kwargs, paths, *_ = case
    runtime = json.loads(paths["runtime"].read_text())
    Path(runtime["fixture_path"]).write_text("{}\n", encoding="utf-8")
    with pytest.raises(admission.PairAdmissionError, match="fixture"):
        admission.admit_pair(**kwargs)


def test_parent_reset_denied(case):
    kwargs, paths, grant, *_ = case
    grant["parent_state_sha256"] = write(kwargs["parent_state_path"], {"status": "READY"})
    kwargs["expected_grant_sha256"] = write(paths["grant"], grant)
    with pytest.raises(admission.PairAdmissionError, match="UNKNOWN"):
        admission.admit_pair(**kwargs)


def test_overlap_denied(case):
    kwargs, *_ = case
    kwargs["state_root"] = kwargs["parent_root"] / "new"
    with pytest.raises(admission.PairAdmissionError, match="overlap"):
        admission.admit_pair(**kwargs)


def test_malformed_grant(case):
    kwargs, paths, *_ = case
    paths["grant"].write_text("[]")
    with pytest.raises(admission.PairAdmissionError):
        admission.admit_pair(**kwargs)


def test_symlink_ancestor_denied(case, tmp_path):
    kwargs, *_ = case
    (tmp_path / "link").symlink_to(tmp_path / "parent", target_is_directory=True)
    kwargs["state_root"] = tmp_path / "link" / "new"
    with pytest.raises(admission.PairAdmissionError, match="symlink"):
        admission.admit_pair(**kwargs)


def fresh_case(case, tmp_path, monkeypatch):
    kwargs, paths, _old_grant, manifest, preflight = case
    now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
    # Explicitly exercise the independent campaign ledger, not the legacy
    # consumed recovery claim used by the prior STOPPED_UNKNOWN operation.
    parent_root = tmp_path / "parent-v2"
    parent_path = parent_root / "state.json"
    parent_root.mkdir()
    parent_hash = write(parent_path, {"status": "STOPPED_UNKNOWN"})
    roots = {"state": str(tmp_path / "state-v2"), "output": str(tmp_path / "output-v2"),
             "work": str(tmp_path / "work-v2"), "archive": str(tmp_path / "archive-v2"),
             "parent": str(parent_root), "old_supplemental": [str(tmp_path / "old-v2")]}
    # Fresh dispatch identity cannot collide with historical or old test IDs.
    task_id, dispatch_id = "task_aacd70ba79d1", "ctx_0abbce3f9f22"
    checkout = (tmp_path / "checkout").resolve(strict=False)
    from benchmarks.autonomous_v01 import daily_budget
    daily_path = tmp_path / "daily-budget.sqlite3"
    monkeypatch.setattr(daily_budget, "resolve_daily_ledger_path", lambda: daily_path)
    manifest = json.loads(paths["manifest"].read_text())
    manifest["profile_id"] = admission.PROFILE_600
    manifest["seconds_per_arm"] = 600
    manifest["manifest_sha256"] = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    write(paths["manifest"], manifest)
    preflight = json.loads(paths["preflight"].read_text())
    preflight["manifest_sha256"] = hashlib.sha256(paths["manifest"].read_bytes()).hexdigest()
    preflight["profile_id"] = admission.PROFILE_600
    preflight["seconds_per_arm"] = 600
    daily = daily_budget.DailyBudgetLedger(daily_path, clock=lambda: now.timestamp())
    prep_charge = daily.charge(f"preflight:{preflight['manifest_sha256']}", 1, category="preparation")
    daily.close()
    preflight["daily_budget_preflight"] = {"ledger_path": str(daily_path),
        "preparation_seconds": 1, "preparation_charge": prep_charge,
        "pair_reservation_seconds": 1980, "scoring_reserve_seconds": 720, "cleanup_reserve_seconds": 60}
    preflight["exploration_python_preflight"] = {
        "status": "READY_NO_DISPATCH",
        "python_binary": str(checkout / ".venv/bin/python"),
        "python_prefix": str(checkout / ".venv"),
        "pydantic_version": "test-version",
        "pinned_cli_path": str(checkout / "src/bananloop/cli.py"),
    }
    write(paths["preflight"], preflight)
    pair_id = f"{task_id}:{dispatch_id}:{hashlib.sha256(paths['manifest'].read_bytes()).hexdigest()}"
    grant = {"schema": admission.FRESH_GRANT_SCHEMA, "approved": True,
             "authorization_basis": "explicit-user-task", "authorization_task_id": task_id,
             "dispatch_id": dispatch_id, "scope": "CARPS_ONE_DIAGNOSTIC_PAIR",
             "max_pairs": 1, "max_arms": 2, "parent_mutation": "PROHIBITED",
             "profile_id": admission.PROFILE_600, "pair_id": pair_id,
             "created_at": now.isoformat(), "expires_at": "2026-12-19T12:30:00+00:00",
             "roots": roots,
             "manifest_sha256": hashlib.sha256(paths["manifest"].read_bytes()).hexdigest(),
             "preflight_sha256": hashlib.sha256(paths["preflight"].read_bytes()).hexdigest(),
             "runtime_descriptor_sha256": hashlib.sha256(paths["runtime"].read_bytes()).hexdigest(),
             "evaluator_descriptor_sha256": hashlib.sha256(paths["evaluator"].read_bytes()).hexdigest(),
             "parent_state_sha256": parent_hash}
    kwargs = {"grant_path": paths["grant"], "expected_grant_sha256": write(paths["grant"], grant),
              "authorization_task_id": task_id, "dispatch_id": dispatch_id,
              "manifest_path": paths["manifest"], "preflight_path": paths["preflight"],
              "runtime_descriptor_path": paths["runtime"], "evaluator_descriptor_path": paths["evaluator"],
              "parent_state_path": parent_path, "parent_root": parent_root,
              "old_supplemental_roots": [tmp_path / "old-v2"],
              "state_root": tmp_path / "state-v2", "output_root": tmp_path / "output-v2",
              "work_root": tmp_path / "work-v2", "archive_root": tmp_path / "archive-v2",
              "candidate_checkout": checkout, "now": now}
    from benchmarks.autonomous_v01 import no_dispatch_reconciliation as active_check
    monkeypatch.setattr(active_check, "_active_processes", lambda: [])
    monkeypatch.setattr(active_check, "_active_containers", lambda: [])
    monkeypatch.setattr(admission, "_source_exact", lambda *_args: None)
    return kwargs


def test_fresh_campaign_admission_is_independent_and_one_use(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    admitted = admission.admit_fresh_pair(**kwargs)
    assert admitted["status"] == "PAIR_ADMITTED_ONCE"
    assert Path(admitted["claim_path"]).is_file()
    assert not (admission.GLOBAL_LEDGER / "carps-reconciled-pair-claim-consumed.json").exists()
    with pytest.raises(admission.PairAdmissionError, match="daily pair reservation already exists"):
        admission.admit_fresh_pair(**kwargs)


def test_fresh_campaign_stops_when_daily_limit_cannot_cover_pair_and_cleanup(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    from benchmarks.autonomous_v01 import daily_budget
    path = daily_budget.resolve_daily_ledger_path()
    ledger = daily_budget.DailyBudgetLedger(path, clock=lambda: kwargs["now"].timestamp())
    ledger.charge("prior-work", 3420, category="other")
    ledger.close()
    with pytest.raises(admission.PairAdmissionError, match="insufficient daily budget including cleanup reserve"):
        admission.admit_fresh_pair(**kwargs)


def test_fresh_campaign_rejects_mixed_profile_grant(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    grant = json.loads(kwargs["grant_path"].read_text())
    grant["profile_id"] = admission.PROFILE_3600
    kwargs["expected_grant_sha256"] = write(kwargs["grant_path"], grant)
    with pytest.raises(admission.PairAdmissionError, match="same 600-second profile"):
        admission.admit_fresh_pair(**kwargs)


def test_fresh_campaign_rejects_candidate_checkout_inside_protected_parent(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    checkout = (kwargs["parent_root"] / "candidate-checkout").resolve(strict=False)
    kwargs["candidate_checkout"] = checkout
    preflight_path = kwargs["preflight_path"]
    preflight = json.loads(preflight_path.read_text())
    preflight["exploration_python_preflight"].update({
        "python_binary": str(checkout / ".venv/bin/python"),
        "python_prefix": str(checkout / ".venv"),
        "pinned_cli_path": str(checkout / "src/bananloop/cli.py"),
    })
    write(preflight_path, preflight)
    grant_path = kwargs["grant_path"]
    grant = json.loads(grant_path.read_text())
    grant["preflight_sha256"] = hashlib.sha256(preflight_path.read_bytes()).hexdigest()
    kwargs["expected_grant_sha256"] = write(grant_path, grant)

    with pytest.raises(admission.PairAdmissionError, match="overlap protected"):
        admission.admit_fresh_pair(**kwargs)


def test_fresh_campaign_rejects_replayed_dispatch(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    kwargs["dispatch_id"] = "ctx_4804adba327a"
    with pytest.raises(admission.PairAdmissionError, match="invalid"):
        admission.admit_fresh_pair(**kwargs)


def test_fresh_campaign_requires_frozen_unknown_parent(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    parent_path = kwargs["parent_state_path"]
    parent_path.write_text('{"status":"READY"}')
    with pytest.raises(admission.PairAdmissionError, match="bindings"):
        admission.admit_fresh_pair(**kwargs)


def test_fresh_campaign_rejects_pair_preflight_for_foreign_cli_checkout(case, tmp_path, monkeypatch):
    kwargs = fresh_case(case, tmp_path, monkeypatch)
    preflight_path = kwargs["preflight_path"]
    preflight = json.loads(preflight_path.read_text())
    preflight["exploration_python_preflight"]["pinned_cli_path"] = str(
        tmp_path / "prior-checkout/src/bananloop/cli.py")
    write(preflight_path, preflight)
    grant_path = kwargs["grant_path"]
    grant = json.loads(grant_path.read_text())
    grant["preflight_sha256"] = hashlib.sha256(preflight_path.read_bytes()).hexdigest()
    kwargs["expected_grant_sha256"] = write(grant_path, grant)

    with pytest.raises(admission.PairAdmissionError, match="preflight is blocked or mismatched"):
        admission.admit_fresh_pair(**kwargs)
