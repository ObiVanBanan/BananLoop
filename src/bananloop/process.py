from __future__ import annotations

import base64
import json
import os
import signal
import socket
import subprocess
import sys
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
_process_scope: ContextVar[str | None] = ContextVar("process_scope", default=None)
_require_process_scope: ContextVar[bool] = ContextVar("require_process_scope", default=False)


@contextmanager
def process_control(check: Callable[[], str | None], *, process_scope: str | None = None,
                    require_process_scope: bool = False):
    token = _control.set(check)
    scope_token = _process_scope.set(process_scope)
    required_token = _require_process_scope.set(require_process_scope)
    try:
        yield
    finally:
        _require_process_scope.reset(required_token)
        _process_scope.reset(scope_token)
        _control.reset(token)


def check_process_control() -> None:
    check = _control.get()
    reason = check() if check else None
    if reason:
        raise ProcessCancelled(reason)


_GATED_EXEC = """
import base64, json, os, socket, sys
control = socket.socket(fileno=int(sys.argv[1]))
if control.recv(1) != b'G':
    raise SystemExit(125)
control.close()
payload = json.loads(base64.urlsafe_b64decode(sys.argv[2].encode('ascii')))
env = os.environ if payload['env'] is None else payload['env']
os.execvpe(payload['argv'][0], payload['argv'], env)
"""


def start_managed_process(argv: list[str], **kwargs) -> subprocess.Popen:
    """Start a child, durably attach it, then release it to execute its command."""
    check_process_control()
    scope = _process_scope.get()
    if scope is None:
        if _require_process_scope.get():
            raise ProcessError("lease worker has no crash-survivable cgroup v2 process scope")
        return subprocess.Popen(argv, **kwargs)

    from .process_cgroup import attach_process

    parent_socket, child_socket = socket.socketpair()
    child_socket.set_inheritable(True)
    env = kwargs.get("env")
    payload = json.dumps({"argv": argv, "env": env}, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii")
    pass_fds = tuple(kwargs.pop("pass_fds", ())) + (child_socket.fileno(),)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", _GATED_EXEC, str(child_socket.fileno()), encoded],
            pass_fds=pass_fds, **kwargs,
        )
    except Exception:
        parent_socket.close()
        child_socket.close()
        raise
    child_socket.close()
    try:
        attach_process(scope, proc.pid)
        check_process_control()
        parent_socket.sendall(b"G")
    except Exception as exc:
        parent_socket.close()
        terminate_process_tree(proc)
        if isinstance(exc, ProcessCancelled):
            raise
        raise ProcessError(f"cannot release gated worker process: {exc}") from exc
    finally:
        try:
            parent_socket.close()
        except OSError:
            pass
    return proc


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
        proc = start_managed_process(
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
    partial_stdout: str | bytes = b"" if binary else ""
    partial_stderr: str | bytes = b"" if binary else ""
    timed_out = False
    try:
        while True:
            check_process_control()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                stdout, stderr = proc.communicate(input=pending_input, timeout=min(0.1, remaining))
                check_process_control()
                break
            except subprocess.TimeoutExpired as exc:
                # communicate() retains captured output on timeout. Keep it so
                # callers can parse complete terminal receipts that arrived
                # before a wrapper stalled; absent/incomplete receipts remain
                # unknown to the caller's parser.
                output = exc.output
                error = exc.stderr
                if output is not None:
                    partial_stdout = output
                if error is not None:
                    partial_stderr = error
                pending_input = None
    finally:
        # Also clean children left behind after a successful parent exit.
        terminate_process_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    if timed_out:
        if not binary:
            if isinstance(partial_stdout, bytes):
                partial_stdout = partial_stdout.decode("utf-8", "replace")
            if isinstance(partial_stderr, bytes):
                partial_stderr = partial_stderr.decode("utf-8", "replace")
        result = ProcessResult(proc.returncode, partial_stdout, partial_stderr)
        raise ProcessError(f"process timed out after {timeout}s: {argv!r}", result)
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
