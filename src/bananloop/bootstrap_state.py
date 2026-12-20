"""Conservative durable state for bootstrap before a campaign database exists."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .registry import assert_safe_local_path


def bootstrap_status(root: Path) -> str:
    path = root / "bootstrap-state.json"
    assert_safe_local_path(path, "bootstrap state")
    try:
        if path.stat().st_size > 1024:
            return "UNKNOWN"
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "UNKNOWN"
    if state == {"version": 1, "status": "PAUSED_NEEDS_INPUT"}:
        return "PAUSED_NEEDS_INPUT"
    # STARTED can mean running, crashed, or a dispatched call with lost result.
    return "UNKNOWN"


def write_bootstrap_status(root: Path, status: str) -> None:
    if status not in {"STARTED", "PAUSED_NEEDS_INPUT"}:
        raise ValueError("invalid bootstrap state")
    root.mkdir(parents=True, exist_ok=True)
    path = root / "bootstrap-state.json"
    assert_safe_local_path(path, "bootstrap state")
    fd, temporary = tempfile.mkstemp(prefix=".bootstrap-state-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "status": status}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
