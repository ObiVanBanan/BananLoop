"""Narrow file-queue bridge from a Codex sandbox to the host public DEV evaluator.

The sandbox never receives Docker access.  It may request only the evaluator
already pinned for the current task, against the frozen candidate entrypoint;
the host snapshots those bytes and invokes the ordinary public DEV adapter.
"""
from __future__ import annotations

import hashlib
import base64
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .arm_watchdog import ArmDeadline

PROXY_SCHEMA = "bananloop-autonomous-v01-host-evaluator-request-v1"
WORKER_ERROR_SCHEMA = "bananloop-autonomous-v01-host-public-dev-worker-error-v1"
MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = 4096
MAX_RESPONSE_BYTES = 16 * 1024
FATAL_RESPONSE_NAME = "_proxy-failed.json"
HOST_EVALUATOR_CLEANUP_GRACE_SECONDS = 60
HOST_EVALUATOR_STARTUP_MARGIN_SECONDS = 5
PUBLIC_DEV_MIN_PANEL_SECONDS = {
    # Two pilot draws, each with a 60 second candidate execution floor.
    "cpu-llm-decode-throughput": 2 * 60 + HOST_EVALUATOR_STARTUP_MARGIN_SECONDS,
    # ACT's latest pinned panel hit its arm-capped timeout at 261 seconds.
    # This is an admission floor, not a completion guarantee; later overruns
    # remain unresolved because candidate and infrastructure time are not separable.
    "act-tensor-sparse-panel-imputation-r2": 300 + HOST_EVALUATOR_STARTUP_MARGIN_SECONDS,
    # HiCard's pinned 24-case scorer used up to 46 seconds in the recorded arm.
    "hicard-latent-encoder": 45 + HOST_EVALUATOR_STARTUP_MARGIN_SECONDS,
}
_REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")


class _ScratchDirectory:
    """Explicit scratch lifecycle; errors retain the directory for evidence."""

    def __init__(self) -> None:
        self.name = tempfile.mkdtemp(prefix="are-host-evaluator-")

    def cleanup(self) -> None:
        path = Path(self.name)
        if path.is_symlink():
            raise OSError("host evaluator scratch root was replaced by a symlink")
        if path.exists():
            if not path.is_dir():
                raise OSError("host evaluator scratch root is not a directory")
            shutil.rmtree(path)


