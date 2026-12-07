"""Durable v2 worker queue colocated with the project budget ledger.

The queue and ledger share one registry SQLite file. Only trusted Core code
uses this class; worker processes receive payloads and fences, never this DB.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import shutil
import time
import hashlib
from pathlib import Path
from typing import Any, Iterator
from contextlib import contextmanager

from .budget_ledger import BudgetLedger, BudgetLedgerError
from .contracts import utc_now
from .process_cgroup import (
    ProcessScopeError, create_process_scope, current_cgroup_v2_path, kill_process_scope,
)


_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GIT_OBJECT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_RESOURCES = frozenset({
    "agent_calls", "evaluator_calls", "model_tokens", "evaluation_units", "experiments", "attempts",
})
_REAPER_INTERVAL_SECONDS = 0.1
_REAPER_STARTUP_TIMEOUT_SECONDS = 5.0


class WorkerQueueError(RuntimeError):
    """Invalid worker state transition or stale lease/fence."""


class WorkerBudgetError(WorkerQueueError):
    """Worker action could not obtain or settle its budget reservation."""


class WorkerAdmissionDeadlineError(WorkerQueueError):
    """Campaign admission or dispatch was fenced by its immutable deadline."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class DurableWorkerQueue:
    """Project-wide queue with transactional claim, budget hold, and event log."""

    def __init__(self, registry_path: str | Path):
        # Resolve once at the API boundary: systemd services do not inherit the
        # caller's working directory, so every process must name the same DB.
        self.path = Path(registry_path).expanduser().resolve()
        bootstrap = BudgetLedger(self.path)
        bootstrap.close()
        self.conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS worker_jobs (
          job_id TEXT PRIMARY KEY,
          enqueue_key TEXT NOT NULL UNIQUE,
          campaign_id TEXT NOT NULL,
          action_id TEXT NOT NULL,
          resource TEXT NOT NULL,
          upper_bound INTEGER NOT NULL CHECK(upper_bound>0),
          request_hash TEXT NOT NULL,
          request_json TEXT NOT NULL,
          state TEXT NOT NULL CHECK(state IN ('READY','LEASED','DISPATCHED','UNKNOWN','COMPLETED','CANCELLED')),
          fence INTEGER NOT NULL DEFAULT 0 CHECK(fence>=0),
          lease_owner TEXT,
          lease_until REAL,
          reservation_id TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS worker_jobs_ready_idx ON worker_jobs(state,created_at,job_id);
        CREATE TABLE IF NOT EXISTS worker_events (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT,
          job_id TEXT NOT NULL REFERENCES worker_jobs(job_id),
          event_type TEXT NOT NULL,
          fence INTEGER NOT NULL,
          payload_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS worker_events_job_idx ON worker_events(job_id,event_id);
        CREATE TABLE IF NOT EXISTS worker_results (
          job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
          fence INTEGER NOT NULL,
          output_digest TEXT NOT NULL,
          actual_amount INTEGER NOT NULL CHECK(actual_amount>=0),
          receipt_digest TEXT NOT NULL,
          response_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS evaluator_candidate_dispositions (
          disposition_id TEXT PRIMARY KEY,
          campaign_id TEXT NOT NULL,
          candidate_node_id TEXT NOT NULL,
          candidate_snapshot_id TEXT NOT NULL,
          unknown_job_id TEXT NOT NULL UNIQUE REFERENCES worker_jobs(job_id),
          disposition TEXT NOT NULL CHECK(disposition='UNKNOWN_TERMINAL'),
          trace_json TEXT NOT NULL,
          trace_digest TEXT NOT NULL,
          cleanup_receipt_json TEXT NOT NULL,
          champion_snapshot_id TEXT NOT NULL,
          champion_revision INTEGER NOT NULL CHECK(champion_revision>0),
          followup_node_id TEXT NOT NULL,
          graph_command_id TEXT NOT NULL UNIQUE,
          followup_payload_json TEXT NOT NULL,
          deadline_epoch REAL NOT NULL,
          created_at TEXT NOT NULL,
          UNIQUE(campaign_id,candidate_node_id,candidate_snapshot_id)
        );
        CREATE INDEX IF NOT EXISTS evaluator_candidate_dispositions_campaign_idx
          ON evaluator_candidate_dispositions(campaign_id,created_at);
        CREATE TRIGGER IF NOT EXISTS evaluator_candidate_dispositions_no_update
          BEFORE UPDATE ON evaluator_candidate_dispositions BEGIN SELECT RAISE(ABORT,'evaluator candidate dispositions are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS evaluator_candidate_dispositions_no_delete
          BEFORE DELETE ON evaluator_candidate_dispositions BEGIN SELECT RAISE(ABORT,'evaluator candidate dispositions are immutable'); END;
        CREATE TABLE IF NOT EXISTS optimizer_invalid_followup_intents (
          job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
          campaign_id TEXT NOT NULL,
          node_id TEXT NOT NULL,
          champion_snapshot_id TEXT NOT NULL,
          champion_revision INTEGER NOT NULL CHECK(champion_revision>=0),
          followup_node_id TEXT NOT NULL UNIQUE,
          graph_command_id TEXT NOT NULL UNIQUE,
          followup_payload_json TEXT NOT NULL,
          deadline_epoch REAL NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS optimizer_invalid_followup_intents_no_update
          BEFORE UPDATE ON optimizer_invalid_followup_intents BEGIN SELECT RAISE(ABORT,'optimizer follow-up intents are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS optimizer_invalid_followup_intents_no_delete
          BEFORE DELETE ON optimizer_invalid_followup_intents BEGIN SELECT RAISE(ABORT,'optimizer follow-up intents are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_events_no_update
          BEFORE UPDATE ON worker_events BEGIN SELECT RAISE(ABORT,'worker event history is immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_events_no_delete
          BEFORE DELETE ON worker_events BEGIN SELECT RAISE(ABORT,'worker event history is immutable'); END;
        CREATE TABLE IF NOT EXISTS worker_campaign_admission_deadlines (
          campaign_id TEXT PRIMARY KEY, deadline_epoch REAL NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS worker_campaign_admission_deadlines_no_update
          BEFORE UPDATE ON worker_campaign_admission_deadlines BEGIN SELECT RAISE(ABORT,'campaign admission deadline is immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_campaign_admission_deadlines_no_delete
          BEFORE DELETE ON worker_campaign_admission_deadlines BEGIN SELECT RAISE(ABORT,'campaign admission deadline is immutable'); END;
        CREATE TABLE IF NOT EXISTS worker_process_scopes (
          job_id TEXT NOT NULL REFERENCES worker_jobs(job_id),
          fence INTEGER NOT NULL CHECK(fence>0),
          scope_path TEXT NOT NULL UNIQUE,
          created_at TEXT NOT NULL,
          PRIMARY KEY(job_id,fence)
        );
        CREATE TABLE IF NOT EXISTS worker_lease_reapers (
          job_id TEXT NOT NULL REFERENCES worker_jobs(job_id),
          fence INTEGER NOT NULL CHECK(fence>0),
          pid INTEGER NOT NULL CHECK(pid>0),
          state TEXT NOT NULL CHECK(state IN ('RUNNING','STOPPED','FAILED')),
          started_at TEXT NOT NULL,
          heartbeat_at TEXT NOT NULL,
          stopped_at TEXT,
          last_error TEXT,
          PRIMARY KEY(job_id,fence,pid)
        );
        CREATE TABLE IF NOT EXISTS worker_campaign_controls (
          campaign_id TEXT PRIMARY KEY,
          state TEXT NOT NULL CHECK(state IN ('RUNNING','PAUSED','STOPPED')),
          revision INTEGER NOT NULL CHECK(revision>0),
          reason TEXT,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS worker_campaign_control_events (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT,
          campaign_id TEXT NOT NULL,
          from_state TEXT NOT NULL,
          to_state TEXT NOT NULL,
          revision INTEGER NOT NULL,
          reason TEXT,
          created_at TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS worker_campaign_control_events_no_update
          BEFORE UPDATE ON worker_campaign_control_events BEGIN SELECT RAISE(ABORT,'campaign control history is immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_campaign_control_events_no_delete
          BEFORE DELETE ON worker_campaign_control_events BEGIN SELECT RAISE(ABORT,'campaign control history is immutable'); END;
        CREATE TABLE IF NOT EXISTS worker_job_resource_bounds (
          job_id TEXT NOT NULL REFERENCES worker_jobs(job_id),
          resource TEXT NOT NULL,
          upper_bound INTEGER NOT NULL CHECK(upper_bound>0),
          PRIMARY KEY(job_id,resource)
        );
        CREATE TABLE IF NOT EXISTS worker_job_reservations (
          job_id TEXT NOT NULL REFERENCES worker_jobs(job_id),
          fence INTEGER NOT NULL CHECK(fence>0),
          resource TEXT NOT NULL,
          upper_bound INTEGER NOT NULL CHECK(upper_bound>0),
          reservation_id TEXT NOT NULL UNIQUE,
          PRIMARY KEY(job_id,fence,resource)
        );
        CREATE TABLE IF NOT EXISTS team_role_call_jobs (
          job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
          campaign_id TEXT NOT NULL,
          manifest_digest TEXT NOT NULL,
          role_instance_id TEXT NOT NULL,
          role_id TEXT NOT NULL,
          upper_bound INTEGER NOT NULL CHECK(upper_bound>0),
          request_hash TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS team_role_call_jobs_scope_idx
          ON team_role_call_jobs(campaign_id,manifest_digest,role_instance_id);
        CREATE TABLE IF NOT EXISTS team_role_token_jobs (
          job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
          campaign_id TEXT NOT NULL,
          manifest_digest TEXT NOT NULL,
          role_instance_id TEXT NOT NULL,
          role_id TEXT NOT NULL,
          upper_bound INTEGER NOT NULL CHECK(upper_bound>0),
          request_hash TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS team_role_token_jobs_scope_idx
          ON team_role_token_jobs(campaign_id,manifest_digest,role_instance_id);
        CREATE TABLE IF NOT EXISTS team_role_allocation_releases (
          job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
          reason TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS team_role_call_jobs_no_update
          BEFORE UPDATE ON team_role_call_jobs BEGIN SELECT RAISE(ABORT,'team role call jobs are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS team_role_call_jobs_no_delete
          BEFORE DELETE ON team_role_call_jobs BEGIN SELECT RAISE(ABORT,'team role call jobs are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS team_role_token_jobs_no_update
          BEFORE UPDATE ON team_role_token_jobs BEGIN SELECT RAISE(ABORT,'team role token jobs are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS team_role_token_jobs_no_delete
          BEFORE DELETE ON team_role_token_jobs BEGIN SELECT RAISE(ABORT,'team role token jobs are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS team_role_allocation_releases_no_update
          BEFORE UPDATE ON team_role_allocation_releases BEGIN SELECT RAISE(ABORT,'team allocation releases are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS team_role_allocation_releases_no_delete
          BEFORE DELETE ON team_role_allocation_releases BEGIN SELECT RAISE(ABORT,'team allocation releases are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_job_resource_bounds_no_update
          BEFORE UPDATE ON worker_job_resource_bounds BEGIN SELECT RAISE(ABORT,'worker job resource bounds are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_job_resource_bounds_no_delete
          BEFORE DELETE ON worker_job_resource_bounds BEGIN SELECT RAISE(ABORT,'worker job resource bounds are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_job_reservations_no_update
          BEFORE UPDATE ON worker_job_reservations BEGIN SELECT RAISE(ABORT,'worker job reservations are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS worker_job_reservations_no_delete
          BEFORE DELETE ON worker_job_reservations BEGIN SELECT RAISE(ABORT,'worker job reservations are immutable'); END;
        """)
        self._migrate_optimizer_invalid_followup_revision_zero()
        self.ledger = BudgetLedger.attach(self.conn)

    def _migrate_optimizer_invalid_followup_revision_zero(self) -> None:
        """Preserve existing immutable intents while permitting revision zero."""
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='optimizer_invalid_followup_intents'",
        ).fetchone()
        schema = row[0] if row is not None else ""
        if not re.search(r"champion_revision\s*>\s*0", schema, re.IGNORECASE):
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DROP TRIGGER IF EXISTS optimizer_invalid_followup_intents_no_update")
            self.conn.execute("DROP TRIGGER IF EXISTS optimizer_invalid_followup_intents_no_delete")
            self.conn.execute("""
                CREATE TABLE optimizer_invalid_followup_intents_revision0 (
                  job_id TEXT PRIMARY KEY REFERENCES worker_jobs(job_id),
                  campaign_id TEXT NOT NULL,
                  node_id TEXT NOT NULL,
                  champion_snapshot_id TEXT NOT NULL,
                  champion_revision INTEGER NOT NULL CHECK(champion_revision>=0),
                  followup_node_id TEXT NOT NULL UNIQUE,
                  graph_command_id TEXT NOT NULL UNIQUE,
                  followup_payload_json TEXT NOT NULL,
                  deadline_epoch REAL NOT NULL,
                  created_at TEXT NOT NULL
                )
            """)
            self.conn.execute("""
                INSERT INTO optimizer_invalid_followup_intents_revision0
                SELECT job_id,campaign_id,node_id,champion_snapshot_id,champion_revision,
                       followup_node_id,graph_command_id,followup_payload_json,deadline_epoch,created_at
                FROM optimizer_invalid_followup_intents
            """)
            self.conn.execute("DROP TABLE optimizer_invalid_followup_intents")
            self.conn.execute(
                "ALTER TABLE optimizer_invalid_followup_intents_revision0 "
                "RENAME TO optimizer_invalid_followup_intents",
            )
            self.conn.execute("""
                CREATE TRIGGER optimizer_invalid_followup_intents_no_update
                BEFORE UPDATE ON optimizer_invalid_followup_intents
                BEGIN SELECT RAISE(ABORT,'optimizer follow-up intents are immutable'); END
            """)
            self.conn.execute("""
                CREATE TRIGGER optimizer_invalid_followup_intents_no_delete
                BEFORE DELETE ON optimizer_invalid_followup_intents
                BEGIN SELECT RAISE(ABORT,'optimizer follow-up intents are immutable'); END
            """)
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def process_guard(self, job_id: str, worker_id: str, fence: int, *,
                      campaign_id: str | None = None):
        """Cancel managed subprocesses when this exact lease stops being live.

        The guard is observed by ``bananloop.process.run_process`` between
        waits. It cannot interrupt arbitrary Python/provider I/O; callers must
        still classify a dispatched call as UNKNOWN if no receipt is returned.
        """
        from .process import ProcessCancelled, process_control

        identity = self.conn.execute(
            "SELECT campaign_id FROM worker_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if identity is None:
            raise WorkerQueueError("unknown job")
        if campaign_id is not None and (
                not isinstance(campaign_id, str) or identity["campaign_id"] != campaign_id):
            raise WorkerQueueError("job does not belong to the expected campaign")
        campaign_id = identity["campaign_id"]
        scope_path = create_process_scope(job_id, fence)
        if scope_path is not None:
            try:
                with self._transaction():
                    self._owned_job(job_id, worker_id, fence,
                                    states={"LEASED", "DISPATCHED"}, now=time.time(),
                                    campaign_id=campaign_id)
                    self.conn.execute(
                        "INSERT INTO worker_process_scopes(job_id,fence,scope_path,created_at) VALUES(?,?,?,?)",
                        (job_id, fence, str(scope_path), utc_now()),
                    )
            except Exception:
                kill_process_scope(scope_path)
                raise

        def check() -> str | None:
            row = self.conn.execute(
                "SELECT state,lease_owner,lease_until,fence FROM worker_jobs "
                "WHERE campaign_id=? AND job_id=?",
                (campaign_id, job_id),
            ).fetchone()
            if (row is None or row["state"] not in {"LEASED", "DISPATCHED"}
                    or row["lease_owner"] != worker_id or int(row["fence"]) != fence
                    or row["lease_until"] is None or float(row["lease_until"]) <= time.time()):
                return "worker lease expired or lost"
            return None

        try:
            with process_control(check, process_scope=str(scope_path) if scope_path else None,
                                 require_process_scope=True):
                reason = check()
                if reason is not None:
                    raise ProcessCancelled(reason)
                yield
        finally:
            if scope_path is not None:
                self._remove_process_scope(job_id, fence, scope_path)

    def _remove_process_scope(self, job_id: str, fence: int, scope_path: str | Path) -> None:
        """Kill and forget one registered scope atomically with reaping."""
        with self._transaction():
            row = self.conn.execute(
                "SELECT scope_path FROM worker_process_scopes WHERE job_id=? AND fence=?",
                (job_id, fence),
            ).fetchone()
            if row is None:
                # A concurrent expiry/cancel reaper already killed and removed it.
                return
            if row["scope_path"] != str(scope_path):
                raise WorkerQueueError("worker process scope changed under its fence")
            try:
                kill_process_scope(row["scope_path"])
            except ProcessScopeError as exc:
                raise WorkerQueueError(f"cannot confirm worker process shutdown: {exc}") from exc
            self.conn.execute(
                "DELETE FROM worker_process_scopes WHERE job_id=? AND fence=?",
                (job_id, fence),
            )

    def _remove_process_scopes_for_job(self, job: sqlite3.Row) -> None:
        rows = self.conn.execute(
            "SELECT scope_path FROM worker_process_scopes WHERE job_id=? AND fence=?",
            (job["job_id"], int(job["fence"])),
        ).fetchall()
        try:
            for row in rows:
                kill_process_scope(row["scope_path"])
        except ProcessScopeError as exc:
            raise WorkerQueueError(f"cannot confirm worker process shutdown: {exc}") from exc
        self.conn.execute(
            "DELETE FROM worker_process_scopes WHERE job_id=? AND fence=?",
            (job["job_id"], int(job["fence"])),
        )

    def campaign_control(self, campaign_id: str) -> dict[str, Any]:
        if not isinstance(campaign_id, str) or not campaign_id:
            raise WorkerQueueError("campaign_id must be nonempty")
        row = self.conn.execute(
            "SELECT state,revision,reason,updated_at FROM worker_campaign_controls WHERE campaign_id=?",
            (campaign_id,),
        ).fetchone()
        if row is None:
            return {"campaign_id": campaign_id, "state": "RUNNING", "revision": 0,
                    "reason": None, "updated_at": None}
        return {"campaign_id": campaign_id, "state": row["state"],
                "revision": int(row["revision"]), "reason": row["reason"],
                "updated_at": row["updated_at"]}

    def set_campaign_control(self, campaign_id: str, state: str, *, reason: str | None = None) -> dict[str, Any]:
        """Durably pause, resume, or stop worker admission for one campaign."""
        if not isinstance(campaign_id, str) or not campaign_id:
            raise WorkerQueueError("campaign_id must be nonempty")
        if state not in {"RUNNING", "PAUSED", "STOPPED"}:
            raise WorkerQueueError("campaign control state is invalid")
        if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 1000):
            raise WorkerQueueError("campaign control reason must be nonempty and bounded")
        with self._transaction():
            row = self.conn.execute(
                "SELECT state,revision,reason FROM worker_campaign_controls WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
            if row is None and state == "RUNNING" and reason is None:
                return self.campaign_control(campaign_id)
            current = row["state"] if row else "RUNNING"
            allowed = {
                "RUNNING": {"RUNNING", "PAUSED", "STOPPED"},
                "PAUSED": {"PAUSED", "RUNNING", "STOPPED"},
                "STOPPED": {"STOPPED"},
            }
            if state not in allowed[current]:
                raise WorkerQueueError("stopped campaign cannot be resumed")
            if row is not None and state == current and reason == row["reason"]:
                revision = int(row["revision"])
            else:
                revision = int(row["revision"]) + 1 if row else 1
                timestamp = utc_now()
                self.conn.execute(
                    "INSERT INTO worker_campaign_controls(campaign_id,state,revision,reason,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(campaign_id) DO UPDATE SET "
                    "state=excluded.state,revision=excluded.revision,reason=excluded.reason,updated_at=excluded.updated_at",
                    (campaign_id, state, revision, reason, timestamp),
                )
                self.conn.execute(
                    "INSERT INTO worker_campaign_control_events "
                    "(campaign_id,from_state,to_state,revision,reason,created_at) VALUES(?,?,?,?,?,?)",
                    (campaign_id, current, state, revision, reason, timestamp),
                )
            result = self.campaign_control(campaign_id)
            return result

    def campaign_control_events(self, campaign_id: str) -> list[dict[str, Any]]:
        if not isinstance(campaign_id, str) or not campaign_id:
            raise WorkerQueueError("campaign_id must be nonempty")
        rows = self.conn.execute(
            "SELECT event_id,from_state,to_state,revision,reason,created_at "
            "FROM worker_campaign_control_events WHERE campaign_id=? ORDER BY event_id",
            (campaign_id,),
        ).fetchall()
        return [{"event_id": int(row["event_id"]), "campaign_id": campaign_id,
                 "from_state": row["from_state"], "to_state": row["to_state"],
                 "revision": int(row["revision"]), "reason": row["reason"],
                 "created_at": row["created_at"]} for row in rows]

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def enqueue(
        self, *, job_id: str, enqueue_key: str, campaign_id: str, action_id: str,
        resource: str, upper_bound: int, request: dict[str, Any],
        resource_bounds: dict[str, int] | None = None,
        role_allocation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist immutable job input; an identical enqueue key replays safely."""
        for value, label, pattern in (
            (job_id, "job_id", _JOB_ID), (enqueue_key, "enqueue_key", _JOB_ID),
            (campaign_id, "campaign_id", _JOB_ID), (action_id, "action_id", _JOB_ID),
        ):
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise WorkerQueueError(f"invalid {label}")
        if not isinstance(request, dict):
            raise WorkerQueueError("request must be a JSON object")
        try:
            request_json = _canonical(request)
        except (TypeError, ValueError) as exc:
            raise WorkerQueueError(f"request is not canonical JSON: {exc}") from exc
        request_hash = _digest(request_json)
        if role_allocation is not None:
            if resource != "agent_calls":
                raise WorkerQueueError("role allocations can only bind agent-call jobs")
            if not isinstance(role_allocation, dict) or set(role_allocation) != {
                    "manifest_digest", "role_instance_id", "role_id", "calls_limit",
                    "tokens_limit", "token_upper_bound"}:
                raise WorkerQueueError("role_allocation must provide immutable call and token ceilings")
            if (not _SHA256.fullmatch(str(role_allocation["manifest_digest"]))
                    or not isinstance(role_allocation["role_instance_id"], str)
                    or not _JOB_ID.fullmatch(role_allocation["role_instance_id"])
                    or not isinstance(role_allocation["role_id"], str)
                    or not re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", role_allocation["role_id"])
                    or isinstance(role_allocation["calls_limit"], bool)
                    or not isinstance(role_allocation["calls_limit"], int)
                    or role_allocation["calls_limit"] < 0
                    or isinstance(role_allocation["tokens_limit"], bool)
                    or not isinstance(role_allocation["tokens_limit"], int)
                    or role_allocation["tokens_limit"] < 0
                    or isinstance(role_allocation["token_upper_bound"], bool)
                    or not isinstance(role_allocation["token_upper_bound"], int)
                    or role_allocation["token_upper_bound"] < 0
                    or (role_allocation["tokens_limit"] != 0
                        and role_allocation["token_upper_bound"] > role_allocation["tokens_limit"])):
                raise WorkerQueueError("role_allocation contains invalid values")
            binding = request.get("role_binding")
            if not isinstance(binding, dict) or (
                    binding.get("team_manifest_digest") != role_allocation["manifest_digest"]
                    or binding.get("role_instance_id") != role_allocation["role_instance_id"]
                    or binding.get("role_id") != role_allocation["role_id"]
                    or (0 if binding.get("allocated_agent_calls") is None
                        else binding.get("allocated_agent_calls")) != role_allocation["calls_limit"]
                    or (0 if binding.get("allocated_model_tokens") is None
                        else binding.get("allocated_model_tokens")) != role_allocation["tokens_limit"]
                    or (1 if binding.get("per_call_model_token_limit") is None
                        else binding.get("per_call_model_token_limit"))
                    != role_allocation["token_upper_bound"]):
                raise WorkerQueueError("immutable job request is not bound to its role allocation")
        if resource not in _RESOURCES:
            raise WorkerQueueError(f"unsupported resource: {resource}")
        if isinstance(upper_bound, bool) or not isinstance(upper_bound, int) or upper_bound <= 0:
            raise WorkerQueueError("upper_bound must be a positive integer")
        if resource_bounds is None:
            normalized_bounds = {resource: upper_bound}
        else:
            normalized_bounds = self._validate_resource_bounds(resource_bounds)
            if normalized_bounds.get(resource) != upper_bound:
                raise WorkerQueueError("primary resource and upper_bound must match resource_bounds")
        now = utc_now()
        with self._transaction():
            binding = self.conn.execute(
                "SELECT g.state FROM child_allocations a "
                "JOIN child_allocation_gates g USING(allocation_id) WHERE a.child_id=?",
                (campaign_id,),
            ).fetchone()
            if binding is not None and binding["state"] != "ACTIVE":
                raise WorkerQueueError("child allocation admission gate is not active")
            replay = self.conn.execute("SELECT * FROM worker_jobs WHERE enqueue_key=?", (enqueue_key,)).fetchone()
            if replay:
                expected = (job_id, campaign_id, action_id, resource, upper_bound, request_hash)
                actual = (replay["job_id"], replay["campaign_id"], replay["action_id"],
                          replay["resource"], int(replay["upper_bound"]), replay["request_hash"])
                if actual != expected:
                    raise WorkerQueueError("enqueue key was reused with different job content")
                if self._resource_bounds(job_id) != normalized_bounds:
                    raise WorkerQueueError("enqueue key was reused with different resource bounds")
                allocation = self.conn.execute(
                    "SELECT * FROM team_role_call_jobs WHERE job_id=?", (job_id,),
                ).fetchone()
                token_allocation = self.conn.execute(
                    "SELECT * FROM team_role_token_jobs WHERE job_id=?", (job_id,),
                ).fetchone()
                if role_allocation is None and allocation is not None:
                    raise WorkerQueueError("replayed role-bound job omitted its allocation")
                if role_allocation is None and token_allocation is not None:
                    raise WorkerQueueError("replayed role-bound job omitted its token allocation")
                if role_allocation is not None:
                    wanted = (campaign_id, role_allocation["manifest_digest"],
                              role_allocation["role_instance_id"], role_allocation["role_id"],
                              upper_bound, request_hash)
                    actual_allocation = None if allocation is None else (
                        allocation["campaign_id"], allocation["manifest_digest"],
                        allocation["role_instance_id"], allocation["role_id"],
                        int(allocation["upper_bound"]), allocation["request_hash"],
                    )
                    if actual_allocation != wanted:
                        raise WorkerQueueError("replayed role-bound job has a different allocation")
                    wanted_token_cost = max(1, role_allocation["token_upper_bound"] * upper_bound)
                    wanted_token = (campaign_id, role_allocation["manifest_digest"],
                                    role_allocation["role_instance_id"], role_allocation["role_id"],
                                    wanted_token_cost, request_hash)
                    actual_token = None if token_allocation is None else (
                        token_allocation["campaign_id"], token_allocation["manifest_digest"],
                        token_allocation["role_instance_id"], token_allocation["role_id"],
                        int(token_allocation["upper_bound"]), token_allocation["request_hash"],
                    )
                    if actual_token != wanted_token:
                        raise WorkerQueueError("replayed role-bound job has a different token allocation")
                return self._job_view(replay)
            self._require_before_campaign_deadline(campaign_id, time.time())
            if role_allocation is not None:
                pinned = self.conn.execute(
                    "SELECT calls_limit FROM team_role_call_allocations WHERE campaign_id=? AND manifest_digest=? AND role_instance_id=? AND role_id=?",
                    (campaign_id, role_allocation["manifest_digest"],
                     role_allocation["role_instance_id"], role_allocation["role_id"]),
                ).fetchone()
                if pinned is None or int(pinned["calls_limit"]) != role_allocation["calls_limit"]:
                    raise WorkerQueueError("role call allocation is not present in the pinned team manifest")
                used = int(self.conn.execute(
                    "SELECT COALESCE(SUM(upper_bound),0) FROM team_role_call_jobs WHERE campaign_id=? AND manifest_digest=? AND role_instance_id=? AND job_id NOT IN (SELECT job_id FROM team_role_allocation_releases)",
                    (campaign_id, role_allocation["manifest_digest"], role_allocation["role_instance_id"]),
                ).fetchone()[0])
                if int(pinned["calls_limit"]) != 0 and used + upper_bound > int(pinned["calls_limit"]):
                    raise WorkerBudgetError("role instance agent-call allocation exhausted")
                pinned_tokens = self.conn.execute(
                    "SELECT tokens_limit FROM team_role_token_allocations WHERE campaign_id=? AND manifest_digest=? AND role_instance_id=? AND role_id=?",
                    (campaign_id, role_allocation["manifest_digest"],
                     role_allocation["role_instance_id"], role_allocation["role_id"]),
                ).fetchone()
                if pinned_tokens is None or int(pinned_tokens["tokens_limit"]) != role_allocation["tokens_limit"]:
                    raise WorkerQueueError("role token allocation is not present in the pinned team manifest")
                token_used = int(self.conn.execute(
                    "SELECT COALESCE(SUM(upper_bound),0) FROM team_role_token_jobs WHERE campaign_id=? AND manifest_digest=? AND role_instance_id=? AND job_id NOT IN (SELECT job_id FROM team_role_allocation_releases)",
                    (campaign_id, role_allocation["manifest_digest"], role_allocation["role_instance_id"]),
                ).fetchone()[0])
                token_cost = max(1, role_allocation["token_upper_bound"] * upper_bound)
                if int(pinned_tokens["tokens_limit"]) != 0 and token_used + token_cost > int(pinned_tokens["tokens_limit"]):
                    raise WorkerBudgetError("role instance model-token allocation exhausted")
            self.conn.execute(
                "INSERT INTO worker_jobs(job_id,enqueue_key,campaign_id,action_id,resource,upper_bound,request_hash,request_json,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,'READY',?,?)",
                (job_id, enqueue_key, campaign_id, action_id, resource, upper_bound, request_hash, request_json, now, now),
            )
            self.conn.executemany(
                "INSERT INTO worker_job_resource_bounds(job_id,resource,upper_bound) VALUES(?,?,?)",
                [(job_id, key, value) for key, value in normalized_bounds.items()],
            )
            if role_allocation is not None:
                self.conn.execute(
                    "INSERT INTO team_role_call_jobs(job_id,campaign_id,manifest_digest,role_instance_id,role_id,upper_bound,request_hash) VALUES(?,?,?,?,?,?,?)",
                    (job_id, campaign_id, role_allocation["manifest_digest"],
                     role_allocation["role_instance_id"], role_allocation["role_id"], upper_bound, request_hash),
                )
                self.conn.execute(
                    "INSERT INTO team_role_token_jobs(job_id,campaign_id,manifest_digest,role_instance_id,role_id,upper_bound,request_hash) VALUES(?,?,?,?,?,?,?)",
                    (job_id, campaign_id, role_allocation["manifest_digest"],
                     role_allocation["role_instance_id"], role_allocation["role_id"],
                     max(1, role_allocation["token_upper_bound"] * upper_bound), request_hash),
                )
            self._event(job_id, "JOB_ENQUEUED", 0,
                        {"request_hash": request_hash, "resource_bounds": normalized_bounds})
            return self._job_view(self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone())

    def claim(self, job_id: str, worker_id: str, *, lease_seconds: int,
              campaign_id: str | None = None, now: float | None = None,
              fail_before_commit: bool = False,
              expected_control_revision: int | None = None) -> dict[str, Any]:
        """Atomically acquire a lease, reserve budget, and append JOB_LEASED."""
        self._validate_job_id(job_id)
        if not isinstance(worker_id, str) or not _WORKER_ID.fullmatch(worker_id):
            raise WorkerQueueError("invalid worker_id")
        if campaign_id is not None and (not isinstance(campaign_id, str)
                                        or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("invalid campaign_id")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds <= 0:
            raise WorkerQueueError("lease_seconds must be a positive integer")
        effective_now = time.time() if now is None else now
        if isinstance(effective_now, bool) or not isinstance(effective_now, (int, float)) or not math.isfinite(effective_now):
            raise WorkerQueueError("now must be a finite timestamp")
        with self._transaction():
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if (job is None or job["state"] != "READY"
                    or (campaign_id is not None and job["campaign_id"] != campaign_id)):
                raise WorkerQueueError("job is missing, not READY, or belongs to another campaign")
            self._require_before_campaign_deadline(job["campaign_id"], float(effective_now))
            control = self.conn.execute(
                "SELECT state,revision FROM worker_campaign_controls WHERE campaign_id=?",
                (job["campaign_id"],),
            ).fetchone()
            control_state = control["state"] if control is not None else "RUNNING"
            control_revision = int(control["revision"]) if control is not None else 0
            if (control_state != "RUNNING"
                    or (expected_control_revision is not None
                        and control_revision != expected_control_revision)):
                if expected_control_revision is None and control_state != "RUNNING":
                    raise WorkerQueueError(
                        f"campaign is {control_state.lower()}; worker admission is closed"
                    )
                raise WorkerQueueError("campaign control generation changed before claim")
            fence = int(job["fence"]) + 1
            action_id = f"{job['action_id']}:{fence}"
            resource_bounds = self._resource_bounds(job_id)
            reservations: dict[str, str] = {}
            enqueue_alloc = self.conn.execute(
                "SELECT allocation_id,state FROM child_allocations WHERE child_id=?",
                (job["campaign_id"],),
            ).fetchone()
            if enqueue_alloc is not None:
                if enqueue_alloc["state"] != "ACTIVE":
                    raise WorkerQueueError("child campaign allocation is not active")
                allocation_id = enqueue_alloc["allocation_id"]
            else:
                allocation_id = None
            try:
                for resource_name, amount in resource_bounds.items():
                    reservation_id = f"job:{job_id}:f{fence}:{resource_name}"
                    self.ledger.reserve_action(
                        reservation_id=reservation_id,
                        campaign_id=job["campaign_id"],
                        action_id=action_id,
                        resource=resource_name,
                        amount=amount,
                        idempotency_key=reservation_id,
                        fence=fence,
                        allocation_id=allocation_id,
                    )
                    reservations[resource_name] = reservation_id
                    self.conn.execute(
                        "INSERT INTO worker_job_reservations(job_id,fence,resource,upper_bound,reservation_id) "
                        "VALUES(?,?,?,?,?)",
                        (job_id, fence, resource_name, amount, reservation_id),
                    )
            except BudgetLedgerError as exc:
                raise WorkerBudgetError(str(exc)) from exc
            reservation_id = reservations[job["resource"]]
            lease_until = effective_now + lease_seconds
            previous_fence = int(job["fence"])
            changed = self.conn.execute(
                "UPDATE worker_jobs SET state='LEASED',fence=?,lease_owner=?,lease_until=?,reservation_id=?,updated_at=? "
                "WHERE campaign_id=? AND job_id=? AND state='READY' AND fence=?",
                (fence, worker_id, lease_until, reservation_id, utc_now(),
                 job["campaign_id"], job_id, previous_fence),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("job state changed during claim")
            self._event(job_id, "JOB_LEASED", fence,
                        {"worker_id": worker_id, "reservation_id": reservation_id,
                         "reservations": reservations, "lease_until": lease_until})
            if fail_before_commit:
                raise RuntimeError("injected failure before atomic claim commit")
            return {"campaign_id": job["campaign_id"], "job_id": job_id,
                    "worker_id": worker_id, "fence": fence,
                    "lease_until": lease_until, "reservation_id": reservation_id,
                    "reservations": reservations, "resource_bounds": resource_bounds,
                    "request_hash": job["request_hash"], "request": json.loads(job["request_json"])}

    def mark_dispatched(self, job_id: str, worker_id: str, fence: int, *,
                        campaign_id: str | None = None, now: float | None = None,
                        expected_control_revision: int | None = None) -> None:
        """Commit the dispatch boundary before calling any external worker/provider."""
        effective_now = time.time() if now is None else now
        if isinstance(effective_now, bool) or not isinstance(effective_now, (int, float)) or not math.isfinite(effective_now):
            raise WorkerQueueError("now must be a finite timestamp")
        if campaign_id is not None and (not isinstance(campaign_id, str)
                                        or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("invalid campaign_id")
        # The process survives this worker and must be ready before dispatch is
        # made durable. Injected timestamps are a deterministic test seam.
        if now is None:
            try:
                self._owned_job(job_id, worker_id, fence, state="LEASED",
                                now=effective_now, campaign_id=campaign_id)
            except WorkerQueueError:
                # If the lease already expired, resolve its pre-dispatch hold even
                # though no reaper was started. A live or newer lease is untouched.
                current = self.conn.execute(
                    "SELECT campaign_id,fence FROM worker_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if (current is not None and int(current["fence"]) == fence
                        and (campaign_id is None or current["campaign_id"] == campaign_id)):
                    self.expire(now=effective_now, job_id=job_id, fence=fence,
                                campaign_id=current["campaign_id"])
                raise
            try:
                self._start_lease_reaper(job_id, fence)
            except Exception as startup_error:
                # Dispatch is still provably absent. Release the reservation
                # immediately so a failed supervisor handshake cannot strand it.
                current = self.get_job(job_id)
                if (current is not None and int(current["fence"]) == fence
                        and current["state"] == "LEASED"
                        and (campaign_id is None or current["campaign_id"] == campaign_id)):
                    try:
                        cutoff = max(time.time(), float(current["lease_until"]))
                        self.expire(now=cutoff, job_id=job_id, fence=fence,
                                    campaign_id=current["campaign_id"])
                    except Exception as release_error:
                        raise WorkerQueueError(
                            f"lease supervisor startup failed and pre-dispatch release failed: {release_error}"
                        ) from startup_error
                raise
        with self._transaction():
            if now is None:
                effective_now = time.time()  # sampled after reaper startup and lock acquisition
            job = self._owned_job(job_id, worker_id, fence, state="LEASED",
                                  now=effective_now, campaign_id=campaign_id)
            self._require_before_campaign_deadline(job["campaign_id"], float(effective_now))
            control = self.conn.execute(
                "SELECT state,revision FROM worker_campaign_controls WHERE campaign_id=?",
                (job["campaign_id"],),
            ).fetchone()
            control_state = control["state"] if control is not None else "RUNNING"
            control_revision = int(control["revision"]) if control is not None else 0
            if (control_state != "RUNNING"
                    or (expected_control_revision is not None
                        and control_revision != expected_control_revision)):
                if expected_control_revision is None and control_state != "RUNNING":
                    raise WorkerQueueError(
                        f"campaign is {control_state.lower()}; dispatch admission is closed"
                    )
                raise WorkerQueueError("campaign control generation changed before dispatch")
            unresolved = self.conn.execute(
                "SELECT j.job_id FROM worker_jobs j JOIN worker_process_scopes s "
                "ON s.job_id=j.job_id AND s.fence=j.fence "
                "WHERE j.state='DISPATCHED' AND j.lease_until<=? LIMIT 1",
                (effective_now,),
            ).fetchone()
            if unresolved is not None:
                raise WorkerQueueError(
                    f"cannot dispatch while expired worker isolation is unconfirmed: {unresolved['job_id']}"
                )
            changed = self.conn.execute(
                "UPDATE worker_jobs SET state='DISPATCHED',updated_at=? "
                "WHERE campaign_id=? AND job_id=? AND lease_owner=? AND state='LEASED' "
                "AND fence=? AND lease_until>?",
                (utc_now(), job["campaign_id"], job_id, worker_id, fence, effective_now),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("lease expired before dispatch")
            reservations = self._reservation_rows(job)
            try:
                for item in reservations:
                    self.ledger.mark_dispatched(item["reservation_id"], fence=fence)
            except BudgetLedgerError as exc:
                raise WorkerBudgetError(str(exc)) from exc
            self._event(job_id, "JOB_DISPATCHED", fence,
                        {"reservation_id": job["reservation_id"],
                         "reservations": {item["resource"]: item["reservation_id"] for item in reservations}})

    def _start_lease_reaper(self, job_id: str, fence: int) -> None:
        """Start a fenced reaper as a systemd-managed service with restart-on-failure."""
        if os.name != "posix" or not shutil.which("systemd-run"):
            raise WorkerQueueError("systemd user service manager is required for worker lease supervision")
        unit = self._lease_unit_name(job_id, fence)
        active = self._lease_unit_active(unit)
        if active:
            self._wait_for_reaper_ready(job_id, fence)
            return
        module_root = str(Path(__file__).resolve().parent.parent)
        process_root = current_cgroup_v2_path()
        start_requested_at = utc_now()
        command = [
            "systemd-run", "--user", "--quiet", "--unit", unit, "--collect",
            "--property=Restart=on-failure", "--property=RestartSec=1s",
            "--property=RestartSteps=4", "--property=RestartMaxDelaySec=5s",
            "--property=RestartPreventExitStatus=2",
            # Disable only this transient unit's burst limiter; recovery remains
            # delegated to systemd and backs off to a fixed maximum interval.
            "--property=StartLimitIntervalSec=0",
            f"--setenv=PYTHONPATH={module_root}",
            *([f"--setenv=BANANLOOP_CGROUP_ROOT={process_root}"]
              if process_root is not None else []),
            sys.executable, "-m", "bananloop.worker_reaper", str(self.path), job_id,
            str(fence), str(_REAPER_INTERVAL_SECONDS),
        ]
        try:
            subprocess.run(command, check=True, timeout=_REAPER_STARTUP_TIMEOUT_SECONDS,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, text=True)
        except (OSError, subprocess.SubprocessError) as exc:
            # Another application process may have won the same fenced unit
            # start race. Trust systemd's unit state and its DB readiness row,
            # never a possibly reused PID from the prior service instance.
            if self._lease_unit_active(unit):
                self._wait_for_reaper_ready(job_id, fence)
                return
            raise WorkerQueueError("cannot start systemd-managed worker lease reaper") from exc
        try:
            self._wait_for_reaper_ready(job_id, fence, started_after=start_requested_at)
        except WorkerQueueError:
            self._stop_lease_unit(unit)
            raise

    def recover_active_leases(self) -> dict[str, int]:
        """Re-arm missing per-fence reapers when the application starts.

        Transient systemd units do not survive a user-manager/host restart. This
        recovery is intentionally application-start-driven: it makes no promise
        while the application is stopped or the user manager is unavailable.
        The unit name is derived from the persisted job fence, never from a PID,
        so stale/reused PIDs cannot authorize recovery or cleanup.
        """
        # A pre-dispatch expiry is safe to release without an external supervisor.
        expired = self.expire()
        rows = self.conn.execute(
            "SELECT campaign_id,job_id,fence FROM worker_jobs "
            "WHERE state IN ('LEASED','DISPATCHED') "
            "ORDER BY job_id,fence"
        ).fetchall()
        started = 0
        for row in rows:
            # Another recovery or a concurrent completion may have changed it.
            current = self.conn.execute(
                "SELECT campaign_id,state,fence FROM worker_jobs WHERE campaign_id=? AND job_id=?",
                (row["campaign_id"], row["job_id"]),
            ).fetchone()
            if (current is None or current["state"] not in {"LEASED", "DISPATCHED"}
                    or int(current["fence"]) != int(row["fence"])):
                continue
            unit = self._lease_unit_name(row["job_id"], int(row["fence"]))
            if self._lease_unit_active(unit):
                continue
            self._start_lease_reaper(row["job_id"], int(row["fence"]))
            started += 1
        return {"started": started, **expired}

    def _lease_unit_name(self, job_id: str, fence: int) -> str:
        suffix = hashlib.sha256(f"{self.path}:{job_id}:{fence}".encode()).hexdigest()[:24]
        return f"bananloop-lease-{suffix}.service"

    @staticmethod
    def _lease_unit_active(unit: str) -> bool:
        """Ask systemd about the deterministic unit, not its last recorded PID."""
        if os.name != "posix" or not shutil.which("systemctl"):
            return False
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", unit], check=False, timeout=2,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def _wait_for_reaper_ready(self, job_id: str, fence: int,
                               *, started_after: str | None = None) -> None:
        deadline = time.monotonic() + _REAPER_STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            row = self.conn.execute(
                "SELECT state,started_at FROM worker_lease_reapers WHERE job_id=? AND fence=? "
                "ORDER BY heartbeat_at DESC LIMIT 1", (job_id, fence),
            ).fetchone()
            if (row is not None and row["state"] == "RUNNING"
                    and (started_after is None or row["started_at"] >= started_after)):
                return
            time.sleep(0.02)
        raise WorkerQueueError("systemd-managed worker lease reaper did not become ready")

    @staticmethod
    def _stop_lease_unit(unit: str) -> None:
        """Do not leave a late-starting unit polling a pre-dispatch lease."""
        try:
            subprocess.run(["systemctl", "--user", "stop", unit], check=False,
                           timeout=2, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass

    def renew(self, job_id: str, worker_id: str, fence: int, *, lease_seconds: int,
              campaign_id: str | None = None, now: float | None = None) -> float:
        """Extend only the current, still-live lease generation."""
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds <= 0:
            raise WorkerQueueError("lease_seconds must be a positive integer")
        if campaign_id is not None and (not isinstance(campaign_id, str)
                                        or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("invalid campaign_id")
        effective_now = time.time() if now is None else now
        if isinstance(effective_now, bool) or not isinstance(effective_now, (int, float)) or not math.isfinite(effective_now):
            raise WorkerQueueError("now must be a finite timestamp")
        with self._transaction():
            job = self._owned_job(job_id, worker_id, fence, states={"LEASED", "DISPATCHED"},
                                  now=effective_now, campaign_id=campaign_id)
            lease_until = max(effective_now + lease_seconds, float(job["lease_until"]))
            changed = self.conn.execute(
                "UPDATE worker_jobs SET lease_until=?,updated_at=? WHERE campaign_id=? "
                "AND job_id=? AND lease_owner=? AND fence=? "
                "AND state IN ('LEASED','DISPATCHED') AND lease_until>?",
                (lease_until, utc_now(), job["campaign_id"], job_id, worker_id, fence, effective_now),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("lease renewal lost its fence race")
            self._event(job_id, "LEASE_RENEWED", fence, {"lease_until": lease_until})
            return lease_until

    def complete(
        self, job_id: str, worker_id: str, fence: int, *, output_digest: str,
        receipt_digest: str, actual_amount: int | None = None,
        actual_usage: dict[str, int | None] | None = None, now: float | None = None,
        result_payload: dict[str, Any] | None = None, fail_before_commit: bool = False,
        campaign_id: str | None = None,
        expected_control_revision: int | None = None,
    ) -> dict[str, Any]:
        """Commit a result and settle its reservation under the active fence.

        The trusted Core must verify the receipt and output before calling this.
        """
        self._validate_job_id(job_id)
        if not isinstance(worker_id, str) or not _WORKER_ID.fullmatch(worker_id):
            raise WorkerQueueError("invalid worker_id")
        if campaign_id is not None and (not isinstance(campaign_id, str)
                                        or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("invalid campaign_id")
        if isinstance(fence, bool) or not isinstance(fence, int) or fence < 0:
            raise WorkerQueueError("fence must be a nonnegative integer")
        self._validate_digest(output_digest, "output_digest")
        self._validate_digest(receipt_digest, "receipt_digest")
        if actual_amount is not None and (isinstance(actual_amount, bool)
                                          or not isinstance(actual_amount, int) or actual_amount < 0):
            raise WorkerQueueError("actual_amount must be a nonnegative integer")
        result_json = None
        if result_payload is not None:
            if not isinstance(result_payload, dict):
                raise WorkerQueueError("result_payload must be a JSON object")
            try:
                result_json = _canonical(result_payload)
            except (TypeError, ValueError) as exc:
                raise WorkerQueueError(f"result_payload is not canonical JSON: {exc}") from exc
            if len(result_json.encode("utf-8")) > 2_000_000:
                raise WorkerQueueError("result_payload exceeds the 2 MB durable-result limit")
            if _digest(result_json) != output_digest:
                raise WorkerQueueError("output_digest does not match the durable result payload")
        effective_now = time.time() if now is None else now
        if isinstance(effective_now, bool) or not isinstance(effective_now, (int, float)) or not math.isfinite(effective_now):
            raise WorkerQueueError("now must be a finite timestamp")
        with self._transaction():
            prior = self.conn.execute("SELECT * FROM worker_results WHERE job_id=?", (job_id,)).fetchone()
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                raise WorkerQueueError("unknown job")
            if campaign_id is not None and job["campaign_id"] != campaign_id:
                raise WorkerQueueError("job does not belong to the expected campaign")
            if expected_control_revision is not None:
                control = self.conn.execute(
                    "SELECT state,revision FROM worker_campaign_controls WHERE campaign_id=?",
                    (job["campaign_id"],),
                ).fetchone()
                state = control["state"] if control is not None else "RUNNING"
                revision = int(control["revision"]) if control is not None else 0
                if state != "RUNNING" or revision != expected_control_revision:
                    raise WorkerQueueError("campaign control generation changed before completion")
            usage = self._normalize_actual_usage(
                job, actual_amount=actual_amount, actual_usage=actual_usage,
            )
            primary_amount = usage[job["resource"]]
            if primary_amount is None:
                raise WorkerQueueError("the primary job resource must have known usage to complete")
            if prior is not None:
                prior_response = json.loads(prior["response_json"])
                expected = (fence, output_digest, primary_amount, receipt_digest, usage)
                actual = (int(prior["fence"]), prior["output_digest"],
                          int(prior["actual_amount"]), prior["receipt_digest"],
                          prior_response.get("actual_usage", {job["resource"]: int(prior["actual_amount"])}))
                if expected != actual:
                    raise WorkerQueueError("job already has a different committed result")
                return json.loads(prior["response_json"])
            job = self._owned_job(job_id, worker_id, fence, state="DISPATCHED",
                                  now=effective_now, campaign_id=campaign_id)
            try:
                for item in self._reservation_rows(job):
                    amount = usage[item["resource"]]
                    self.ledger.settle_action(item["reservation_id"], actual=amount,
                                              quality="unknown" if amount is None else "actual",
                                              receipt_digest=receipt_digest,
                                              fence=fence)
            except BudgetLedgerError as exc:
                raise WorkerBudgetError(str(exc)) from exc
            snapshot = self.ledger.snapshot(job["campaign_id"])
            reservation_bounds = self._resource_bounds(job_id)
            budget_breached_by_resource = {
                name: (
                    (amount is not None and amount > reservation_bounds[name])
                    or (snapshot[name]["cap"] is not None
                        and snapshot[name]["spent"] + snapshot[name]["reserved"] + snapshot[name]["unknown"]
                        > snapshot[name]["cap"])
                ) for name, amount in usage.items()
            }
            budget_breached = any(budget_breached_by_resource.values())
            response = {"job_id": job_id, "fence": fence, "output_digest": output_digest,
                        "actual_amount": primary_amount, "actual_usage": usage,
                        "receipt_digest": receipt_digest, "budget_breached": budget_breached,
                        "budget_breached_by_resource": budget_breached_by_resource}
            if result_payload is not None:
                response["result"] = result_payload
            changed = self.conn.execute(
                "UPDATE worker_jobs SET state='COMPLETED',lease_owner=NULL,lease_until=NULL,updated_at=? "
                "WHERE campaign_id=? AND job_id=? AND lease_owner=? AND fence=? "
                "AND state='DISPATCHED' AND lease_until>?",
                (utc_now(), job["campaign_id"], job_id, worker_id, fence, effective_now),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("completion lost its campaign/job/fence transition")
            self.conn.execute("INSERT INTO worker_results VALUES(?,?,?,?,?,?,?)",
                              (job_id, fence, output_digest, primary_amount, receipt_digest, _canonical(response), utc_now()))
            self._event(job_id, "JOB_COMPLETED", fence, response)
            if fail_before_commit:
                raise RuntimeError("injected failure before atomic result commit")
            return response

    def cancel(self, job_id: str, *, reason: str,
               expected_fence: int | None = None,
               campaign_id: str | None = None) -> str:
        """Cancel READY/LEASED jobs; dispatched cancellation becomes UNKNOWN."""
        self._validate_job_id(job_id)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            raise WorkerQueueError("cancellation reason must be nonempty and bounded")
        if expected_fence is not None and (
                isinstance(expected_fence, bool) or not isinstance(expected_fence, int)
                or expected_fence < 0):
            raise WorkerQueueError("expected_fence must be a nonnegative integer")
        if campaign_id is not None and (
                not isinstance(campaign_id, str) or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("campaign_id is invalid")
        with self._transaction():
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                raise WorkerQueueError("unknown job")
            if (expected_fence is not None and int(job["fence"]) != expected_fence
                    or campaign_id is not None and job["campaign_id"] != campaign_id):
                raise WorkerQueueError("cancellation does not match the campaign/job/fence")
            if job["state"] == "CANCELLED":
                return "CANCELLED"
            if job["state"] == "COMPLETED":
                raise WorkerQueueError("completed job cannot be cancelled")
            if job["state"] == "UNKNOWN":
                return "UNKNOWN"
            if job["state"] == "LEASED":
                self._remove_process_scopes_for_job(job)
                try:
                    self._release_reservations(job, fence=int(job["fence"]))
                except BudgetLedgerError as exc:
                    raise WorkerBudgetError(str(exc)) from exc
                state = "CANCELLED"
            elif job["state"] == "DISPATCHED":
                self._remove_process_scopes_for_job(job)
                state = "UNKNOWN"
                self._mark_unknown(job)
            else:
                state = "CANCELLED"
            changed = self.conn.execute(
                "UPDATE worker_jobs SET state=?,lease_owner=NULL,lease_until=NULL,updated_at=? "
                "WHERE campaign_id=? AND job_id=? AND fence=? AND state=?",
                (state, utc_now(), job["campaign_id"], job_id, int(job["fence"]), job["state"]),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("cancellation lost its campaign/job/fence transition")
            if state == "CANCELLED" and self.conn.execute(
                    "SELECT 1 FROM team_role_call_jobs WHERE job_id=?", (job_id,)).fetchone():
                self.conn.execute(
                    "INSERT OR IGNORE INTO team_role_allocation_releases(job_id,reason,created_at) VALUES(?,?,?)",
                    (job_id, "dispatch_proven_absent", utc_now()),
                )
            self._event(job_id, "JOB_CANCELLED" if state == "CANCELLED" else "JOB_UNKNOWN",
                        int(job["fence"]), {"reason": reason})
            return state

    def expire(self, *, now: float | None = None, job_id: str | None = None,
               fence: int | None = None, campaign_id: str | None = None) -> dict[str, int]:
        """Release expired pre-dispatch leases; retain dispatched calls as UNKNOWN."""
        effective_now = time.time() if now is None else now
        if isinstance(effective_now, bool) or not isinstance(effective_now, (int, float)) or not math.isfinite(effective_now):
            raise WorkerQueueError("now must be a finite timestamp")
        if (job_id is None) != (fence is None):
            raise WorkerQueueError("targeted expiry requires both job_id and fence")
        if job_id is not None:
            self._validate_job_id(job_id)
            if isinstance(fence, bool) or not isinstance(fence, int) or fence <= 0:
                raise WorkerQueueError("targeted expiry fence must be a positive integer")
            if campaign_id is not None and (
                    not isinstance(campaign_id, str) or not _JOB_ID.fullmatch(campaign_id)):
                raise WorkerQueueError("targeted expiry campaign_id is invalid")
        elif campaign_id is not None:
            raise WorkerQueueError("campaign_id requires targeted expiry")
        released = unknown = 0
        with self._transaction():
            if job_id is None:
                rows = self.conn.execute(
                    "SELECT * FROM worker_jobs WHERE state IN ('LEASED','DISPATCHED') "
                    "AND lease_until<=? ORDER BY job_id", (effective_now,),
                ).fetchall()
            else:
                query = (
                    "SELECT * FROM worker_jobs WHERE job_id=? AND fence=? "
                    "AND state IN ('LEASED','DISPATCHED') AND lease_until<=?"
                )
                params: tuple[Any, ...] = (job_id, fence, effective_now)
                if campaign_id is not None:
                    query += " AND campaign_id=?"
                    params += (campaign_id,)
                rows = self.conn.execute(query, params).fetchall()
            for job in rows:
                if job["state"] == "LEASED":
                    # A crashed worker may have left its managed child tree in
                    # a registered scope. Keep the reservation and lease until
                    # that exact scope is confirmed empty.
                    self._remove_process_scopes_for_job(job)
                    try:
                        self._release_reservations(job, fence=int(job["fence"]))
                    except BudgetLedgerError as exc:
                        raise WorkerBudgetError(str(exc)) from exc
                    changed = self.conn.execute(
                        "UPDATE worker_jobs SET state='READY',lease_owner=NULL,lease_until=NULL,updated_at=? "
                        "WHERE campaign_id=? AND job_id=? AND fence=? AND state='LEASED' AND lease_until<=?",
                        (utc_now(), job["campaign_id"], job["job_id"], job["fence"], effective_now),
                    ).rowcount
                    if changed != 1:
                        raise WorkerQueueError("pre-dispatch expiry lost its campaign/job/fence transition")
                    self._event(job["job_id"], "LEASE_EXPIRED_PRE_DISPATCH", int(job["fence"]), {})
                    released += 1
                else:
                    self._remove_process_scopes_for_job(job)
                    self._mark_unknown(job)
                    changed = self.conn.execute(
                        "UPDATE worker_jobs SET state='UNKNOWN',lease_owner=NULL,lease_until=NULL,updated_at=? "
                        "WHERE campaign_id=? AND job_id=? AND fence=? AND state='DISPATCHED' AND lease_until<=?",
                        (utc_now(), job["campaign_id"], job["job_id"], job["fence"], effective_now),
                    ).rowcount
                    if changed != 1:
                        raise WorkerQueueError("dispatched expiry lost its campaign/job/fence transition")
                    self._event(job["job_id"], "JOB_UNKNOWN", int(job["fence"]), {"reason": "dispatched lease expired"})
                    unknown += 1
        return {"released": released, "unknown": unknown}

    def reconcile_unknown(
        self, job_id: str, *, actual_amount: int | None = None,
        actual_usage: dict[str, int] | None = None,
        receipt_digest: str, output_digest: str, campaign_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve UNKNOWN only after a trusted provider adapter verifies a receipt."""
        self._validate_job_id(job_id)
        if campaign_id is not None and (not isinstance(campaign_id, str)
                                        or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("invalid campaign_id")
        self._validate_digest(receipt_digest, "receipt_digest")
        self._validate_digest(output_digest, "output_digest")
        if actual_amount is not None and (isinstance(actual_amount, bool)
                                          or not isinstance(actual_amount, int) or actual_amount < 0):
            raise WorkerQueueError("actual_amount must be a nonnegative integer or None")
        with self._transaction():
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                raise WorkerQueueError("unknown job")
            if campaign_id is not None and job["campaign_id"] != campaign_id:
                raise WorkerQueueError("job does not belong to the expected campaign")
            bounds = self._resource_bounds(job_id)
            upper_bound_only = actual_usage is None and actual_amount is None
            charged_usage = (dict(bounds) if upper_bound_only else self._normalize_actual_usage(
                job, actual_amount=actual_amount, actual_usage=actual_usage,
            ))
            prior = self.conn.execute("SELECT * FROM worker_results WHERE job_id=?", (job_id,)).fetchone()
            primary_amount = charged_usage[job["resource"]]
            expected = (int(job["fence"]), output_digest, primary_amount, receipt_digest, charged_usage)
            if prior is not None:
                prior_response = json.loads(prior["response_json"])
                actual = (int(prior["fence"]), prior["output_digest"], int(prior["actual_amount"]), prior["receipt_digest"])
                actual = (*actual, prior_response.get(
                    "actual_usage", {job["resource"]: int(prior["actual_amount"])}))
                if expected == actual:
                    return json.loads(prior["response_json"])
                raise WorkerQueueError("unknown job was already reconciled with different evidence")
            if job["state"] != "UNKNOWN":
                raise WorkerQueueError("job is not UNKNOWN")
            try:
                for item in self._reservation_rows(job):
                    resource_name = item["resource"]
                    self.ledger.settle_action(
                        item["reservation_id"],
                        actual=None if upper_bound_only else charged_usage[resource_name],
                        quality="upper_bound" if upper_bound_only else "actual",
                        receipt_digest=receipt_digest,
                        fence=int(job["fence"]), authoritative=True,
                    )
            except BudgetLedgerError as exc:
                raise WorkerBudgetError(str(exc)) from exc
            snapshot = self.ledger.snapshot(job["campaign_id"])
            budget_breached_by_resource = {
                name: (
                    (amount is not None and amount > bounds[name])
                    or snapshot[name]["spent"] + snapshot[name]["reserved"] + snapshot[name]["unknown"]
                    > snapshot[name]["cap"]
                ) for name, amount in charged_usage.items()
            }
            response = {
                "job_id": job_id, "fence": int(job["fence"]), "output_digest": output_digest,
                "actual_amount": primary_amount, "actual_usage": charged_usage,
                "usage_quality": "upper_bound" if upper_bound_only else "actual",
                "receipt_digest": receipt_digest,
                "budget_breached": any(budget_breached_by_resource.values()),
                "budget_breached_by_resource": budget_breached_by_resource,
            }
            changed = self.conn.execute(
                "UPDATE worker_jobs SET state='COMPLETED',updated_at=? WHERE campaign_id=? "
                "AND job_id=? AND fence=? AND state='UNKNOWN'",
                (utc_now(), job["campaign_id"], job_id, int(job["fence"])),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("UNKNOWN reconciliation lost its campaign/job/fence transition")
            self.conn.execute("INSERT INTO worker_results VALUES(?,?,?,?,?,?,?)",
                              (job_id, int(job["fence"]), output_digest, primary_amount,
                               receipt_digest, _canonical(response), utc_now()))
            self._event(job_id, "UNKNOWN_RECONCILED", int(job["fence"]), response)
            return response

    def reconcile_completed_usage(
        self, job_id: str, *, actual_usage: dict[str, int],
        provider_receipt_digest: str, output_digest: str,
        campaign_id: str | None = None,
    ) -> dict[str, Any]:
        """Settle secondary resources omitted from an otherwise completed job.

        The caller must verify the provider receipt. The original worker result,
        output digest, fence, and all already-known resource amounts remain
        pinned; this only replaces previously UNKNOWN secondary usage.
        """
        self._validate_job_id(job_id)
        if campaign_id is not None and (not isinstance(campaign_id, str)
                                        or not _JOB_ID.fullmatch(campaign_id)):
            raise WorkerQueueError("invalid campaign_id")
        self._validate_digest(provider_receipt_digest, "provider_receipt_digest")
        self._validate_digest(output_digest, "output_digest")
        if not isinstance(actual_usage, dict) or not actual_usage:
            raise WorkerQueueError("actual_usage must be a nonempty mapping")
        if any(not isinstance(key, str) or isinstance(value, bool)
               or not isinstance(value, int) or value < 0
               for key, value in actual_usage.items()):
            raise WorkerQueueError("actual_usage amounts must be nonnegative integers")
        with self._transaction():
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            prior = self.conn.execute("SELECT * FROM worker_results WHERE job_id=?", (job_id,)).fetchone()
            if job is None or prior is None or job["state"] != "COMPLETED":
                raise WorkerQueueError("usage reconciliation requires a completed job result")
            if campaign_id is not None and job["campaign_id"] != campaign_id:
                raise WorkerQueueError("job does not belong to the expected campaign")
            if int(prior["fence"]) != int(job["fence"]) or prior["output_digest"] != output_digest:
                raise WorkerQueueError("usage reconciliation does not match the completed result")
            response = json.loads(prior["response_json"])
            usage = response.get("actual_usage")
            if not isinstance(usage, dict):
                raise WorkerQueueError("completed result has no resource usage record")
            unknown = {key for key, value in usage.items() if value is None}
            already = response.get("usage_reconciliations", {})
            if not unknown:
                if (all(usage.get(key) == value for key, value in actual_usage.items())
                        and all(already.get(key) == provider_receipt_digest
                                for key in actual_usage)):
                    return response
                raise WorkerQueueError("completed job has no unresolved resource usage")
            if set(actual_usage) != unknown:
                raise WorkerQueueError("reconciliation must resolve every UNKNOWN resource exactly once")
            bounds = self._resource_bounds(job_id)
            if any(key not in bounds for key in unknown):
                raise WorkerQueueError("unknown usage resource is outside the job reservation")
            reservations = {row["resource"]: row for row in self._reservation_rows(job)}
            for resource, amount in actual_usage.items():
                reservation = reservations.get(resource)
                if reservation is None:
                    raise WorkerQueueError("unknown usage resource has no durable reservation")
                self.ledger.settle_action(
                    reservation["reservation_id"], actual=amount, quality="actual",
                    receipt_digest=provider_receipt_digest,
                    fence=int(job["fence"]), authoritative=True,
                )
                usage[resource] = amount
            reconciliations = dict(already)
            reconciliations.update({key: provider_receipt_digest for key in actual_usage})
            response["actual_usage"] = usage
            response["usage_reconciliations"] = reconciliations
            response["usage_quality"] = "actual"
            snapshot = self.ledger.snapshot(job["campaign_id"])
            breached = {
                name: snapshot[name]["spent"] + snapshot[name]["reserved"]
                + snapshot[name]["unknown"] > snapshot[name]["cap"]
                for name in usage
            }
            response["budget_breached_by_resource"] = breached
            response["budget_breached"] = any(breached.values())
            changed = self.conn.execute(
                "UPDATE worker_results SET response_json=? WHERE job_id=? AND fence=? "
                "AND output_digest=?",
                (_canonical(response), job_id, int(job["fence"]), output_digest),
            ).rowcount
            if changed != 1:
                raise WorkerQueueError("usage reconciliation lost its job/fence result")
            self._event(job_id, "USAGE_RECONCILED", int(job["fence"]), {
                "actual_usage": actual_usage,
                "provider_receipt_digest": provider_receipt_digest,
                "output_digest": output_digest,
            })
            return response

    def get_job(self, job_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise WorkerQueueError("unknown job")
        return self._job_view(row)

    def set_campaign_admission_deadline(self, campaign_id: str, deadline_epoch: float) -> None:
        """Persist one immutable dispatch deadline for the campaign."""
        if (not isinstance(campaign_id, str) or not campaign_id
                or isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float))
                or not math.isfinite(deadline_epoch) or deadline_epoch <= 0):
            raise WorkerQueueError("campaign admission deadline is invalid")
        with self._transaction():
            row = self.conn.execute(
                "SELECT deadline_epoch FROM worker_campaign_admission_deadlines WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
            if row is not None and float(row[0]) != float(deadline_epoch):
                raise WorkerQueueError("campaign admission deadline cannot be extended or changed")
            self.conn.execute(
                "INSERT OR IGNORE INTO worker_campaign_admission_deadlines VALUES(?,?,?)",
                (campaign_id, float(deadline_epoch), utc_now()),
            )

    def _require_before_campaign_deadline(self, campaign_id: str, now: float) -> None:
        row = self.conn.execute(
            "SELECT deadline_epoch FROM worker_campaign_admission_deadlines WHERE campaign_id=?",
            (campaign_id,),
        ).fetchone()
        if row is not None and now >= float(row[0]):
            raise WorkerAdmissionDeadlineError("campaign dispatch admission is closed at its deadline")

    def get_job_for_action(self, campaign_id: str, action_id: str) -> dict[str, Any] | None:
        """Find a previously admitted action for deterministic crash recovery."""
        if (not isinstance(campaign_id, str) or not campaign_id
                or not isinstance(action_id, str) or not action_id):
            raise WorkerQueueError("campaign_id and action_id must be nonempty strings")
        rows = self.conn.execute(
            "SELECT * FROM worker_jobs WHERE campaign_id=? AND action_id=? ORDER BY created_at,job_id",
            (campaign_id, action_id),
        ).fetchall()
        if len(rows) > 1:
            raise WorkerQueueError("action identity maps to multiple durable jobs")
        return self._job_view(rows[0]) if rows else None

    def get_latest_job_for_resource(self, campaign_id: str, resource: str) -> dict[str, Any] | None:
        """Return the most recently admitted job for one campaign resource."""
        if (not isinstance(campaign_id, str) or not campaign_id
                or not isinstance(resource, str) or not resource):
            raise WorkerQueueError("campaign_id and resource must be nonempty strings")
        row = self.conn.execute(
            "SELECT * FROM worker_jobs WHERE campaign_id=? AND resource=? "
            "ORDER BY created_at DESC,job_id DESC LIMIT 1",
            (campaign_id, resource),
        ).fetchone()
        return self._job_view(row) if row else None

    def get_result(self, job_id: str) -> dict[str, Any]:
        """Return the durable result payload for crash-safe downstream projection."""
        self._validate_job_id(job_id)
        row = self.conn.execute("SELECT * FROM worker_results WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise WorkerQueueError("job has no committed result")
        response = json.loads(row["response_json"])
        return {**dict(row), "response": response,
                "result": response.get("result")}

    def completed_invalid_optimizer_jobs(self, campaign_id: str) -> list[dict[str, Any]]:
        """List only conclusive, charged invalid-JSON optimizer completions."""
        rows = self.conn.execute(
            "SELECT job_id FROM worker_jobs WHERE campaign_id=? AND state='COMPLETED' "
            "AND resource='agent_calls' AND action_id LIKE 'optimization:%' "
            "ORDER BY created_at,job_id", (campaign_id,),
        ).fetchall()
        found = []
        for row in rows:
            try:
                result = self.get_result(row["job_id"])
            except WorkerQueueError:
                continue
            payload = result.get("result")
            if (isinstance(payload, dict)
                    and payload.get("schema") == "v2-optimization-failure-v1"
                    and payload.get("status") == "COMPLETED_INVALID_MODEL_RESPONSE"):
                found.append(result)
        return found

    def record_completed_invalid_optimizer_followup(
        self, *, campaign_id: str, job_id: str, node_id: str,
        champion_snapshot_id: str, champion_revision: int,
        followup_node_id: str, graph_command_id: str,
        followup_payload: dict[str, Any], deadline_epoch: float,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist an idempotent continuation intent for a settled invalid response."""
        effective_now = time.time() if now is None else now
        if (isinstance(effective_now, bool) or not isinstance(effective_now, (int, float))
                or not math.isfinite(effective_now) or isinstance(deadline_epoch, bool)
                or not isinstance(deadline_epoch, (int, float))
                or not math.isfinite(deadline_epoch) or effective_now >= deadline_epoch):
            raise WorkerAdmissionDeadlineError("optimizer continuation is closed at the inherited deadline")
        for value, label in ((campaign_id, "campaign_id"), (node_id, "node_id"),
                             (followup_node_id, "followup_node_id"),
                             (graph_command_id, "graph_command_id")):
            if not isinstance(value, str) or not _JOB_ID.fullmatch(value):
                raise WorkerQueueError(f"{label} is invalid")
        if not isinstance(champion_snapshot_id, str) or not _GIT_OBJECT_ID.fullmatch(champion_snapshot_id):
            raise WorkerQueueError("Champion snapshot ID must be a full Git object ID")
        if (isinstance(champion_revision, bool) or not isinstance(champion_revision, int)
                or champion_revision < 0 or not isinstance(followup_payload, dict)):
            raise WorkerQueueError("optimizer follow-up intent is malformed")
        payload_json = _canonical(followup_payload)
        with self._transaction():
            self._require_before_campaign_deadline(campaign_id, float(effective_now))
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if (job is None or job["campaign_id"] != campaign_id or job["state"] != "COMPLETED"
                    or job["resource"] != "agent_calls"
                    or not str(job["action_id"]).startswith("optimization:")):
                raise WorkerQueueError("optimizer follow-up requires a completed optimizer job")
            request = json.loads(job["request_json"])
            if (champion_revision == 0
                    and (request.get("source_snapshot_id") != champion_snapshot_id
                         or followup_payload.get("source_snapshot_id") != champion_snapshot_id)):
                raise WorkerQueueError(
                    "revision-zero optimizer follow-up must retain its exact source Champion"
                )
            durable = self.get_result(job_id)
            failure = durable.get("result")
            if (request.get("node_id") != node_id or not isinstance(failure, dict)
                    or failure.get("schema") != "v2-optimization-failure-v1"
                    or failure.get("status") != "COMPLETED_INVALID_MODEL_RESPONSE"
                    or failure.get("node_id") != node_id
                    or not isinstance(failure.get("provider_request_id"), str)
                    or not failure.get("provider_request_id")
                    or not isinstance(failure.get("provider_response_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", failure["provider_response_sha256"])
                    or not isinstance(failure.get("usage"), dict)
                    or any(type(failure["usage"].get(k)) is not int or failure["usage"][k] < 0
                           for k in ("input_tokens", "output_tokens", "total_tokens"))):
                raise WorkerQueueError("completed invalid optimizer receipt is incomplete or mismatched")
            events = self.events(job_id)
            dispatched = [e for e in events if e["event_type"] == "JOB_DISPATCHED"]
            completed = [e for e in events if e["event_type"] == "JOB_COMPLETED"]
            if (len(dispatched) != 1 or len(completed) != 1
                    or any(e["event_type"] == "JOB_UNKNOWN" for e in events)
                    or int(dispatched[0]["fence"]) != int(job["fence"])
                    or int(completed[0]["fence"]) != int(job["fence"])
                    or completed[0]["payload"].get("output_digest") != durable["output_digest"]
                    or completed[0]["payload"].get("budget_breached") is not False):
                raise WorkerQueueError("optimizer invalid-output trace is not a single conclusive dispatch")
            actual_usage = completed[0]["payload"].get("actual_usage")
            if (not isinstance(actual_usage, dict)
                    or any(actual_usage.get(resource) != 1
                           for resource in ("agent_calls", "experiments", "attempts"))):
                raise WorkerQueueError("optimizer invalid-output resource accounting is incomplete")
            reservations = self._reservation_rows(job)
            if not reservations:
                raise WorkerQueueError("completed invalid optimizer job lacks settled reservations")
            for reservation in reservations:
                row = self.conn.execute(
                    "SELECT state,quality,actual,dispatch_state,fence FROM budget_reservations "
                    "WHERE reservation_id=?", (reservation["reservation_id"],),
                ).fetchone()
                if (row is None or row["state"] != "SETTLED" or row["quality"] != "actual"
                        or row["actual"] is None or row["dispatch_state"] != "DISPATCHED"
                        or int(row["fence"]) != int(job["fence"])):
                    raise WorkerQueueError("completed invalid optimizer reservation is not exactly settled")
                if (reservation["resource"] == "model_tokens"
                        and int(row["actual"]) != int(failure["usage"]["total_tokens"])):
                    raise WorkerQueueError("optimizer token settlement differs from provider receipt")
            existing = self.conn.execute(
                "SELECT * FROM optimizer_invalid_followup_intents WHERE job_id=?", (job_id,),
            ).fetchone()
            expected = (campaign_id, node_id, champion_snapshot_id, champion_revision,
                        followup_node_id, graph_command_id, payload_json, float(deadline_epoch))
            if existing is not None:
                observed = tuple(existing[k] for k in (
                    "campaign_id", "node_id", "champion_snapshot_id", "champion_revision",
                    "followup_node_id", "graph_command_id", "followup_payload_json", "deadline_epoch"))
                if observed != expected:
                    raise WorkerQueueError("optimizer follow-up replay conflicts with durable intent")
                return {**dict(existing), "followup_payload": json.loads(existing["followup_payload_json"])}
            self.conn.execute(
                "INSERT INTO optimizer_invalid_followup_intents VALUES(?,?,?,?,?,?,?,?,?,?)",
                (job_id, campaign_id, node_id, champion_snapshot_id, champion_revision,
                 followup_node_id, graph_command_id, payload_json, float(deadline_epoch), utc_now()),
            )
            row = self.conn.execute(
                "SELECT * FROM optimizer_invalid_followup_intents WHERE job_id=?", (job_id,),
            ).fetchone()
            return {**dict(row), "followup_payload": json.loads(row["followup_payload_json"])}

    def completed_invalid_optimizer_followup_intents(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM optimizer_invalid_followup_intents WHERE campaign_id=? ORDER BY created_at,job_id",
            (campaign_id,),
        ).fetchall()
        return [{**dict(row), "followup_payload": json.loads(row["followup_payload_json"])}
                for row in rows]

    def completed_invalid_optimizer_retired_node_ids(self, campaign_id: str) -> set[str]:
        """Exclude failed task nodes whose new Champion follow-up is durable."""
        return {item["node_id"] for item in
                self.completed_invalid_optimizer_followup_intents(campaign_id)}

    def events(self, job_id: str) -> list[dict[str, Any]]:
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in self.conn.execute(
            "SELECT * FROM worker_events WHERE job_id=? ORDER BY event_id", (job_id,)
        )]

    def record_unknown_candidate_disposition(
        self, *, campaign_id: str, candidate_node_id: str,
        candidate_snapshot_id: str, job_id: str,
        cleanup_receipt: dict[str, Any], champion_snapshot_id: str,
        champion_revision: int, followup_node_id: str,
        graph_command_id: str, followup_payload: dict[str, Any],
        deadline_epoch: float, now: float | None = None,
        related_jobs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Retire one proven-stopped UNKNOWN evaluation without settling it.

        The worker job and its UNKNOWN budget reservations remain unchanged.
        This append-only sidecar is a non-scoring terminal disposition used by
        the scheduler to skip exactly this candidate after restart.
        """
        for value, label in ((campaign_id, "campaign_id"),
                             (candidate_node_id, "candidate_node_id"),
                             (followup_node_id, "followup_node_id"),
                             (graph_command_id, "graph_command_id")):
            if not isinstance(value, str) or not _JOB_ID.fullmatch(value):
                raise WorkerQueueError(f"{label} is invalid")
        for value, label in ((candidate_snapshot_id, "candidate_snapshot_id"),
                             (champion_snapshot_id, "champion_snapshot_id")):
            if not isinstance(value, str) or not _GIT_OBJECT_ID.fullmatch(value):
                raise WorkerQueueError(f"{label} must be a full Git object ID")
        if (isinstance(champion_revision, bool) or not isinstance(champion_revision, int)
                or champion_revision < 1):
            raise WorkerQueueError("champion_revision must be positive")
        effective_now = time.time() if now is None else now
        if (isinstance(effective_now, bool) or not isinstance(effective_now, (int, float))
                or not math.isfinite(effective_now) or isinstance(deadline_epoch, bool)
                or not isinstance(deadline_epoch, (int, float)) or not math.isfinite(deadline_epoch)
                or effective_now >= deadline_epoch):
            raise WorkerQueueError("UNKNOWN disposition cannot schedule after its inherited deadline")
        if (not isinstance(cleanup_receipt, dict)
                or cleanup_receipt.get("status") != "VERIFIED_STOPPED"
                or cleanup_receipt.get("container_absent") is not True
                or cleanup_receipt.get("evaluator_process_group_absent") is not True
                or cleanup_receipt.get("candidate_mount_readonly") is not True):
            raise WorkerQueueError("UNKNOWN candidate cleanup/isolation is not proven")
        if not isinstance(followup_payload, dict):
            raise WorkerQueueError("followup_payload must be an object")
        try:
            followup_payload_json = _canonical(followup_payload)
            cleanup_json = _canonical(cleanup_receipt)
        except (TypeError, ValueError) as exc:
            raise WorkerQueueError("disposition payload is not canonical JSON") from exc
        attempt_key = _digest(_canonical({
            "campaign_id": campaign_id, "candidate_node_id": candidate_node_id,
            "candidate_snapshot_id": candidate_snapshot_id, "job_id": job_id,
        }))
        with self._transaction():
            existing = self.conn.execute(
                "SELECT * FROM evaluator_candidate_dispositions WHERE disposition_id=?",
                (attempt_key,),
            ).fetchone()
            if existing is not None:
                actual = self._candidate_disposition_view(existing, verify=True)
                expected = (campaign_id, candidate_node_id, candidate_snapshot_id,
                            job_id, champion_snapshot_id, champion_revision,
                            followup_node_id, graph_command_id, followup_payload_json,
                            float(deadline_epoch), cleanup_json)
                observed = (actual["campaign_id"], actual["candidate_node_id"],
                            actual["candidate_snapshot_id"], actual["unknown_job_id"],
                            actual["champion_snapshot_id"], actual["champion_revision"],
                            actual["followup_node_id"], actual["graph_command_id"],
                            actual["followup_payload_json"], actual["deadline_epoch"],
                            actual["cleanup_receipt_json"])
                if expected != observed:
                    raise WorkerQueueError("UNKNOWN candidate disposition replay conflicts with durable intent")
                return actual

            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if (job is None or job["state"] != "UNKNOWN"
                    or job["campaign_id"] != campaign_id
                    or job["resource"] != "evaluator_calls"
                    or not str(job["action_id"]).startswith("evaluator:")
                    or int(job["fence"]) < 1):
                raise WorkerQueueError("candidate disposition requires its campaign's UNKNOWN evaluator job")
            request = json.loads(job["request_json"])
            if request.get("candidate_snapshot_id") != candidate_snapshot_id:
                raise WorkerQueueError("UNKNOWN evaluator job candidate scope changed")
            if self.conn.execute(
                    "SELECT 1 FROM worker_results WHERE job_id=?", (job_id,)).fetchone() is not None:
                raise WorkerQueueError("UNKNOWN evaluator job unexpectedly has a result")
            events = self.events(job_id)
            dispatched = [event for event in events if event["event_type"] == "JOB_DISPATCHED"
                          and int(event["fence"]) == int(job["fence"])]
            unknown = [event for event in events if event["event_type"] == "JOB_UNKNOWN"
                       and int(event["fence"]) == int(job["fence"])]
            if (not dispatched or not unknown
                    or "PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH"
                    not in unknown[-1]["payload"].get("reason", "")):
                raise WorkerQueueError("UNKNOWN job trace lacks the matching dispatch and timeout evidence")
            reservations = self._reservation_rows(job)
            if not reservations:
                raise WorkerQueueError("UNKNOWN evaluator job has no preserved reservation")
            for reservation in reservations:
                row = self.conn.execute(
                    "SELECT * FROM budget_reservations WHERE reservation_id=?",
                    (reservation["reservation_id"],),
                ).fetchone()
                if (row is None or row["state"] != "UNKNOWN"
                        or row["dispatch_state"] != "DISPATCHED"
                        or int(row["fence"]) != int(job["fence"])):
                    raise WorkerQueueError("UNKNOWN evaluator reservation is not preserved unchanged")
                reservation.update(dict(row))
            self._event(job_id, "EVALUATOR_ATTEMPT_TERMINAL_UNKNOWN", int(job["fence"]), {
                "disposition_id": attempt_key,
                "candidate_node_id": candidate_node_id,
                "candidate_snapshot_id": candidate_snapshot_id,
                "cleanup_status": "VERIFIED_STOPPED",
                "scoring": False,
            })
            trace = {
                "job": {
                    "job_id": job_id, "campaign_id": campaign_id,
                    "action_id": job["action_id"], "state": "UNKNOWN",
                    "fence": int(job["fence"]), "request_hash": job["request_hash"],
                    "candidate_snapshot_id": candidate_snapshot_id,
                },
                "events": self.events(job_id),
                "reservations": reservations,
                "cleanup_receipt": cleanup_receipt,
                "disposition": "UNKNOWN_TERMINAL_NON_SCORING",
                "related_jobs": related_jobs or [],
                "continuation": {
                    "champion_snapshot_id": champion_snapshot_id,
                    "champion_revision": champion_revision,
                    "followup_node_id": followup_node_id,
                    "graph_command_id": graph_command_id,
                    "followup_payload": followup_payload,
                    "deadline_epoch": float(deadline_epoch),
                },
            }
            trace_json = _canonical(trace)
            trace_digest = _digest(trace_json)
            self.conn.execute(
                "INSERT INTO evaluator_candidate_dispositions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (attempt_key, campaign_id, candidate_node_id, candidate_snapshot_id,
                 job_id, "UNKNOWN_TERMINAL", trace_json, trace_digest, cleanup_json,
                 champion_snapshot_id, champion_revision, followup_node_id,
                 graph_command_id, followup_payload_json, float(deadline_epoch), utc_now()),
            )
            row = self.conn.execute(
                "SELECT * FROM evaluator_candidate_dispositions WHERE disposition_id=?",
                (attempt_key,),
            ).fetchone()
            return self._candidate_disposition_view(row, verify=True)

    def record_unknown_terminal_without_followup(
        self, *, campaign_id: str, candidate_node_id: str,
        candidate_snapshot_id: str, job_id: str,
        cleanup_receipt: dict[str, Any], reason: str,
    ) -> dict[str, Any]:
        """Durably close a proven UNKNOWN attempt when no deadline remains."""
        if (not isinstance(cleanup_receipt, dict)
                or cleanup_receipt.get("status") != "VERIFIED_STOPPED"
                or cleanup_receipt.get("container_absent") is not True
                or cleanup_receipt.get("evaluator_process_group_absent") is not True
                or cleanup_receipt.get("candidate_mount_readonly") is not True
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 200):
            raise WorkerQueueError("terminal UNKNOWN lacks cleanup proof or a safe stop reason")
        with self._transaction():
            job = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
            if (job is None or job["state"] != "UNKNOWN" or job["campaign_id"] != campaign_id
                    or job["resource"] != "evaluator_calls"
                    or json.loads(job["request_json"]).get("candidate_snapshot_id") != candidate_snapshot_id):
                raise WorkerQueueError("terminal UNKNOWN attempt scope does not match its job")
            reservations = []
            for item in self._reservation_rows(job):
                row = self.conn.execute(
                    "SELECT * FROM budget_reservations WHERE reservation_id=?",
                    (item["reservation_id"],),
                ).fetchone()
                if (row is None or row["state"] != "UNKNOWN"
                        or row["dispatch_state"] != "DISPATCHED"
                        or int(row["fence"]) != int(job["fence"])):
                    raise WorkerQueueError("terminal UNKNOWN reservation is not preserved")
                reservations.append({**item, **dict(row)})
            prior_events = [event for event in self.events(job_id)
                            if event["event_type"] != "EVALUATOR_ATTEMPT_TERMINAL_UNKNOWN"]
            payload = {
                "disposition": "UNKNOWN_TERMINAL_NON_SCORING",
                "campaign_id": campaign_id, "candidate_node_id": candidate_node_id,
                "candidate_snapshot_id": candidate_snapshot_id, "job_id": job_id,
                "fence": int(job["fence"]), "reason": reason,
                "cleanup_receipt": cleanup_receipt, "reservations": reservations,
                "events_before": prior_events,
                "scoring": False, "followup_scheduled": False,
            }
            existing = [event for event in self.events(job_id)
                        if event["event_type"] == "EVALUATOR_ATTEMPT_TERMINAL_UNKNOWN"]
            if existing:
                if existing[-1]["payload"] != payload:
                    raise WorkerQueueError("terminal UNKNOWN replay conflicts with durable trace")
                return existing[-1]
            self._event(job_id, "EVALUATOR_ATTEMPT_TERMINAL_UNKNOWN", int(job["fence"]), payload)
            return self.events(job_id)[-1]

    def candidate_dispositions(self, campaign_id: str) -> list[dict[str, Any]]:
        if not isinstance(campaign_id, str) or not campaign_id:
            raise WorkerQueueError("campaign_id must be nonempty")
        rows = self.conn.execute(
            "SELECT * FROM evaluator_candidate_dispositions WHERE campaign_id=? ORDER BY created_at,disposition_id",
            (campaign_id,),
        ).fetchall()
        return [self._candidate_disposition_view(row, verify=True) for row in rows]

    def terminal_unknown_candidate_node_ids(self, campaign_id: str) -> set[str]:
        """Return nodes with a validated sidecar or event-only terminal record."""
        nodes = {item["candidate_node_id"] for item in self.candidate_dispositions(campaign_id)}
        for row in self.conn.execute(
            "SELECT e.payload_json,j.campaign_id FROM worker_events e "
            "JOIN worker_jobs j ON j.job_id=e.job_id "
            "WHERE e.event_type='EVALUATOR_ATTEMPT_TERMINAL_UNKNOWN' AND j.campaign_id=?",
            (campaign_id,),
        ):
            payload = json.loads(row["payload_json"])
            if (payload.get("campaign_id") == campaign_id
                    and payload.get("disposition") == "UNKNOWN_TERMINAL_NON_SCORING"
                    and payload.get("scoring") is False):
                candidate_node_id = payload.get("candidate_node_id")
                if isinstance(candidate_node_id, str):
                    nodes.add(candidate_node_id)
        return nodes

    def _candidate_disposition_view(self, row: sqlite3.Row, *, verify: bool) -> dict[str, Any]:
        trace_json = row["trace_json"]
        if _digest(trace_json) != row["trace_digest"]:
            raise WorkerQueueError("UNKNOWN candidate disposition trace digest is corrupt")
        value = dict(row)
        value["trace"] = json.loads(trace_json)
        value["cleanup_receipt"] = json.loads(row["cleanup_receipt_json"])
        value["followup_payload"] = json.loads(row["followup_payload_json"])
        if verify:
            continuation = value["trace"].get("continuation", {})
            if (continuation.get("champion_snapshot_id") != row["champion_snapshot_id"]
                    or continuation.get("champion_revision") != int(row["champion_revision"])
                    or continuation.get("followup_node_id") != row["followup_node_id"]
                    or continuation.get("graph_command_id") != row["graph_command_id"]
                    or _canonical(continuation.get("followup_payload")) != row["followup_payload_json"]
                    or continuation.get("deadline_epoch") != float(row["deadline_epoch"])
                    or _canonical(value["cleanup_receipt"]) != row["cleanup_receipt_json"]
                    or value["trace"].get("job", {}).get("candidate_snapshot_id") != row["candidate_snapshot_id"]):
                raise WorkerQueueError("UNKNOWN disposition continuation evidence is corrupt")
            job = self.conn.execute(
                "SELECT * FROM worker_jobs WHERE job_id=?",
                (row["unknown_job_id"],),
            ).fetchone()
            current_events = self.events(row["unknown_job_id"])
            if (job is None or job["state"] != "UNKNOWN"
                    or job["campaign_id"] != row["campaign_id"]
                    or int(job["fence"]) != int(value["trace"]["job"]["fence"])
                    or job["request_hash"] != value["trace"]["job"].get("request_hash")
                    or job["action_id"] != value["trace"]["job"].get("action_id")
                    or current_events != value["trace"].get("events")
                    or self.conn.execute(
                        "SELECT 1 FROM worker_results WHERE job_id=?", (row["unknown_job_id"],),
                    ).fetchone() is not None):
                raise WorkerQueueError("UNKNOWN candidate disposition no longer matches its fenced job trace")
            current_job = self.conn.execute(
                "SELECT * FROM worker_jobs WHERE job_id=?", (row["unknown_job_id"],),
            ).fetchone()
            for reservation in self._reservation_rows(current_job):
                usage = self.conn.execute(
                    "SELECT * FROM budget_reservations WHERE reservation_id=?",
                    (reservation["reservation_id"],),
                ).fetchone()
                if (usage is None or usage["state"] != "UNKNOWN"
                        or usage["dispatch_state"] != "DISPATCHED"
                        or int(usage["fence"]) != int(job["fence"])):
                    raise WorkerQueueError("UNKNOWN disposition reservation state was changed")
                observed = {**reservation, **dict(usage)}
                expected = next((item for item in value["trace"].get("reservations", [])
                                 if item.get("reservation_id") == reservation["reservation_id"]), None)
                if expected != observed:
                    raise WorkerQueueError("UNKNOWN disposition reservation usage evidence changed")
            for related in value["trace"].get("related_jobs", []):
                related_id = related.get("job", {}).get("job_id")
                related_row = self.conn.execute(
                    "SELECT * FROM worker_jobs WHERE job_id=?", (related_id,),
                ).fetchone()
                if (related_row is None
                        or related_row["state"] not in {"COMPLETED", "CANCELLED"}
                        or related.get("events") != self.events(related_id)
                        or related["job"].get("state") != related_row["state"]
                        or related["job"].get("fence") != int(related_row["fence"])
                        or related["job"].get("request_hash") != related_row["request_hash"]
                        or related["job"].get("campaign_id") != related_row["campaign_id"]
                        or related["job"].get("action_id") != related_row["action_id"]):
                    raise WorkerQueueError("UNKNOWN repeatability sibling trace changed")
                has_result = self.conn.execute(
                    "SELECT 1 FROM worker_results WHERE job_id=?", (related_id,),
                ).fetchone() is not None
                if has_result != (related_row["state"] == "COMPLETED"):
                    raise WorkerQueueError("UNKNOWN repeatability sibling result state changed")
                for reservation in related.get("reservations", []):
                    usage = self.conn.execute(
                        "SELECT * FROM budget_reservations WHERE reservation_id=?",
                        (reservation.get("reservation_id"),),
                    ).fetchone()
                    if usage is None or {**{k: v for k, v in reservation.items()
                                            if k not in dict(usage).keys()}, **dict(usage)} != reservation:
                        raise WorkerQueueError("UNKNOWN repeatability sibling usage trace changed")
            if not value["cleanup_receipt"].get("status") == "VERIFIED_STOPPED":
                raise WorkerQueueError("UNKNOWN candidate disposition lacks verified cleanup")
        return value

    def events_after(self, cursor: int, *, limit: int = 200) -> list[dict[str, Any]]:
        """Read the authoritative event stream for replayable projections."""
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise WorkerQueueError("event cursor must be a nonnegative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise WorkerQueueError("event page size must be between 1 and 1000")
        rows = self.conn.execute(
            "SELECT * FROM worker_events WHERE event_id>? ORDER BY event_id LIMIT ?",
            (cursor, limit),
        ).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]

    def _owned_job(self, job_id: str, worker_id: str, fence: int, *,
                   state: str | None = None, states: set[str] | None = None,
                   now: float, campaign_id: str | None = None) -> sqlite3.Row:
        self._validate_job_id(job_id)
        if not isinstance(worker_id, str) or not _WORKER_ID.fullmatch(worker_id):
            raise WorkerQueueError("invalid worker_id")
        if isinstance(fence, bool) or not isinstance(fence, int) or fence < 0:
            raise WorkerQueueError("fence must be a nonnegative integer")
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise WorkerQueueError("now must be a finite timestamp")
        row = self.conn.execute("SELECT * FROM worker_jobs WHERE job_id=?", (job_id,)).fetchone()
        valid_states = states if states is not None else ({state} if state is not None else set())
        if (row is None or (campaign_id is not None and row["campaign_id"] != campaign_id)
                or row["state"] not in valid_states or row["lease_owner"] != worker_id
                or int(row["fence"]) != fence or row["lease_until"] is None
                or float(row["lease_until"]) <= now):
            raise WorkerQueueError("worker does not own a live lease at the current fence")
        return row

    def _mark_unknown(self, job: sqlite3.Row) -> None:
        try:
            for item in self._reservation_rows(job):
                self.ledger.settle_action(item["reservation_id"], actual=None, quality="unknown",
                                          receipt_digest=None, fence=int(job["fence"]))
        except BudgetLedgerError as exc:
            raise WorkerBudgetError(str(exc)) from exc

    def _release_reservations(self, job: sqlite3.Row, *, fence: int) -> None:
        for item in self._reservation_rows(job):
            self.ledger.release_action(item["reservation_id"], fence=fence,
                                       dispatch_proven_absent=True)

    def _reservation_rows(self, job: sqlite3.Row) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT resource,upper_bound,reservation_id FROM worker_job_reservations "
            "WHERE job_id=? AND fence=? ORDER BY resource",
            (job["job_id"], int(job["fence"])),
        ).fetchall()
        if rows:
            return [dict(row) for row in rows]
        # Jobs claimed by an older queue version have only the primary hold.
        if job["reservation_id"] is None:
            return []
        return [{"resource": job["resource"], "upper_bound": int(job["upper_bound"]),
                 "reservation_id": job["reservation_id"]}]

    def _resource_bounds(self, job_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT resource,upper_bound FROM worker_job_resource_bounds WHERE job_id=? ORDER BY resource",
            (job_id,),
        ).fetchall()
        if rows:
            return {row["resource"]: int(row["upper_bound"]) for row in rows}
        # Backward-compatible view for jobs persisted before vector support.
        row = self.conn.execute(
            "SELECT resource,upper_bound FROM worker_jobs WHERE job_id=?", (job_id,),
        ).fetchone()
        if row is None:
            raise WorkerQueueError("unknown job")
        return {row["resource"]: int(row["upper_bound"])}

    @staticmethod
    def _validate_resource_bounds(value: dict[str, int]) -> dict[str, int]:
        if not isinstance(value, dict) or not value:
            raise WorkerQueueError("resource_bounds must be a nonempty resource-to-positive-integer mapping")
        if any(not isinstance(resource, str) for resource in value):
            raise WorkerQueueError("resource_bounds keys must be resource names")
        normalized: dict[str, int] = {}
        for resource, amount in sorted(value.items()):
            if resource not in _RESOURCES:
                raise WorkerQueueError(f"unsupported resource: {resource}")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                raise WorkerQueueError("resource_bounds amounts must be positive integers")
            normalized[resource] = amount
        return normalized

    def _normalize_actual_usage(
        self, job: sqlite3.Row, *, actual_amount: int | None,
        actual_usage: dict[str, int | None] | None,
    ) -> dict[str, int | None]:
        bounds = self._resource_bounds(job["job_id"])
        if actual_usage is None:
            if set(bounds) != {job["resource"]}:
                raise WorkerQueueError("multi-resource jobs require actual_usage for every reserved resource")
            if actual_amount is None:
                raise WorkerQueueError("completed jobs require known actual usage")
            usage = {job["resource"]: actual_amount}
        else:
            if not isinstance(actual_usage, dict) or not actual_usage:
                raise WorkerQueueError("actual_usage must be a nonempty resource-to-nonnegative-integer mapping")
            if any(not isinstance(resource, str) for resource in actual_usage):
                raise WorkerQueueError("actual_usage keys must be resource names")
            usage: dict[str, int | None] = {}
            for resource, amount in sorted(actual_usage.items()):
                if resource not in _RESOURCES:
                    raise WorkerQueueError(f"unsupported resource: {resource}")
                if amount is None:
                    usage[resource] = None
                    continue
                if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                    raise WorkerQueueError("actual_usage amounts must be nonnegative integers")
                usage[resource] = amount
            if set(usage) != set(bounds):
                raise WorkerQueueError("actual_usage must include every reserved resource exactly once")
            if actual_amount is not None and usage[job["resource"]] != actual_amount:
                raise WorkerQueueError("actual_amount conflicts with the primary resource usage")
        return usage

    def _event(self, job_id: str, event_type: str, fence: int, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO worker_events(job_id,event_type,fence,payload_json,created_at) VALUES(?,?,?,?,?)",
            (job_id, event_type, fence, _canonical(payload), utc_now()),
        )

    def _job_view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {"job_id": row["job_id"], "campaign_id": row["campaign_id"],
                "action_id": row["action_id"], "resource": row["resource"],
                "upper_bound": int(row["upper_bound"]), "request_hash": row["request_hash"],
                "resource_bounds": self._resource_bounds(row["job_id"]),
                "request": json.loads(row["request_json"]), "state": row["state"],
                "fence": int(row["fence"]), "lease_owner": row["lease_owner"],
                "lease_until": row["lease_until"], "reservation_id": row["reservation_id"]}

    @staticmethod
    def _validate_job_id(job_id: str) -> None:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise WorkerQueueError("invalid job_id")

    @staticmethod
    def _validate_digest(value: str, label: str) -> None:
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise WorkerQueueError(f"{label} must be a lowercase SHA-256 digest")
