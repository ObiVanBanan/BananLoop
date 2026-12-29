import json
from pathlib import Path

import pytest

from benchmarks.autonomous_v01 import classic_series as series, host_evaluator_worker as worker


def test_safe_public_dev_failure_codes_survive_truncated_traceback():
    error = "traceback " + ("x" * 4000) + " PUBLIC_DEV_CPUDECODER_AGGREGATE_NON_EQUIVALENT"
    assert series.safe_public_dev_failure_codes(error) == [
        "PUBLIC_DEV_CPUDECODER_AGGREGATE_NON_EQUIVALENT"
    ]
    assert series.safe_public_dev_failure_codes("Bearer do-not-copy") == []


def test_cate_memory_admission_uses_evidence_scoped_eight_gib_floor():
    task = {
        "task_id": series.CATE_TASK_ID,
        "resources": {"cpus": 8, "memory_mb": 14336},
    }
    with pytest.raises(RuntimeError, match="insufficient RAM"):
        series.memory_admission(task, 6143, swap_total_mib=0, swap_free_mib=0)

    admitted = series.memory_admission(task, 6144, swap_total_mib=0, swap_free_mib=0)
    assert admitted["policy"] == series.CATE_ADMISSION_POLICY
    assert admitted["host_mem_floor_mib"] == 6144
    assert admitted["task_container_memory_cap_mib"] == 14336
    assert admitted["cpus_required"] == 8
    assert admitted["baseline_cgroup_peak_bytes"] == 69_201_920
    assert admitted["candidate_may_use_more_than_baseline"] is True
    assert admitted["swap_total_mib"] == admitted["swap_free_mib"] == 0
    assert "OOM" in admitted["candidate_memory_risk"]
    assert series.CATE_ADMISSION_PLAN["host_available_floor_mib"] == 6144
    assert series.CATE_ADMISSION_PLAN["container_memory_cap_mib"] == 14336
    assert series.CATE_ADMISSION_PLAN["cpus"] == 8
    assert series.CATE_ADMISSION_PLAN["smoke_assessment_sha256"] == (
        "4061872dcfbbec063cf779955472b473059eefef4ba1b013bc914385202a4ee2"
    )
    changed_resources = {**task, "resources": {"cpus": 8, "memory_mb": 8192}}
    with pytest.raises(RuntimeError, match="resource pins changed"):
        series.memory_admission(changed_resources, 8192, swap_total_mib=0, swap_free_mib=0)


def test_act_memory_admission_uses_measured_twelve_gib_floor():
    task = {
        "task_id": series.ACT_TASK_ID,
        "resources": {"cpus": 8, "memory_mb": 14336},
    }
    with pytest.raises(RuntimeError, match="insufficient RAM"):
        series.memory_admission(task, 12287, swap_total_mib=0, swap_free_mib=0)

    admitted = series.memory_admission(task, 12288, swap_total_mib=0, swap_free_mib=0)
    assert admitted["policy"] == series.ACT_ADMISSION_POLICY
    assert admitted["host_mem_floor_mib"] == 12288
    assert admitted["task_container_memory_cap_mib"] == 14336
    assert admitted["cpus_required"] == 8
    assert admitted["baseline_cgroup_peak_bytes"] == 126_078_976
    assert admitted["candidate_may_use_more_than_baseline"] is True
    assert admitted["swap_total_mib"] == admitted["swap_free_mib"] == 0
    assert "OOM" in admitted["candidate_memory_risk"]
    assert series.ACT_ADMISSION_PLAN["host_available_floor_mib"] == 12288
    assert series.ACT_ADMISSION_PLAN["container_memory_cap_mib"] == 14336
    assert series.ACT_ADMISSION_PLAN["cpus"] == 8
    assert series.ACT_ADMISSION_PLAN["baseline_smoke_result_sha256"] == (
        "921cfac0fa72e46b7b831b79df2237d37f45236c965b178161de4a208fabf2d4"
    )
    changed_resources = {**task, "resources": {"cpus": 4, "memory_mb": 14336}}
    with pytest.raises(RuntimeError, match="ACT resource pins changed"):
        series.memory_admission(changed_resources, 12288, swap_total_mib=0, swap_free_mib=0)


