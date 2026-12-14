"""Run the public ARE development panel in a networkless, read-only container."""
from __future__ import annotations

import math
import os
import re
import select
import signal
import subprocess
import tempfile
import time
from uuid import uuid4
from pathlib import Path
from typing import Any


_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_PANEL_RESULT = re.compile(
    r"(?m)^panel mean over (?P<count>[0-9]+) cells: "
    r"(?P<score>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)$"
)
_MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
_MAX_STDOUT_BYTES = 1024 * 1024
# Pinned by the public ARE imputation instruction.md resource contract.
PUBLIC_DEV_CPUS = "8"
PUBLIC_DEV_MEMORY = "14g"


class PublicDevkitError(RuntimeError):
    """The public development evaluator could not produce a trusted aggregate."""


class PublicDevkitTimeoutError(PublicDevkitError):
    """The bounded public DEV process exceeded its assigned execution budget."""

    def __init__(self, message: str = "public ARE DEV container timed out", *, cleanup_receipt: dict[str, Any] | None = None):
        self.safe_category = "public_dev_timeout"
        self.cleanup_receipt = cleanup_receipt
        super().__init__(message)


class PublicDevkitDispatchExpired(PublicDevkitError):
    """The execution budget expired before a Docker process was dispatched."""


class PublicDevkitCleanupError(PublicDevkitError):
    """The evaluator stopped without proof that its workload is isolated."""

    def __init__(self, message: str, *, timeout_observed: bool = False):
        super().__init__(message)
        # A safe, closed vocabulary fact for the trusted adapter.  Do not keep
        # exception text, candidate data, or container output here.
        self.timeout_observed = timeout_observed


class PublicDevkitNonzeroExitError(PublicDevkitError):
    """A container exited nonzero after its cleanup was verified."""

    def __init__(self, exit_code: int):
        self.exit_code = exit_code
        self.cleanup_receipt = {
            "status": "VERIFIED_STOPPED", "container_absent": True,
            "evaluator_process_group_absent": True,
            "candidate_mount_readonly": True,
        }
        super().__init__("public DEV container exited nonzero")


