"""One-shot trusted worker for pinned public DEV scoring outside Codex sandbox."""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

MAX_CANDIDATE_BYTES = 2 * 1024 * 1024

# The supervisor starts this script with Python isolated mode. Re-enable only
# this source checkout for trusted benchmark-package imports; never add the
# candidate checkout or a path inherited through PYTHONPATH.
TRUSTED_REPOSITORY_ROOT = Path(__file__).resolve(strict=True).parents[2]
sys.path.insert(0, str(TRUSTED_REPOSITORY_ROOT))


def score_request(request: Any) -> dict[str, Any]:
    if (not isinstance(request, dict)
            or request.get("schema") != "bananloop-autonomous-v01-host-public-dev-worker-v1"):
        raise ValueError("host evaluator worker request is malformed")
    task = request.get("task")
    if not isinstance(task, dict):
        raise ValueError("task pin is malformed")
    adapter = task.get("adapter")
    if not isinstance(adapter, dict) or not isinstance(adapter.get("candidate_path"), str):
        raise ValueError("candidate entrypoint pin is malformed")
    try:
        candidate = base64.b64decode(request["candidate_base64"], validate=True)
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("candidate snapshot is malformed") from exc
    if not candidate or len(candidate) > MAX_CANDIDATE_BYTES:
        raise ValueError("candidate snapshot is empty or oversized")
    timeout = request.get("timeout_seconds")
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("public DEV timeout is outside the pinned limit")
    source_root = Path(request.get("source_task_root", ""))
    if source_root.is_symlink() or not source_root.is_dir():
        raise ValueError("pinned public task source is missing or unsafe")

    from benchmarks.autoresearchexam.public_dev_cli import score

    with tempfile.TemporaryDirectory(prefix="are-host-dev-input-") as temporary:
        workspace = Path(temporary)
        candidate_path = Path(adapter["candidate_path"])
        if (candidate_path.is_absolute() or ".." in candidate_path.parts
                or candidate_path.as_posix() != adapter["candidate_path"]):
            raise ValueError("candidate entrypoint path is unsafe")
        target = workspace / candidate_path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(candidate)
        target.chmod(0o400)
        # This one-shot process has no other concurrent work, so the standard
        # public CLI's usual cwd-based candidate lookup remains byte-for-byte
        # unchanged.
        original_cwd = Path.cwd()
        try:
            os.chdir(workspace)
            result = score(
                task_id=task["task_id"], candidate_path=candidate_path,
                source_task=source_root, image=task["public_dev_image"],
                image_id=task["public_dev_image_id"], timeout_seconds=timeout,
            )
        finally:
            # The worker is normally a one-shot subprocess, but restoring cwd
            # also makes the callable safe for in-process tests and callers.
            os.chdir(original_cwd)
    if (not isinstance(result, dict) or result.get("status") != "GRADED"
            or result.get("task_id") != task.get("task_id")):
        raise ValueError("pinned public DEV scorer returned an invalid result")
    return result


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_CANDIDATE_BYTES * 2 + 1024 * 1024)
        if len(raw) >= MAX_CANDIDATE_BYTES * 2 + 1024 * 1024:
            raise ValueError("host evaluator worker request is oversized")
        request = json.loads(raw.decode("utf-8"))
        result = score_request(request)
        sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n")
        return 0
    except BaseException as exc:
        # Keep host paths, traces, and runtime details out of the candidate-visible
        # response; the supervisor records only the error class in its receipt.
        sys.stderr.write(type(exc).__name__ + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
