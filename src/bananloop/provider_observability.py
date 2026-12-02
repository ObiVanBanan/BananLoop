"""Durable write-ahead evidence for fenced provider dispatches."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import utc_now


class ProviderDispatchDeadlineExpired(RuntimeError):
    """The provider request reached its durable dispatch boundary too late."""


def check_provider_dispatch_deadline(deadline_epoch: float | None) -> float:
    """Check the inherited deadline at the just-in-time local HTTP-call gate."""
    checked_epoch = time.time()
    if deadline_epoch is not None and checked_epoch >= float(deadline_epoch):
        raise ProviderDispatchDeadlineExpired(
            "campaign deadline expired before provider HTTP request invocation"
        )
    return checked_epoch


def record_provider_dispatch(database: Path, dispatch: dict[str, Any], *,
                             deadline_epoch: float | None) -> None:
    """Persist a unique provider dispatch boundary, fenced by the campaign deadline.

    This is a durable admission intent, not proof of HTTP invocation or remote
    provider acceptance. A separate just-in-time gate runs after this transaction
    and immediately before `connection.request`; a killed process remains UNKNOWN.
    """
    conn = sqlite3.connect(database, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        admitted_epoch = check_provider_dispatch_deadline(deadline_epoch)
        timestamp = utc_now()
        payload = {
            **dispatch,
            "admitted_at_epoch": admitted_epoch,
            "admitted_at_utc": timestamp,
            "task_deadline_epoch": deadline_epoch,
        }
        conn.execute(
            "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
            ("V2_PROVIDER_DISPATCH_ADMITTED",
             json.dumps(payload, sort_keys=True, separators=(",", ":")), timestamp),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def record_local_http_invocation(database: Path, invocation: dict[str, Any], *,
                                 deadline_epoch: float | None) -> None:
    """Persist the adapter's local HTTP-call entry timestamp before socket work.

    The timestamp is sampled by the caller at entry to the wrapper that invokes
    HTTPConnection.request. It is not a provider receipt or socket-send timestamp.
    """
    invoked_epoch = invocation.get("local_http_invoked_at_epoch")
    if (isinstance(invoked_epoch, bool)
            or not isinstance(invoked_epoch, (int, float))):
        raise ValueError("local HTTP invocation timestamp is invalid")
    if deadline_epoch is not None and float(invoked_epoch) >= float(deadline_epoch):
        raise ProviderDispatchDeadlineExpired(
            "campaign deadline expired before local HTTP request invocation"
        )
    invoked_utc = datetime.fromtimestamp(float(invoked_epoch), timezone.utc).isoformat()
    payload = {
        **invocation,
        "local_http_invoked_at_utc": invoked_utc,
        "task_deadline_epoch": deadline_epoch,
    }
    conn = sqlite3.connect(database, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
            ("V2_LOCAL_HTTP_REQUEST_INVOKED",
             json.dumps(payload, sort_keys=True, separators=(",", ":")), invoked_utc),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
