"""One-shot trusted worker for pinned public DEV scoring outside Codex sandbox."""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
WORKER_ERROR_SCHEMA = "bananloop-autonomous-v01-host-public-dev-worker-error-v1"
_CLEANUP_STATUS_ATTR = "_are_host_worker_cleanup_status"

# The supervisor starts this script with Python isolated mode. Re-enable only
# this source checkout for trusted benchmark-package imports; never add the
# candidate checkout or a path inherited through PYTHONPATH.
TRUSTED_REPOSITORY_ROOT = Path(__file__).resolve(strict=True).parents[2]
sys.path.insert(0, str(TRUSTED_REPOSITORY_ROOT))


def score_request(request: Any) -> dict[str, Any]:
    cleanup_status = "NOT_REQUIRED"
    try:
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

        temporary = tempfile.TemporaryDirectory(prefix="are-host-dev-input-")
        workspace = Path(temporary.name)
        result = None
        operation_error: BaseException | None = None
        candidate_path = Path(adapter["candidate_path"])
        try:
            if (candidate_path.is_absolute() or ".." in candidate_path.parts
                    or candidate_path.as_posix() != adapter["candidate_path"]):
                raise ValueError("candidate entrypoint path is unsafe")
            target = workspace / candidate_path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(candidate)
            target.chmod(0o400)
            # This one-shot process has no other concurrent work, so the standard
            # public CLI's cwd-based candidate lookup remains byte-for-byte unchanged.
            original_cwd = Path.cwd()
            try:
                os.chdir(workspace)
                result = score(
                    task_id=task["task_id"], candidate_path=candidate_path,
                    source_task=source_root, image=task["public_dev_image"],
                    image_id=task["public_dev_image_id"], timeout_seconds=timeout,
                )
            except BaseException as exc:
                operation_error = exc
            finally:
                try:
                    os.chdir(original_cwd)
                except OSError as exc:
                    operation_error = operation_error or exc
        except BaseException as exc:
            operation_error = operation_error or exc
        finally:
            try:
                temporary.cleanup()
            except OSError:
                cleanup_status = "UNKNOWN"
            else:
                cleanup_status = ("CLEAN" if not workspace.exists() and not workspace.is_symlink()
                                  else "UNKNOWN")
        if operation_error is not None:
            setattr(operation_error, _CLEANUP_STATUS_ATTR, cleanup_status)
            raise operation_error
        if cleanup_status != "CLEAN":
            error = RuntimeError("public DEV worker scratch cleanup could not be verified")
            setattr(error, _CLEANUP_STATUS_ATTR, cleanup_status)
            raise error
        if (not isinstance(result, dict) or result.get("status") != "GRADED"
                or result.get("task_id") != task.get("task_id")):
            raise ValueError("pinned public DEV scorer returned an invalid result")
        return result
    except BaseException as exc:
        if not hasattr(exc, _CLEANUP_STATUS_ATTR):
            setattr(exc, _CLEANUP_STATUS_ATTR, cleanup_status)
        raise


def failure_code_for_exception(exc: BaseException) -> str | None:
    """Return only an explicit bounded code or a recognized safe category."""
    code = getattr(exc, "failure_code", None)
    if isinstance(code, str) and re.fullmatch(r"PUBLIC_DEV_[A-Z0-9_]{1,72}", code):
        return code
    safe_categories = {
        "public_dev_timeout": "PUBLIC_DEV_EVALUATOR_TIMEOUT",
    }
    return safe_categories.get(getattr(exc, "safe_category", None))


def _is_safe_diagnostic(value: Any) -> bool:
    keys = {
        "stdout_bytes", "stdout_sha256_prefix_64k", "stdout_truncated",
        "stderr_bytes", "stderr_sha256_prefix_64k", "stderr_truncated",
    }
    if set(value) != keys:
        return False
    return all(
        type(value[f"{stream}_bytes"]) is int and 0 <= value[f"{stream}_bytes"] <= 2**31
        and isinstance(value[f"{stream}_sha256_prefix_64k"], str)
        and re.fullmatch(r"[0-9a-f]{64}", value[f"{stream}_sha256_prefix_64k"])
        and type(value[f"{stream}_truncated"]) is bool
        for stream in ("stdout", "stderr")
    )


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
        # Return only bounded error/cleanup classification, never host paths,
        # exception messages, or tracebacks to the candidate-facing wrapper.
        error = {"schema": WORKER_ERROR_SCHEMA, "status": "ERROR",
                 "error_class": type(exc).__name__,
                 "cleanup_status": getattr(exc, _CLEANUP_STATUS_ATTR, "NOT_REQUIRED")}
        failure_code = failure_code_for_exception(exc)
        if failure_code is not None:
            error["failure_code"] = failure_code
        diagnostic = getattr(exc, "diagnostic", None)
        if isinstance(diagnostic, dict) and _is_safe_diagnostic(diagnostic):
            error["diagnostic"] = diagnostic
        sys.stdout.write(json.dumps(error, sort_keys=True, separators=(",", ":")) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