def test_non_cate_memory_admission_keeps_pinned_task_requirement():
    task = {
        "task_id": "hicard-latent-encoder",
        "resources": {"cpus": 8, "memory_mb": 14336},
    }
    with pytest.raises(RuntimeError, match="insufficient RAM"):
        series.memory_admission(task, 6143, swap_total_mib=0, swap_free_mib=0)

    admitted = series.memory_admission(task, 14336, swap_total_mib=0, swap_free_mib=0)
    assert admitted["policy"] == "pinned-task-resource-envelope-v1"
    assert admitted["host_mem_floor_mib"] == 14336
    assert admitted["task_container_memory_cap_mib"] == 14336
    assert admitted["baseline_cgroup_peak_bytes"] is None
    assert admitted["candidate_may_use_more_than_baseline"] is False


def test_engine_arm_rechecks_cate_floor_before_creating_arm(tmp_path, monkeypatch):
    task = {
        "task_id": series.CATE_TASK_ID,
        "resources": {"cpus": 8, "memory_mb": 14336},
        "adapter": {"candidate_path": "estimator.py", "direction": "MINIMIZE"},
    }
    folder = tmp_path / "attempt"
    folder.mkdir()
    monkeypatch.setattr(
        series,
        "capacity",
        lambda *args: series.memory_admission(task, 6143, swap_total_mib=0, swap_free_mib=0)[
            "host_mem_available_mib"
        ],
    )

    with pytest.raises(RuntimeError, match="insufficient RAM"):
        series.run_engine(folder, {"task": task, "source_task_root": str(tmp_path)}, "manifest")

    assert not (folder / "engine").exists()


def test_continuation_history_supports_attempt_scoped_folders(tmp_path):
    parent = tmp_path / "parent-series"
    parent.mkdir()
    plan = parent / "plan.json"
    plan.write_text("{}")
    attempt = parent / "task--attempt-4"
    direct = attempt / "direct" / "result.json"
    direct.parent.mkdir(parents=True)
    direct.write_text(json.dumps({
        "result": {
            "status": "INTERRUPTED_UNKNOWN",
            "host_evaluator": {"status": "UNKNOWN"},
        }
    }))
    continuation = {
        "schema": "bl043-continuation-v2",
        "parent_series": str(parent),
        "parent_plan_sha256": series.digest(plan),
        "historical_records": [{
            "task_id": "task",
            "attempt_id": "task--attempt-4",
            "folder": "task--attempt-4",
            "evidence_file": "direct/result.json",
            "evidence_sha256": series.digest(direct),
            "status": "DIRECT_INTERRUPTED_UNKNOWN_ENGINE_NOT_STARTED",
        }],
    }

    series.validate_continuation(parent, continuation)

    continuation["historical_records"][0]["folder"] = "../outside"
    with pytest.raises(RuntimeError, match="escaped parent series"):
        series.validate_continuation(parent, continuation)


def fixtures(tmp_path):
    rows = []
    for i in range(12):
        tid = f"test-{i}"
        row = dict(
            task=dict(task_id=tid, adapter=dict(direction="MINIMIZE" if i % 2 else "MAXIMIZE")),
            source_task_root="public",
        )
        rows.append(row)
        folder = tmp_path / tid
        folder.mkdir()
        manifest = series.record(folder / "manifest.json", dict(series="plan"))
        hashes = {}
        for side in ("engine", "direct"):
            path = folder / side / "frozen-candidate.py"
            path.parent.mkdir()
            path.write_text(side)
            hashes[side] = series.digest(path)
        series.record(folder / "frozen.json", dict(manifest=manifest, hashes=hashes))
    return rows


def test_freeze_is_required_and_score_direction_preserved(tmp_path, monkeypatch):
    rows = fixtures(tmp_path)
    calls = []

    def grade(req):
        assert (tmp_path / "global-freeze.json").is_file()
        calls.append(req["task"]["task_id"])
        return dict(status="GRADED", dev_score=len(calls), dev_cells=1, task_id=calls[-1])

    monkeypatch.setattr(worker, "score_request", grade)
    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series, "_active_containers", lambda: [])
    series.assess(tmp_path, rows, "plan")
    scores = json.loads((tmp_path / "comparison.json").read_text())
    assert len(calls) == 24
    assert scores["test-0"]["gain"] == 1
    assert scores["test-1"]["gain"] == -1
    (tmp_path / "comparison.json").unlink()
    series.assess(tmp_path, rows, "plan")
    assert len(calls) == 24
    (tmp_path / "test-3/direct/frozen-candidate.py").write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="changed"):
        series.freeze_all(tmp_path, rows, "plan")


