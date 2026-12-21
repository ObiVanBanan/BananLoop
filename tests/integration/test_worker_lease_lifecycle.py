from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time

import pytest

from bananloop.budget_ledger import BudgetLedger
from bananloop.process import ProcessCancelled, ProcessError, run_process
from bananloop.process_cgroup import ProcessScopeError, current_cgroup_v2_path
from bananloop.contracts import RuntimePaths
from bananloop.registry import CampaignRegistry
from bananloop.worker_queue import DurableWorkerQueue, WorkerQueueError
import bananloop.worker_queue as worker_queue_module
import bananloop.worker_reaper as worker_reaper_module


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


def _persist_fake_scope(queue, tmp_path, job_id, fence):
    scope = tmp_path / f"bananloop-worker-{'a' * 24}"
    scope.mkdir(exist_ok=True)
    with queue._transaction():
        queue.conn.execute(
            "INSERT INTO worker_process_scopes(job_id,fence,scope_path,created_at) VALUES(?,?,?,?)",
            (job_id, fence, str(scope), "test"),
        )
    return scope


def test_pre_dispatch_expiry_after_worker_crash_cleans_scope_before_reclaim(
        tmp_path, monkeypatch):
    path, queue = _queue(tmp_path, "leased-crash")
    lease = queue.claim("leased-crash", "worker-crashed", lease_seconds=1, now=100)
    scope = _persist_fake_scope(queue, tmp_path, "leased-crash", lease["fence"])
    queue.close()

    killed = []
    monkeypatch.setattr(worker_queue_module, "kill_process_scope",
                        lambda value: killed.append(str(value)) or True)
    recovered = DurableWorkerQueue(path)
    assert recovered.expire(now=102) == {"released": 1, "unknown": 0}
    assert killed == [str(scope)]
    assert recovered.get_job("leased-crash")["state"] == "READY"
    assert recovered.conn.execute(
        "SELECT COUNT(*) FROM worker_process_scopes WHERE job_id='leased-crash'",
    ).fetchone()[0] == 0
    retry = recovered.claim("leased-crash", "worker-retry", lease_seconds=10, now=103)
    assert retry["fence"] == lease["fence"] + 1
    recovered.close()


def test_pre_dispatch_expiry_keeps_lease_and_reservation_when_scope_kill_fails(
        tmp_path, monkeypatch):
    _, queue = _queue(tmp_path, "leased-cleanup-failure")
    lease = queue.claim("leased-cleanup-failure", "worker-crashed", lease_seconds=1, now=100)
    _persist_fake_scope(queue, tmp_path, "leased-cleanup-failure", lease["fence"])

    def fail_kill(_scope):
        raise ProcessScopeError("injected pre-dispatch cleanup failure")

    monkeypatch.setattr(worker_queue_module, "kill_process_scope", fail_kill)
    with pytest.raises(WorkerQueueError, match="cannot confirm worker process shutdown"):
        queue.expire(now=102)
    assert queue.get_job("leased-cleanup-failure")["state"] == "LEASED"
    assert queue.ledger.snapshot("campaign")["agent_calls"]["reserved"] == 3
    with pytest.raises(WorkerQueueError, match="not READY"):
        queue.claim("leased-cleanup-failure", "worker-retry", lease_seconds=10, now=103)

    monkeypatch.setattr(worker_queue_module, "kill_process_scope", lambda _scope: True)
    assert queue.expire(now=102) == {"released": 1, "unknown": 0}
    assert queue.get_job("leased-cleanup-failure")["state"] == "READY"
    queue.close()


def test_pre_dispatch_cancel_cleans_registered_scope_before_terminal_state(
        tmp_path, monkeypatch):
    _, queue = _queue(tmp_path, "leased-cancel-scope")
    lease = queue.claim("leased-cancel-scope", "worker-cancelled", lease_seconds=30, now=100)
    scope = _persist_fake_scope(queue, tmp_path, "leased-cancel-scope", lease["fence"])
    killed = []
    monkeypatch.setattr(worker_queue_module, "kill_process_scope",
                        lambda value: killed.append(str(value)) or True)
    assert queue.cancel("leased-cancel-scope", reason="cancel before dispatch") == "CANCELLED"
    assert killed == [str(scope)]
    assert queue.get_job("leased-cancel-scope")["state"] == "CANCELLED"
    assert queue.conn.execute(
        "SELECT COUNT(*) FROM worker_process_scopes WHERE job_id='leased-cancel-scope'",
    ).fetchone()[0] == 0
    queue.close()


