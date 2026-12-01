"""Load test-only helpers in subprocesses explicitly opted in by a fixture."""
from __future__ import annotations

import os
from pathlib import Path


if os.environ.get("BANANLOOP_TEST_OFFLINE_LEASE_SUPERVISION") == "1":
    from offline_lease_supervision import install

    root = os.environ.get("BANANLOOP_TEST_OFFLINE_LEASE_ROOT")
    if not root:
        raise RuntimeError("offline lease test injection requires its private test root")
    install(root=Path(root))
