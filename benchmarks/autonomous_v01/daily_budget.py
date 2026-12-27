"""Durable, fail-closed daily wall-clock budget for the BL-043 short series.

Reservations are permanent accounting entries: after an arm may have started,
the caller must never release its reservation, including after UNKNOWN outcomes.
All timestamps are UTC epochs; budget days are derived in Asia/Yekaterinburg.
"""
from __future__ import annotations

import math
import sqlite3
import time
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

DAILY_LIMIT_SECONDS = 5400
OVERRIDE_LIMIT_SECONDS = 7200
EVENING_LIMIT_SECONDS = 14100  # one additional pair in the authorized 26 Dec window
EXTENDED_LIMIT_SECONDS = 18000
CLASSIC_SERIES_LIMIT_SECONDS = 43200  # explicit extended classic Engine series only
LOCAL_ZONE = ZoneInfo("Asia/Yekaterinburg")
PAIR_ARM_SECONDS = 600
DEFAULT_CLEANUP_RESERVE_SECONDS = 60
DEFAULT_SCORE_OVERHEAD_RESERVE_SECONDS = 300
SCORE_TIMEOUT_SECONDS = 3600
LEDGER_PATH_ENV = "BANANLOOP_BL043_DAILY_LEDGER"


def resolve_daily_ledger_path(*, configured_path: str | Path | None = None) -> Path:
    """Resolve one durable ledger shared across run/result roots.

    An explicit configuration wins, then the dedicated environment variable,
    then a stable per-user state directory. The supplied path must not be
    beneath a caller's run root; callers may pass that root for validation.
    """
    selected = configured_path or os.environ.get(LEDGER_PATH_ENV)
    if selected:
        return Path(selected).expanduser().resolve(strict=False)
    return Path.home() / ".local" / "state" / "bananloop" / "bl043" / "daily-budget.sqlite3"


class DailyBudgetError(RuntimeError):
    """The daily ledger is corrupt, rolled back, or lacks room for work."""


