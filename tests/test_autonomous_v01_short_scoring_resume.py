import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from benchmarks.autonomous_v01.production_series import (
    _freeze_file_map, _index_archive, _atomic_json,
    resume_short_profile_scoring, verify_archive_index,
)
from benchmarks.autonomous_v01.runner import (
    BL043_SHORT_PROFILE_ID, CATALOGUE, build_manifest, canonical_sha,
)
from benchmarks.autonomous_v01.daily_budget import DailyBudgetLedger


def _prepare_frozen_short_series(tmp_path: Path) -> tuple[Path, Path, Path, dict]:
    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    manifest = build_manifest(
        catalogue=catalogue, seed=43, model="gpt-6-luna", reasoning="medium",
        codex_version="codex-cli offline fake", full_feature_flags={"mode": "Full"},
        execution_profile_id=BL043_SHORT_PROFILE_ID,
    )
    manifest.update(kind="ARE_PREPARATION_ONLY", launch_authorized=False,
                    candidate_source_sha="a" * 40)
    manifest["manifest_sha256"] = canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )
    manifest_path = tmp_path / "experiment-manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result_root, archive_root = tmp_path / "result", tmp_path / "archive"
    result_root.mkdir()
    archive_root.mkdir()
    shutil.copy2(manifest_path, result_root / "experiment-manifest.json")
    shutil.copy2(manifest_path, archive_root / "experiment-manifest.json")
    for pair in manifest["tasks"]:
        task_id = pair["task"]["task_id"]
        for arm in pair["arms"]:
            system = arm["system"]
            arm_id = f"{task_id}--{system}"
            arm_root = result_root / arm_id
            artifact_root = arm_root / "final-artifacts"
            artifact_root.mkdir(parents=True)
            payload = f"{task_id}:{system}\n".encode()
            (artifact_root / "solution.py").write_bytes(payload)
            import hashlib
            result = {"status": "COMPLETED", "usage": {"input_tokens": 1},
                      "final_artifact": {
                          "status": "CAPTURED", "files": [{
                              "path": "solution.py", "size_bytes": len(payload),
                              "sha256": hashlib.sha256(payload).hexdigest(),
                          }],
                      }}
            _atomic_json(arm_root / "started.json", {"arm_id": arm_id, "status": "STARTED"})
            _atomic_json(arm_root / "result.json", {"arm_id": arm_id, "task_id": task_id,
                                                       "system": system, "result": result})
            shutil.copytree(arm_root, archive_root / arm_id)
    frozen_files = _freeze_file_map(result_root)
    freeze = {"schema": "bananloop-autonomous-v01-global-freeze-v1",
              "manifest_sha256": manifest["manifest_sha256"], "arm_count": 24,
              "result_sha256": {arm_id: digest["sha256"]
                                for arm_id, digest in frozen_files.items()
                                if arm_id.endswith("/result.json")},
              "frozen_arm_files": frozen_files, "scoring_started": False}
    _atomic_json(archive_root / "global-freeze.json", freeze)
    _atomic_json(result_root / "global-freeze.json", freeze)
    _index_archive(archive_root, manifest["manifest_sha256"])
    return manifest_path, result_root, archive_root, manifest


def test_full_12x2_scoring_pauses_prepaid_and_resumes_without_duplicate_calls(tmp_path):
    manifest_path, result_root, archive_root, manifest = _prepare_frozen_short_series(tmp_path)
    ledger_path = tmp_path / "shared-daily.sqlite3"
    now = [datetime(2026, 12, 23, 9, tzinfo=ZoneInfo("Asia/Yekaterinburg")).timestamp()]
    # Pair dispatch/cleanup already consumed 4,680 seconds today; one scorer
    # requires 3,660 prepaid seconds, so defer it before calling the evaluator.
    ledger = DailyBudgetLedger(ledger_path, clock=lambda: now[0])
    ledger.charge("three-pair-day-work", 4680, category="preparation")
    ledger.close()
    called = []

    def costly_fake_scorer(task_id, files):
        payload = next(iter(files.values())).decode().strip()
        called.append((task_id, payload.split(":", 1)[1]))
        now[0] += 3500  # fake bounded public-DEV evaluator time
        return float(len(called))

    first = resume_short_profile_scoring(
        manifest_path=manifest_path, result_root=result_root, archive_root=archive_root,
        scorer=costly_fake_scorer, clock=lambda: now[0], ledger_path=ledger_path,
    )
    assert first["status"] == "SCORING_PAUSED_BUDGET"
    assert called == []
    assert verify_archive_index(archive_root)

    # Reopen at the next Yekaterinburg date. Each call pays one 3,600s scorer
    # deadline plus cleanup, then pauses before the next unstarted scorer.
    for _ in range(40):
        current_local = datetime.fromtimestamp(now[0], ZoneInfo("Asia/Yekaterinburg"))
        next_day = (current_local.replace(hour=0, minute=0, second=0, microsecond=0)
                    + timedelta(days=1, hours=9)).timestamp()
        now[0] = max(now[0], next_day)
        outcome = resume_short_profile_scoring(
            manifest_path=manifest_path, result_root=result_root, archive_root=archive_root,
            scorer=costly_fake_scorer, clock=lambda: now[0], ledger_path=ledger_path,
        )
        if outcome["status"] == "ARCHIVED_AND_SCORED":
            break
        assert outcome["status"] == "SCORING_PAUSED_BUDGET"
        assert outcome["task_id"]
        assert verify_archive_index(archive_root)
    else:
        raise AssertionError("scoring resume did not finish in the fake-clock horizon")

    assert len(called) == 24
    assert set(called) == {
        (task["task"]["task_id"], system)
        for task in manifest["tasks"] for system in ("codex_direct", "bananloop_full")
    }
    assert len(outcome["scores"]) == 12
    assert all(len(score["arms"]) == 2 for score in outcome["scores"])
    assert verify_archive_index(archive_root)
    repeated = resume_short_profile_scoring(
        manifest_path=manifest_path, result_root=result_root, archive_root=archive_root,
        scorer=costly_fake_scorer, clock=lambda: now[0], ledger_path=ledger_path,
    )
    assert repeated["status"] == "ARCHIVED_AND_SCORED"
    assert len(called) == 24


