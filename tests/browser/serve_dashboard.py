from __future__ import annotations

import json
import tempfile
import os
import sys
from pathlib import Path

from bananloop.api import create_server
from bananloop.ui_studio import StudioLauncher


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="bananloop-dashboard-browser-") as repo:
        studio_e2e = os.environ.get("BANANLOOP_STUDIO_ENGINE_E2E") == "1"
        root = Path(repo)
        launcher_factory = None
        evidence_reader = None
        if studio_e2e:
            (root / ".bananloop-studio-owner").write_text("test harness\n", encoding="utf-8")
            (root / ".gitignore").write_text(".bananloop-studio/\n.test-data/\n", encoding="utf-8")
            os.environ["XDG_DATA_HOME"] = str(root / ".test-data")

            class E2ELauncher(StudioLauncher):
                def __init__(self, path):
                    def argv(workspace, plan, _prepare_only):
                        goal = plan["goal"].casefold()
                        scenario = "failure" if "failure" in goal else (
                            "stages" if "stages" in goal else "interruption")
                        return [sys.executable, str(Path(__file__).with_name("studio_engine_worker.py")),
                                str(workspace), plan["request_id"], scenario, plan["goal"]]
                    super().__init__(path, test_engine_argv_factory=argv)

            launcher_factory = E2ELauncher

            def evidence_reader(request_id):
                path = root / ".bananloop-studio" / f"e2e-{request_id}.json"
                try:
                    return json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return None
        server = create_server(
            repo, host="127.0.0.1", port=8765,
            token=None if studio_e2e else "browser-test-token",
            studio_mode=studio_e2e,
            _studio_launcher_factory=launcher_factory,
            _studio_test_evidence_reader=evidence_reader,
        )
        try:
            server.serve_forever(poll_interval=0.1)
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