class DailyBudgetLedger:
    """SQLite-backed idempotent reservations and elapsed-time charges.

    A reservation for a complete pair charges both profile arm deadlines and
    its declared overhead at once. Preparation is charged with ``charge``;
    each final score call uses ``reserve_score`` before it starts. Reservations
    are permanent and idempotent. The supplied clock makes offline transition
    tests deterministic.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time,
                 limit_seconds: int = DAILY_LIMIT_SECONDS):
        if type(limit_seconds) is not int or limit_seconds not in {DAILY_LIMIT_SECONDS, OVERRIDE_LIMIT_SECONDS, EVENING_LIMIT_SECONDS, EXTENDED_LIMIT_SECONDS, CLASSIC_SERIES_LIMIT_SECONDS}:
            raise ValueError("unsupported BL-043 daily limit; use the default, explicit 7200-second override, or an authorized series window")
        self.limit_seconds = limit_seconds
        self.path = Path(path)
        if self.path.is_symlink():
            raise DailyBudgetError("daily budget ledger cannot be a symlink")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("CREATE TABLE IF NOT EXISTS charges ("
                         "charge_id TEXT PRIMARY KEY, day TEXT NOT NULL, "
                         "seconds INTEGER NOT NULL CHECK(seconds > 0), "
                         "category TEXT NOT NULL, created_epoch REAL NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS clock_guard ("
                         "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                         "max_epoch REAL NOT NULL)")
        self._db.execute("INSERT OR IGNORE INTO clock_guard VALUES (1, ?)", (float(self.clock()),))

    def close(self) -> None:
        self._db.close()

    def _now(self) -> tuple[float, str]:
        now = float(self.clock())
        if now < 0:
            raise DailyBudgetError("clock returned an invalid timestamp")
        row = self._db.execute("SELECT max_epoch FROM clock_guard WHERE singleton=1").fetchone()
        if row and now < float(row[0]):
            raise DailyBudgetError("clock moved backwards; refusing daily budget reset")
        self._db.execute("UPDATE clock_guard SET max_epoch=max(max_epoch, ?) WHERE singleton=1", (now,))
        day = datetime.fromtimestamp(now, timezone.utc).astimezone(LOCAL_ZONE).date().isoformat()
        if self.limit_seconds == EXTENDED_LIMIT_SECONDS and not ("2026-12-26" <= day <= "2026-12-27"):
            raise DailyBudgetError("extended override outside the authorized window")
        if self.limit_seconds == EVENING_LIMIT_SECONDS and day != "2026-12-26":
            raise DailyBudgetError("evening override outside the authorized day")
        return now, day

    def snapshot(self) -> dict[str, int | str]:
        now, day = self._now()
        used = int(self._db.execute("SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?",
                                    (day,)).fetchone()[0])
        return {"day": day, "used_seconds": used,
                "remaining_seconds": max(0, self.limit_seconds - used),
                "limit_seconds": self.limit_seconds}

    def _add(self, charge_id: str, seconds: int, category: str) -> dict[str, int | str]:
        if not isinstance(charge_id, str) or not charge_id or not isinstance(category, str) or not category:
            raise ValueError("charge ID and category are required")
        if type(seconds) is not int or seconds <= 0:
            raise ValueError("charge seconds must be a positive integer")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            now, day = self._now()
            existing = self._db.execute("SELECT day, seconds, category FROM charges WHERE charge_id=?",
                                        (charge_id,)).fetchone()
            if existing:
                # The same operation may be resumed on a later day. Its
                # original reservation remains charged to its original day;
                # repeating an UNKNOWN or consumed pair must not launch it or
                # charge that pair again.
                if existing[1:] != (seconds, category):
                    raise DailyBudgetError("charge ID was already used with different parameters")
            else:
                used = int(self._db.execute("SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?",
                                            (day,)).fetchone()[0])
                if used + seconds > self.limit_seconds:
                    raise DailyBudgetError("insufficient daily budget; pause until a later Yekaterinburg day")
                self._db.execute("INSERT INTO charges VALUES (?, ?, ?, ?, ?)",
                                 (charge_id, day, seconds, category, now))
            used = int(self._db.execute("SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?",
                                        (day,)).fetchone()[0])
            self._db.execute("COMMIT")
            return {"day": day, "used_seconds": used,
                    "remaining_seconds": self.limit_seconds-used,
                    "limit_seconds": self.limit_seconds}
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def reserve_pair(self, pair_id: str, *, profile_id: str,
                     cleanup_reserve_seconds: int = DEFAULT_CLEANUP_RESERVE_SECONDS,
                     scoring_reserve_seconds: int = 0, now_epoch: float | None = None) -> dict[str, int | str | bool]:
        if profile_id != "BL-043-12x2-600s-v1":
            raise DailyBudgetError("daily pair reservation requires the pinned BL-043 short profile")
        if type(scoring_reserve_seconds) is not int or scoring_reserve_seconds < 0:
            raise ValueError("invalid scoring reserve")
        if type(cleanup_reserve_seconds) is not int or cleanup_reserve_seconds <= 0:
            raise ValueError("a positive cleanup reserve is required")
        # Include every non-arm stage and cleanup before authorizing a pair.
        # Reading the clock inside the same immediate transaction serializes
        # competing starts and binds the reservation to exactly one local day.
        charge_id = f"pair:{pair_id}"
        seconds = 2 * PAIR_ARM_SECONDS + cleanup_reserve_seconds + scoring_reserve_seconds
        self._db.execute("BEGIN IMMEDIATE")
        try:
            now, day = self._now()
            if now_epoch is not None and abs(float(now_epoch) - now) > 1:
                raise DailyBudgetError("pair-start clock does not match the durable ledger clock")
            existing = self._db.execute(
                "SELECT day, seconds, category FROM charges WHERE charge_id=?", (charge_id,)
            ).fetchone()
            if existing:
                if existing[1:] != (seconds, "whole_pair_reservation"):
                    raise DailyBudgetError("pair reservation ID was already used with different parameters")
                used = int(self._db.execute(
                    "SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?", (day,)
                ).fetchone()[0])
                self._db.execute("COMMIT")
                return {"day": day, "used_seconds": used,
                        "remaining_seconds": self.limit_seconds-used,
                        "limit_seconds": self.limit_seconds, "created": False}
            # Do not begin a pair whose reserved execution/cleanup window runs
            # into the next local day. Resume is a new scheduling decision.
            local = datetime.fromtimestamp(now, timezone.utc).astimezone(LOCAL_ZONE)
            day_end = datetime.combine(local.date(), datetime.min.time(), LOCAL_ZONE).timestamp() + 86400
            if now + seconds > day_end and self.limit_seconds != EXTENDED_LIMIT_SECONDS:
                raise DailyBudgetError("insufficient time before Yekaterinburg midnight; pause pair")
            used = int(self._db.execute(
                "SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?", (day,)
            ).fetchone()[0])
            if used + seconds > self.limit_seconds:
                raise DailyBudgetError("insufficient daily budget including cleanup reserve; pause")
            self._db.execute("INSERT INTO charges VALUES (?, ?, ?, ?, ?)",
                             (charge_id, day, seconds, "whole_pair_reservation", now))
            used += seconds
            self._db.execute("COMMIT")
            return {"day": day, "used_seconds": used,
                    "remaining_seconds": self.limit_seconds-used,
                    "limit_seconds": self.limit_seconds, "created": True}
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def charge(self, charge_id: str, seconds: int, *, category: str) -> dict[str, int | str]:
        """Account preparation, scoring, cleanup, or other non-arm work."""
        if category not in {"preparation", "scoring", "cleanup", "other"}:
            raise ValueError("unsupported daily charge category")
        return self._add(f"work:{charge_id}", seconds, category)

    def verify_pair_reservation(self, pair_id: str, *, profile_id: str,
                                cleanup_reserve_seconds: int = DEFAULT_CLEANUP_RESERVE_SECONDS,
                                scoring_reserve_seconds: int = 0
                                ) -> dict[str, int | str | bool]:
        """Read an existing short-profile reservation without authorizing replay."""
        if profile_id != "BL-043-12x2-600s-v1" or not isinstance(pair_id, str) or not pair_id:
            raise DailyBudgetError("daily pair reservation verification requires the pinned short profile")
        if type(scoring_reserve_seconds) is not int or scoring_reserve_seconds < 0:
            raise ValueError("invalid scoring reserve")
        if type(cleanup_reserve_seconds) is not int or cleanup_reserve_seconds <= 0:
            raise ValueError("a positive cleanup reserve is required")
        now, day = self._now()
        row = self._db.execute("SELECT day, seconds, category, created_epoch FROM charges WHERE charge_id=?",
                               (f"pair:{pair_id}",)).fetchone()
        expected = 2 * PAIR_ARM_SECONDS + cleanup_reserve_seconds + scoring_reserve_seconds
        if row is None or row[1] != expected or row[2] != "whole_pair_reservation":
            raise DailyBudgetError("short-profile daily pair reservation is missing or mismatched")
        end_day = datetime.fromtimestamp(now + expected - 0.000001, LOCAL_ZONE).date().isoformat()
        if self.limit_seconds == EXTENDED_LIMIT_SECONDS:
            if now > row[3] + expected or day not in {row[0], datetime.fromtimestamp(row[3] + expected, LOCAL_ZONE).date().isoformat()}:
                raise DailyBudgetError("extended pair reservation expired")
        elif row[0] != day or end_day != day:
            raise DailyBudgetError("pair reservation no longer fits the current budget day")
        return {"present": True, "day": row[0], "seconds": row[1], "category": row[2],
                "created_epoch": row[3], "current_day": day, "verified_at_epoch": now}

    def verify_charge(self, charge_id: str, seconds: int, *, category: str) -> bool:
        """Verify a previously recorded stage charge without repeating it."""
        if not isinstance(charge_id, str) or not charge_id or type(seconds) is not int or seconds <= 0:
            raise ValueError("charge ID and positive whole seconds are required")
        row = self._db.execute("SELECT seconds, category FROM charges WHERE charge_id=?",
                               (f"work:{charge_id}",)).fetchone()
        if row != (seconds, category):
            raise DailyBudgetError("daily stage charge is missing or mismatched")
        return True

    def reserve_score(self, *, manifest_sha256: str, task_id: str, system: str,
                      profile_id: str, timeout_seconds: int = SCORE_TIMEOUT_SECONDS,
                      cleanup_reserve_seconds: int = DEFAULT_SCORE_OVERHEAD_RESERVE_SECONDS
                      ) -> dict[str, int | str | bool]:
        """Prepay one bounded scorer call before it starts; exactly-once by arm.

        A duplicate reservation returns ``created=False`` and never authorizes
        a retry. The full scorer deadline and cleanup margin must fit before
        the current local midnight and inside today's remaining budget.
        """
        if profile_id != "BL-043-12x2-600s-v1":
            raise DailyBudgetError("scoring reservation requires the pinned BL-043 short profile")
        if (not isinstance(manifest_sha256, str) or len(manifest_sha256) != 64
                or any(char not in "0123456789abcdef" for char in manifest_sha256)
                or not isinstance(task_id, str) or not task_id
                or system not in {"codex_direct", "bananloop_full"}):
            raise ValueError("score reservation identity is malformed")
        if type(timeout_seconds) is not int or timeout_seconds != SCORE_TIMEOUT_SECONDS:
            raise ValueError("score timeout is pinned to 3600 seconds")
        if type(cleanup_reserve_seconds) is not int or cleanup_reserve_seconds <= 0:
            raise ValueError("a positive score cleanup reserve is required")
        charge_id = f"score:{manifest_sha256}:{task_id}:{system}"
        seconds = timeout_seconds + cleanup_reserve_seconds
        self._db.execute("BEGIN IMMEDIATE")
        try:
            now, day = self._now()
            existing = self._db.execute(
                "SELECT day, seconds, category FROM charges WHERE charge_id=?", (charge_id,)
            ).fetchone()
            category = "score_arm_reservation"
            if existing:
                if existing[2] == "score_completed":
                    used = self._db.execute(
                        "SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?", (day,)
                    ).fetchone()[0]
                    self._db.execute("COMMIT")
                    return {"day": day, "used_seconds": used,
                            "remaining_seconds": self.limit_seconds-used,
                            "limit_seconds": self.limit_seconds, "created": False}
                if existing[1:] != (seconds, category):
                    raise DailyBudgetError("score reservation ID was already used with different parameters")
                used = int(self._db.execute(
                    "SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?", (day,)
                ).fetchone()[0])
                self._db.execute("COMMIT")
                return {"day": day, "used_seconds": used,
                        "remaining_seconds": self.limit_seconds-used,
                        "limit_seconds": self.limit_seconds, "created": False}
            local = datetime.fromtimestamp(now, timezone.utc).astimezone(LOCAL_ZONE)
            day_end = datetime.combine(local.date(), datetime.min.time(), LOCAL_ZONE).timestamp() + 86400
            if now + seconds > day_end and self.limit_seconds != EXTENDED_LIMIT_SECONDS:
                raise DailyBudgetError("scorer deadline and cleanup cannot fit before midnight; defer scoring")
            used = int(self._db.execute(
                "SELECT COALESCE(SUM(seconds), 0) FROM charges WHERE day=?", (day,)
            ).fetchone()[0])
            if used + seconds > self.limit_seconds:
                raise DailyBudgetError("insufficient daily budget for scorer deadline and cleanup; defer scoring")
            self._db.execute("INSERT INTO charges VALUES (?, ?, ?, ?, ?)",
                             (charge_id, day, seconds, category, now))
            used += seconds
            self._db.execute("COMMIT")
            return {"day": day, "used_seconds": used,
                    "remaining_seconds": self.limit_seconds-used,
                    "limit_seconds": self.limit_seconds, "created": True}
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def settle_completed_score(self, *, manifest_sha256: str, task_id: str, system: str,
                               elapsed_seconds: int) -> None:
        """Settle only after the terminal score is durable. Keep its one-use key."""
        if type(elapsed_seconds) is not int or elapsed_seconds < 1:
            raise ValueError("elapsed score time must be positive whole seconds")
        key = f"score:{manifest_sha256}:{task_id}:{system}"
        self._db.execute("BEGIN IMMEDIATE")
        try:
            now, day = self._now()
            row = self._db.execute(
                "SELECT day, seconds, category, created_epoch FROM charges WHERE charge_id=?", (key,)
            ).fetchone()
            if not row or row[2] != "score_arm_reservation" or row[0] != day:
                raise DailyBudgetError("missing, expired or settled score reservation")
            charged = max(elapsed_seconds, math.ceil(now - row[3]))
            if charged > row[1]:
                raise DailyBudgetError("scoring exceeded its reserved window")
            self._db.execute(
                "UPDATE charges SET seconds=?, category='score_completed' WHERE charge_id=?",
                (charged, key),
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