def test_unknown_direct_is_recorded_without_replaying_or_starting_engine(tmp_path, monkeypatch):
    task = dict(
        task_id="carps-test",
        resources={"cpus": 8, "memory_mb": 14336},
        adapter=dict(candidate_path="candidate.py"),
    )
    row = dict(task=task, source_task_root="public")
    folder = tmp_path / task["task_id"]
    folder.mkdir()
    (folder / "carps-test.json").write_text('{"dev_command": []}')
    calls = []
    admission_checks = []

    class Usage:
        def summary(self):
            return {"input_tokens": 9, "output_tokens": 2}

    class Backend:
        def run(self, *args):
            calls.append(args[0])
            return dict(
                status="INTERRUPTED_UNKNOWN",
                host_evaluator=dict(status="UNKNOWN", cleanup_status="RETAINED"),
            )

    monkeypatch.setattr(series, "CodexDirectBackend", lambda **kwargs: Backend())
    monkeypatch.setattr(series, "UsageLedger", lambda path: Usage())
    monkeypatch.setattr(series, "capacity", lambda *args: admission_checks.append(args) or 16000)
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])
    assert series.run_direct(folder, row, "manifest", "preflight", "base") is None
    result = json.loads((folder / "direct/result.json").read_text())
    assert result["result"]["status"] == "INTERRUPTED_UNKNOWN"
    assert calls == ["carps-test--codex_direct"]
    assert admission_checks == [(folder, task)]
    assert not (folder / "engine").exists()


