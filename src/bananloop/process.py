from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(slots=True)
class ProcessResult:
    returncode: int
    stdout: str | bytes
    stderr: str | bytes


class ProcessError(RuntimeError):
    def __init__(self, message: str, result: ProcessResult | None = None):
        super().__init__(message)
        self.result = result


class ProcessCancelled(RuntimeError):
    """Campaign control, deliberately distinct from an infrastructure failure."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_control: ContextVar[Callable[[], str | None] | None] = ContextVar("process_control", default=None)


@contextmanager
def process_control(check: Callable[[], str | None]):
    token = _control.set(check)
    try:
        yield
    finally:
        _control.reset(token)


def check_process_control() -> None:
    check = _control.get()
    reason = check() if check else None
    if reason:
        raise ProcessCancelled(reason)


def process_group_options() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def terminate_process_tree(proc: subprocess.Popen) -> None:
    """Terminate only the process group created for this invocation."""
    if os.name == "nt":
        # Windows sandbox/job boundaries can deny taskkill even for a child we
        # started. CTRL_BREAK reaches the CREATE_NEW_PROCESS_GROUP members first
        # and lets wrappers such as cmd.exe and their descendants exit together.
        try:
            os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
        except (OSError, ValueError):
            pass
        try:
            proc.communicate(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        # Give wrappers a short graceful window, then kill the whole group.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        graceful_deadline = time.monotonic() + 0.5
        while time.monotonic() < graceful_deadline and _process_group_running(proc.pid):
            time.sleep(0.02)
        if _process_group_running(proc.pid):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    if proc.poll() is None:
        proc.kill()
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
    if os.name != "nt" and _process_group_running(proc.pid):
        raise ProcessError("process group termination could not be confirmed")


def _process_group_running(pgid: int) -> bool:
    """Conservatively check for live members; Linux zombies are not running."""
    procfs = Path("/proc")
    if procfs.is_dir():
        try:
            for entry in procfs.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat_line = (entry / "stat").read_text(encoding="ascii")
                    fields = stat_line[stat_line.rfind(")") + 2:].split()
                    if len(fields) > 2 and int(fields[2]) == pgid and fields[0] != "Z":
                        return True
                except (FileNotFoundError, PermissionError, ValueError):
                    continue
            return False
        except OSError:
            pass
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_process(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    input_text: str | None = None,
    input_bytes: bytes | None = None,
    binary: bool = False,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> ProcessResult:
    if input_text is not None and input_bytes is not None:
        raise ValueError("provide either input_text or input_bytes, not both")
    if input_bytes is not None and not binary:
        raise ValueError("input_bytes requires binary=True")
    if binary and input_text is not None:
        raise ValueError("input_text cannot be used with binary=True")
    check_process_control()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE if input_text is not None or input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=not binary,
            **({"encoding": "utf-8", "errors": "replace"} if not binary else {}),
            shell=False,
            env=env,
            **process_group_options(),
        )
    except OSError as exc:
        raise ProcessError(f"cannot start process: {argv!r}: {exc}") from exc
    deadline = time.monotonic() + timeout
    pending_input = input_bytes if binary else input_text
    try:
        while True:
            check_process_control()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProcessError(f"process timed out after {timeout}s: {argv!r}")
            try:
                stdout, stderr = proc.communicate(input=pending_input, timeout=min(0.1, remaining))
                check_process_control()
                break
            except subprocess.TimeoutExpired:
                pending_input = None
    finally:
        # Also clean children left behind after a successful parent exit.
        terminate_process_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    result = ProcessResult(proc.returncode, stdout, stderr)
    if check and result.returncode != 0:
        details: list[str] = []
        if result.stdout.strip():
            output = result.stdout[-4000:]
            details.append("stdout:\n" + (output.decode("utf-8", "replace") if isinstance(output, bytes) else output.rstrip()))
        if result.stderr.strip():
            output = result.stderr[-4000:]
            details.append("stderr:\n" + (output.decode("utf-8", "replace") if isinstance(output, bytes) else output.rstrip()))
        suffix = "\n" + "\n".join(details) if details else ""
        raise ProcessError(
            f"process failed with exit code {result.returncode}: {argv!r}{suffix}",
            result,
        )
    return result


def parse_json_output(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProcessError(f"expected JSON output, got: {text[:500]!r}") from exc
    if not isinstance(data, dict):
        raise ProcessError("expected top-level JSON object")
    return data