def run_public_devkit(
    candidate: bytes,
    *,
    image: str,
    expected_image_id: str,
    timeout_seconds: int,
    expected_cell_count: int = 42,
    docker_binary: str = "docker",
) -> dict[str, Any]:
    """Run the pinned public devkit in an isolated container; return its aggregate."""
    if not isinstance(candidate, bytes) or not candidate or len(candidate) > _MAX_CANDIDATE_BYTES:
        raise PublicDevkitError("candidate source is empty or exceeds the file-size limit")
    if (not isinstance(image, str) or not image or any(ch.isspace() for ch in image)
            or image.startswith("-") or not _IMAGE_ID.fullmatch(expected_image_id)):
        raise PublicDevkitError("public DEV container image pin is malformed")
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= 3600):
        raise PublicDevkitError("public DEV timeout must be between 1 and 3600 seconds")
    if (isinstance(expected_cell_count, bool) or not isinstance(expected_cell_count, int)
            or not 1 <= expected_cell_count <= 10_000):
        raise PublicDevkitError("public DEV cell count is invalid")

    execution_deadline = time.monotonic() + timeout_seconds
    try:
        inspect_remaining = execution_deadline - time.monotonic()
        if inspect_remaining <= 0:
            raise PublicDevkitDispatchExpired("public DEV deadline expired before image inspection")
        inspected = subprocess.run(
            [docker_binary, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True, text=True, timeout=min(20, inspect_remaining), check=False,
        )
    except PublicDevkitDispatchExpired:
        raise
    except (OSError, subprocess.TimeoutExpired):
        raise PublicDevkitError("could not inspect pinned public DEV image") from None
    if inspected.returncode != 0 or inspected.stdout.strip() != expected_image_id:
        raise PublicDevkitError("public DEV image ID differs from the frozen protocol pin")
    if time.monotonic() >= execution_deadline:
        raise PublicDevkitDispatchExpired("public DEV deadline expired before candidate staging")

    try:
        with tempfile.TemporaryDirectory(prefix="bananloop-are-dev-") as temp_name:
            temp = Path(temp_name)
            temp.chmod(0o755)
            output = temp / "output"
            output.mkdir(mode=0o755)
            candidate_path = output / "impute.py"
            candidate_path.write_bytes(candidate)
            candidate_path.chmod(0o444)
            argv = [
                docker_binary, "run", "--rm", "--pull=never", "--network", "none", "--read-only",
                "--name", "bananloop-are-dev-" + uuid4().hex,
                "--pids-limit", "32", "--memory", PUBLIC_DEV_MEMORY, "--cpus", PUBLIC_DEV_CPUS,
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
                "--mount", f"type=bind,src={output},dst=/app/output,readonly",
                "--entrypoint", "python3", image,
                "/app/devkit.py", "--module", "/app/output",
            ]
            container_name = argv[argv.index("--name") + 1]
            stdout = _run_bounded_container(
                argv, docker_binary=docker_binary, container_name=container_name,
                execution_deadline=execution_deadline,
            )
            if stdout is None:
                raise PublicDevkitError("public ARE DEV container returned an error")
            matches = list(_PANEL_RESULT.finditer(stdout))
            if len(matches) != 1:
                raise PublicDevkitError("public ARE DEV output lacks one terminal panel aggregate")
            count = int(matches[0].group("count"))
            score = float(matches[0].group("score"))
            if count != expected_cell_count or not math.isfinite(score):
                raise PublicDevkitError("public ARE DEV aggregate does not match its frozen panel")
            return {"status": "GRADED", "dev_score": score, "dev_cells": count}
    except OSError:
        raise PublicDevkitError("could not prepare the isolated public DEV candidate") from None


def _run_bounded_container(
    argv: list[str], *, docker_binary: str, container_name: str,
    timeout_seconds: int | None = None, execution_deadline: float | None = None,
    startup_deadline: float | None = None, startup_marker: str | None = None,
    raise_on_nonzero: bool = False,
) -> str | None:
    """Read bounded Docker output, optionally honoring an owner's absolute deadline."""
    if (execution_deadline is None) == (timeout_seconds is None):
        raise ValueError("provide exactly one of timeout_seconds or execution_deadline")
    if (startup_deadline is None) != (startup_marker is None):
        raise ValueError("startup_deadline and startup_marker must be provided together")
    if startup_deadline is not None:
        if (execution_deadline is None or not isinstance(startup_deadline, (int, float))
                or isinstance(startup_deadline, bool) or not math.isfinite(startup_deadline)
                or startup_deadline > execution_deadline or not startup_marker):
            raise ValueError("startup deadline must be finite, bounded by execution, with a marker")
        if startup_deadline <= time.monotonic():
            raise PublicDevkitDispatchExpired("public DEV startup deadline expired before Docker dispatch")
    if execution_deadline is not None:
        if (isinstance(execution_deadline, bool)
                or not isinstance(execution_deadline, (int, float))
                or not math.isfinite(execution_deadline)):
            raise ValueError("execution_deadline must be a finite monotonic timestamp")
        if execution_deadline - time.monotonic() <= 0:
            raise PublicDevkitDispatchExpired("public DEV deadline expired before Docker dispatch")
    elif (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
          or timeout_seconds < 0):
        raise ValueError("timeout_seconds must be a nonnegative integer")
    try:
        process = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        raise PublicDevkitError("could not start the public ARE DEV container") from None
    assert process.stdout is not None
    output = bytearray()
    # Legacy relative callers keep their previous post-spawn timeout behavior;
    # deadline-aware adapters keep the original owner deadline across Popen.
    deadline = (float(execution_deadline) if execution_deadline is not None
                else time.monotonic() + timeout_seconds)
    fd = process.stdout.fileno()
    nonzero_exit = False
    startup_seen = startup_marker is None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PublicDevkitTimeoutError()
            phase_remaining = remaining
            if not startup_seen:
                phase_remaining = min(phase_remaining, float(startup_deadline) - time.monotonic())
                if phase_remaining <= 0:
                    raise PublicDevkitTimeoutError("public DEV startup phase timed out")
            readable, _, _ = select.select([fd], [], [], min(phase_remaining, 0.25))
            if readable:
                chunk = os.read(fd, min(65536, _MAX_STDOUT_BYTES + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > _MAX_STDOUT_BYTES:
                    raise PublicDevkitError("public ARE DEV output exceeded its limit")
                if not startup_seen and startup_marker.encode("utf-8") in output:
                    startup_seen = True
            elif process.poll() is not None:
                # Keep draining until EOF after the CLI has exited.
                continue
        if not startup_seen:
            raise PublicDevkitTimeoutError("public DEV exited without its startup marker")
        try:
            wait_remaining = deadline - time.monotonic()
            if wait_remaining <= 0:
                raise PublicDevkitTimeoutError()
            returncode = process.wait(timeout=min(10, wait_remaining))
        except subprocess.TimeoutExpired:
            raise PublicDevkitTimeoutError() from None
        if returncode != 0:
            nonzero_exit = True
        else:
            try:
                result = output.decode("utf-8")
            except UnicodeDecodeError:
                raise PublicDevkitError("public ARE DEV output is not UTF-8") from None
    except BaseException as exc:
        # Attempt both containment cleanup operations even if the first one
        # fails.  A Docker CLI stop/remove error must not skip killing/reaping
        # the local process group.
        timeout_observed = isinstance(exc, PublicDevkitTimeoutError)
        container_absent = False
        try:
            container_receipt = _stop_container(docker_binary, container_name)
            container_absent = container_receipt.get("container_absent") is True
        except Exception:
            container_receipt = None
        try:
            process_group_absent = _stop_evaluator_process_group(process)
        except Exception:
            process_group_absent = False
        if not container_absent or not process_group_absent:
            raise PublicDevkitCleanupError(
                "public DEV cleanup could not be verified",
                timeout_observed=timeout_observed,
            ) from None
        if isinstance(exc, PublicDevkitTimeoutError):
            exc.cleanup_receipt = {
                "status": "VERIFIED_STOPPED",
                "container_absent": True,
                "evaluator_process_group_absent": True,
                "candidate_mount_readonly": True,
            }
        raise
    finally:
        process.stdout.close()

    if nonzero_exit:
        # Docker can exit nonzero after leaving a same-session helper behind.
        # The process was launched in a private session, so this group is
        # bounded to this evaluator invocation and safe to terminate here.
        container_absent = False
        try:
            receipt = _stop_container(docker_binary, container_name)
            container_absent = receipt.get("container_absent") is True
        except Exception:
            pass
        try:
            process_group_absent = _stop_evaluator_process_group(process)
        except Exception:
            process_group_absent = False
        if not container_absent or not process_group_absent:
            raise PublicDevkitCleanupError(
                "public DEV cleanup could not be verified",
                timeout_observed=False,
            )
        if raise_on_nonzero:
            raise PublicDevkitNonzeroExitError(returncode)
        return None
    try:
        process_group_absent = _stop_evaluator_process_group(process)
    except Exception:
        process_group_absent = False
    if not process_group_absent:
        raise PublicDevkitCleanupError(
            "public DEV cleanup could not be verified",
            timeout_observed=False,
        )
    return result


def _stop_container(docker_binary: str, container_name: str) -> dict[str, Any]:
    """Force-remove and verify the named container within a 15-second bound."""
    # `docker rm -f` already stops a running container; a preceding `kill`
    # needlessly doubled the worst-case cleanup time beyond the 25s reserve.
    try:
        subprocess.run(
            [docker_binary, "rm", "-f", container_name], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PublicDevkitCleanupError(
            "public DEV container stop/remove command did not finish",
        ) from None
    try:
        inspected = subprocess.run(
            [docker_binary, "ps", "-aq", "--filter", f"name=^/{container_name}$"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PublicDevkitCleanupError(
            "public DEV container absence could not be verified",
        ) from None
    if inspected.returncode != 0 or inspected.stdout.strip():
        raise PublicDevkitCleanupError(
            "public DEV container remains or its absence is unknown",
        )
    return {"container_absent": True}


def _stop_evaluator_process_group(process: subprocess.Popen[Any]) -> bool:
    """Kill the private docker-client session and verify the process group is gone."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        return False
    try:
        process.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        return False
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        time.sleep(0.01)
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False