def test_prior_evaluator_unknown_is_bound_and_cannot_restart_engine(tmp_path):
    folder = tmp_path / "cpu-decoder--attempt-2"
    folder.mkdir()
    manifest = series.record(folder / "manifest.json", {"attempt_id": "cpu-decoder--attempt-2"})
    direct_path = folder / "direct" / "result.json"
    direct_path.parent.mkdir()
    series.record(direct_path, {"result": {
        "status": "INTERRUPTED_UNKNOWN",
        "host_evaluator": {"status": "UNKNOWN", "worker_cleanup_status": "CLEAN"},
    }})
    incomplete = series.record(folder / "incomplete.json", {
        "status": "INCOMPLETE_PAIR",
        "reason": "DIRECT_INTERRUPTED_UNKNOWN",
        "direct_result_sha256": series.digest(direct_path),
        "manifest": manifest,
    })
    assert incomplete == series.digest(folder / "incomplete.json")
    refs = [
        "cpu-decoder--attempt-2/direct/result.json",
        "cpu-decoder--attempt-2/incomplete.json",
        "cpu-decoder--attempt-2/manifest.json",
    ]
    item = {
        "attempt_id": "cpu-decoder--attempt-2",
        "task_id": "cpu-decoder-graph-executor",
        "folder": str(folder),
        "series_root": str(tmp_path),
        "status": "INCOMPLETE_DIRECT_EVALUATOR_UNKNOWN",
        "evidence": [
            {"path": rel, "sha256": series.digest(tmp_path / rel)} for rel in refs
        ],
    }
    series.validate_prior_attempts([item])
    (folder / "engine").mkdir()
    (folder / "engine" / "started.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="incomplete Direct evaluator evidence changed"):
        series.validate_prior_attempts([item])


def test_prior_direct_timeout_with_unknown_usage_is_preserved_and_excluded(tmp_path):
    folder = tmp_path / "label-risk--attempt-1"
    (folder / "direct").mkdir(parents=True)
    (folder / "engine").mkdir()
    (folder / "direct/frozen-candidate.py").write_text("direct", encoding="utf-8")
    (folder / "engine/frozen-candidate.py").write_text("engine", encoding="utf-8")
    series.record(folder / "direct/result.json", {"result": {
        "status": "TIMED_OUT",
        "usage_unknown": True,
        "usage": None,
    }})
    series.record(folder / "pair-summary.json", {
        "pair_eligibility": "DO_NOT_COUNT_AS_SUCCESSFUL_USAGE_COMPARISON: Direct timed out",
        "direct": {"usage_unknown": True},
        "engine": {"campaign_status": "STOPPED"},
    })
    series.record(folder / "frozen.json", {"hashes": {
        "direct": series.digest(folder / "direct/frozen-candidate.py"),
        "engine": series.digest(folder / "engine/frozen-candidate.py"),
    }})
    refs = [
        "label-risk--attempt-1/direct/result.json",
        "label-risk--attempt-1/pair-summary.json",
        "label-risk--attempt-1/frozen.json",
        "label-risk--attempt-1/direct/frozen-candidate.py",
        "label-risk--attempt-1/engine/frozen-candidate.py",
    ]
    item = {
        "attempt_id": "label-risk--attempt-1",
        "task_id": "label-efficient-risk-estimator",
        "folder": str(folder),
        "series_root": str(tmp_path),
        "status": "DIRECT_TIMEOUT_USAGE_UNKNOWN",
        "evidence": [
            {"path": rel, "sha256": series.digest(tmp_path / rel)} for rel in refs
        ],
    }
    series.validate_prior_attempts([item])

    changed = [dict(ref) for ref in item["evidence"]]
    changed[0]["sha256"] = "0" * 64
    with pytest.raises(RuntimeError, match="prior attempt evidence changed"):
        series.validate_prior_attempts([dict(item, evidence=changed)])


def test_unknown_score_cannot_be_replayed(tmp_path, monkeypatch):
    calls = []
    rows = fixtures(tmp_path)
    monkeypatch.setattr(series, "capacity", lambda *args: 15000)

    def interrupted(req):
        calls.append(req)
        raise TimeoutError()

    monkeypatch.setattr(worker, "score_request", interrupted)
    with pytest.raises(TimeoutError):
        series.assess(tmp_path, rows, "plan")
    with pytest.raises(RuntimeError, match="started score cannot be replayed"):
        series.assess(tmp_path, rows, "plan")
    assert len(calls) == 1


def test_bad_public_input_blocks_before_dispatch(tmp_path):
    task = series.read(Path(series.__file__).with_name("task-catalogue.json"))["tasks"][0]
    folder = tmp_path / task["task_id"]
    folder.mkdir()
    (folder / "task.toml").write_bytes(b"wrong")
    with pytest.raises(RuntimeError, match="changed"):
        series.inventory(task, tmp_path)
    assert not (folder / "direct").exists()


def test_extended_series_keeps_prior_cost_and_prevents_replay(tmp_path):
    from benchmarks.autonomous_v01.daily_budget import (
        CLASSIC_SERIES_LIMIT_SECONDS,
        DailyBudgetLedger,
    )
    from datetime import datetime
    from zoneinfo import ZoneInfo

    path = tmp_path / "ledger.sqlite3"
    now = datetime(2026, 12, 27, 12, tzinfo=ZoneInfo("Asia/Yekaterinburg")).timestamp()
    daily = DailyBudgetLedger(path, clock=lambda: now)
    daily.charge("preparation", 100, category="preparation")
    daily.close()
    ledger = DailyBudgetLedger(path, clock=lambda: now, limit_seconds=CLASSIC_SERIES_LIMIT_SECONDS)
    kwargs = dict(
        profile_id=series.PROFILE, cleanup_reserve_seconds=180, scoring_reserve_seconds=600
    )
    for i in range(12):
        assert ledger.reserve_pair(f"engine-{i}", **kwargs)["created"]
        assert not ledger.reserve_pair(f"engine-{i}", **kwargs)["created"]
    assert ledger.snapshot()["used_seconds"] == 100 + 12 * 1980
    ledger.close()


@pytest.mark.parametrize(
    ("kind", "remaining", "evaluator_reserve", "expected"),
    [
        ("agent", 41, 32, True),
        ("agent", 92, 32, True),
        ("agent", 93, 32, False),
        ("agent", 60, 0, True),
        ("agent", 61, 0, False),
        ("evaluator", 31, 32, True),
        ("evaluator", 32, 32, True),
        ("evaluator", 33, 32, False),
    ],
)
def test_timed_engine_deadline_reserve(kind, remaining, evaluator_reserve, expected):
    reserve = series.TimedEngine._deadline_reserve_seconds(kind, evaluator_reserve)
    assert (remaining <= reserve) is expected


def test_timed_engine_blocks_model_call_at_41_seconds_and_records_budget_stop(monkeypatch):
    from bananloop.engine import Engine

    monkeypatch.setattr(Engine, "_budget_or_stop", lambda self, kind, stage=None: False)
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 141.0
    engine.minimum = 30
    stopped = []
    monkeypatch.setattr(engine, "_stop", lambda reason: stopped.append(reason))

    blocked = engine._budget_or_stop("agent", "EXECUTE")

    assert blocked is True
    assert stopped == [series.StopReason.BUDGET_EXHAUSTED]


def test_timed_engine_does_not_block_model_call_above_combined_reserve(monkeypatch):
    from bananloop.engine import Engine

    monkeypatch.setattr(Engine, "_budget_or_stop", lambda self, kind, stage=None: False)
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 193.0
    engine.minimum = 30
    stopped = []
    monkeypatch.setattr(engine, "_stop", lambda reason: stopped.append(reason))

    blocked = engine._budget_or_stop("agent", "EXECUTE")

    assert blocked is False
    assert stopped == []


def test_timed_engine_agent_timeout_preserves_evaluator_reserve(monkeypatch):
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 193.0
    engine.minimum = 30

    assert engine._agent_timeout(900) == 1


def test_timed_engine_pivot_budget_gate_blocks_before_reserved_tail(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 185.0
    engine.minimum = 30
    engine.store = SimpleNamespace(
        experiments=lambda: [{"ordinal": 5}],
        event=lambda name, payload: events.append((name, payload)),
        conn=SimpleNamespace(commit=lambda: None),
    )
    events = []
    stopped = []
    monkeypatch.setattr(engine, "_stop", lambda reason: stopped.append(reason))

    assert engine._pivot_budget_or_pause() is True
    assert events == [("PIVOT_PROPOSAL_BLOCKED", {
        "trigger_experiment_ordinal": 5,
        "reason": series.StopReason.BUDGET_EXHAUSTED.value,
        "agent_call_started": False,
    })]
    assert stopped == [series.StopReason.PAUSED_NEEDS_INPUT]


def test_timed_engine_agent_timeout_preserves_model_and_evaluator_reserves(monkeypatch):
    monkeypatch.setattr(series.time, "monotonic", lambda: 100.0)
    engine = object.__new__(series.TimedEngine)
    engine.deadline = 218.0  # 118 seconds remain; evaluator needs 32, reserve is 60.
    engine.minimum = 30

    assert engine._agent_timeout(900) == 26


def test_run_engine_records_propose_timeout_as_unresolved_without_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace

    folder = tmp_path / "attempt"
    repo = folder / "initial"
    repo.mkdir(parents=True)
    (repo / "candidate.py").write_text("baseline")
    task = dict(task_id="test-task", resources={"cpus": 8, "memory_mb": 14336}, adapter=dict(
        candidate_path="candidate.py", direction="MAXIMIZE", metric_field="score"
    ))
    row = dict(task=task, source_task_root=str(tmp_path / "source"), starter_sha256=series.digest(repo / "candidate.py"))
    state = folder / "engine" / "state"
    db = state / "campaign.sqlite3"
    usage = folder / "engine" / "usage.jsonl"

    class Store:
        def __init__(self, path):
            self.conn = SimpleNamespace(commit=lambda: None)

        def campaign(self):
            return {"status": "PAUSED_INFRA", "active_attempt_id": 4}

        def attempt(self, attempt_id):
            assert attempt_id == 4
            return {"experiment_id": 4, "stage": "PROPOSE"}

        def close(self):
            pass

    class Lock:
        def __init__(self, path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class TimedOutEngine:
        def __init__(self, *args, usage_path, **kwargs):
            Path(usage_path).write_text('{"role":"propose","usage":null}\\n')

        def run(self):
            raise RuntimeError("propose failed: process timed out after 85s")

    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series, "command", lambda *args: "")
    def fake_init(*args, **kwargs):
        db.parent.mkdir(parents=True)
        db.write_bytes(b"offline fake campaign db")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(series.subprocess, "run", fake_init)
    monkeypatch.setattr(series, "RuntimePaths", SimpleNamespace(for_repo=lambda *args: SimpleNamespace(root=state, db=db, workspace=repo)))
    monkeypatch.setattr(series, "CampaignLock", Lock)
    monkeypatch.setattr(series, "CampaignStore", Store)
    monkeypatch.setattr(series, "WorkspaceManager", lambda *args: object())
    monkeypatch.setattr(series, "TimedEngine", TimedOutEngine)
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])

    with pytest.raises(RuntimeError, match="process timed out after 85s"):
        series.run_engine(folder, row, "manifest")

    failure = json.loads((folder / "engine" / "failure.json").read_text())
    assert failure["status"] == "ENGINE_PROPOSE_TIMEOUT_UNRESOLVED"
    assert failure["failure_class"] == "process_timeout"
    assert failure["attempted_stage"] == "experiment_4_propose"
    assert failure["retry"] == "PROHIBITED"
    assert failure["evidence"]["usage_sha256"] == series.digest(usage)
    assert not (folder / "engine" / "result.json").exists()


