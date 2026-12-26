from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from benchmarks.autonomous_v01.daily_budget import (
    DailyBudgetError, DailyBudgetLedger, resolve_daily_ledger_path,
)


def epoch(local: str) -> float:
    return datetime.fromisoformat(local).replace(tzinfo=ZoneInfo("Asia/Yekaterinburg")).timestamp()


def test_daily_pair_reservation_is_durable_and_idempotent(tmp_path: Path):
    now = [epoch("2026-12-23T12:00:00")]
    path = tmp_path / "day.sqlite3"
    ledger = DailyBudgetLedger(path, clock=lambda: now[0])
    first = ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    assert first["used_seconds"] == 1260 and first["created"] is True
    repeat = ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    assert repeat["used_seconds"] == 1260 and repeat["created"] is False
    ledger.charge("prep-p1", 300, category="preparation")
    ledger.close()
    ledger = DailyBudgetLedger(path, clock=lambda: now[0])
    assert ledger.snapshot()["used_seconds"] == 1560
    with pytest.raises(DailyBudgetError, match="different parameters"):
        ledger.charge("prep-p1", 301, category="preparation")
    ledger.close()


def test_day_rollover_keeps_prior_unknown_reservation_without_repeating_it(tmp_path: Path):
    now = [epoch("2026-12-23T10:00:00")]
    path = tmp_path / "day.sqlite3"
    ledger = DailyBudgetLedger(path, clock=lambda: now[0])
    first = ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    assert first["created"] is True
    ledger.close()
    now[0] = epoch("2026-12-24T10:00:00")
    ledger = DailyBudgetLedger(path, clock=lambda: now[0])
    assert ledger.snapshot()["used_seconds"] == 0
    repeated = ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    assert repeated["used_seconds"] == 0 and repeated["created"] is False
    with pytest.raises(DailyBudgetError, match="moved backwards"):
        ledger._db.close()
        DailyBudgetLedger(path, clock=lambda: epoch("2026-12-23T23:58:00")).snapshot()


def test_refuses_partial_pair_and_over_budget_work(tmp_path: Path):
    ledger = DailyBudgetLedger(tmp_path / "day.sqlite3", clock=lambda: epoch("2026-12-23T10:00:00"))
    with pytest.raises(DailyBudgetError, match="profile"):
        ledger.reserve_pair("p1", profile_id="legacy-3600")
    ledger.charge("prep", 4200, category="preparation")
    with pytest.raises(DailyBudgetError, match="insufficient"):
        ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    ledger.close()


def test_pair_that_cannot_finish_before_midnight_is_not_started(tmp_path: Path):
    now = epoch("2026-12-23T23:59:00")
    ledger = DailyBudgetLedger(tmp_path / "day.sqlite3", clock=lambda: now)
    with pytest.raises(DailyBudgetError, match="midnight"):
        ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    assert ledger.snapshot()["used_seconds"] == 0
    ledger.close()


def test_score_is_prepaid_once_with_timeout_and_cleanup_margin(tmp_path: Path):
    now = [epoch("2026-12-23T09:00:00")]
    ledger = DailyBudgetLedger(tmp_path / "day.sqlite3", clock=lambda: now[0])
    reservation = ledger.reserve_score(
        manifest_sha256="a" * 64, task_id="task-one", system="codex_direct",
        profile_id="BL-043-12x2-600s-v1",
    )
    assert reservation["created"] is True
    assert reservation["used_seconds"] == 3900
    now[0] += 3600
    repeated = ledger.reserve_score(
        manifest_sha256="a" * 64, task_id="task-one", system="codex_direct",
        profile_id="BL-043-12x2-600s-v1",
    )
    assert repeated["created"] is False
    assert repeated["used_seconds"] == 3900
    ledger.close()


