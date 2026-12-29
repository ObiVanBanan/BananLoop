import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bananloop.evaluator_binding import canonical_hash
from bananloop.process import ProcessError, run_process
from bananloop.workspace import WorkspaceManager
from benchmarks.autonomous_v01 import classic_series as series


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _champion_fixture(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.name", "BL test")
    _git(workspace, "config", "user.email", "bl-test@localhost")
    candidate_path = "candidate.py"
    candidate = workspace / candidate_path
    candidate.write_text("verified champion\n")
    _git(workspace, "add", candidate_path)
    _git(workspace, "commit", "-qm", "verified champion")
    snapshot = _git(workspace, "rev-parse", "HEAD")
    candidate_bytes = candidate.read_bytes()
    candidate_sha = series.hashlib.sha256(candidate_bytes).hexdigest()
    manager = WorkspaceManager(workspace, workspace)
    proof = manager.snapshot_proof(snapshot, snapshot)
    evaluation = {
        "status": "ok",
        "metrics": {"dev_score": {"value": 0.75}},
        "diagnostics": {"candidate_sha256": candidate_sha},
    }
    action_id = "exp:1:evaluate"
    receipt = {
        "action_id": action_id,
        "candidate_snapshot": snapshot,
        "candidate_proof_sha256": canonical_hash(proof),
        "tier": "dev",
        "exit_code": 0,
        "result_hash": canonical_hash(evaluation),
    }
    receipt["receipt_hash"] = canonical_hash(receipt)
    stored = {"receipt_hash": receipt["receipt_hash"], "receipt": receipt}
    campaign = {
        "status": "PAUSED_INFRA",
        "active_attempt_id": 2,
        "champion_snapshot": snapshot,
        "champion_json": json.dumps({
            "metrics": {"dev_score": {"value": 0.75}},
            "diagnostics": {"candidate_sha256": candidate_sha},
        }),
    }
    experiment = {
        "id": 1,
        "status": "ACCEPTED",
        "candidate_snapshot": snapshot,
        "parent_snapshot": snapshot,
        "evaluation_json": json.dumps(evaluation),
        "decision_json": json.dumps({"accepted": True}),
    }

    class Store:
        conn = SimpleNamespace(commit=lambda: None)

        def campaign(self):
            return campaign

        def experiments(self):
            return [experiment]

        def action(self, requested):
            assert requested == action_id
            return {"status": "COMPLETED"}

        def evaluation_receipt(self, requested):
            assert requested == action_id
            return stored

        def attempt(self, attempt_id):
            assert attempt_id == 2
            return {"experiment_id": 2, "stage": "PROPOSE"}

        def close(self):
            pass

    class Engine:
        def __init__(self):
            self.workspace = manager
            self.spec = SimpleNamespace(primary_metric=SimpleNamespace(name="dev_score"))

        def _verify_completed_receipt(self, requested):
            assert requested == action_id
            body = dict(receipt)
            identity = body.pop("receipt_hash")
            assert canonical_hash(body) == identity == stored["receipt_hash"]

    return SimpleNamespace(
        workspace=workspace,
        candidate=candidate_bytes,
        candidate_sha=candidate_sha,
        snapshot=snapshot,
        store=Store(),
        engine=Engine(),
        paths=SimpleNamespace(workspace=workspace),
        task={"adapter": {"candidate_path": candidate_path}},
        receipt=receipt,
        stored=stored,
        evaluation=evaluation,
    )


def test_missing_receipt_rejects_timeout_champion(tmp_path):
    fixture = _champion_fixture(tmp_path)
    fixture.stored.clear()

    with pytest.raises(RuntimeError, match="completed evaluator receipt"):
        series.verified_timeout_champion_candidate(
            fixture.engine, fixture.store, fixture.paths, fixture.task,
            processes=[], containers=[],
        )


def test_candidate_sha_mismatch_rejects_timeout_champion(tmp_path):
    fixture = _champion_fixture(tmp_path)
    fixture.evaluation["diagnostics"]["candidate_sha256"] = "0" * 64
    fixture.receipt["result_hash"] = canonical_hash(fixture.evaluation)
    fixture.receipt.pop("receipt_hash")
    fixture.receipt["receipt_hash"] = canonical_hash(fixture.receipt)
    fixture.stored["receipt_hash"] = fixture.receipt["receipt_hash"]
    experiment, = fixture.store.experiments()
    experiment["evaluation_json"] = json.dumps(fixture.evaluation)
    fixture.store.campaign()["champion_json"] = json.dumps({
        "metrics": {"dev_score": {"value": 0.75}},
        "diagnostics": {"candidate_sha256": "0" * 64},
    })

    with pytest.raises(RuntimeError, match="candidate SHA"):
        series.verified_timeout_champion_candidate(
            fixture.engine, fixture.store, fixture.paths, fixture.task,
            processes=[], containers=[],
        )


def test_unproven_cleanup_rejects_timeout_champion(tmp_path):
    fixture = _champion_fixture(tmp_path)

    with pytest.raises(RuntimeError, match="cleanup is not confirmed"):
        series.verified_timeout_champion_candidate(
            fixture.engine, fixture.store, fixture.paths, fixture.task,
            processes=[{"pid": 123}], containers=[],
        )


def test_real_controlled_process_timeout_keeps_only_verified_champion(tmp_path, monkeypatch):
    fixture = _champion_fixture(tmp_path)
    folder = tmp_path / "attempt"
    initial = folder / "initial"
    initial.mkdir(parents=True)
    (initial / "candidate.py").write_text("baseline\n")
    _git(initial, "init", "-q")
    _git(initial, "config", "user.name", "BL test")
    _git(initial, "config", "user.email", "bl-test@localhost")
    _git(initial, "add", "candidate.py")
    _git(initial, "commit", "-qm", "baseline")
    starter_sha = series.digest(initial / "candidate.py")
    folder.mkdir(exist_ok=True)
    state = folder / "engine" / "state"
    db = state / "campaign.sqlite3"
    usage_path = folder / "engine" / "usage.jsonl"
    sentinel = tmp_path / "escaped-child.txt"
    child_started = tmp_path / "child-started.txt"

    child = tmp_path / "child.py"
    child.write_text(
        "from pathlib import Path\nimport time\n"
        f"time.sleep(2)\nPath({str(sentinel)!r}).write_text('survived')\n"
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        f"subprocess.Popen([sys.executable, {str(child)!r}])\n"
        f"Path({str(child_started)!r}).write_text('spawned')\n"
        "time.sleep(10)\n"
    )

    class Lock:
        def __init__(self, path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class TimedOutEngine:
        def __init__(self, store, workspace, *, usage_path, **kwargs):
            self.store = store
            self.workspace = workspace
            self.spec = SimpleNamespace(primary_metric=SimpleNamespace(name="dev_score"))
            self.usage_path = Path(usage_path)

        def _verify_completed_receipt(self, action_id):
            fixture.engine._verify_completed_receipt(action_id)

        def run(self):
            try:
                run_process(
                    [sys.executable, str(parent)], cwd=tmp_path, timeout=1
                )
            except ProcessError as exc:
                self.usage_path.write_text('{"role":"propose","usage":null}\n')
                assert child_started.exists()
                time.sleep(2.1)
                assert not sentinel.exists()
                raise RuntimeError(f"propose failed: {exc}") from exc
            raise AssertionError("controlled subprocess did not time out")

    real_run = subprocess.run

    def fake_init(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        if "bananloop.cli" not in command:
            return real_run(*args, **kwargs)
        db.parent.mkdir(parents=True)
        db.write_bytes(b"offline state")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series.subprocess, "run", fake_init)
    monkeypatch.setattr(
        series, "RuntimePaths",
        SimpleNamespace(for_repo=lambda *args: SimpleNamespace(
            root=state, db=db, workspace=fixture.workspace
        )),
    )
    monkeypatch.setattr(series, "CampaignLock", Lock)
    monkeypatch.setattr(series, "CampaignStore", lambda path: fixture.store)
    monkeypatch.setattr(series, "TimedEngine", TimedOutEngine)
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])

    task = {"task_id": "controlled-timeout", "resources": {"memory_mb": 1024, "cpus": 1}, "adapter": {
        "candidate_path": "candidate.py", "direction": "MAXIMIZE", "metric_field": "dev_score"
    }}
    row = {"task": task, "source_task_root": str(tmp_path), "starter_sha256": starter_sha}

    candidate = series.run_engine(folder, row, "manifest")

    assert candidate == fixture.candidate
    failure = json.loads((folder / "engine" / "failure.json").read_text())
    result = json.loads((folder / "engine" / "result.json").read_text())
    assert failure["failure_class"] == "process_timeout"
    assert failure["cleanup_status"] == "CLEAN"
    assert failure["usage_status"] == "UNKNOWN"
    assert failure["unknown_usage_events"] == 1
    assert failure["champion_verification"]["status"] == "VERIFIED"
    assert result["disposition"] == "STOPPED_AFTER_AGENT_TIMEOUT_WITH_VERIFIED_CHAMPION"
    assert result["completed_normally"] is False
    assert result["usage_status"] == "UNKNOWN"


