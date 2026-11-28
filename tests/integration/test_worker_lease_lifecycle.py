from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time

import pytest

from bananloop.budget_ledger import BudgetLedger
from bananloop.process import ProcessCancelled, run_process
from bananloop.worker_queue import DurableWorkerQueue, WorkerQueueError


def _queue(tmp_path, job_id: str):
    path = tmp_path / "registry.sqlite3"
    ledger = BudgetLedger(path)
    ledger.create_root("campaign", {"agent_calls": 10})
    ledger.close()
    queue = DurableWorkerQueue(path)
    queue.enqueue(job_id=job_id, enqueue_key=job_id, campaign_id="campaign",
                  action_id=f"action:{job_id}", resource="agent_calls",
                  upper_bound=3, request={"job": job_id})
    return path, queue


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _pid_is_running(pid: int) -> bool:
    if sys.platform.startswith("linux"):
        try:
            stat = open(f"/proc/{pid}/stat", encoding="ascii").read()
        except FileNotFoundError:
            return False
        return stat[stat.rfind(")") + 2:].split()[0] != "Z"
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.skipif(os.name == "nt", reason="real process-group assertion is POSIX-specific")
def test_expiry_stops_real_child_tree_and_classifies_unknown(tmp_path):
    _, queue = _queue(tmp_path, "expiry-process")
    marker = tmp_path / "ticks"
    pidfile = tmp_path / "child.pid"
    lease = queue.claim("expiry-process", "worker-a", lease_seconds=1)
    queue.mark_dispatched("expiry-process", "worker-a", lease["fence"])
    child = "import pathlib,time,os; p=pathlib.Path(%r); open(%r,'w').write(str(os.getpid()));\nwhile True: p.open('a').write('x'); time.sleep(.03)" % (str(marker), str(pidfile))
    parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',%r]);\nwhile True: time.sleep(.1)" % child

    with pytest.raises(ProcessCancelled, match="lease expired"):
        with queue.process_guard("expiry-process", "worker-a", lease["fence"]):
            run_process([sys.executable, "-c", parent], cwd=tmp_path, timeout=10)
    pid = int(pidfile.read_text())
    count = len(marker.read_text())
    time.sleep(0.15)
    assert len(marker.read_text()) == count
    assert not _pid_is_running(pid)

    assert queue.cancel("expiry-process", reason="lease expired") == "UNKNOWN"
    assert queue.get_job("expiry-process")["state"] == "UNKNOWN"
    unknown = queue.events("expiry-process")
    assert [event["event_type"] for event in unknown].count("JOB_UNKNOWN") == 1
    ledger = BudgetLedger(queue.path)
    try:
        snapshot = ledger.snapshot("campaign")["agent_calls"]
        assert snapshot["unknown"] == 3
        assert snapshot["spent"] == 0
    finally:
        ledger.close()
    queue.close()


def test_completion_and_expiry_race_has_one_terminal_classification(tmp_path):
    path, queue = _queue(tmp_path, "race")
    lease = queue.claim("race", "worker-race", lease_seconds=1)
    queue.mark_dispatched("race", "worker-race", lease["fence"])
    time.sleep(0.95)
    barrier = threading.Barrier(3)
    outcomes: list[str] = []

    def complete():
        other = DurableWorkerQueue(path)
        barrier.wait()
        try:
            other.complete("race", "worker-race", lease["fence"],
                           output_digest=_digest(b"out"), receipt_digest=_digest(b"receipt"),
                           actual_amount=1, result_payload={"value": "out"})
            outcomes.append("COMPLETED")
        except WorkerQueueError:
            outcomes.append("LOST")
        finally:
            other.close()

    def expire():
        other = DurableWorkerQueue(path)
        barrier.wait()
        other.expire(now=time.time() + 1)
        outcomes.append("EXPIRED")
        other.close()

    threads = [threading.Thread(target=complete), threading.Thread(target=expire)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    terminal = queue.get_job("race")["state"]
    assert terminal in {"COMPLETED", "UNKNOWN"}
    events = queue.events("race")
    terminal_events = [e for e in events if e["event_type"] in {"JOB_COMPLETED", "JOB_UNKNOWN"}]
    assert len(terminal_events) == 1
    if terminal == "COMPLETED":
        result = queue.get_result("race")
        assert result["response"]["actual_usage"] == {"agent_calls": 1}
        assert queue.complete(
            "race", "worker-race", lease["fence"],
            output_digest=_digest(b"out"), receipt_digest=_digest(b"receipt"),
            actual_amount=1, result_payload={"value": "out"},
        ) == result["response"]
        assert outcomes.count("COMPLETED") == 1
        ledger = BudgetLedger(queue.path)
        try:
            assert ledger.snapshot("campaign")["agent_calls"]["spent"] == 1
        finally:
            ledger.close()
    else:
        with pytest.raises(WorkerQueueError, match="no committed result"):
            queue.get_result("race")
        assert outcomes.count("LOST") == 1
        assert queue.expire() == {"released": 0, "unknown": 0}
    queue.close()


def test_abrupt_worker_exit_after_dispatch_remains_unknown_and_is_not_retried(tmp_path):
    path, queue = _queue(tmp_path, "crash")
    source_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
    worker = (
        "import os,sys; sys.path.insert(0, %r); "
        "from bananloop.worker_queue import DurableWorkerQueue; "
        "q=DurableWorkerQueue(%r); "
        "lease=q.claim('crash','worker-crash',lease_seconds=1); "
        "q.mark_dispatched('crash','worker-crash',lease['fence']); os._exit(71)"
    ) % (source_root, str(path))
    crashed = subprocess.run([sys.executable, "-c", worker], cwd=tmp_path, timeout=10,
                             check=False, capture_output=True)
    assert crashed.returncode == 71
    # The child died after the durable dispatch boundary and before writing a receipt.
    time.sleep(1.05)
    assert queue.expire() == {"released": 0, "unknown": 1}
    assert queue.get_job("crash")["state"] == "UNKNOWN"
    with pytest.raises(WorkerQueueError, match="not READY"):
        queue.claim("crash", "worker-retry", lease_seconds=10)
    assert [e["event_type"] for e in queue.events("crash")].count("JOB_UNKNOWN") == 1
    ledger = BudgetLedger(queue.path)
    try:
        assert ledger.snapshot("campaign")["agent_calls"]["unknown"] == 3
    finally:
        ledger.close()
    queue.close()