def test_score_refuses_to_start_if_its_full_deadline_cannot_fit_today(tmp_path: Path):
    now = epoch("2026-12-23T23:10:00")
    ledger = DailyBudgetLedger(tmp_path / "day.sqlite3", clock=lambda: now)
    with pytest.raises(DailyBudgetError, match="before midnight"):
        ledger.reserve_score(
            manifest_sha256="b" * 64, task_id="task-one", system="bananloop_full",
            profile_id="BL-043-12x2-600s-v1",
        )
    assert ledger.snapshot()["used_seconds"] == 0
    ledger.close()


def test_score_requires_full_timeout_when_exactly_1200_seconds_remain(tmp_path: Path):
    now = epoch("2026-12-23T09:00:00")
    ledger = DailyBudgetLedger(tmp_path / "day.sqlite3", clock=lambda: now)
    ledger.charge("prior-work", 4200, category="preparation")
    assert ledger.snapshot()["remaining_seconds"] == 1200
    with pytest.raises(DailyBudgetError, match="insufficient daily budget"):
        ledger.reserve_score(
            manifest_sha256="c" * 64, task_id="task-one", system="codex_direct",
            profile_id="BL-043-12x2-600s-v1",
        )
    ledger.close()


def test_exact_pair_budget_is_refused_when_cleanup_must_be_reserved(tmp_path: Path):
    now = epoch("2026-12-23T10:00:00")
    ledger = DailyBudgetLedger(tmp_path / "day.sqlite3", clock=lambda: now)
    ledger.charge("spent", 4200, category="preparation")
    assert ledger.snapshot()["remaining_seconds"] == 1200
    with pytest.raises(DailyBudgetError, match="cleanup reserve"):
        ledger.reserve_pair("p1", profile_id="BL-043-12x2-600s-v1")
    ledger.close()


def test_resolver_is_independent_of_run_roots(tmp_path: Path, monkeypatch):
    explicit = tmp_path / "shared" / "budget.sqlite3"
    monkeypatch.setenv("BANANLOOP_BL043_DAILY_LEDGER", str(explicit))
    first_run_root = tmp_path / "run-a"
    second_run_root = tmp_path / "run-b"
    assert resolve_daily_ledger_path() == resolve_daily_ledger_path()
    assert resolve_daily_ledger_path() != first_run_root / "daily-budget.sqlite3"
    assert resolve_daily_ledger_path() != second_run_root / "daily-budget.sqlite3"
    now = epoch("2026-12-23T10:00:00")
    ledger = DailyBudgetLedger(resolve_daily_ledger_path(), clock=lambda: now)
    ledger.charge("prep", 100, category="preparation")
    ledger.close()
    reopened = DailyBudgetLedger(resolve_daily_ledger_path(), clock=lambda: now)
    assert reopened.snapshot()["used_seconds"] == 100
    reopened.close()


def test_scored_pair_requires_both_windows_on_launch_day(tmp_path):
    now = [epoch("2026-12-23T12:00:00")]
    ledger = DailyBudgetLedger(tmp_path / "scored.sqlite3", clock=lambda: now[0])
    opts = dict(profile_id="BL-043-12x2-600s-v1", scoring_reserve_seconds=720)
    assert ledger.reserve_pair("probe", **opts)["used_seconds"] == 1980
    assert ledger.verify_pair_reservation("probe", **opts)["present"]
    for instant in ["2026-12-23T23:30:00", "2026-12-24T12:00:00"]:
        now[0] = epoch(instant)
        with pytest.raises(DailyBudgetError, match="current budget day"):
            ledger.verify_pair_reservation("probe", **opts)
    ledger.close()