def test_pair_freeze_marks_verified_timeout_as_quality_only(tmp_path, monkeypatch):
    task = {"task_id": "controlled-timeout", "resources": {"memory_mb": 1024, "cpus": 1}, "adapter": {
        "candidate_path": "candidate.py", "direction": "MAXIMIZE", "metric_field": "dev_score"
    }}
    row = {
        "task": task,
        "attempt_id": "controlled-timeout--attempt-1",
        "source_task_root": "source",
        "starter_sha256": "starter",
    }

    class Ledger:
        def __init__(self, *args, **kwargs):
            pass

        def reserve_pair(self, *args, **kwargs):
            return {"created": True}

        def close(self):
            pass

    def direct(folder, *args):
        arm = folder / "direct"
        artifact = arm / "final-artifacts" / "candidate.py"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"direct")
        series.record(arm / "result.json", {
            "result": {
                "status": "COMPLETED", "usage_unknown": False,
                "final_artifact": {
                    "status": "CAPTURED", "entrypoint_sha256": series.digest(artifact)
                },
            },
            "processes": [],
            "containers": [],
        })
        return b"direct"

    def engine(folder, *args):
        arm = folder / "engine"
        arm.mkdir()
        series.record(arm / "failure.json", {"status": "ENGINE_PROPOSE_TIMEOUT_UNRESOLVED"})
        series.record(arm / "result.json", {
            "disposition": "STOPPED_AFTER_AGENT_TIMEOUT_WITH_VERIFIED_CHAMPION",
            "completed_normally": False,
            "usage_status": "UNKNOWN",
            "unknown_usage_events": 1,
            "failure_sha256": series.digest(arm / "failure.json"),
            "verified_champion": {"candidate_sha256": series.hashlib.sha256(b"engine").hexdigest()},
            "processes": [], "containers": [],
        })
        return b"engine"

    monkeypatch.setattr(series, "inventory", lambda task, source: {
        "task": task, "starter_sha256": "starter", "source_task_root": "source"
    })
    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series, "baseline", lambda *args: "base")
    monkeypatch.setattr(series, "runtime", lambda *args: {"dev_command": []})
    monkeypatch.setattr(series, "DailyBudgetLedger", Ledger)
    monkeypatch.setattr(series, "resolve_daily_ledger_path", lambda: tmp_path / "ledger")
    monkeypatch.setattr(series, "run_direct", direct)
    monkeypatch.setattr(series, "run_engine", engine)
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])

    series.run_pair(tmp_path, "plan", row)

    frozen = json.loads((tmp_path / row["attempt_id"] / "frozen.json").read_text())
    assert frozen["pair_disposition"] == "QUALITY_ONLY_TIMEOUT_CHAMPION"
    assert frozen["reliability_status"] == "ENGINE_AGENT_TIMEOUT"
    assert frozen["cost_usage_status"] == "UNKNOWN"
    assert frozen["usage_unknown_events"] == 1
    assert frozen["hashes"]["engine"] == series.hashlib.sha256(b"engine").hexdigest()
    assert not (tmp_path / row["attempt_id"] / "incomplete.json").exists()
