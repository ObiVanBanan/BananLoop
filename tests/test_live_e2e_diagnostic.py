"""Offline unit checks for the diagnostic reader only, not live qualification."""
import json
import sqlite3
import hashlib
import pytest

pytestmark = pytest.mark.usefixtures("offline_artifact_inventory")

from benchmarks.autonomous_v01.live_e2e import diagnose, read_db


def test_empty_archive_is_not_live_pass(tmp_path):
    result = diagnose(tmp_path)
    assert result["worker_status"] == "MISSING_OUTPUT"
    assert result["scenario_results"]["full"] == "NOT_PASSED"
    assert result["scenario_results"]["deadline"] == "NOT_PASSED"
    assert result["scenario_results"]["multi"] == "NOT_PASSED"
    assert result["scenario_results"]["verifier"] == "NOT_OBSERVED"


def test_read_db_reports_real_state_shape_without_mutation(tmp_path):
    db_path = tmp_path / "registry.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
        CREATE TABLE worker_jobs(job_id, campaign_id, action_id, resource, state, updated_at);
        CREATE TABLE worker_events(event_id INTEGER PRIMARY KEY, job_id, event_type, payload_json);
        CREATE TABLE team_role_call_jobs(job_id, role_id);
        """)
        db.execute("INSERT INTO worker_jobs VALUES(?,?,?,?,?,?)",
                   ("integration-1", "c-1", "a-1", "agent_calls", "UNKNOWN", "now"))
        db.execute("INSERT INTO team_role_call_jobs VALUES(?,?)",
                   ("integration-1", "integration_verifier"))
        db.execute("INSERT INTO worker_events VALUES(?,?,?,?)",
                   (1, "integration-1", "JOB_UNKNOWN",
                    json.dumps({"failure_stage": "provider call", "raw_prompt": "private"})))
    original = db_path.read_bytes()
    result = read_db(db_path)
    assert result["read_errors"] == []
    assert result["jobs"][0]["role_id"] == "integration_verifier"
    assert result["jobs"][0]["diagnostics"] == {"failure_stage": "provider call"}
    assert db_path.read_bytes() == original
    report = diagnose(tmp_path, state=tmp_path)
    assert report["scenario_results"]["verifier"] == "OBSERVED_REVIEW_REQUIRED"
    assert report["scenario_results"]["full"] == "NOT_PASSED"



def test_diagnostics_ignore_candidate_snapshot_databases(tmp_path):
    state = tmp_path / "state"
    campaign = state / "arm" / "campaigns" / "c-1"
    snapshot = campaign / "s" / "c-1" / "abc" / "benchmarks" / "other"
    snapshot.mkdir(parents=True)
    for folder in (campaign, snapshot):
        with sqlite3.connect(folder / "campaign.sqlite3") as db:
            db.execute("CREATE TABLE events(seq, event_type, payload_json)")
            db.execute("INSERT INTO events VALUES(1, 'V2_PROVIDER_CALL', ?)", (
                json.dumps({"role_id": "optimizer", "request_id": str(folder),
                            "status": "COMPLETED", "dispatched": True}),))
    report = diagnose(tmp_path)
    assert len(report["database_evidence"]) == 1
    assert report["role_completed_request_counts"]["optimizer"] == 1


def test_failed_comparison_does_not_make_full_run_pass(tmp_path):
    child = "c-1"
    arm = tmp_path / "arm"
    arm.mkdir()
    (arm / "result.json").write_text(json.dumps({"result": {
        "status": "OPTIMIZATION_FAILED", "child_campaign_id": child,
        "usage_unknown": True,
    }}))
    reports = tmp_path / "state" / "campaigns" / child / "reports"
    reports.mkdir(parents=True)
    with sqlite3.connect(reports.parent / "campaign.sqlite3"):
        pass
    (reports / "v2-optimization-cli-c-1.json").write_text(json.dumps({
        "campaign_id": child, "status": "RUN_FAILED",
        "baseline_candidate_delta": {"status": "VERIFIED", "tier": "dev",
                                     "source": "DURABLE_PRE_FAILURE_CHAMPION",
                                     "campaign_completed": False},
    }))
    result = diagnose(tmp_path)
    assert result["checks"]["dev_comparison_verified"] is True
    assert result["checks"]["worker_completed"] is False
    assert result["scenario_results"]["full"] == "NOT_PASSED"


def test_normal_launcher_exit_is_distinct_from_deadline_campaign_completion(tmp_path):
    arm = tmp_path / "arm"
    arm.mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps({}))
    (tmp_path / "selection.json").write_text(json.dumps({}))
    (arm / "result.json").write_text(json.dumps({
        "worker": {"status": "COMPLETED", "returncode": 0,
                   "creator_quiescence": "PROVEN"},
        "result": {"status": "DEADLINE_FINALIZED", "usage_unknown": False},
        "cleanup_status": "CLEANED",
    }))

    report = diagnose(tmp_path)

    assert report["launcher_process"]["completed_normally"] is True
    assert report["worker_status"] == "DEADLINE_FINALIZED"
    assert report["checks"]["worker_completed"] is False
    assert report["scenario_results"]["full"] == "NOT_PASSED"


def _produced_deadline(tmp_path, monkeypatch):
    from tests.test_autonomous_v01_full_arm_launch import _launch_synthetic_deadline

    record, arm, checkout, baseline, champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="cooperative",
    )
    return record, arm, checkout, baseline, champion


def _produced_deadline_with_sidecar(tmp_path, monkeypatch):
    from tests.test_autonomous_v01_full_arm_launch import _launch_synthetic_deadline

    record, arm, checkout, baseline, champion = _launch_synthetic_deadline(
        tmp_path, monkeypatch, mode="cooperative", extra_output_file=True,
    )
    return record, arm, checkout, baseline, champion


def test_deadline_diagnosis_proves_producer_git_checkout_and_archive(tmp_path, monkeypatch):
    record, _arm, _checkout, _baseline, champion = _produced_deadline(tmp_path, monkeypatch)
    report = diagnose(tmp_path)
    assert record["result"]["selected_snapshot_id"] == champion
    assert report["deadline_checks"]["selected_best_verified"] is True, (
        report["selected_snapshot_provenance"]
    )
    assert report["deadline_checks"]["launcher_deadline_finalized"] is True
    assert report["selected_snapshot_provenance"]["status"] == "PROVEN", (
        report["selected_snapshot_provenance"]
    )
    assert report["selected_snapshot_provenance"]["materialized_head"] == champion


def test_deadline_diagnosis_allows_complete_multifile_git_output(tmp_path, monkeypatch):
    _record, arm, _checkout, _baseline, _champion = _produced_deadline_with_sidecar(
        tmp_path, monkeypatch,
    )
    report = diagnose(tmp_path)
    assert report["selected_snapshot_provenance"]["status"] == "PROVEN", (
        report["selected_snapshot_provenance"]
    )
    assert set(report["selected_snapshot_provenance"]["archive_files"]) == {
        "answer.py", "nested/helper.py",
    }
    assert (arm / "final-artifacts" / "nested" / "helper.py").read_text() == (
        "def helper(): return 1\n"
    )


@pytest.mark.parametrize("tamper", [
    "missing_path", "wrong_head", "archive_mismatch", "extra_nested", "symlink",
    "missing_archive_file", "duplicate_archive_record",
])
def test_deadline_diagnosis_fails_closed_on_broken_snapshot_provenance(
        tmp_path, monkeypatch, tamper):
    record, arm, _checkout, baseline, _champion = _produced_deadline(tmp_path, monkeypatch)
    recovered = arm / "recovered-project"
    archive = arm / "final-artifacts" / "answer.py"
    if tamper == "missing_path":
        import shutil
        shutil.rmtree(recovered)
    elif tamper == "wrong_head":
        import subprocess
        subprocess.run(["git", "-C", str(recovered), "checkout", "--detach", baseline],
                       check=True, capture_output=True)
    elif tamper == "extra_nested":
        (arm / "final-artifacts" / "nested").mkdir()
        (arm / "final-artifacts" / "nested" / "unlisted.txt").write_text("not in Git\n")
    elif tamper == "symlink":
        (arm / "final-artifacts" / "linked.txt").symlink_to(tmp_path / "outside.txt")
    elif tamper == "missing_archive_file":
        archive.chmod(0o600)
        archive.unlink()
    elif tamper == "duplicate_archive_record":
        record["result"]["final_artifact"]["files"].append(
            dict(record["result"]["final_artifact"]["files"][0])
        )
        (arm / "result.json").write_text(json.dumps(record))
    else:
        payload = b"forged archive bytes\n"
        archive.chmod(0o600)
        archive.write_bytes(payload)
        record["result"]["final_artifact"]["files"][0]["sha256"] = hashlib.sha256(payload).hexdigest()
        (arm / "result.json").write_text(json.dumps(record))

    report = diagnose(tmp_path)
    assert report["deadline_checks"]["selected_best_verified"] is False
    assert report["selected_snapshot_provenance"]["status"] == "NOT_PROVEN"


def test_artifact_producer_does_not_follow_output_symlinks(tmp_path):
    from benchmarks.autonomous_v01.runner import CodexDirectBackend

    repo = tmp_path / "repo"
    output = repo / "output"
    output.mkdir(parents=True)
    (output / "answer.py").write_text("candidate\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("must not be copied\n")
    (output / "linked.txt").symlink_to(outside)
    arm_root = tmp_path / "arm"
    arm_root.mkdir()
    artifact = CodexDirectBackend.snapshot_final_artifacts(
        task={"adapter": {"candidate_path": "output/answer.py"}},
        repo=repo, arm_root=arm_root,
    )
    assert artifact["status"] == "PARTIAL_INVALID"
    assert artifact["violations"] == ["symlink:linked.txt"]
    assert {entry["path"] for entry in artifact["files"]} == {"answer.py"}
    assert not (tmp_path / "arm" / "final-artifacts" / "linked.txt").exists()
