from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def offline_lease_supervision(monkeypatch, tmp_path):
    """Inject non-isolating lease stubs only into Windows offline logic tests.

    The fixture is opt-in. Linux keeps the real systemd/cgroup backend, and
    process-lifecycle tests must not request this fixture.
    """
    if os.name != "nt":
        return

    plugin_root = Path(__file__).parent / "plugins"
    private_root = tmp_path / "offline-test-lease-scopes"
    private_root.mkdir()
    monkeypatch.syspath_prepend(str(plugin_root))
    current_pythonpath = os.environ.get("PYTHONPATH", "")
    path_entries = [str(plugin_root), *filter(None, current_pythonpath.split(os.pathsep))]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(dict.fromkeys(path_entries)))
    monkeypatch.setenv("BANANLOOP_TEST_OFFLINE_LEASE_SUPERVISION", "1")
    monkeypatch.setenv("BANANLOOP_TEST_OFFLINE_LEASE_ROOT", str(private_root))

    from offline_lease_supervision import install

    install(root=private_root, monkeypatch=monkeypatch)