def test_run_engine_exports_champion_after_clean_needs_input_pause(tmp_path, monkeypatch):
    from types import SimpleNamespace

    folder = tmp_path / "attempt"
    repo = folder / "initial"
    repo.mkdir(parents=True)
    candidate_path = "candidate.py"
    (repo / candidate_path).write_text("baseline")
    task = dict(task_id="test-task", resources={"cpus": 8, "memory_mb": 14336}, adapter=dict(
        candidate_path=candidate_path, direction="MAXIMIZE", metric_field="score"
    ))
    row = dict(task=task, source_task_root=str(tmp_path / "source"),
               starter_sha256=series.digest(repo / candidate_path))
    state = folder / "engine" / "state"
    workspace = state / "workspace"

    class Store:
        def __init__(self, path):
            self.conn = SimpleNamespace(commit=lambda: None)

        def close(self):
            pass

    class Lock:
        def __init__(self, path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class PausedEngine:
        def __init__(self, *args, **kwargs):
            pass

        def run(self):
            return {"status": "PAUSED_NEEDS_INPUT", "champion_snapshot": "snapshot"}

    admission_checks = []
    monkeypatch.setattr(series, "capacity", lambda *args: admission_checks.append(args) or 16000)
    monkeypatch.setattr(series, "command", lambda *args: "")
    monkeypatch.setattr(series.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(series.subprocess, "check_output", lambda *args, **kwargs: b"champion")
    monkeypatch.setattr(
        series, "RuntimePaths",
        SimpleNamespace(for_repo=lambda *args: SimpleNamespace(root=state, db=state / "db", workspace=workspace)),
    )
    monkeypatch.setattr(series, "CampaignLock", Lock)
    monkeypatch.setattr(series, "CampaignStore", Store)
    monkeypatch.setattr(series, "WorkspaceManager", lambda *args: object())
    monkeypatch.setattr(series, "TimedEngine", PausedEngine)
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])

    assert series.run_engine(folder, row, "manifest") == b"champion"
    result = json.loads((folder / "engine" / "result.json").read_text())
    assert result["campaign"]["status"] == "PAUSED_NEEDS_INPUT"
    assert admission_checks == [(folder, task)]


