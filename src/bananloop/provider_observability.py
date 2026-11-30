"""Durable write-ahead evidence for fenced provider dispatches."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .contracts import utc_now


class ProviderDispatchDeadlineExpired(RuntimeError):
    """The provider request reached its durable dispatch boundary too late."""


def record_provider_dispatch(database: Path, dispatch: dict[str, Any], *,
                             deadline_epoch: float | None) -> None:
    """Persist a unique provider dispatch boundary, fenced by the campaign deadline.

    This event commits before the HTTP request is invoked. A process killed after
    it leaves a durable start record while its outcome and usage remain UNKNOWN.
    """
    conn = sqlite3.connect(database, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        started_epoch = time.time()
        if deadline_epoch is not None and started_epoch >= float(deadline_epoch):
            raise ProviderDispatchDeadlineExpired(
                "campaign deadline expired before provider dispatch"
            )
        timestamp = utc_now()
        payload = {
            **dispatch,
            "dispatch_started_at_epoch": started_epoch,
            "dispatch_started_at_utc": timestamp,
            "task_deadline_epoch": deadline_epoch,
        }
        conn.execute(
            "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
            ("V2_PROVIDER_DISPATCH_STARTED",
             json.dumps(payload, sort_keys=True, separators=(",", ":")), timestamp),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
