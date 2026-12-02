"""Parent-process supervision for one prepared benchmark arm."""

from __future__ import annotations

import math
import os
import re
import signal
import subprocess
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

ARM_SECONDS = 3600
DEADLINE_EPOCH_ENV = "BANANLOOP_ARM_DEADLINE_EPOCH"
DEADLINE_MONOTONIC_ENV = "BANANLOOP_ARM_DEADLINE_MONOTONIC"


@dataclass(frozen=True)
class ArmDeadline:
    epoch: float
    monotonic: float

    @classmethod
    def start(cls, seconds: float = ARM_SECONDS) -> ArmDeadline:
        if type(seconds) not in (float, int) or not math.isfinite(seconds) or not 0 < seconds <= ARM_SECONDS:
            raise ValueError("arm duration must be positive and at most 3600 seconds")
        monotonic = time.monotonic() + seconds
        return cls(time.time() + seconds, monotonic)

    def remaining(self) -> float:
        return self.monotonic - time.monotonic()


def inherited_arm_deadline(epoch: float) -> ArmDeadline | None:
    """Recover the parent's monotonic deadline in a worker in its own session."""
    if DEADLINE_EPOCH_ENV not in os.environ and DEADLINE_MONOTONIC_ENV not in os.environ:
        return None
    if os.name == "nt" or os.getsid(0) != os.getpgrp():
        raise ValueError("arm worker is outside the watchdog process group")
    try:
        inherited_epoch = float(os.environ[DEADLINE_EPOCH_ENV])
        monotonic = float(os.environ[DEADLINE_MONOTONIC_ENV])
    except (KeyError, ValueError) as exc:
        raise ValueError("arm worker deadline environment is incomplete or invalid") from exc
    if (inherited_epoch != epoch or not math.isfinite(epoch) or not math.isfinite(monotonic)
            or monotonic - time.monotonic() > ARM_SECONDS):
        raise ValueError("arm worker deadline does not match its parent")
    return ArmDeadline(epoch, monotonic)


def _active_compose_mutation(process_group_id: int) -> bool | None:
    """Detect an in-flight Compose command that may still create resources.

    Docker Engine requests are synchronous from Compose. If the process group
    is killed while `up`, `create`, or `run` is active, the daemon may finish an
    already accepted request after the client is gone, so cleanup is UNKNOWN.
    """
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None
    try:
        processes = list(proc_root.iterdir())
    except OSError:
        return None
    for entry in processes:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", errors="replace").strip()
        except OSError:
            continue
        close = stat.rfind(")")
        if close < 0:
            continue
        fields = stat[close + 1:].split()
        if len(fields) < 3:
            continue
        try:
            process_group = int(fields[2])
        except ValueError:
            continue
        if process_group != process_group_id or not command:
            continue
        if re.search(r"\bdocker(?:-compose)?\s+(?:compose\s+)?[^\n]*\b(?:up|create|run)\b",
                     command, flags=re.IGNORECASE):
            return True
    return False