def test_explicit_7200_override_preserves_existing_ledger_charges(tmp_path):
    now = epoch("2026-12-23T12:00:00")
    path = tmp_path / "day.sqlite3"
    ledger = DailyBudgetLedger(path, clock=lambda: now)
    ledger.charge("previous-work", 3508, category="preparation")
    assert ledger.snapshot()["limit_seconds"] == 5400
    ledger.close()

    # The override is caller scoped and reads the same durable rows.
    ledger = DailyBudgetLedger(path, clock=lambda: now, limit_seconds=7200)
    assert ledger.snapshot() == {"day": "2026-12-23", "used_seconds": 3508,
                                 "remaining_seconds": 3692, "limit_seconds": 7200}
    pair = ledger.reserve_pair("new-task:dispatch:pair", profile_id="BL-043-12x2-600s-v1",
                               scoring_reserve_seconds=720)
    assert pair["created"] is True and pair["used_seconds"] == 5488
    ledger.close()

    # A default caller still sees the historical cap and cannot authorize more work.
    ledger = DailyBudgetLedger(path, clock=lambda: now)
    assert ledger.snapshot()["used_seconds"] == 5488
    assert ledger.snapshot()["remaining_seconds"] == 0
    with pytest.raises(DailyBudgetError, match="insufficient"):
        ledger.charge("over-default", 1, category="other")
    ledger.close()


def test_daily_limit_override_rejects_unrecognized_values(tmp_path):
    with pytest.raises(ValueError, match="explicit 7200-second override"):
        DailyBudgetLedger(tmp_path / "invalid.sqlite3", limit_seconds=7201)


def test_evening_override_preserves_spending_and_expires(tmp_path):
    now = [epoch("2026-12-26T17:00:00")]
    path = tmp_path / "ledger.sqlite3"
    ledger = DailyBudgetLedger(path, clock=lambda: now[0], limit_seconds=14100)
    ledger.charge("prior", 11898, category="other")
    ledger.close()
    ledger = DailyBudgetLedger(path, clock=lambda: now[0], limit_seconds=14100)
    assert ledger.snapshot()["remaining_seconds"] == 2202
    now[0] = epoch("2026-12-27T00:00:00")
    with pytest.raises(DailyBudgetError, match="authorized day"):
        ledger.snapshot()
    ledger.close()


def test_extended_window_keeps_prior_charges_and_expires(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from benchmarks.autonomous_v01.daily_budget import DailyBudgetLedger, DailyBudgetError

    instant = [datetime(2026, 12, 26, 22, tzinfo=ZoneInfo('Asia/Yekaterinburg')).timestamp()]
    path = tmp_path / 'ledger.sqlite3'
    ledger = DailyBudgetLedger(path, clock=lambda: instant[0], limit_seconds=14100)
    ledger.charge('existing', 13881, category='other')
    ledger.close()
    ledger = DailyBudgetLedger(path, clock=lambda: instant[0], limit_seconds=18000)
    assert ledger.snapshot()['remaining_seconds'] == 4119
    instant[0] = datetime(2026, 12, 28, tzinfo=ZoneInfo('Asia/Yekaterinburg')).timestamp()
    with pytest.raises(DailyBudgetError, match='authorized window'):
        ledger.snapshot()
    ledger.close()


def test_extended_window_reserves_full_pair_before_midnight(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from benchmarks.autonomous_v01.daily_budget import DailyBudgetLedger

    instant = [datetime(2026, 12, 26, 23, 45, tzinfo=ZoneInfo('Asia/Yekaterinburg')).timestamp()]
    ledger = DailyBudgetLedger(tmp_path / 'ledger.sqlite3', clock=lambda: instant[0], limit_seconds=18000)
    result = ledger.reserve_pair('one-pair', profile_id='BL-043-12x2-600s-v1', cleanup_reserve_seconds=60, scoring_reserve_seconds=720)
    assert result['created'] is True
    assert ledger.snapshot()['used_seconds'] == 1980
    assert ledger.verify_pair_reservation('one-pair', profile_id='BL-043-12x2-600s-v1', cleanup_reserve_seconds=60, scoring_reserve_seconds=720)['present']
    instant[0] = datetime(2026, 12, 27, 0, 1, tzinfo=ZoneInfo('Asia/Yekaterinburg')).timestamp()
    assert ledger.verify_pair_reservation('one-pair', profile_id='BL-043-12x2-600s-v1', cleanup_reserve_seconds=60, scoring_reserve_seconds=720)['present']
    assert ledger.reserve_pair('one-pair', profile_id='BL-043-12x2-600s-v1', cleanup_reserve_seconds=60, scoring_reserve_seconds=720)['created'] is False
    ledger.close()