def test_unknown_prepaid_score_is_not_replayed_but_later_arms_resume(tmp_path):
    manifest_path, result_root, archive_root, manifest = _prepare_frozen_short_series(tmp_path)
    ledger_path = tmp_path / "shared-daily.sqlite3"
    now = [datetime(2026, 12, 23, 9, tzinfo=ZoneInfo("Asia/Yekaterinburg")).timestamp()]
    called = []
    interrupted = False

    def interrupt_once(task_id, files):
        nonlocal interrupted
        system = next(iter(files.values())).decode().strip().split(":", 1)[1]
        called.append((task_id, system))
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt("fake scorer worker disappeared")
        now[0] += 3500
        return float(len(called))

    try:
        resume_short_profile_scoring(
            manifest_path=manifest_path, result_root=result_root, archive_root=archive_root,
            scorer=interrupt_once, clock=lambda: now[0], ledger_path=ledger_path,
        )
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("fake scorer interruption did not escape")

    terminal = None
    for _ in range(40):
        current_local = datetime.fromtimestamp(now[0], ZoneInfo("Asia/Yekaterinburg"))
        now[0] = (current_local.replace(hour=0, minute=0, second=0, microsecond=0)
                  + timedelta(days=1, hours=9)).timestamp()
        terminal = resume_short_profile_scoring(
            manifest_path=manifest_path, result_root=result_root, archive_root=archive_root,
            scorer=interrupt_once, clock=lambda: now[0], ledger_path=ledger_path,
        )
        if terminal["status"] == "ARCHIVED_WITH_SCORING_UNKNOWN":
            break
        assert terminal["status"] == "SCORING_PAUSED_BUDGET"
    else:
        raise AssertionError("UNKNOWN scoring route did not finish in the fake-clock horizon")

    first_task = manifest["tasks"][0]["task"]["task_id"]
    assert called.count((first_task, "codex_direct")) == 1
    assert len(called) == 24  # one UNKNOWN attempt plus 23 terminal scorer calls
    state = json.loads((result_root / "scoring-state.json").read_text())
    assert state["arms"][f"{first_task}--codex_direct"]["status"] == "SCORER_UNKNOWN"
    repeated = resume_short_profile_scoring(
        manifest_path=manifest_path, result_root=result_root, archive_root=archive_root,
        scorer=interrupt_once, clock=lambda: now[0], ledger_path=ledger_path,
    )
    assert repeated["status"] == "ARCHIVED_WITH_SCORING_UNKNOWN"
    assert len(called) == 24


def test_fast_scores_share_one_day_and_remain_consumed(tmp_path):
    path, results, archive, manifest = _prepare_frozen_short_series(tmp_path)
    ledger_path = tmp_path / "daily.sqlite3"
    now = [datetime(2026, 12, 23, 9, tzinfo=ZoneInfo("Asia/Yekaterinburg")).timestamp()]
    calls = []

    def fast_score(task_id, files):
        calls.append(task_id)
        now[0] += 30
        return 1.0

    outcome = resume_short_profile_scoring(
        manifest_path=path, result_root=results, archive_root=archive,
        scorer=fast_score, clock=lambda: now[0], ledger_path=ledger_path,
    )
    assert outcome["status"] == "ARCHIVED_AND_SCORED"
    assert len(calls) == 24
    ledger = DailyBudgetLedger(ledger_path, clock=lambda: now[0])
    try:
        assert ledger.snapshot()["used_seconds"] == 720
        assert not ledger.reserve_score(
            manifest_sha256=manifest["manifest_sha256"], task_id=calls[0],
            system="codex_direct", profile_id=manifest["execution_profile_id"],
        )["created"]
    finally:
        ledger.close()