def test_validate_prior_engine_failure_preserves_terminal_evidence(tmp_path):
    import hashlib

    root = tmp_path / "series"
    folder = root / "task--attempt-1"
    (folder / "direct").mkdir(parents=True)
    (folder / "engine").mkdir()
    (folder / "direct/result.json").write_text(json.dumps({"result": {"status": "COMPLETED"}}))
    (folder / "engine/result.json").write_text(json.dumps({"campaign": {"status": "PAUSED_INFRA"}}))
    failure = {"status": "ENGINE_RUN_FAILED_UNRESOLVED", "retry": "PROHIBITED"}
    (folder / "engine/failure.json").write_text(json.dumps(failure))
    (folder / "manifest.json").write_text(json.dumps({"attempt": "task--attempt-1"}))
    direct_sha = series.digest(folder / "direct/result.json")
    failure_sha = series.digest(folder / "engine/failure.json")
    manifest_sha = series.digest(folder / "manifest.json")
    (folder / "incomplete.json").write_text(json.dumps({
        "status": "INCOMPLETE_PAIR", "reason": "ENGINE_RUN_FAILED_UNRESOLVED",
        "direct_result_sha256": direct_sha, "engine_failure_sha256": failure_sha,
        "manifest": manifest_sha,
    }))
    evidence = []
    for path in [
        "direct/result.json", "engine/result.json", "engine/failure.json",
        "manifest.json", "incomplete.json",
    ]:
        item = folder / path
        evidence.append({
            "path": f"task--attempt-1/{path}",
            "sha256": hashlib.sha256(item.read_bytes()).hexdigest(),
        })
    prior = [{
        "attempt_id": "task--attempt-1", "task_id": "task",
        "status": "ENGINE_RUN_FAILED_UNRESOLVED", "folder": str(folder),
        "series_root": str(root), "evidence": evidence,
    }]

    series.validate_prior_attempts(prior)

    (folder / "engine/failure.json").write_text(json.dumps({
        "status": "ENGINE_RUN_FAILED_UNRESOLVED", "retry": "ALLOWED",
    }))
    with pytest.raises(RuntimeError, match="prior attempt evidence changed"):
        series.validate_prior_attempts(prior)