def _read_fixed_candidate(repo: Path, relative: str) -> bytes:
    """Read only the manifest entrypoint, traversing without following symlinks."""
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise ValueError("invalid pinned candidate path")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = os.open(repo, flags)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
        try:
            metadata = os.fstat(file_fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or metadata.st_size <= 0 or metadata.st_size > MAX_CANDIDATE_BYTES):
                raise ValueError("candidate output is not a bounded single-link regular file")
            chunks = []
            remaining = MAX_CANDIDATE_BYTES + 1
            while remaining:
                chunk = os.read(file_fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            payload = b"".join(chunks)
            if not payload or len(payload) > MAX_CANDIDATE_BYTES:
                raise ValueError("candidate output is empty or oversized")
            return payload
        finally:
            os.close(file_fd)
    finally:
        os.close(directory_fd)


class HostEvaluatorProxy:
    """Serve pinned public DEV requests while the Direct agent stays sandboxed."""

    def __init__(self, *, task: Mapping[str, Any], repo: Path, arm_root: Path,
                 runtime: Mapping[str, Any], deadline: ArmDeadline,
                 arm_id: str | None = None,
                 score_callback: Callable[[bytes, int], Mapping[str, Any]] | None = None,
                 scorer_command: Sequence[str] | None = None,
                 binding: Mapping[str, str] | None = None,
                 poll_interval: float = 0.02):
        self.task = dict(task)
        self.repo = Path(repo).resolve(strict=True)
        self.arm_root = Path(arm_root).resolve(strict=True)
        self.runtime = dict(runtime)
        self.binding = dict(binding or {})
        self.score_callback = score_callback
        self.arm_id = arm_id or f"{self.task.get('task_id', '')}--codex_direct"
        if self.score_callback is None and (not isinstance(arm_id, str) or not arm_id):
            raise ValueError("production host evaluator requires a frozen arm identity")
        adapter = self.task.get("adapter")
        if not isinstance(adapter, dict) or not isinstance(adapter.get("candidate_path"), str):
            raise ValueError("host evaluator requires a frozen candidate entrypoint")
        self.candidate_path = adapter["candidate_path"]
        self.dev_command = self.runtime.get("dev_command")
        if (not self.task.get("task_id") or not self.task.get("public_dev_image")
                or not self.task.get("public_dev_image_id") or not self.runtime.get("source_task_root")
                or not isinstance(self.dev_command, list) or not self.dev_command
                or self.dev_command[0] != "python"):
            raise ValueError("host evaluator task or image pins are incomplete")
        if self.score_callback is None and any(
                not re.fullmatch(r"[0-9a-f]{64}", self.binding.get(name, ""))
                for name in ("manifest_sha256", "preflight_sha256", "runtime_descriptor_sha256")):
            raise ValueError("production host evaluator requires complete SHA-256 launch binding")
        if self.score_callback is None and not re.fullmatch(
                r"[0-9a-f]{40}", self.binding.get("candidate_source_sha", "")):
            raise ValueError("production host evaluator requires pinned candidate source SHA")
        self.deadline = deadline
        self._uses_trusted_worker = score_callback is None and scorer_command is None
        worker_script = Path(__file__).with_name("host_evaluator_worker.py").resolve(strict=True)
        self.scorer_command = list(scorer_command) if scorer_command is not None else [
            sys.executable, "-I", str(worker_script),
        ]
        self.poll_interval = max(0.005, min(float(poll_interval), 0.1))
        self._scratch = _ScratchDirectory()
        self.scratch = Path(self._scratch.name)
        # The queue is outside the candidate checkout and the run archive.
        # Only requests is added to Codex's writable roots; responses remain
        # readable to the wrapper but are host-writable only.
        self.spool = self.scratch / "spool"
        self.requests = self.spool / "requests"
        self.responses = self.spool / "responses"
        self.host_log = self.arm_root / "host-evaluator-feedback.jsonl"
        self.wrapper_dir = self.scratch / "bin"
        self.wrapper_path = self.wrapper_dir / "python"
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._worker: threading.Thread | None = None
        self._error: str | None = None
        self._worker_error_class: str | None = None
        self._worker_failure_code: str | None = None
        self._worker_diagnostic: dict[str, Any] | None = None
        self._worker_cleanup_status: str | None = None
        self._lock = threading.Lock()
        self._evaluation_count = 0
        self._failure_count = 0
        self._last_candidate_sha: str | None = None
        self._last_graded_candidate_sha: str | None = None
        self._last_graded_candidate: bytes | None = None
        self._budget_exhausted = False
        self._budget_exhaustion_receipt_sha256: str | None = None
        self._request_fd: int | None = None
        self._response_fd: int | None = None
        self._seen_requests: set[str] = set()
        self._active_scorer_process: subprocess.Popen[bytes] | None = None

    def start(self) -> Path:
        if self._worker is not None:
            raise RuntimeError("host evaluator proxy already started")
        if os.name != "posix":
            raise RuntimeError("host evaluator proxy requires POSIX descriptor-safe queue semantics")
        self.spool.mkdir(mode=0o700, exist_ok=False)
        self.requests.mkdir(mode=0o700)
        self.responses.mkdir(mode=0o700)
        self.wrapper_dir.mkdir(mode=0o700, exist_ok=False)
        self._request_fd = os.open(self.requests, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                                   | getattr(os, "O_NOFOLLOW", 0))
        self._response_fd = os.open(self.responses, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                                    | getattr(os, "O_NOFOLLOW", 0))
        self.wrapper_path.write_text(self._wrapper_source(), encoding="utf-8")
        self.wrapper_path.chmod(0o500)
        (self.wrapper_dir / "python3").symlink_to(self.wrapper_path.name)
        self.host_log.touch(mode=0o600, exist_ok=False)
        self._worker = threading.Thread(target=self._serve, name="are-host-evaluator", daemon=True)
        self._worker.start()
        if not self._ready.wait(timeout=2):
            raise RuntimeError("host evaluator proxy did not become ready")
        if self._error:
            raise RuntimeError(self._error)
        return self.wrapper_dir

    def close(self) -> dict[str, Any]:
        self._stop.set()
        if self._worker is not None:
            remaining = max(0.0, self.deadline.remaining())
            self._worker.join(timeout=remaining + 1.0)
            if self._worker.is_alive():
                self._error = self._error or "HOST_EVALUATOR_DID_NOT_STOP_BEFORE_DEADLINE"
        worker_alive = self._worker is not None and self._worker.is_alive()
        if worker_alive and self._active_scorer_process is not None:
            from .arm_watchdog import terminate_arm_process

            proof: dict[str, Any] = {}
            stopped = terminate_arm_process(
                self._active_scorer_process, own_group=(os.name != "nt"), evidence=proof,
            )
            self._error = self._error or (
                "HOST_EVALUATOR_TERMINATED_BEFORE_VERIFIED_CONTAINER_CLEANUP"
                if stopped else "HOST_EVALUATOR_PROCESS_STOP_UNKNOWN"
            )
            self._worker.join(timeout=1.0)
            worker_alive = self._worker.is_alive()
        persisted_candidate: Path | None = None
        if self._budget_exhausted and self._last_graded_candidate is not None:
            try:
                persisted_candidate = self._persist_last_graded_candidate()
            except OSError:
                self._error = self._error or "HOST_EVALUATOR_LAST_GRADED_CANDIDATE_PERSIST_FAILED"
        candidate_timeout_receipt_sha256 = self._verified_candidate_timeout_receipt_sha256()
        known_candidate_timeout = (
            not worker_alive
            and self._error == "HOST_EVALUATOR_WORKER_FAILED"
            and self._failure_count == 1
            and self._evaluation_count == 0
            and self._worker_error_class == "PublicDevScoringError"
            and self._worker_failure_code == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
            and self._worker_cleanup_status == "CLEAN"
            and candidate_timeout_receipt_sha256 is not None
        )
        if known_candidate_timeout:
            retained = self.scratch.exists() and not self.scratch.is_symlink()
            if retained:
                return {"status": "FAILED", "failure": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                        "failure_code": "PUBLIC_DEV_CANDIDATE_TIMEOUT",
                        "evaluation_count": self._evaluation_count,
                        "failure_count": self._failure_count,
                        "last_candidate_sha256": self._last_candidate_sha,
                        "failure_receipt_sha256": candidate_timeout_receipt_sha256,
                        "receipt_path": str(self.host_log),
                        "worker_error_class": self._worker_error_class,
                        "worker_failure_code": self._worker_failure_code,
                        "worker_cleanup_status": self._worker_cleanup_status,
                        "cleanup_status": "RETAINED",
                        "scratch_retained": str(self.scratch)}
            self._error = "HOST_EVALUATOR_SCRATCH_CLEANUP_UNKNOWN"
        if worker_alive or self._error:
            retained = self.scratch.exists() and not self.scratch.is_symlink()
            return {"status": "UNKNOWN", "evaluation_count": self._evaluation_count,
                    "failure_count": self._failure_count,
                    "last_candidate_sha256": self._last_candidate_sha,
                    "last_graded_candidate_sha256": self._last_graded_candidate_sha,
                    "budget_exhausted": self._budget_exhausted,
                    "receipt_path": str(self.host_log), "failure": self._error,
                    "worker_error_class": self._worker_error_class,
                    "worker_failure_code": self._worker_failure_code,
                    "worker_cleanup_status": self._worker_cleanup_status,
                    "cleanup_status": "RETAINED" if retained else "UNKNOWN",
                    "scratch_retained": str(self.scratch) if retained else None}
        for descriptor in (self._request_fd, self._response_fd):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        self._request_fd = self._response_fd = None
        try:
            self._scratch.cleanup()
        except OSError:
            self._error = self._error or "HOST_EVALUATOR_SCRATCH_CLEANUP_UNKNOWN"
        if self.scratch.exists() or self.scratch.is_symlink():
            self._error = self._error or "HOST_EVALUATOR_SCRATCH_CLEANUP_UNKNOWN"
        cleaned = not self.scratch.exists() and not self.scratch.is_symlink()
        return {"status": "CLEAN" if not self._error else "UNKNOWN",
                "evaluation_count": self._evaluation_count,
                "failure_count": self._failure_count,
                "last_candidate_sha256": self._last_candidate_sha,
                "last_graded_candidate_sha256": self._last_graded_candidate_sha,
                "budget_exhausted": self._budget_exhausted,
                "budget_exhaustion_receipt_sha256": self._budget_exhaustion_receipt_sha256,
                **({"last_graded_candidate_path": str(persisted_candidate)}
                   if persisted_candidate is not None else {}),
                "receipt_path": str(self.host_log),
                "failure": self._error,
                "worker_error_class": self._worker_error_class,
                "worker_failure_code": self._worker_failure_code,
                "worker_cleanup_status": self._worker_cleanup_status,
                "cleanup_status": "CLEAN" if cleaned else "UNKNOWN",
                **({"scratch_retained": str(self.scratch)} if not cleaned else {})}

    def _persist_last_graded_candidate(self) -> Path:
        """Keep the last actually graded bytes outside the mutable worktree."""
        if self._last_graded_candidate is None or self._last_graded_candidate_sha is None:
            raise OSError("no graded candidate snapshot is available")
        path = self.arm_root / "last-graded-candidate.bin"
        if path.exists() or path.is_symlink():
            raise OSError("last graded candidate snapshot already exists")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o400)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self._last_graded_candidate)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            try:
                path.unlink()
            except OSError:
                pass
            raise
        if hashlib.sha256(path.read_bytes()).hexdigest() != self._last_graded_candidate_sha:
            raise OSError("persisted last graded candidate digest differs")
        return path

    @property
    def budget_exhausted(self) -> bool:
        return self._budget_exhausted

    def _verified_candidate_timeout_receipt_sha256(self) -> str | None:
        """Verify the single durable failure receipt before classifying a timeout."""
        try:
            if self.host_log.is_symlink() or not self.host_log.is_file():
                return None
            raw = self.host_log.read_bytes()
            lines = raw.splitlines(keepends=True)
            if len(lines) != 1 or not lines[0].endswith(b"\n"):
                return None
            record = json.loads(lines[0].decode("utf-8"))
            if (not isinstance(record, dict)
                    or (json.dumps(record, sort_keys=True, separators=(",", ":"),
                                   allow_nan=False) + "\n").encode() != lines[0]
                    or record.get("schema") != PROXY_SCHEMA
                    or record.get("status") != "ERROR"
                    or record.get("arm_id") != self.arm_id
                    or record.get("task_id") != self.task["task_id"]
                    or any(record.get(key) != value for key, value in self.binding.items())
                    or record.get("error_class") != "RuntimeError"
                    or record.get("proxy_failure") != "HOST_EVALUATOR_WORKER_FAILED"
                    or record.get("worker_error_class") != "PublicDevScoringError"
                    or record.get("worker_failure_code") != "PUBLIC_DEV_CANDIDATE_TIMEOUT"
                    or record.get("worker_cleanup_status") != "CLEAN"
                    or record.get("candidate_sha256") != self._last_candidate_sha
                    or not isinstance(record.get("candidate_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", record["candidate_sha256"])
                    or not isinstance(record.get("request_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", record["request_sha256"])
                    or not isinstance(record.get("request_id"), str)
                    or not _REQUEST_ID.fullmatch(record["request_id"])):
                return None
            return hashlib.sha256(raw).hexdigest()
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            return None

    def _verified_candidate_timeout_code(self) -> str | None:
        if (self._worker_error_class == "PublicDevScoringError"
                and self._worker_failure_code == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
                and self._worker_cleanup_status == "CLEAN"
                and self._verified_candidate_timeout_receipt_sha256() is not None):
            return "PUBLIC_DEV_CANDIDATE_TIMEOUT"
        return None

    def _wrapper_source(self) -> str:
        config = {
            "real_python": sys.executable,
            "request_dir": str(self.requests),
            "response_dir": str(self.responses),
            "task_id": self.task["task_id"],
            "candidate_path": self.candidate_path,
            "source_task": str(Path(self.runtime["source_task_root"]).resolve(strict=True)),
            "image": self.task["public_dev_image"],
            "image_id": self.task["public_dev_image_id"],
            "dev_command": self.dev_command,
            "deadline_epoch": self.deadline.epoch,
        }
        return "#!/usr/bin/python3\n" + _SANDBOX_WRAPPER.replace("__CONFIG__", repr(config))

    def _serve(self) -> None:
        self._ready.set()
        try:
            while not self._stop.is_set():
                if self.deadline.remaining() <= 0:
                    break
                assert self._request_fd is not None
                requests = sorted(name for name in os.listdir(self._request_fd)
                                  if name.endswith(".json"))
                if not requests:
                    self._stop.wait(self.poll_interval)
                    continue
                for request_name in requests:
                    if self._stop.is_set() or self.deadline.remaining() <= 0:
                        break
                    self._handle_request(request_name)
                    if self._error:
                        self._write_failure_marker()
                        self._stop.set()
                        break
        except BaseException as exc:
            self._error = f"HOST_EVALUATOR_PROXY_{type(exc).__name__}"
            self._write_failure_marker()

    def _write_failure_marker(self) -> None:
        """Wake queued and future wrappers immediately after scorer failure."""
        if self._response_fd is None:
            return
        code = self._verified_candidate_timeout_code()
        data = (json.dumps({"status": "ERROR", "error": code or "PINNED_PUBLIC_DEV_PROXY_FAILED"},
                           sort_keys=True, separators=(",", ":")) + "\n").encode()
        try:
            fd = os.open(FATAL_RESPONSE_NAME, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                         | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=self._response_fd)
        except FileExistsError:
            return
        except OSError:
            self._error = self._error or "HOST_EVALUATOR_FAILURE_MARKER_WRITE_FAILED"
            return
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            self._error = self._error or "HOST_EVALUATOR_FAILURE_MARKER_WRITE_FAILED"

    def _handle_request(self, name: str) -> None:
        job_id = name[:-5] if name.endswith(".json") else ""
        assert self._request_fd is not None
        try:
            if not _REQUEST_ID.fullmatch(job_id):
                raise ValueError("invalid request file")
            if job_id in self._seen_requests:
                raise ValueError("request ID was already consumed")
            request_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                                 dir_fd=self._request_fd)
            try:
                metadata = os.fstat(request_fd)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_REQUEST_BYTES:
                    raise ValueError("invalid request file")
                raw = os.read(request_fd, MAX_REQUEST_BYTES + 1)
            finally:
                os.close(request_fd)
            if len(raw) > MAX_REQUEST_BYTES:
                raise ValueError("oversized request")
            request = json.loads(raw.decode("utf-8"))
            if (not isinstance(request, dict) or request.get("schema") != PROXY_SCHEMA
                    or request.get("request_id") != job_id
                    or set(request) != {"schema", "request_id", "timeout_seconds"}
                    or type(request.get("timeout_seconds")) is not int
                    or not 1 <= request["timeout_seconds"] <= 3600):
                raise ValueError("request schema mismatch")
            self._seen_requests.add(job_id)
            candidate = _read_fixed_candidate(self.repo, self.candidate_path)
            candidate_sha = hashlib.sha256(candidate).hexdigest()
            remaining = self.deadline.remaining()
            cleanup_grace = (HOST_EVALUATOR_CLEANUP_GRACE_SECONDS
                             if self._uses_trusted_worker else 0)
            available = math.floor(remaining) - cleanup_grace
            if available < 1:
                raise TimeoutError("arm deadline leaves no time for host evaluator cleanup")
            timeout = max(1, min(request["timeout_seconds"], 3600, available))
            required_panel = 0
            if self.task["task_id"] == "carps-star-discrepancy-subset-select":
                from benchmarks.autoresearchexam.public_carps_dev import MIN_PANEL_TIMEOUT_SECONDS
                required_panel = MIN_PANEL_TIMEOUT_SECONDS + HOST_EVALUATOR_STARTUP_MARGIN_SECONDS
            required_panel = max(required_panel, PUBLIC_DEV_MIN_PANEL_SECONDS.get(
                self.task["task_id"], 0))
            if self._budget_exhausted or timeout < required_panel:
                self._last_candidate_sha = candidate_sha
                self._budget_exhausted = True
                response = {"status": "BUDGET_EXHAUSTED", "task_id": self.task["task_id"],
                            "reason": "PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
                            "last_graded_candidate_sha256": self._last_graded_candidate_sha}
                self._budget_exhaustion_receipt_sha256 = self._append_receipt({
                    "schema": PROXY_SCHEMA, "request_id": job_id, "arm_id": self.arm_id,
                    "task_id": self.task["task_id"], **self.binding,
                    "status": "BUDGET_EXHAUSTED", "reason": "PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
                    "available_timeout_seconds": timeout,
                    "required_timeout_seconds": required_panel,
                    "candidate_sha256": candidate_sha,
                    "last_graded_candidate_sha256": self._last_graded_candidate_sha,
                    "request_sha256": hashlib.sha256(raw).hexdigest(),
                    "completed_at_epoch": time.time(),
                })
            else:
                evaluator_code = _evaluator_code_binding()
                if self._uses_trusted_worker:
                    remaining_after_binding = math.floor(self.deadline.remaining())
                    timeout = min(timeout, remaining_after_binding - HOST_EVALUATOR_CLEANUP_GRACE_SECONDS)
                    if required_panel and timeout < required_panel:
                        self._budget_exhausted = True
                        self._last_candidate_sha = candidate_sha
                        self._budget_exhaustion_receipt_sha256 = self._append_receipt({
                            "schema": PROXY_SCHEMA, "request_id": job_id, "arm_id": self.arm_id,
                            "task_id": self.task["task_id"], **self.binding,
                            "status": "BUDGET_EXHAUSTED",
                            "reason": "PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
                            "available_timeout_seconds": max(0, timeout),
                            "required_timeout_seconds": required_panel,
                            "candidate_sha256": candidate_sha,
                            "last_graded_candidate_sha256": self._last_graded_candidate_sha,
                            "request_sha256": hashlib.sha256(raw).hexdigest(),
                            "completed_at_epoch": time.time(),
                        })
                        response = {"status": "BUDGET_EXHAUSTED", "task_id": self.task["task_id"],
                                    "reason": "PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
                                    "last_graded_candidate_sha256": self._last_graded_candidate_sha}
                        self._write_response(job_id, response)
                        return
                    if timeout < 1:
                        raise TimeoutError("arm deadline leaves no time for evaluator and cleanup")
                result = dict(self._run_host_score(candidate, timeout))
                if _evaluator_code_binding() != evaluator_code:
                    raise RuntimeError("trusted evaluator source changed during scoring")
                if (result.get("status") != "GRADED" or result.get("task_id") != self.task["task_id"]
                        or isinstance(result.get("dev_score"), bool)
                        or not isinstance(result.get("dev_score"), (int, float))
                        or not math.isfinite(float(result["dev_score"]))
                        or isinstance(result.get("dev_cells"), bool)
                        or not isinstance(result.get("dev_cells"), int) or result["dev_cells"] < 1):
                    raise ValueError("public DEV adapter returned an invalid aggregate")
                response = {"status": "GRADED", "task_id": self.task["task_id"],
                            "dev_score": float(result["dev_score"]), "dev_cells": result["dev_cells"]}
                self._evaluation_count += 1
                self._last_candidate_sha = candidate_sha
                self._last_graded_candidate_sha = candidate_sha
                self._last_graded_candidate = candidate
                configuration_hash = _canonical_sha({
                    "task_id": self.task["task_id"],
                    "candidate_path": self.candidate_path,
                    "source_task": str(Path(self.runtime["source_task_root"]).resolve(strict=True)),
                    "image": self.task["public_dev_image"],
                    "image_id": self.task["public_dev_image_id"],
                    "dev_command": self.dev_command,
                    "timeout_seconds": timeout,
                    "arm_deadline_epoch": self.deadline.epoch,
                })
                receipt_sha = self._append_receipt({"schema": PROXY_SCHEMA, "request_id": job_id,
                    "arm_id": self.arm_id,
                    "task_id": self.task["task_id"],
                    **self.binding,
                    **evaluator_code,
                    "evaluator_config_sha256": configuration_hash,
                    "candidate_sha256": candidate_sha,
                    "request_sha256": hashlib.sha256(raw).hexdigest(),
                    "response_sha256": hashlib.sha256(
                        (json.dumps(response, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False) + "\n").encode()).hexdigest(),
                    "image": self.task["public_dev_image"],
                    "image_id": self.task["public_dev_image_id"],
                    "dev_score": response["dev_score"], "dev_cells": response["dev_cells"],
                    "status": "GRADED", "completed_at_epoch": time.time()})
        except BaseException as exc:
            clean_evaluator_timeout = (
                self._worker_error_class == "PublicDevkitTimeoutError"
                and self._worker_failure_code == "PUBLIC_DEV_EVALUATOR_TIMEOUT"
                and self._worker_cleanup_status == "CLEAN"
            )
            if clean_evaluator_timeout:
                self._budget_exhausted = True
                self._error = None
            else:
                self._failure_count += 1
            candidate_digest = locals().get("candidate_sha")
            if isinstance(candidate_digest, str) and re.fullmatch(r"[0-9a-f]{64}", candidate_digest):
                self._last_candidate_sha = candidate_digest
            response = {"status": "ERROR", "error": "PINNED_PUBLIC_DEV_EVALUATION_FAILED"}
            receipt = {"schema": PROXY_SCHEMA, "request_id": job_id,
                                  "arm_id": self.arm_id, "task_id": self.task["task_id"],
                                  **self.binding,
                                  "status": "BUDGET_EXHAUSTED" if clean_evaluator_timeout else "ERROR",
                                  "request_sha256": hashlib.sha256(raw).hexdigest()
                                  if "raw" in locals() else None,
                                  "candidate_sha256": candidate_digest,
                                  "error_class": type(exc).__name__,
                                  "proxy_failure": self._error,
                                  "worker_error_class": self._worker_error_class,
                                  "worker_failure_code": self._worker_failure_code,
                                  "worker_cleanup_status": self._worker_cleanup_status,
                                  **({"worker_diagnostic": self._worker_diagnostic}
                                     if self._worker_diagnostic is not None else {}),
                                  "completed_at_epoch": time.time()}
            receipt_sha = self._append_receipt(receipt)
            if clean_evaluator_timeout:
                self._budget_exhaustion_receipt_sha256 = receipt_sha
                response = {"status": "BUDGET_EXHAUSTED", "task_id": self.task["task_id"],
                            "reason": "PUBLIC_DEV_EVALUATOR_TIMEOUT_CLEANUP_VERIFIED"}
            code = self._verified_candidate_timeout_code()
            if code is not None and not clean_evaluator_timeout:
                response = {"status": "ERROR", "error": code}
        finally:
            try:
                os.unlink(name, dir_fd=self._request_fd)
            except OSError:
                # The candidate can remove or replace an untrusted queue file;
                # descriptor-based reads above ensure this cannot escape spool.
                pass
        self._write_response(job_id, response)

    def _run_host_score(self, candidate: bytes, timeout: int) -> Mapping[str, Any]:
        if self.score_callback is not None:
            return self.score_callback(candidate, timeout)
        payload = {
            "schema": "bananloop-autonomous-v01-host-public-dev-worker-v1",
            "task": self.task,
            "source_task_root": self.runtime["source_task_root"],
            "candidate_base64": base64.b64encode(candidate).decode("ascii"),
            "timeout_seconds": timeout,
        }
        remaining = self.deadline.remaining()
        if remaining <= 0:
            raise TimeoutError("arm deadline expired before host evaluator dispatch")
        process = subprocess.Popen(
            self.scorer_command, cwd=Path(__file__).resolve().parents[2],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=(os.name != "nt"), env=_trusted_worker_environment(),
        )
        with self._lock:
            self._active_scorer_process = process
        try:
            stdout, _stderr = process.communicate(
                (json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode(),
                timeout=min(float(timeout + (55 if self._uses_trusted_worker else 0)), remaining),
            )
        except subprocess.TimeoutExpired as exc:
            from .arm_watchdog import terminate_arm_process

            proof: dict[str, Any] = {}
            stopped = terminate_arm_process(process, own_group=(os.name != "nt"), evidence=proof)
            self._error = ("HOST_EVALUATOR_TERMINATED_BEFORE_VERIFIED_CONTAINER_CLEANUP"
                           if stopped else "HOST_EVALUATOR_PROCESS_STOP_UNKNOWN")
            raise TimeoutError("pinned host evaluator exceeded the arm deadline") from exc
        finally:
            with self._lock:
                if self._active_scorer_process is process:
                    self._active_scorer_process = None
        if len(stdout) > MAX_RESPONSE_BYTES:
            self._error = "HOST_EVALUATOR_WORKER_RESPONSE_TOO_LARGE"
            raise RuntimeError("pinned host evaluator returned oversized output")
        try:
            result = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if process.returncode != 0:
                self._error = "HOST_EVALUATOR_WORKER_FAILED_UNVERIFIABLE"
                raise RuntimeError("pinned host evaluator failed without a safe error receipt") from exc
            raise ValueError("pinned host evaluator response is malformed") from exc
        if process.returncode != 0:
            if (isinstance(result, dict)
                    and result.get("schema") == WORKER_ERROR_SCHEMA
                    and result.get("status") == "ERROR"
                    and isinstance(result.get("error_class"), str)
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,80}", result["error_class"])
                    and (result.get("failure_code") is None
                         or isinstance(result.get("failure_code"), str)
                         and re.fullmatch(r"PUBLIC_DEV_[A-Z0-9_]{1,72}", result["failure_code"]))
                    and result.get("cleanup_status") in {"CLEAN", "UNKNOWN", "NOT_REQUIRED"}):
                self._worker_error_class = result["error_class"]
                self._worker_failure_code = result.get("failure_code")
                self._worker_cleanup_status = result["cleanup_status"]
                diagnostic = result.get("diagnostic")
                if diagnostic is not None:
                    from .host_evaluator_worker import _is_safe_diagnostic

                    if not isinstance(diagnostic, dict) or not _is_safe_diagnostic(diagnostic):
                        self._error = "HOST_EVALUATOR_WORKER_FAILED_UNVERIFIABLE"
                        raise RuntimeError("pinned host evaluator returned unsafe diagnostics")
                    self._worker_diagnostic = diagnostic
                self._error = ("HOST_EVALUATOR_WORKER_FAILED_CLEANUP_UNKNOWN"
                               if result["cleanup_status"] == "UNKNOWN"
                               else "HOST_EVALUATOR_WORKER_FAILED")
            else:
                self._error = "HOST_EVALUATOR_WORKER_FAILED_UNVERIFIABLE"
            raise RuntimeError("pinned host evaluator worker failed")
        if not isinstance(result, dict):
            raise ValueError("pinned host evaluator response is malformed")
        return result

    def _append_receipt(self, record: Mapping[str, Any]) -> str:
        encoded = (json.dumps(dict(record), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
        fd = os.open(self.host_log, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        try:
            with os.fdopen(fd, "ab") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            return hashlib.sha256(encoded).hexdigest()
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _write_response(self, job_id: str, response: Mapping[str, Any]) -> None:
        target = f"{job_id}.json"
        data = (json.dumps(dict(response), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
        if len(data) > MAX_RESPONSE_BYTES or self._response_fd is None:
            self._error = self._error or "HOST_EVALUATOR_RESPONSE_PATH_UNSAFE"
            return
        try:
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                          | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=self._response_fd)
        except FileExistsError:
            self._error = self._error or "HOST_EVALUATOR_RESPONSE_PATH_UNSAFE"
            return
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())


_SANDBOX_WRAPPER = r'''import json, os, pathlib, sys, tempfile, time, uuid
CFG = __CONFIG__
args = sys.argv[1:]
prefix = ["-m", "benchmarks.autoresearchexam.public_dev_cli", "score"]
if args[:3] != prefix:
    os.execv(CFG["real_python"], [CFG["real_python"], *args])
if len(args) != len(CFG["dev_command"]) - 1:
    print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_REQUEST_MISMATCH"}))
    raise SystemExit(2)
expected_args = CFG["dev_command"][1:]
try:
    timeout_position = expected_args.index("--timeout-seconds") + 1
except ValueError:
    timeout_position = -1
if timeout_position < 0 or any(args[index] != expected_args[index]
                               for index in range(len(args)) if index != timeout_position):
    print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_REQUEST_MISMATCH"}))
    raise SystemExit(2)
def option(name):
    try: return args[args.index(name) + 1]
    except (ValueError, IndexError): return None
expected = {"--task-id": CFG["task_id"], "--candidate": CFG["candidate_path"],
            "--source-task": CFG["source_task"], "--image": CFG["image"],
            "--image-id": CFG["image_id"]}
if any(option(k) != v for k, v in expected.items()):
    print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_REQUEST_MISMATCH"}))
    raise SystemExit(2)
try:
    timeout = int(option("--timeout-seconds"))
except (TypeError, ValueError):
    timeout = 0
if not 1 <= timeout <= 3600 or str(timeout) != option("--timeout-seconds"):
    print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_TIMEOUT_INVALID"}))
    raise SystemExit(2)
rid = uuid.uuid4().hex
request_dir = pathlib.Path(CFG["request_dir"])
response_dir = pathlib.Path(CFG["response_dir"])
request = request_dir / (rid + ".json")
temporary = request_dir / (rid + ".tmp")
payload = json.dumps({"schema":"bananloop-autonomous-v01-host-evaluator-request-v1",
                      "request_id":rid,"timeout_seconds":timeout}, separators=(",", ":")) + "\n"
fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
with os.fdopen(fd, "w") as stream:
    stream.write(payload); stream.flush(); os.fsync(stream.fileno())
os.replace(temporary, request)
deadline = min(time.monotonic() + timeout, time.monotonic() + max(0.0, CFG["deadline_epoch"] - time.time()))
response_path = response_dir / (rid + ".json")
failure_path = response_dir / "_proxy-failed.json"
while time.monotonic() < deadline:
    if failure_path.is_symlink():
        print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_PROXY_FAILED"}))
        raise SystemExit(1)
    try:
        if failure_path.is_file() and failure_path.stat().st_size <= 16384:
            result = json.loads(failure_path.read_text(encoding="utf-8"))
            if isinstance(result, dict):
                error = result.get("error")
                if result.get("status") == "ERROR" and error == "PUBLIC_DEV_CANDIDATE_TIMEOUT":
                    print(json.dumps({"status":"ERROR","error":error}))
                else:
                    print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_PROXY_FAILED"}))
                raise SystemExit(1)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    if response_path.is_symlink():
        break
    try:
        if response_path.is_file() and response_path.stat().st_size <= 16384:
            result = json.loads(response_path.read_text(encoding="utf-8"))
            if isinstance(result, dict):
                print(json.dumps(result, sort_keys=True))
                raise SystemExit(0 if result.get("status") in {"GRADED", "BUDGET_EXHAUSTED"} else 1)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    time.sleep(0.02)
print(json.dumps({"status":"ERROR","error":"PINNED_PUBLIC_DEV_EVALUATOR_TIMEOUT"}))
raise SystemExit(1)
'''


def _trusted_worker_environment() -> dict[str, str]:
    """Keep Python startup and Docker endpoint selection out of inherited env."""
    blocked = {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT",
               "PYTHONUSERBASE", "PYTHONEXECUTABLE", "DOCKER_HOST", "DOCKER_CONTEXT",
               "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"}
    environment = {key: value for key, value in os.environ.items()
                   if key not in blocked and not key.startswith("PYTHON")}
    environment["PYTHONHASHSEED"] = "0"
    return environment


def _canonical_sha(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _evaluator_code_binding() -> dict[str, str]:
    """Digest evaluator package, catalogue, bridge and worker code."""
    repo = Path(__file__).resolve().parents[2]
    evaluator_root = repo / "benchmarks" / "autoresearchexam"
    files = []
    for path in sorted(evaluator_root.rglob("*"),
                       key=lambda item: item.relative_to(repo).as_posix()):
        if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("trusted evaluator source tree contains an unsafe entry")
        data = path.read_bytes()
        files.append({"path": path.relative_to(repo).as_posix(),
                      "sha256": hashlib.sha256(data).hexdigest(),
                      "size_bytes": len(data)})
    catalogue = repo / "benchmarks" / "autonomous_v01" / "task-catalogue.json"
    if catalogue.is_symlink() or not catalogue.is_file():
        raise ValueError("trusted evaluator task catalogue is missing or unsafe")
    data = catalogue.read_bytes()
    files.append({"path": catalogue.relative_to(repo).as_posix(),
                  "sha256": hashlib.sha256(data).hexdigest(),
                  "size_bytes": len(data)})
    bridge = Path(__file__).resolve(strict=True)
    worker = bridge.with_name("host_evaluator_worker.py").resolve(strict=True)
    return {
        "public_evaluator_tree_sha256": _canonical_sha(files),
        "host_evaluator_bridge_sha256": hashlib.sha256(bridge.read_bytes()).hexdigest(),
        "host_evaluator_worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest(),
    }