def test_concurrent_pre_dispatch_expiry_kills_scope_once(tmp_path, monkeypatch):
    path, queue = _queue(tmp_path, "leased-expiry-race")
    lease = queue.claim("leased-expiry-race", "worker-crashed", lease_seconds=1, now=100)
    _persist_fake_scope(queue, tmp_path, "leased-expiry-race", lease["fence"])
    killed = []
    kill_lock = threading.Lock()

    def kill(scope):
        with kill_lock:
            killed.append(str(scope))
        time.sleep(0.1)
        return True

    monkeypatch.setattr(worker_queue_module, "kill_process_scope", kill)
    barrier = threading.Barrier(3)
    results = []

    def expire_from_other_connection():
        other = DurableWorkerQueue(path)
        barrier.wait()
        results.append(other.expire(now=102, job_id="leased-expiry-race",
                                    fence=lease["fence"], campaign_id="campaign"))
        other.close()

    threads = [threading.Thread(target=expire_from_other_connection) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert len(killed) == 1
    assert sum(result["released"] for result in results) == 1
    assert queue.get_job("leased-expiry-race")["state"] == "READY"
    queue.close()


def test_persisted_scope_must_be_direct_child_of_service_delegation_root(
        tmp_path, monkeypatch):
    from bananloop.process_cgroup import _validate_scope_path

    delegated = tmp_path / "service-delegated"
    unrelated = tmp_path / "other-cgroup"
    delegated.mkdir()
    unrelated.mkdir()

    def make_scope(parent):
        scope = parent / f"bananloop-worker-{'b' * 24}"
        scope.mkdir()
        for name in ("cgroup.procs", "cgroup.events", "cgroup.kill"):
            (scope / name).write_text("populated 0" if name == "cgroup.events" else "",
                                      encoding="ascii")
        return scope

    allowed = make_scope(delegated)
    forged = make_scope(unrelated)
    monkeypatch.setattr("bananloop.process_cgroup.current_cgroup_v2_path",
                        lambda: delegated)
    monkeypatch.setattr("bananloop.process_cgroup._is_cgroup2_path", lambda _path: True)
    monkeypatch.setattr(os, "geteuid", lambda: delegated.stat().st_uid, raising=False)
    assert _validate_scope_path(allowed) == allowed
    with pytest.raises(ProcessScopeError, match="service delegated subtree"):
        _validate_scope_path(forged)


@pytest.mark.skipif(os.name != "posix", reason="systemd reaper command is Linux/POSIX-specific")
def test_systemd_reaper_receives_service_delegation_root(tmp_path, monkeypatch):
    _, queue = _queue(tmp_path, "reaper-root")
    root = tmp_path / "delegated-service"
    root.mkdir()
    command = []
    monkeypatch.setattr(worker_queue_module.shutil, "which", lambda _name: "/usr/bin/systemd-run")
    monkeypatch.setattr(worker_queue_module, "current_cgroup_v2_path", lambda: root)
    monkeypatch.setattr(queue, "_lease_unit_active", lambda _unit: False)
    monkeypatch.setattr(queue, "_wait_for_reaper_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker_queue_module.subprocess, "run",
                        lambda argv, **_kwargs: command.extend(argv))
    queue._start_lease_reaper("reaper-root", 1)
    assert f"--setenv=BANANLOOP_CGROUP_ROOT={root}" in command
    queue.close()


def _pid_is_running(pid: int) -> bool:
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as stream:
                stat = stream.read()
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
    if current_cgroup_v2_path() is None:
        pytest.skip("a writable delegated cgroup v2 scope is required for process-tree proof")
    _, queue = _queue(tmp_path, "expiry-process")
    marker = tmp_path / "ticks"
    pidfile = tmp_path / "child.pid"
    lease = queue.claim("expiry-process", "worker-a", lease_seconds=1)
    queue.mark_dispatched("expiry-process", "worker-a", lease["fence"],
                          now=lease["lease_until"] - 1)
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
    queue.mark_dispatched("race", "worker-race", lease["fence"],
                          now=lease["lease_until"] - 0.5)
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


def test_reaper_waits_for_short_writer_lock_during_heartbeat(tmp_path, monkeypatch):
    import sqlite3

    path, queue = _queue(tmp_path, "heartbeat-lock")
    monkeypatch.setattr(queue, "_start_lease_reaper", lambda *_args: None)
    lease = queue.claim("heartbeat-lock", "worker-a", lease_seconds=30)
    queue.mark_dispatched("heartbeat-lock", "worker-a", lease["fence"])

    inserted = threading.Event()
    heartbeat_ready = threading.Event()
    allow_heartbeat = threading.Event()
    original_record = worker_reaper_module._record
    monkeypatch.setattr(worker_reaper_module, "_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(worker_reaper_module, "configure_service_delegated_root", lambda _root: None)

    def synchronized_record(reaper_queue, job_id, fence, state, error=None, *, insert=False):
        if insert:
            result = original_record(reaper_queue, job_id, fence, state, error, insert=True)
            inserted.set()
            return result
        if state == "RUNNING" and not heartbeat_ready.is_set():
            heartbeat_ready.set()
            assert allow_heartbeat.wait(timeout=5)
        return original_record(reaper_queue, job_id, fence, state, error, insert=insert)

    monkeypatch.setattr(worker_reaper_module, "_record", synchronized_record)
    outcomes = []
    reaper = threading.Thread(
        target=lambda: outcomes.append(worker_reaper_module.run(
            str(path), "heartbeat-lock", int(lease["fence"]), 0.01,
        )),
        daemon=True,
    )
    reaper.start()
    blocker = sqlite3.connect(path, timeout=2, isolation_level=None)
    try:
        assert inserted.wait(timeout=5)
        blocker.execute("BEGIN IMMEDIATE")
        assert heartbeat_ready.wait(timeout=5)
        allow_heartbeat.set()
        # The old one-second override expired during this deterministic writer
        # hold; the queue's normal 30-second bound should wait and recover.
        time.sleep(1.25)
        blocker.commit()
        queue.complete(
            "heartbeat-lock", "worker-a", lease["fence"],
            output_digest=_digest(b'{"result":"completed"}'), receipt_digest=_digest(b"receipt"),
            actual_amount=1, result_payload={"result": "completed"},
        )
        reaper.join(timeout=5)
        assert not reaper.is_alive(), "reaper did not observe the terminal job"
        assert outcomes == [0]
        rows = queue.conn.execute(
            "SELECT state,last_error FROM worker_lease_reapers "
            "WHERE job_id='heartbeat-lock' AND fence=?", (lease["fence"],),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["state"] == "STOPPED"
        assert rows[0]["last_error"] is None
        events = [row["event_type"] for row in queue.events("heartbeat-lock")]
        assert events.count("JOB_DISPATCHED") == 1
        assert events.count("JOB_COMPLETED") == 1
    finally:
        allow_heartbeat.set()
        if blocker.in_transaction:
            blocker.rollback()
        blocker.close()
        if reaper.is_alive():
            try:
                queue.cancel("heartbeat-lock", reason="test cleanup")
            except WorkerQueueError:
                pass
            reaper.join(timeout=5)
        queue.close()


def test_reaper_expires_under_writer_lock_after_unlock_without_retry(tmp_path, monkeypatch):
    import sqlite3

    path, queue = _queue(tmp_path, "expiry-lock")
    monkeypatch.setattr(queue, "_start_lease_reaper", lambda *_args: None)
    lease = queue.claim("expiry-lock", "worker-a", lease_seconds=1)
    queue.mark_dispatched("expiry-lock", "worker-a", lease["fence"])
    scope = _persist_fake_scope(queue, tmp_path, "expiry-lock", lease["fence"])
    removed_scopes = []
    monkeypatch.setattr(worker_queue_module, "kill_process_scope",
                        lambda scope_path: removed_scopes.append(scope_path))

    inserted = threading.Event()
    heartbeat_ready = threading.Event()
    allow_heartbeat = threading.Event()
    original_record = worker_reaper_module._record
    monkeypatch.setattr(worker_reaper_module, "_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(worker_reaper_module, "configure_service_delegated_root", lambda _root: None)

    def synchronized_record(reaper_queue, job_id, fence, state, error=None, *, insert=False):
        if insert:
            result = original_record(reaper_queue, job_id, fence, state, error, insert=True)
            inserted.set()
            return result
        if state == "RUNNING" and not heartbeat_ready.is_set():
            heartbeat_ready.set()
            assert allow_heartbeat.wait(timeout=5)
        return original_record(reaper_queue, job_id, fence, state, error, insert=insert)

    monkeypatch.setattr(worker_reaper_module, "_record", synchronized_record)
    outcomes = []
    reaper = threading.Thread(
        target=lambda: outcomes.append(worker_reaper_module.run(
            str(path), "expiry-lock", int(lease["fence"]), 0.01,
        )),
        daemon=True,
    )
    reaper.start()
    blocker = sqlite3.connect(path, timeout=2, isolation_level=None)
    try:
        assert inserted.wait(timeout=5)
        blocker.execute("BEGIN IMMEDIATE")
        assert heartbeat_ready.wait(timeout=5)
        allow_heartbeat.set()
        time.sleep(1.25)
        assert time.time() >= lease["lease_until"]
        assert queue.get_job("expiry-lock")["state"] == "DISPATCHED"
        blocker.commit()

        reaper.join(timeout=5)
        assert not reaper.is_alive(), "reaper did not settle the expired dispatched lease"
        assert outcomes == [0]
        assert removed_scopes == [str(scope)]
        assert queue.get_job("expiry-lock")["state"] == "UNKNOWN"
        events = [row["event_type"] for row in queue.events("expiry-lock")]
        assert events.count("JOB_DISPATCHED") == 1
        assert events.count("JOB_UNKNOWN") == 1
        assert queue.ledger.snapshot("campaign")["agent_calls"]["unknown"] == 3
        with pytest.raises(WorkerQueueError, match="not READY"):
            queue.claim("expiry-lock", "worker-retry", lease_seconds=10)
        with pytest.raises(WorkerQueueError, match="does not own a live lease"):
            queue.complete(
                "expiry-lock", "worker-a", lease["fence"],
                output_digest=_digest(b'{"result":"late"}'), receipt_digest=_digest(b"late-receipt"),
                actual_amount=1, result_payload={"result": "late"},
            )
    finally:
        allow_heartbeat.set()
        if blocker.in_transaction:
            blocker.rollback()
        blocker.close()
        if reaper.is_alive():
            reaper.join(timeout=5)
        queue.close()


@pytest.mark.skipif(os.name == "nt", reason="systemd/cgroup crash recovery is not implemented on Windows")
def test_abrupt_worker_exit_after_dispatch_remains_unknown_and_is_not_retried(tmp_path):
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode:
        pytest.skip("systemd user manager is unavailable")
    if current_cgroup_v2_path() is None:
        pytest.skip("a writable delegated cgroup v2 scope is required for process-tree proof")
    path, queue = _queue(tmp_path, "crash")
    source_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
    marker = tmp_path / "crash-ticks"
    pidfile = tmp_path / "crash-child.pid"
    workload = (
        "import pathlib,os,time; p=pathlib.Path(%r); open(%r,'w').write(str(os.getpid()));\n"
        "while True: p.open('a').write('x'); time.sleep(.03)"
    ) % (str(marker), str(pidfile))
    worker = (
        "import sys\n"
        "sys.path.insert(0, %r)\n"
        "from bananloop.worker_queue import DurableWorkerQueue\n"
        "from bananloop.process import run_process\n"
        "q=DurableWorkerQueue(%r)\n"
        # This test runs a real child process and a systemd scope. A one second
        # lease can expire while a loaded CI runner is starting Python, before
        # the worker reaches mark_dispatched, which makes the crash scenario
        # fail before the behavior under test. Keep enough startup margin while
        # preserving the real expiry/reaper path below.
        "lease=q.claim('crash','worker-crash',lease_seconds=10)\n"
        "q.mark_dispatched('crash','worker-crash',lease['fence'])\n"
        "with q.process_guard('crash','worker-crash',lease['fence']):\n"
        "    run_process([sys.executable,'-c',%r],cwd=%r,timeout=30)\n"
    ) % (source_root, str(path), workload, str(tmp_path))
    worker_proc = subprocess.Popen([sys.executable, "-c", worker], cwd=tmp_path,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not pidfile.exists():
        if worker_proc.poll() is not None:
            stdout, stderr = worker_proc.communicate()
            pytest.fail(f"worker exited before child launched: {stdout!r} {stderr!r}")
        time.sleep(0.02)
    assert pidfile.exists(), "worker did not start its managed child"
    child_pid = int(pidfile.read_text())
    before = len(marker.read_text())
    os.kill(worker_proc.pid, 9)
    assert worker_proc.wait(timeout=5) == -9
    subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL",
                    _lease_unit(path, "crash", queue.get_job("crash")["fence"])], check=True)
    lease_until = float(queue.get_job("crash")["lease_until"])
    time.sleep(0.15)
    before_reap = len(marker.read_text())
    assert before_reap > before, "child should remain live after SIGKILL and before lease expiry"
    assert queue.conn.execute(
        "SELECT COUNT(*) FROM worker_process_scopes WHERE job_id='crash'",
    ).fetchone()[0] == 1
    # No call to expire() here: systemd recovers the killed lease supervisor.
    deadline = time.monotonic() + max(4.0, lease_until - time.time() + 3.0)
    while time.monotonic() < deadline:
        job_state = queue.get_job("crash")["state"]
        reapers = queue.conn.execute(
            "SELECT pid,state,started_at FROM worker_lease_reapers WHERE job_id='crash' AND fence=?",
            (int(queue.get_job("crash")["fence"]),),
        ).fetchall()
        if (job_state == "UNKNOWN" and reapers
                and all(row["state"] in {"STOPPED", "FAILED"} for row in reapers)):
            break
        time.sleep(0.02)
    assert job_state == "UNKNOWN", "detached reaper did not classify expiry within its bounded interval"
    assert reapers and all(row["state"] in {"STOPPED", "FAILED"} for row in reapers)
    assert any(row["state"] == "STOPPED" for row in reapers)
    reaped_at = time.time()
    assert reaped_at - lease_until < 2.0
    dispatch_event = next(event for event in queue.events("crash")
                          if event["event_type"] == "JOB_DISPATCHED")
    assert min(row["started_at"] for row in reapers) <= dispatch_event["created_at"]
    after_expiry = len(marker.read_text())
    time.sleep(0.15)
    assert len(marker.read_text()) == after_expiry
    assert after_expiry > before_reap
    assert not _pid_is_running(child_pid)
    assert queue.conn.execute(
        "SELECT COUNT(*) FROM worker_process_scopes WHERE job_id='crash'",
    ).fetchone()[0] == 0
    shutdown_deadline = time.monotonic() + 2
    while time.monotonic() < shutdown_deadline and any(
            _pid_is_running(int(row["pid"])) for row in reapers):
        time.sleep(0.02)
    assert all(not _pid_is_running(int(row["pid"])) for row in reapers)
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


def _lease_unit(path, job_id, fence):
    suffix = hashlib.sha256(f"{path.resolve()}:{job_id}:{fence}".encode()).hexdigest()[:24]
    return f"bananloop-lease-{suffix}.service"


@pytest.mark.skipif(os.name != "posix", reason="systemd user service recovery is POSIX-specific")
def test_application_startup_rearms_missing_dispatched_reaper(tmp_path):
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode:
        pytest.skip("systemd user manager is unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = CampaignRegistry(repo, paths=RuntimePaths.for_repo(repo, tmp_path / "state"))
    ledger = registry.budget_ledger()
    ledger.create_root("campaign", {"agent_calls": 10})
    ledger.close()

    queue = registry.worker_queue()
    queue.enqueue(job_id="startup-recovery", enqueue_key="startup-recovery",
                  campaign_id="campaign", action_id="action:startup-recovery",
                  resource="agent_calls", upper_bound=3, request={"job": "startup-recovery"})
    lease = queue.claim("startup-recovery", "worker-a", lease_seconds=4)
    queue.mark_dispatched("startup-recovery", "worker-a", lease["fence"])
    unit = _lease_unit(registry.path, "startup-recovery", lease["fence"])
    old = queue.conn.execute(
        "SELECT pid,started_at FROM worker_lease_reapers "
        "WHERE job_id=? AND fence=? AND state='RUNNING'",
        ("startup-recovery", lease["fence"]),
    ).fetchone()
    assert old is not None
    queue.close()

    # Model a manager restart that lost its transient unit without terminating
    # systemd itself; stopping this test-owned unit leaves the durable DB row.
    subprocess.run(["systemctl", "--user", "stop", unit], check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert subprocess.run(["systemctl", "--user", "is-active", unit],
                          capture_output=True).returncode != 0

    recovered = registry.worker_queue(recover=True)
    current = recovered.conn.execute(
        "SELECT pid,state,started_at FROM worker_lease_reapers WHERE job_id=? AND fence=? "
        "AND state='RUNNING' ORDER BY started_at DESC LIMIT 1",
        ("startup-recovery", lease["fence"]),
    ).fetchone()
    assert current is not None
    # The OS may reuse the same numeric PID immediately. Startup identity is
    # established by the systemd unit and a new started_at record, not PID.
    assert current["started_at"] > old["started_at"]
    assert recovered.get_job("startup-recovery")["state"] == "DISPATCHED"
    assert recovered.ledger.snapshot("campaign")["agent_calls"]["reserved"] == 3
    assert subprocess.run(["systemctl", "--user", "is-active", unit],
                          capture_output=True).returncode == 0
    deadline = time.monotonic() + 10
    while (time.monotonic() < deadline
           and recovered.get_job("startup-recovery")["state"] != "UNKNOWN"):
        time.sleep(0.05)
    assert recovered.get_job("startup-recovery")["state"] == "UNKNOWN"
    assert [event["event_type"] for event in recovered.events("startup-recovery")].count(
        "JOB_UNKNOWN"
    ) == 1
    assert recovered.ledger.snapshot("campaign")["agent_calls"]["unknown"] == 3
    with pytest.raises(WorkerQueueError, match="not READY"):
        recovered.claim("startup-recovery", "worker-retry", lease_seconds=10)
    recovered.close()


@pytest.mark.skipif(os.name != "posix", reason="systemd user service recovery is POSIX-specific")
def test_systemd_restarts_killed_reaper_and_expires_without_manual_expire(tmp_path):
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode:
        pytest.skip("systemd user manager is unavailable")
    path, queue = _queue(tmp_path, "reaper-crash")
    lease = queue.claim("reaper-crash", "worker-a", lease_seconds=2)
    queue.mark_dispatched("reaper-crash", "worker-a", lease["fence"])
    unit = _lease_unit(path, "reaper-crash", lease["fence"])
    first = queue.conn.execute(
        "SELECT pid FROM worker_lease_reapers WHERE job_id=? AND fence=? AND state='RUNNING'",
        ("reaper-crash", lease["fence"]),
    ).fetchone()
    assert first is not None
    subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", unit], check=True)
    deadline = time.monotonic() + 10
    restarted = False
    while time.monotonic() < deadline:
        rows = queue.conn.execute(
            "SELECT pid,state FROM worker_lease_reapers WHERE job_id=? AND fence=?",
            ("reaper-crash", lease["fence"]),
        ).fetchall()
        restarted = any(row["pid"] != first["pid"] for row in rows)
        if restarted and queue.get_job("reaper-crash")["state"] == "UNKNOWN":
            break
        time.sleep(0.05)
    assert restarted, "systemd did not restart the killed reaper"
    assert queue.get_job("reaper-crash")["state"] == "UNKNOWN"
    assert [event["event_type"] for event in queue.events("reaper-crash")].count("JOB_UNKNOWN") == 1
    assert queue.ledger.snapshot("campaign")["agent_calls"]["unknown"] == 3
    queue.close()


@pytest.mark.skipif(os.name != "posix", reason="systemd user service recovery is POSIX-specific")
def test_reaper_survives_six_restarts_then_expires_automatically(tmp_path):
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode:
        pytest.skip("systemd user manager is unavailable")
    path, queue = _queue(tmp_path, "six-restarts")
    lease = queue.claim("six-restarts", "worker-a", lease_seconds=30)
    queue.mark_dispatched("six-restarts", "worker-a", lease["fence"])
    unit = _lease_unit(path, "six-restarts", lease["fence"])
    previous = queue.conn.execute(
        "SELECT pid FROM worker_lease_reapers WHERE job_id=? AND fence=? AND state='RUNNING'",
        ("six-restarts", lease["fence"]),
    ).fetchone()["pid"]
    for restart_number in range(1, 7):
        subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", unit], check=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            current = queue.conn.execute(
                "SELECT pid,state FROM worker_lease_reapers WHERE job_id=? AND fence=? "
                "AND state='RUNNING' ORDER BY started_at DESC LIMIT 1",
                ("six-restarts", lease["fence"]),
            ).fetchone()
            if current is not None and current["pid"] != previous:
                break
            time.sleep(0.05)
        assert current is not None and current["pid"] != previous, (
            f"reaper restart {restart_number} did not occur"
        )
        previous = current["pid"]
    restart_count = int(subprocess.run(
        ["systemctl", "--user", "show", unit, "--property=NRestarts", "--value"],
        check=True, capture_output=True, text=True,
    ).stdout.strip())
    assert restart_count >= 6
    assert queue.get_job("six-restarts")["state"] == "DISPATCHED"
    assert subprocess.run(["systemctl", "--user", "is-active", unit],
                          capture_output=True, text=True).stdout.strip() == "active"

    deadline = time.monotonic() + 40
    while time.monotonic() < deadline and queue.get_job("six-restarts")["state"] != "UNKNOWN":
        time.sleep(0.05)
    assert queue.get_job("six-restarts")["state"] == "UNKNOWN"
    assert [event["event_type"] for event in queue.events("six-restarts")].count("JOB_UNKNOWN") == 1
    assert queue.ledger.snapshot("campaign")["agent_calls"]["unknown"] == 3
    with pytest.raises(WorkerQueueError, match="not READY"):
        queue.claim("six-restarts", "worker-retry", lease_seconds=10)
    queue.close()


@pytest.mark.skipif(os.name != "posix", reason="systemd user service recovery is POSIX-specific")
def test_systemd_reaper_uses_absolute_registry_from_other_working_directory(tmp_path, monkeypatch):
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode:
        pytest.skip("systemd user manager is unavailable")
    caller_cwd = tmp_path / "caller"
    manager_cwd = tmp_path / "manager"
    caller_cwd.mkdir()
    manager_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)
    ledger = BudgetLedger("relative-registry.sqlite3")
    ledger.create_root("campaign", {"agent_calls": 10})
    ledger.close()
    queue = DurableWorkerQueue("relative-registry.sqlite3")
    assert queue.path == (caller_cwd / "relative-registry.sqlite3").resolve()
    queue.enqueue(job_id="relative", enqueue_key="relative", campaign_id="campaign",
                  action_id="action:relative", resource="agent_calls", upper_bound=3,
                  request={"job": "relative"})
    lease = queue.claim("relative", "worker-a", lease_seconds=30)
    monkeypatch.chdir(manager_cwd)
    queue.mark_dispatched("relative", "worker-a", lease["fence"])
    assert queue.get_job("relative")["state"] == "DISPATCHED"
    assert queue.conn.execute(
        "SELECT COUNT(*) FROM worker_lease_reapers WHERE job_id='relative' AND state='RUNNING'",
    ).fetchone()[0] == 1
    queue.cancel("relative", reason="test complete")
    queue.close()


@pytest.mark.skipif(os.name != "posix", reason="systemd user service recovery is POSIX-specific")
def test_cleanup_failure_is_bounded_and_blocks_new_dispatch(tmp_path):
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode:
        pytest.skip("systemd user manager is unavailable")
    path, queue = _queue(tmp_path, "cleanup-stuck")
    lease = queue.claim("cleanup-stuck", "worker-a", lease_seconds=1)
    queue.mark_dispatched("cleanup-stuck", "worker-a", lease["fence"])
    invalid_scope = tmp_path / "bananloop-worker-invalid"
    invalid_scope.mkdir()
    with queue._transaction():
        queue.conn.execute(
            "INSERT INTO worker_process_scopes(job_id,fence,scope_path,created_at) VALUES(?,?,?,?)",
            ("cleanup-stuck", lease["fence"], str(invalid_scope), "test"),
        )
        queue.conn.execute(
            "UPDATE worker_jobs SET lease_until=? WHERE job_id='cleanup-stuck'",
            (time.time() - 1,),
        )
    deadline = time.monotonic() + 8
    reaper = None
    while time.monotonic() < deadline:
        reaper = queue.conn.execute(
            "SELECT last_error FROM worker_lease_reapers WHERE job_id=? AND fence=? "
            "AND state='RUNNING' ORDER BY heartbeat_at DESC LIMIT 1",
            ("cleanup-stuck", lease["fence"]),
        ).fetchone()
        if reaper is not None and reaper["last_error"]:
            break
        time.sleep(0.05)
    assert reaper is not None and reaper["last_error"]
    assert len(reaper["last_error"]) <= 1000
    assert queue.get_job("cleanup-stuck")["state"] == "DISPATCHED"
    queue.enqueue(job_id="blocked", enqueue_key="blocked", campaign_id="campaign",
                  action_id="action:blocked", resource="agent_calls", upper_bound=1,
                  request={"job": "blocked"})
    second = queue.claim("blocked", "worker-b", lease_seconds=30)
    with pytest.raises(WorkerQueueError, match="isolation is unconfirmed"):
        queue.mark_dispatched("blocked", "worker-b", second["fence"])
    assert queue.get_job("blocked")["state"] == "LEASED"
    subprocess.run(["systemctl", "--user", "stop", _lease_unit(path, "cleanup-stuck", lease["fence"])],
                   check=True)
    queue.close()


def test_managed_command_fails_closed_without_cgroup_supervisor(tmp_path, monkeypatch):
    _, queue = _queue(tmp_path, "no-supervisor")
    lease = queue.claim("no-supervisor", "worker-no-scope", lease_seconds=30)
    queue.mark_dispatched("no-supervisor", "worker-no-scope", lease["fence"],
                          now=lease["lease_until"] - 1)
    marker = tmp_path / "must-not-run"
    monkeypatch.setattr("bananloop.worker_queue.create_process_scope", lambda *_args: None)
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
    with pytest.raises(ProcessError, match="no crash-survivable cgroup"):
        with queue.process_guard("no-supervisor", "worker-no-scope", lease["fence"]):
            run_process(command, cwd=tmp_path, timeout=5)
    assert not marker.exists()
    assert queue.cancel("no-supervisor", reason="no process supervisor available") == "UNKNOWN"
    assert queue.get_job("no-supervisor")["state"] == "UNKNOWN"
    queue.close()


def test_reaper_does_not_classify_unknown_until_cgroup_is_confirmed_empty(tmp_path, monkeypatch):
    if current_cgroup_v2_path() is None:
        pytest.skip("a writable delegated cgroup v2 scope is required for process-tree proof")
    _, queue = _queue(tmp_path, "cleanup-failure")
    lease = queue.claim("cleanup-failure", "worker-cleanup", lease_seconds=1)
    queue.mark_dispatched("cleanup-failure", "worker-cleanup", lease["fence"],
                          now=lease["lease_until"] - 1)

    def fail_cleanup(_scope):
        raise ProcessScopeError("injected cgroup kill failure")

    with monkeypatch.context() as scoped_patch:
        scoped_patch.setattr(worker_queue_module, "kill_process_scope", fail_cleanup)
        with pytest.raises(WorkerQueueError, match="cannot confirm worker process shutdown"):
            with queue.process_guard("cleanup-failure", "worker-cleanup", lease["fence"]):
                pass
        with pytest.raises(WorkerQueueError, match="cannot confirm worker process shutdown"):
            queue.expire(now=time.time() + 2)
        assert queue.get_job("cleanup-failure")["state"] == "DISPATCHED"
        snapshot = queue.ledger.snapshot("campaign")["agent_calls"]
        assert snapshot["reserved"] == 3
        assert snapshot["unknown"] == 0

    assert queue.expire(now=time.time() + 2) == {"released": 0, "unknown": 1}
    assert queue.get_job("cleanup-failure")["state"] == "UNKNOWN"
    queue.close()


def test_dispatch_does_not_cross_boundary_when_reaper_startup_fails(tmp_path, monkeypatch):
    _, queue = _queue(tmp_path, "reaper-start-failure")
    lease = queue.claim("reaper-start-failure", "worker-start-failure", lease_seconds=30)

    def fail_start(_job_id, _fence):
        raise WorkerQueueError("injected supervisor startup failure")

    monkeypatch.setattr(queue, "_start_lease_reaper", fail_start)
    with pytest.raises(WorkerQueueError, match="supervisor startup failure"):
        queue.mark_dispatched("reaper-start-failure", "worker-start-failure", lease["fence"])
    assert queue.get_job("reaper-start-failure")["state"] == "READY"
    assert not any(event["event_type"] == "JOB_DISPATCHED"
                   for event in queue.events("reaper-start-failure"))
    assert queue.conn.execute(
        "SELECT COUNT(*) FROM worker_lease_reapers WHERE job_id='reaper-start-failure'",
    ).fetchone()[0] == 0
    assert queue.ledger.snapshot("campaign")["agent_calls"]["reserved"] == 0
    queue.close()


def test_production_dispatch_fails_closed_without_systemd_supervisor(tmp_path, monkeypatch):
    _, queue = _queue(tmp_path, "production-supervisor-required")
    lease = queue.claim("production-supervisor-required", "worker", lease_seconds=30)
    monkeypatch.setattr(worker_queue_module.shutil, "which", lambda _name: None)

    with pytest.raises(WorkerQueueError, match="systemd user service manager is required"):
        queue.mark_dispatched("production-supervisor-required", "worker", lease["fence"])

    assert queue.get_job("production-supervisor-required")["state"] == "READY"
    assert not any(event["event_type"] == "JOB_DISPATCHED"
                   for event in queue.events("production-supervisor-required"))
    assert queue.ledger.snapshot("campaign")["agent_calls"]["reserved"] == 0
    queue.close()
