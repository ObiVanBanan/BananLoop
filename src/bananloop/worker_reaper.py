"""Detached lease reaper. One short-lived supervisor follows one fenced job."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from .contracts import utc_now
from .process_cgroup import configure_service_delegated_root
from .worker_queue import DurableWorkerQueue


_HEARTBEAT_INTERVAL_SECONDS = 1.0


def _record(queue: DurableWorkerQueue, job_id: str, fence: int, state: str,
            error: str | None = None, *, insert: bool = False) -> None:
    now = utc_now()
    with queue._transaction():
        if insert:
            queue.conn.execute(
                "INSERT INTO worker_lease_reapers(job_id,fence,pid,state,started_at,heartbeat_at,last_error) "
                "VALUES(?,?,?,'RUNNING',?,?,NULL) "
                "ON CONFLICT(job_id,fence,pid) DO UPDATE SET state='RUNNING',"
                "started_at=excluded.started_at,heartbeat_at=excluded.heartbeat_at,"
                "stopped_at=NULL,last_error=NULL",
                (job_id, fence, os.getpid(), now, now),
            )
        else:
            queue.conn.execute(
                "UPDATE worker_lease_reapers SET state=?,heartbeat_at=?,stopped_at=?,last_error=? "
                "WHERE job_id=? AND fence=? AND pid=?",
                (state, now, now if state != "RUNNING" else None,
                 None if error is None else error[:1000],
                 job_id, fence, os.getpid()),
            )


def run(registry_path: str, job_id: str, fence: int, interval: float) -> int:
    configure_service_delegated_root(os.environ.get("BANANLOOP_CGROUP_ROOT"))
    queue = DurableWorkerQueue(registry_path)
    try:
        # Match the queue's 30-second bounded write wait. A short heartbeat
        # timeout can turn ordinary terminal-settlement contention into a
        # failed reaper row immediately after the job has completed.
        job = queue.get_job(job_id)
        if int(job["fence"]) != fence or job["state"] not in {"LEASED", "DISPATCHED"}:
            return 2
        with queue._transaction():
            now = utc_now()
            queue.conn.execute(
                "UPDATE worker_lease_reapers SET state='FAILED',heartbeat_at=?,stopped_at=?,"
                "last_error='reaper process restarted by service manager' "
                "WHERE job_id=? AND fence=? AND state='RUNNING'",
                (now, now, job_id, fence),
            )
        _record(queue, job_id, fence, "RUNNING", insert=True)
        last_heartbeat = time.monotonic()
        cleanup_failures = 0
        while True:
            job = queue.get_job(job_id)
            if int(job["fence"]) != fence or job["state"] not in {"LEASED", "DISPATCHED"}:
                _record(queue, job_id, fence, "STOPPED")
                return 0
            lease_until = job["lease_until"]
            if lease_until is None:
                _record(queue, job_id, fence, "FAILED", "active lease has no expiry")
                return 1
            remaining = float(lease_until) - time.time()
            if remaining <= 0:
                try:
                    queue.expire(job_id=job_id, fence=fence,
                                 campaign_id=job["campaign_id"])
                except Exception as exc:
                    # UNKNOWN is committed only after process cleanup succeeds.
                    _record(queue, job_id, fence, "RUNNING",
                            f"{type(exc).__name__}: {exc}")
                    last_heartbeat = time.monotonic()
                    # Keep one bounded diagnostic row and back off while cleanup
                    # remains impossible; the systemd unit stays alive to retry.
                    cleanup_failures += 1
                    time.sleep(min(30.0, max(interval, 1.0) * 2 ** min(cleanup_failures - 1, 5)))
                    continue
                continue
            if time.monotonic() - last_heartbeat >= _HEARTBEAT_INTERVAL_SECONDS:
                _record(queue, job_id, fence, "RUNNING")
                last_heartbeat = time.monotonic()
            time.sleep(min(interval, remaining))
    except Exception as exc:
        try:
            _record(queue, job_id, fence, "FAILED", f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return 1
    finally:
        queue.close()


def main(argv: list[str] | None = None) -> int:
    values = sys.argv[1:] if argv is None else argv
    if len(values) != 4:
        return 2
    registry_path, job_id, fence_raw, interval_raw = values
    try:
        fence, interval = int(fence_raw), float(interval_raw)
        if fence <= 0 or not 0 < interval <= 1:
            return 2
    except ValueError:
        return 2
    return run(registry_path, job_id, fence, interval)


if __name__ == "__main__":  # pragma: no cover - launched as a detached supervisor
    raise SystemExit(main())