def test_validate_prior_pre_dispatch_budget_cutoff_has_no_arm_or_reservation(tmp_path):
    import hashlib

    root = tmp_path / "series"
    folder = root / "task--attempt-1"
    folder.mkdir(parents=True)
    for name in ["manifest.json", "preflight.json", "task.json"]:
        (folder / name).write_text("{}")
    abort = {
        "status": "NOT_DISPATCHED_BUDGET_CUTOFF", "attempt_id": "task--attempt-1",
        "pair_reservation_created": False, "direct_started": False,
        "engine_started": False, "model_calls": 0,
        "manifest_sha256": series.digest(folder / "manifest.json"),
        "preflight_sha256": series.digest(folder / "preflight.json"),
        "runtime_descriptor_sha256": series.digest(folder / "task.json"),
    }
    (folder / "pre-dispatch-abort.json").write_text(json.dumps(abort))
    evidence = []
    for name in ["manifest.json", "preflight.json", "task.json", "pre-dispatch-abort.json"]:
        item = folder / name
        evidence.append({
            "path": f"task--attempt-1/{name}",
            "sha256": hashlib.sha256(item.read_bytes()).hexdigest(),
        })
    prior = [{
        "attempt_id": "task--attempt-1", "task_id": "task",
        "status": "NOT_DISPATCHED_BUDGET_CUTOFF", "folder": str(folder),
        "series_root": str(root), "evidence": evidence,
    }]

    series.validate_prior_attempts(prior)

    (folder / "direct").mkdir()
    (folder / "direct/started.json").write_text("{}")
    evidence.append({
        "path": "task--attempt-1/direct/started.json",
        "sha256": series.digest(folder / "direct/started.json"),
    })
    prior[0]["evidence"] = evidence
    with pytest.raises(RuntimeError, match="pre-dispatch budget cutoff evidence changed"):
        series.validate_prior_attempts(prior)


def test_timed_out_direct_artifact_is_kept_but_engine_timeout_blocks_pair_freeze(
    tmp_path, monkeypatch
):
    task = dict(task_id="test-task", resources={"cpus": 8, "memory_mb": 14336}, adapter={})
    row = dict(
        task=task,
        attempt_id="test-task--attempt-1",
        source_task_root="source",
        starter_sha256="starter",
    )
    monkeypatch.setattr(
        series, "inventory",
        lambda task, source: dict(task=task, starter_sha256="starter", source_task_root="source"),
    )
    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series, "baseline", lambda *args: "base")
    monkeypatch.setattr(series, "runtime", lambda *args: {"dev_command": []})

    class Ledger:
        def __init__(self, *args, **kwargs):
            pass

        def reserve_pair(self, *args, **kwargs):
            return {"created": True}

        def close(self):
            pass

    def direct(folder, row, manifest, preflight, base):
        arm = folder / "direct"
        artifact = arm / "final-artifacts" / "candidate.py"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"captured direct candidate")
        series.record(arm / "result.json", {"result": {
            "status": "TIMED_OUT",
            "usage_unknown": True,
            "final_artifact": {
                "status": "CAPTURED", "entrypoint_sha256": series.digest(artifact)
            },
        }})
        return artifact.read_bytes()

    def engine(folder, row, manifest):
        arm = folder / "engine"
        arm.mkdir()
        usage = arm / "usage.jsonl"
        usage.write_text('{"role":"propose","usage":null}\n')
        series.record(arm / "failure.json", {
            "schema": "bl043-engine-arm-failure-v1",
            "status": "ENGINE_PROPOSE_TIMEOUT_UNRESOLVED",
            "failure_class": "process_timeout",
            "attempted_stage": "experiment_4_propose",
            "campaign_status": "PAUSED_INFRA",
            "retry": "PROHIBITED",
            "evidence": {"usage_sha256": series.digest(usage)},
        })
        raise RuntimeError("process timed out after 85s")

    monkeypatch.setattr(series, "DailyBudgetLedger", Ledger)
    monkeypatch.setattr(series, "resolve_daily_ledger_path", lambda: tmp_path / "ledger")
    monkeypatch.setattr(series, "run_direct", direct)
    monkeypatch.setattr(series, "run_engine", engine)

    result = series.run_pair(tmp_path, "plan", row)

    folder = tmp_path / row["attempt_id"]
    artifact = folder / "direct" / "final-artifacts" / "candidate.py"
    incomplete = json.loads((folder / "incomplete.json").read_text())
    assert artifact.read_bytes() == b"captured direct candidate"
    assert incomplete["reason"] == "ENGINE_PROPOSE_TIMEOUT_UNRESOLVED"
    assert incomplete["direct_result_sha256"] == series.digest(folder / "direct" / "result.json")
    assert not (folder / "frozen.json").exists()
    assert not (folder / "engine" / "frozen-candidate.py").exists()
    assert result == series.digest(folder / "incomplete.json")


def test_distinct_attempt_ids_have_separate_paths_and_reservations(tmp_path):
    task = dict(task_id="same-task")
    first = dict(task=task, attempt_id="same-task--attempt-1")
    second = dict(task=task, attempt_id="same-task--attempt-2")

    first_folder = series.claim_attempt_folder(tmp_path, first)
    second_folder = series.claim_attempt_folder(tmp_path, second)

    assert first_folder != second_folder
    assert series.reservation_id("plan", first) != series.reservation_id("plan", second)
    with pytest.raises(FileExistsError):
        series.claim_attempt_folder(tmp_path, first)


