"""Explicit fake lease supervisor for Windows offline logic tests only.

This backend records the expected supervisor-ready row and tracks synthetic
scope paths so queue/runtime behavior can be tested where systemd and cgroup v2
do not exist. It does not contain processes and must never be used by a test
claiming to verify crash recovery or process-tree isolation.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from bananloop.contracts import utc_now
from bananloop import process, process_cgroup, worker_queue


_SCOPE_NAME = re.compile(r"^bananloop-worker-[0-9a-f]{24}$")


def install(*, root: Path, monkeypatch=None) -> None:
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)

    def set_attr(target, name, value):
        if monkeypatch is None:
            setattr(target, name, value)
        else:
            monkeypatch.setattr(target, name, value)

    def create_scope(_job_id, _fence):
        path = root / f"bananloop-worker-{uuid.uuid4().hex[:24]}"
        path.mkdir()
        return path

    def attach_fake_process(scope_path, pid):
        scope = Path(scope_path).resolve()
        if scope.parent != root or not _SCOPE_NAME.fullmatch(scope.name) or pid <= 0:
            raise RuntimeError("invalid synthetic worker process scope")

    def kill_fake_scope(scope_path, *, timeout=5.0):
        del timeout
        scope = Path(scope_path).resolve()
        if scope.parent != root or not _SCOPE_NAME.fullmatch(scope.name):
            raise RuntimeError("synthetic scope escaped its test root")
        shutil.rmtree(scope, ignore_errors=True)
        return True

    def start_fake_reaper(queue, job_id, fence):
        job = queue.get_job(job_id)
        if (job is None or int(job["fence"]) != fence or job["state"] != "LEASED"):
            raise worker_queue.WorkerQueueError("test supervisor readiness lost the active lease")
        now = utc_now()
        with queue._transaction():
            queue.conn.execute(
                "INSERT INTO worker_lease_reapers(job_id,fence,pid,state,started_at,heartbeat_at,last_error) "
                "VALUES(?,?,?,'RUNNING',?,?,NULL) "
                "ON CONFLICT(job_id,fence,pid) DO UPDATE SET state='RUNNING',"
                "started_at=excluded.started_at,heartbeat_at=excluded.heartbeat_at,"
                "stopped_at=NULL,last_error=NULL",
                (job_id, fence, os.getpid(), now, now),
            )

    def start_offline_process(argv, **kwargs):
        # Offline logic tests need their child process to run, but cannot claim
        # cgroup containment. Production keeps the gated pass_fds path and its
        # fail-closed checks unchanged.
        process.check_process_control()
        return subprocess.Popen(argv, **kwargs)

    set_attr(worker_queue, "create_process_scope", create_scope)
    set_attr(worker_queue, "kill_process_scope", kill_fake_scope)
    set_attr(worker_queue.DurableWorkerQueue, "_start_lease_reaper", start_fake_reaper)
    set_attr(process_cgroup, "attach_process", attach_fake_process)
    set_attr(process, "start_managed_process", start_offline_process)