def _process_group_states(process_group_id: int) -> list[tuple[int, str]] | None:
    """Return Linux process states in a group, or None if /proc is unavailable."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None
    try:
        processes = list(proc_root.iterdir())
    except OSError:
        return None
    states: list[tuple[int, str]] = []
    for entry in processes:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
        except OSError:
            continue
        close = stat.rfind(")")
        fields = stat[close + 1:].split() if close >= 0 else []
        if len(fields) < 3:
            continue
        try:
            group = int(fields[2])
        except ValueError:
            continue
        if group == process_group_id:
            states.append((int(entry.name), fields[0]))
    return states


def _freeze_process_group(process_group_id: int, timeout: float = 0.5) -> bool:
    """Stop every process before checking for a late Compose create request."""
    try:
        os.killpg(process_group_id, signal.SIGSTOP)
    except ProcessLookupError:
        return _process_group_states(process_group_id) == []
    except PermissionError:
        return False
    deadline = time.monotonic() + timeout
    previous_members: set[int] | None = None
    while time.monotonic() < deadline:
        states = _process_group_states(process_group_id)
        if states is None:
            return False
        if not states:
            return True
        stopped = all(state in {"T", "t", "Z"} for _, state in states)
        members = {pid for pid, _ in states}
        if stopped and members == previous_members:
            return True
        previous_members = members if stopped else None
        time.sleep(0.01)
    return False


def terminate_arm_process(process: subprocess.Popen[Any], *, own_group: bool = True,
                          graceful: bool = True,
                          evidence: dict[str, Any] | None = None) -> bool:
    """Stop the session group and prove it has no remaining members."""
    if os.name == "nt" or not own_group:
        if process.poll() is None:
            if graceful:
                process.terminate()
            else:
                process.kill()
        try:
            process.wait(timeout=1)
            return True
        except subprocess.TimeoutExpired:
            return False
    else:
        if graceful:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
        # Killing the leader is not enough: Compose/Harbor descendants share
        # this session and may still be creating labeled resources.
        group_frozen = _freeze_process_group(process.pid)
        active_creator = _active_compose_mutation(process.pid) if group_frozen else None
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

        deadline = time.monotonic() + 1.0
        group_absent = False
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                group_absent = True
                break
            except PermissionError:
                break
            time.sleep(0.02)
        # A process group that still exists may contain a late resource
        # creator; an in-flight Compose mutation may also still be finishing in
        # the daemon after its client exits. Either case is UNKNOWN.
        if not group_absent:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                group_absent = True
            except PermissionError:
                pass
        if evidence is not None:
            evidence.update({"process_group_frozen": group_frozen,
                             "active_compose_mutation_at_termination": active_creator,
                             "process_group_absent": group_absent,
                             "process_group_absent_at_utc": (
                                 datetime.now(timezone.utc).isoformat() if group_absent else None)})
        return group_frozen and active_creator is False and group_absent


def run_arm_command(command: Sequence[str], *, cwd: Path, arm_root: Path,
                    deadline: ArmDeadline) -> dict[str, Any]:
    """Run a prepared worker in its own POSIX session under the parent's timer.

    Final-artifact recovery and stopping external services are the launcher's
    responsibility. Workers must keep their local subprocesses in the session.
    """
    if os.name == "nt":
        raise RuntimeError("whole-arm process-group supervision requires POSIX")
    if not math.isfinite(deadline.epoch) or not math.isfinite(deadline.monotonic):
        raise ValueError("arm deadline must be finite")
    remaining = deadline.remaining()
    if remaining > ARM_SECONDS:
        raise ValueError("arm deadline exceeds 3600 seconds")
    result: dict[str, Any] = {"deadline_epoch": deadline.epoch, "returncode": None}
    if remaining <= 0:
        return {**result, "status": "TIMED_OUT_BEFORE_START", "creator_quiescence": "PROVEN"}
    env = {
        **os.environ,
        DEADLINE_EPOCH_ENV: str(deadline.epoch),
        DEADLINE_MONOTONIC_ENV: str(deadline.monotonic),
    }
    stdout_path = arm_root / "arm-worker.stdout"
    stderr_path = arm_root / "arm-worker.stderr"
    created = []
    try:
        with stdout_path.open("xb") as stdout:
            created.append(stdout_path)
            with stderr_path.open("xb") as stderr:
                created.append(stderr_path)
                if deadline.remaining() <= 0:
                    raise TimeoutError
                process = subprocess.Popen(
                    command, cwd=cwd, stdout=stdout, stderr=stderr,
                    env=env, start_new_session=True,
                )
    except (OSError, ValueError) as exc:
        for path in created:
            path.unlink()
        status = "TIMED_OUT_BEFORE_START" if isinstance(exc, TimeoutError) else "FAILED_TO_START"
        return {**result, "status": status, "creator_quiescence": "PROVEN"}

    status = "INTERRUPTED"
    creator_evidence: dict[str, Any] = {}
    try:
        process.wait(timeout=max(0.0, deadline.remaining()))
        if deadline.remaining() <= 0:
            status = "TIMED_OUT"
        else:
            status = "COMPLETED" if process.returncode == 0 else "FAILED"
    except subprocess.TimeoutExpired:
        status = "TIMED_OUT"
    finally:
        creators_stopped = terminate_arm_process(process, graceful=status != "TIMED_OUT",
                                                 evidence=creator_evidence)
    return {**result, "status": status, "returncode": process.returncode,
            "process_group_id": process.pid,
            **creator_evidence,
            "creator_quiescence": "PROVEN" if creators_stopped else "UNKNOWN"}