def test_direct_attempt_id_does_not_replace_scorer_task_id(tmp_path, monkeypatch):
    task = series.read(Path(series.__file__).with_name("task-catalogue.json"))["tasks"][0]
    tid = task["task_id"]
    row = dict(task=task, attempt_id="same-task--attempt-2", source_task_root="source")
    folder = tmp_path / row["attempt_id"]
    folder.mkdir()
    (folder / f"{tid}.json").write_text('{"dev_command": []}')
    calls = []

    class Usage:
        def summary(self):
            return {"input_tokens": 9, "output_tokens": 2}

    class Backend:
        def run(self, arm_id, received_task, arm, deadline, usage):
            calls.append((arm_id, received_task["task_id"]))
            output = arm / "final-artifacts" / Path(
                received_task["adapter"]["candidate_path"]
            ).name
            output.parent.mkdir()
            output.write_bytes(b"candidate")
            return dict(
                status="COMPLETED",
                host_evaluator=dict(status="CLEAN", cleanup_status="CLEAN"),
                final_artifact=dict(
                    status="CAPTURED", entrypoint_sha256=series.digest(output)
                ),
            )

    monkeypatch.setattr(series, "CodexDirectBackend", lambda **kwargs: Backend())
    monkeypatch.setattr(series, "UsageLedger", lambda path: Usage())
    monkeypatch.setattr(series, "capacity", lambda *args: 16000)
    monkeypatch.setattr(series, "_active_processes", lambda: [])
    monkeypatch.setattr(series, "_active_containers", lambda: [])

    result = series.run_direct(folder, row, "manifest", "preflight", "base")
    descriptor = series.runtime(task, Path("source"))

    assert result == b"candidate"
    assert calls == [("same-task--attempt-2--codex_direct", tid)]
    assert descriptor["dev_command"][descriptor["dev_command"].index("--task-id") + 1] == tid


def test_saved_frozen_pair_digest_is_bound_once(tmp_path):
    catalogue = series.read(Path(series.__file__).with_name("task-catalogue.json"))["tasks"]
    task = catalogue[0]
    tid = task["task_id"]
    old_series = tmp_path / "old-series"
    old_folder = old_series / tid
    (old_folder / "direct").mkdir(parents=True)
    (old_folder / "engine").mkdir()
    hashes = {}
    for side in ("direct", "engine"):
        candidate = old_folder / side / "frozen-candidate.py"
        candidate.write_bytes(side.encode())
        hashes[side] = series.digest(candidate)
    manifest = series.record(
        old_folder / "manifest.json", dict(series="old-plan", task_id=tid)
    )
    frozen_sha = series.record(
        old_folder / "frozen.json", dict(manifest=manifest, hashes=hashes)
    )
    prior_plan = tmp_path / "old-plan.json"
    prior_plan.write_text(
        json.dumps(dict(rows=[dict(task=task, source_task_root="public-source")]))
    )
    saved = dict(
        attempt_id=tid + "--legacy-1",
        task_id=tid,
        folder=str(old_folder),
        frozen_sha256=frozen_sha,
        plan_path=str(prior_plan),
    )
    new_series = tmp_path / "new-series"
    new_series.mkdir()
    row = dict(
        task=task,
        attempt_id=tid + "--attempt-2",
        source_task_root="public-source",
        starter_sha256="starter",
    )
    new_folder = series.attempt_folder(new_series, row)
    new_folder.mkdir()
    (new_folder / "direct").mkdir()
    series.record(
        new_folder / "manifest.json", dict(series="new-plan", task_id=tid, attempt_id=row["attempt_id"])
    )
    result_sha = series.record(
        new_folder / "direct/result.json", dict(result=dict(status="INTERRUPTED_UNKNOWN"))
    )
    series.record(
        new_folder / "incomplete.json",
        dict(
            status="INCOMPLETE_PAIR",
            manifest=series.digest(new_folder / "manifest.json"),
            direct_result_sha256=result_sha,
        ),
    )
    (new_series / "plan.json").write_text(json.dumps(dict(saved_pairs=[saved])))

    refs = series.freeze_all(new_series, [row], "new-plan")["saved_pairs"]

    assert list(refs) == [saved["attempt_id"]]
    assert refs[saved["attempt_id"]]["frozen_sha256"] == frozen_sha
    with pytest.raises(RuntimeError, match="duplicate saved pair attempt_id"):
        series.validate_saved_pairs([saved, saved])
