"""Explicit one-request, test-only transport interruption for BL-050 T2.

This module is deliberately outside the ordinary BananLoop CLI. It wraps the
production HTTPSConnection used by ChatGPTPlanOptimizer, sends one request to
the unchanged official endpoint, and closes the socket after ``request`` has
returned but before response reading begins. It never records headers, tokens,
or request contents. Live use requires both an explicit command-line approval
and an environment opt-in; do not use it before independent review.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import time
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from bananloop.contracts import RuntimePaths
from bananloop.budget_ledger import BudgetLedger
from bananloop.registry import CampaignRegistry
from bananloop.v2_optimization_cli import run_v2_optimize


class TransportFaultHarnessError(RuntimeError):
    """The controlled post-send interruption could not be proven safely."""


@dataclass(frozen=True)
class _T2AuthorityClaim:
    """In-process capability for the caller that atomically claimed a run root."""

    root: Path
    token: str


def _claim_t2_authority(root: Path) -> _T2AuthorityClaim:
    """Create a durable one-shot authority fence before any optimizer work."""
    try:
        root.mkdir(mode=0o700, parents=False, exist_ok=False)
    except FileExistsError:
        raise TransportFaultHarnessError("one-shot T2 authority already exists; refusing resume") from None
    token = secrets.token_hex(32)
    marker = root / ".t2-authority.json"
    payload = (json.dumps({"schema": "bananloop-t2-authority-v1", "token": token},
                          sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        # Leave the root as a durable fail-closed fence even if marker creation
        # is interrupted; callers must never infer that it is safe to retry.
        raise
    return _T2AuthorityClaim(root=root, token=token)


def _validate_t2_authority(root: Path, claim: _T2AuthorityClaim) -> None:
    marker = root / ".t2-authority.json"
    if claim.root != root or marker.is_symlink() or not marker.is_file():
        raise TransportFaultHarnessError("T2 authority claim does not match the evidence root")
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise TransportFaultHarnessError("durable T2 authority marker is unreadable") from None
    if payload != {"schema": "bananloop-t2-authority-v1", "token": claim.token}:
        raise TransportFaultHarnessError("durable T2 authority marker does not match this caller")


@dataclass
class PostSendFaultState:
    """In-memory counters; intentionally contains no request or credential data."""

    request_attempts: int = 0
    requests_sent: int = 0
    sockets_closed_before_response: int = 0
    redispatch_attempts_blocked: int = 0
    _lock: Lock = field(default_factory=Lock, repr=False)


def post_send_reset_transport_factory(
    state: PostSendFaultState, boundary_path: Path,
) -> Callable[..., http.client.HTTPSConnection]:
    """Return a real official-host HTTPS transport that faults once post-send.

    ``HTTPSConnection.request`` returns only after its send path has completed
    locally. The wrapper then closes the underlying socket without calling
    ``getresponse``. This establishes a post-local-send transport ambiguity; it
    does not claim that OpenAI received, accepted, or billed the request.
    """
    target = Path(boundary_path).absolute()
    if target.exists() or target.is_symlink():
        raise TransportFaultHarnessError("post-send evidence path must be new")
    parent = target.parent
    if parent.is_symlink() or not parent.is_dir() or parent.resolve() != parent:
        raise TransportFaultHarnessError("post-send evidence directory must be a real existing directory")

    def persist_boundary() -> None:
        event = {
            "schema": "bananloop-t2-post-send-boundary-v1",
            "event": "REQUEST_SEND_RETURNED_SOCKET_CLOSED_BEFORE_RESPONSE",
            "host": "api.openai.com",
            "method": "POST",
            "path": "/v1/responses",
            "request_attempt": 1,
            "request_send_returned": True,
            "response_read_started": False,
            "socket_closed": True,
            "observed_at_epoch": time.time(),
            "credentials_recorded": False,
            "request_contents_recorded": False,
        }
        encoded = (json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    class PostSendResetConnection(http.client.HTTPSConnection):
        def request(self, method: str, url: str, body: Any = None,
                    headers: Any = {}, *, encode_chunked: bool = False) -> None:
            if self.host != "api.openai.com" or method != "POST" or url != "/v1/responses":
                raise TransportFaultHarnessError("fault harness is pinned to one official Responses request")
            with state._lock:
                state.request_attempts += 1
                attempt = state.request_attempts
                if attempt != 1:
                    state.redispatch_attempts_blocked += 1
                    raise TransportFaultHarnessError("a second provider request was blocked before send")

            # Keep the production TLS implementation, host, headers, body,
            # certificate validation and endpoint. Do not inspect or copy them.
            super().request(method, url, body=body, headers=headers,
                            encode_chunked=encode_chunked)
            with state._lock:
                state.requests_sent += 1
            try:
                if self.sock is not None:
                    try:
                        self.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                self.close()
            finally:
                with state._lock:
                    state.sockets_closed_before_response += 1
                # Persist only after the send call returned and the socket was
                # closed. If persistence fails, the campaign still fails closed
                # as UNKNOWN, while the harness refuses to claim proof.
                persist_boundary()
            raise ConnectionResetError("test-only transport interruption after request send")

    def factory(host: str, *, timeout: float | None = None, **kwargs: Any) -> http.client.HTTPSConnection:
        if host != "api.openai.com":
            raise TransportFaultHarnessError("fault harness refuses non-official HTTPS hosts")
        return PostSendResetConnection(host, timeout=timeout, **kwargs)

    return factory


def _read_events(database: Path, event_type: str, *, role_id: str) -> list[dict[str, Any]]:
    uri = database.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as conn:
        rows = conn.execute(
            "SELECT payload_json FROM events WHERE event_type=? ORDER BY seq", (event_type,),
        ).fetchall()
    return [payload for (raw,) in rows
            if isinstance((payload := json.loads(raw)), dict)
            and payload.get("role_id") == role_id]


def run_t2_transport_interruption(
    args: Any, *, run_root: str | Path, seconds: int,
    _authority_claim: _T2AuthorityClaim | None = None,
) -> dict[str, Any]:
    """Run one bounded optimizer call after a receipt-backed Champion exists.

    The campaign and its Champion must already have been produced by the
    ordinary approved Exploration/Pivot/Optimization/evaluator flow. This
    helper never clones or rewrites campaign identity/evidence and refuses
    baseline-only or malformed state. ``run_root`` is a new evidence directory
    outside the checkout; campaign state must also be outside the checkout.
    """
    if os.environ.get("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT") != "I_APPROVE_ONE_REAL_REQUEST":
        raise TransportFaultHarnessError("explicit test-only live transport opt-in is missing")
    if os.environ.get("OPENAI_API_KEY"):
        raise TransportFaultHarnessError("T2 only permits the official subscription transport")
    if getattr(args, "approve_live_transport_fault", False) is not True:
        raise TransportFaultHarnessError("explicit live transport fault approval is missing")
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 300 <= seconds <= 600:
        raise TransportFaultHarnessError("T2 deadline must be between 300 and 600 seconds")
    deadline_epoch = getattr(args, "task_deadline_epoch", None)
    remaining = (deadline_epoch - time.time()
                 if isinstance(deadline_epoch, (int, float)) and not isinstance(deadline_epoch, bool)
                 else -1)
    if not 0 < remaining <= seconds:
        raise TransportFaultHarnessError("T2 requires the inherited live arm deadline; it is never reset")
    if (getattr(args, "approve_up_to_calls", None) != 1
            or getattr(args, "max_steps", None) != 1
            or getattr(args, "benchmark_time_only", False) is not True
            or getattr(args, "approve_time_only_unlimited_calls", False) is not True):
        raise TransportFaultHarnessError("T2 requires explicit one-request approval in the Time Only profile")

    repo = Path(args.repo).expanduser().resolve()
    state_dir = Path(args.state_dir).expanduser().absolute()
    if (not repo.is_dir() or repo.is_symlink() or state_dir.is_symlink()
            or state_dir.resolve() != state_dir):
        raise TransportFaultHarnessError("repository and state directory must be real local paths")
    if state_dir.resolve().is_relative_to(repo):
        raise TransportFaultHarnessError("campaign state must be outside the Git checkout")
    clean = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
        capture_output=True, check=False, text=True,
    )
    if clean.returncode or clean.stdout.strip():
        raise TransportFaultHarnessError("T2 requires a clean exact-HEAD checkout")
    source_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo,
        capture_output=True, check=True, text=True,
    ).stdout.strip()

    root = Path(run_root).expanduser().absolute()
    if (root.resolve().is_relative_to(repo) or root.is_symlink()
            or root.parent.is_symlink() or root.parent.resolve() != root.parent):
        raise TransportFaultHarnessError("T2 evidence root must be a new directory outside the checkout")
    if _authority_claim is None:
        if root.exists():
            raise TransportFaultHarnessError("T2 evidence root already exists")
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    else:
        if not root.is_dir():
            raise TransportFaultHarnessError("claimed T2 evidence root is missing")
        _validate_t2_authority(root, _authority_claim)
    boundary_path = root / "transport-boundary.json"
    state = PostSendFaultState()

    paths = RuntimePaths.for_repo(repo, state_dir)
    registry = CampaignRegistry(repo, paths=paths)
    try:
        campaign_root, resolved_id = registry.resolve_readonly(args.campaign_id)
    except Exception as exc:
        raise TransportFaultHarnessError("isolated T2 campaign identity cannot be resolved") from exc
    if resolved_id != args.campaign_id:
        raise TransportFaultHarnessError("isolated T2 campaign identity does not match the request")
    if not campaign_root.resolve().is_relative_to(state_dir.resolve()):
        raise TransportFaultHarnessError("campaign is not inside the isolated state directory")
    database = campaign_root / "campaign.sqlite3"
    if database.is_symlink() or not database.is_file():
        raise TransportFaultHarnessError("isolated T2 campaign database is missing or unsafe")

    from benchmarks.autonomous_v01.champion_recovery import resolve_champion
    from bananloop.contracts import parse_campaign_spec_document

    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as conn:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise TransportFaultHarnessError("campaign database integrity check failed")
        identity = conn.execute(
            "SELECT campaign_id FROM graph_campaign_identity WHERE id=1",
        ).fetchone()
        campaign_spec_row = conn.execute(
            "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
        ).fetchone()
        if identity is None or identity[0] != args.campaign_id or campaign_spec_row is None:
            raise TransportFaultHarnessError("campaign identity or frozen spec is missing")
        spec = parse_campaign_spec_document(campaign_spec_row[0])
        if spec.approved_hash() != campaign_spec_row[1]:
            raise TransportFaultHarnessError("campaign spec hash does not match its stored identity")
        if not getattr(spec, "parent", None):
            raise TransportFaultHarnessError("T2 requires a fresh ordinary parent/Optimization child pair")
        if (not getattr(spec, "time_only", False)
                or getattr(getattr(spec, "autonomy", None), "mode", None) != "FULL_AUTO"
                or getattr(spec, "max_candidate_iterations", 1) is not None):
            raise TransportFaultHarnessError("T2 requires the approved unbounded Time Only child contract")
        proposal_row = conn.execute(
            "SELECT p.proposal_json FROM evaluator_protocol_proposals p "
            "JOIN evaluator_verifier_receipts v ON v.proposal_digest=p.proposal_digest "
            "WHERE v.approval_digest=? AND v.decision='APPROVE' AND v.campaign_id=?",
            (spec.evaluation.approval_digest, args.campaign_id),
        ).fetchone()
        if proposal_row is None:
            raise TransportFaultHarnessError("campaign lacks its approved protocol proposal")
        proposal = json.loads(proposal_row[0])
        protocol_tiers = proposal.get("protocol", {}).get("tiers")
        if (not isinstance(protocol_tiers, list) or not protocol_tiers
                or any(not isinstance(tier, dict) or tier.get("tier") != "dev"
                       for tier in protocol_tiers)
                or getattr(spec, "benchmark_integration_tier", None) != "dev"):
            raise TransportFaultHarnessError("T2 requires an approved public DEV-only protocol")
    if getattr(spec, "source_repo", None) != str(repo):
        raise TransportFaultHarnessError("campaign source repository is not this exact checkout")
    if getattr(spec, "base_commit", None) != source_sha:
        raise TransportFaultHarnessError("campaign source snapshot does not match this exact committed HEAD")
    with sqlite3.connect(registry.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as conn:
        indexed = conn.execute(
            "SELECT campaign_id,state_path,origin,created_at FROM campaign_index ORDER BY created_at",
        ).fetchall()
    expected_ids = {args.campaign_id, spec.parent.parent_campaign_id}
    indexed_ids = {row[0] for row in indexed}
    if (len(indexed) != 2 or indexed_ids != expected_ids
            or any(row[2] != "managed" for row in indexed)):
        raise TransportFaultHarnessError("isolated T2 state must contain only its fresh parent/child campaigns")
    arm_started_at = deadline_epoch - seconds
    indexed_by_id = {row[0]: row for row in indexed}
    parent_id = spec.parent.parent_campaign_id
    if parent_id not in indexed_by_id or args.campaign_id not in indexed_by_id:
        raise TransportFaultHarnessError("isolated T2 parent/child campaign identities are incomplete")
    parent_row = indexed_by_id[parent_id]
    child_row = indexed_by_id[args.campaign_id]
    try:
        parent_root = registry._validate_state_path(parent_row[1], parent_row[2])
        child_root = registry._validate_state_path(child_row[1], child_row[2])
        parent_spec_json, parent_spec_hash = _campaign_spec(parent_root / "campaign.sqlite3")
        child_spec_json, child_spec_hash = _campaign_spec(child_root / "campaign.sqlite3")
        parent_spec = parse_campaign_spec_document(parent_spec_json)
        child_frozen_spec = parse_campaign_spec_document(child_spec_json)
    except Exception as exc:
        raise TransportFaultHarnessError("isolated T2 parent/child frozen specs cannot be verified") from exc
    if (parent_spec_hash != spec.parent.parent_spec_hash
            or parent_spec.approved_hash() != parent_spec_hash
            or child_spec_hash != campaign_spec_row[1]
            or child_frozen_spec.approved_hash() != child_spec_hash
            or child_frozen_spec.parent.parent_campaign_id != parent_id
            or child_frozen_spec.parent.parent_spec_hash != parent_spec_hash
            or child_frozen_spec.parent.protocol_handoff_digest != spec.parent.protocol_handoff_digest):
        raise TransportFaultHarnessError("child lineage does not match the frozen parent/child specs")

    _verify_campaign_deadline(
        child_root, parent_root, child_id=args.campaign_id, parent_id=parent_id,
        child_spec_hash=child_spec_hash, parent_spec_hash=parent_spec_hash,
        handoff_digest=spec.parent.protocol_handoff_digest,
        seconds=seconds, deadline_epoch=deadline_epoch,
    )

    for row in indexed:
        try:
            created_at = datetime.fromisoformat(row[3].replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            raise TransportFaultHarnessError("isolated campaign creation timestamp is invalid") from None
        if not arm_started_at <= created_at <= time.time():
            raise TransportFaultHarnessError("campaign is not fresh within this inherited 300–600s arm")
        try:
            indexed_root = registry._validate_state_path(row[1], row[2])
        except Exception as exc:
            raise TransportFaultHarnessError("indexed campaign state path is unsafe") from exc
    initial_snapshot, champion_status = resolve_champion(campaign_root, args.campaign_id)
    if champion_status != "CHAMPION_RECOVERED":
        raise TransportFaultHarnessError("T2 requires a receipt-backed promoted Champion, not baseline fallback")
    if subprocess.run(
            ["git", "cat-file", "-e", f"{initial_snapshot}^{{commit}}"], cwd=repo,
            capture_output=True, check=False).returncode:
        raise TransportFaultHarnessError("receipt-backed Champion Git snapshot is unavailable")

    dispatch_before = len(_read_events(database, "V2_PROVIDER_DISPATCH_ADMITTED", role_id="optimizer"))
    invocation_before = len(_read_events(database, "V2_LOCAL_HTTP_REQUEST_INVOKED", role_id="optimizer"))
    receipt_before = len(_read_events(database, "V2_PROVIDER_CALL", role_id="optimizer"))
    evaluator_jobs_before = _count_open_evaluator_jobs(registry.path, args.campaign_id)
    if evaluator_jobs_before:
        raise TransportFaultHarnessError("T2 requires no pre-existing open evaluator jobs")
    optimizer_jobs_before = _count_jobs(registry.path, args.campaign_id, "agent_calls")
    unknown_jobs_before = _unknown_optimizer_job_ids(registry.path, args.campaign_id)
    ledger_before = BudgetLedger(registry.path)
    try:
        usage_before = ledger_before.snapshot(args.campaign_id).get("agent_calls", {})
    finally:
        ledger_before.close()
    if usage_before.get("reserved", 0) != 0:
        raise TransportFaultHarnessError("T2 requires no pre-existing reserved model-call usage")

    result = run_v2_optimize(
        args,
        optimizer_transport_factory=post_send_reset_transport_factory(state, boundary_path),
    )

    final_snapshot, final_champion_status = resolve_champion(campaign_root, args.campaign_id)
    dispatch_after = len(_read_events(database, "V2_PROVIDER_DISPATCH_ADMITTED", role_id="optimizer"))
    invocation_after = len(_read_events(database, "V2_LOCAL_HTTP_REQUEST_INVOKED", role_id="optimizer"))
    receipt_after = len(_read_events(database, "V2_PROVIDER_CALL", role_id="optimizer"))
    evaluator_jobs_after = _count_open_evaluator_jobs(registry.path, args.campaign_id)
    optimizer_jobs_after = _count_jobs(registry.path, args.campaign_id, "agent_calls")
    budget = BudgetLedger(registry.path)
    try:
        usage_snapshot = budget.snapshot(args.campaign_id)
    finally:
        budget.close()
    agent_usage = usage_snapshot.get("agent_calls", {})
    unknown_job_ids_after = _unknown_optimizer_job_ids(registry.path, args.campaign_id)
    new_unknown_jobs = unknown_job_ids_after - unknown_jobs_before
    unknown_job = _unknown_optimizer_job(registry.path, args.campaign_id, new_unknown_jobs)
    event = json.loads(boundary_path.read_text(encoding="utf-8")) if boundary_path.is_file() else None
    history = result.get("request_history", {}).get("optimizer", [])
    acceptance = {
        "one_transport_attempt": state.request_attempts == 1,
        "one_request_send": state.requests_sent == 1,
        "socket_closed_before_response": state.sockets_closed_before_response == 1,
        "no_redispatch_attempt": state.redispatch_attempts_blocked == 0,
        "one_durable_admission": dispatch_after - dispatch_before == 1,
        "one_durable_http_invocation": invocation_after - invocation_before == 1,
        "one_durable_terminal_receipt": receipt_after - receipt_before == 1,
        "durable_unknown_usage": result.get("usage") == "UNKNOWN"
        and result.get("usage_summary", {}).get("unknown_usage_requests") == 1,
        "single_failed_dispatched_request": len(history) == 1
        and history[0].get("dispatched") is True
        and history[0].get("status") == "FAILED"
        and history[0].get("usage") == "UNKNOWN",
        "no_automatic_replay": result.get("automatic_replay") is False
        and result.get("provider_call_attempts") == 1,
        "one_durable_unknown_optimizer_job": optimizer_jobs_after - optimizer_jobs_before == 1
        and len(new_unknown_jobs) == 1 and unknown_job is not None,
        "unknown_accounting_retained": agent_usage.get("unknown", 0) - usage_before.get("unknown", 0) == 1
        and agent_usage.get("reserved", 0) == 0,
        "champion_unchanged": final_snapshot == initial_snapshot
        and final_champion_status == "CHAMPION_RECOVERED",
        "no_evaluator_dispatch": evaluator_jobs_after == evaluator_jobs_before,
        "post_send_boundary_artifact": isinstance(event, dict)
        and event.get("request_send_returned") is True
        and event.get("socket_closed") is True
        and event.get("response_read_started") is False,
    }
    report = {
        "schema": "bananloop-t2-live-transport-report-v1",
        "status": "PASS" if all(acceptance.values()) else "NOT_PROVEN",
        "source_sha": source_sha,
        "task_deadline_epoch": deadline_epoch,
        "task_deadline_remaining_seconds": max(0, round(deadline_epoch - time.time(), 3)),
        "campaign_id": args.campaign_id,
        "champion_snapshot_before": initial_snapshot,
        "champion_snapshot_after": final_snapshot,
        "provider_request_counts": {
            "transport_attempts": state.request_attempts,
            "requests_sent": state.requests_sent,
            "redispatch_attempts_blocked": state.redispatch_attempts_blocked,
            "dispatch_admissions_delta": dispatch_after - dispatch_before,
            "http_invocations_delta": invocation_after - invocation_before,
            "provider_receipts_delta": receipt_after - receipt_before,
        },
        "model_usage": result.get("usage", "UNKNOWN"),
        "accounting": {"agent_calls": agent_usage, "unknown_optimizer_job": unknown_job},
        "optimization_status": result.get("status"),
        "evaluator_job_delta": evaluator_jobs_after - evaluator_jobs_before,
        "acceptance": acceptance,
        "automatic_replay": result.get("automatic_replay"),
        "cleanup": "NO_DOCKER_RESOURCES_CREATED_BY_T2_HARNESS",
        "transport_boundary_artifact": str(boundary_path) if event else None,
        "report_path": str(root / "t2-report.json"),
    }
    _write_private_report(Path(report["report_path"]), report)
    if not all(acceptance.values()):
        raise TransportFaultHarnessError("T2 acceptance is NOT_PROVEN; inspect the redacted report")
    return report


def run_t2_campaign_handoff(
    args: Any, *, run_root: str | Path, optimizer_kwargs: dict[str, Any] | None = None,
    cancelled: Callable[[], bool] | None = None,
    optimizer_runner: Callable[..., dict[str, Any]] | None = None,
    transport_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run ordinary Optimization to a verified promotion, then one T2 call.

    The opt-in promotion checkpoint returns control before the runtime selects
    or dispatches another campaign step. Only the exact durable handoff status
    permits the transport harness to run. The new evidence directory is also a
    one-shot resume fence: if it already exists, neither optimizer nor provider
    transport is invoked again.
    """
    if os.environ.get("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT") != "I_APPROVE_ONE_REAL_REQUEST":
        raise TransportFaultHarnessError("explicit test-only live transport opt-in is missing")
    if os.environ.get("OPENAI_API_KEY"):
        raise TransportFaultHarnessError("T2 only permits the official subscription transport")
    if getattr(args, "approve_live_transport_fault", False) is not True:
        raise TransportFaultHarnessError("explicit live transport fault approval is missing")
    root = Path(run_root).expanduser().absolute()
    repo = Path(args.repo).expanduser().resolve()
    if (root.parent.is_symlink() or not root.parent.is_dir()
            or root.parent.resolve() != root.parent or root.resolve().is_relative_to(repo)):
        raise TransportFaultHarnessError("T2 handoff evidence parent is unsafe or inside the checkout")
    try:
        authority_claim = _claim_t2_authority(root)
    except TransportFaultHarnessError:
        return {"status": "T2_RESUME_BLOCKED", "reason": "one-shot evidence root already exists"}
    optimizer_runner = optimizer_runner or run_v2_optimize
    transport_runner = transport_runner or run_t2_transport_interruption
    options = argparse.Namespace(**vars(args))
    outcome = optimizer_runner(
        options, test_only_t2_promotion_handoff=True, **(optimizer_kwargs or {}),
    )
    if not isinstance(outcome, dict):
        raise TransportFaultHarnessError("ordinary Optimization returned no structured handoff")
    if outcome.get("status") != "T2_PROMOTION_HANDOFF":
        return {
            "status": "T2_NOT_REACHED", "optimization_status": outcome.get("status"),
            "provider_call_attempts": outcome.get("provider_call_attempts"),
            "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
            "automatic_replay": outcome.get("automatic_replay", False),
        }
    checkpoint = outcome.get("t2_promotion_handoff")
    if (not isinstance(checkpoint, dict)
            or checkpoint.get("campaign_id") != getattr(args, "campaign_id", None)
            or not isinstance(checkpoint.get("snapshot_id"), str)
            or type(checkpoint.get("revision")) is not int
            or checkpoint.get("revision", 0) < 1
            or not isinstance(checkpoint.get("integration_receipt_digest"), str)):
        raise TransportFaultHarnessError("durable Champion handoff is malformed")
    if cancelled is not None and cancelled():
        return {"status": "T2_HANDOFF_CANCELLED", "promotion_handoff": checkpoint,
                "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
                "provider_call_attempts": outcome.get("provider_call_attempts"),
                "automatic_replay": False}

    deadline_epoch = getattr(args, "task_deadline_epoch", None)
    if (isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float))
            or deadline_epoch <= time.time()):
        return {"status": "T2_HANDOFF_DEADLINE_EXPIRED", "promotion_handoff": checkpoint,
                "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
                "provider_call_attempts": outcome.get("provider_call_attempts"),
                "automatic_replay": False}
    campaign_root = Path(args.state_dir).expanduser().absolute() / "campaigns" / args.campaign_id
    deadline_record_path = campaign_root / "campaign-run-deadline.json"
    try:
        deadline_record = json.loads(deadline_record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "T2_HANDOFF_DEADLINE_UNVERIFIED",
                "promotion_handoff": checkpoint,
                "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
                "provider_call_attempts": outcome.get("provider_call_attempts"),
                "automatic_replay": False}
    seconds = deadline_record.get("time_limit_seconds")
    if (deadline_record.get("campaign_id") != args.campaign_id
            or deadline_record.get("deadline_epoch") != deadline_epoch
            or type(seconds) is not int or not 300 <= seconds <= 600):
        return {"status": "T2_HANDOFF_DEADLINE_UNVERIFIED",
                "promotion_handoff": checkpoint,
                "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
                "provider_call_attempts": outcome.get("provider_call_attempts"),
                "automatic_replay": False}

    fault_args = argparse.Namespace(**vars(args))
    fault_args.approve_up_to_calls = 1
    fault_args.max_steps = 1
    fault_args.benchmark_time_only = True
    fault_args.approve_time_only_unlimited_calls = True
    fault_args.task_deadline_epoch = deadline_epoch
    fault_args.approve_live_transport_fault = True
    try:
        report = transport_runner(
            fault_args, run_root=root, seconds=seconds,
            _authority_claim=authority_claim,
        )
    except TransportFaultHarnessError as exc:
        return {"status": "T2_NOT_PROVEN", "failure_type": type(exc).__name__,
                "promotion_handoff": checkpoint,
                "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
                "provider_call_attempts": outcome.get("provider_call_attempts"),
                "automatic_replay": False,
                **({"transport_report_path": str(root / "t2-report.json")}
                   if (root / "t2-report.json").is_file() else {})}
    except Exception as exc:
        return {"status": "T2_NOT_PROVEN", "failure_type": type(exc).__name__,
                "promotion_handoff": checkpoint,
                "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
                "provider_call_attempts": outcome.get("provider_call_attempts"),
                "automatic_replay": False,
                **({"transport_report_path": str(root / "t2-report.json")}
                   if (root / "t2-report.json").is_file() else {})}
    transport_attempts = report.get("provider_request_counts", {}).get("transport_attempts", 0)
    return {
        "status": "T2_TRANSPORT_INTERRUPTED"
        if report.get("status") == "PASS" else "T2_NOT_PROVEN",
        "promotion_handoff": checkpoint,
        "provider_call_attempts": outcome.get("provider_call_attempts", 0) + transport_attempts,
        "campaign_provider_call_attempts": outcome.get("provider_call_attempts"),
        "automatic_replay": False,
        "optimization_provider_call_attempts": outcome.get("provider_call_attempts"),
        "transport_report_path": report.get("report_path"),
        "transport_report": report,
    }


def _count_open_evaluator_jobs(registry_db: Path, campaign_id: str) -> int:
    if not registry_db.is_file() or registry_db.is_symlink():
        raise TransportFaultHarnessError("campaign registry database is missing or unsafe")
    uri = registry_db.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM worker_jobs WHERE campaign_id=? "
            "AND resource='evaluator_calls' AND state IN ('READY','LEASED','DISPATCHED','UNKNOWN')",
            (campaign_id,),
        ).fetchone()
    return int(row[0])


def _campaign_spec(campaign_db: Path) -> tuple[str, str]:
    uri = campaign_db.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as conn:
        row = conn.execute(
            "SELECT spec_json,spec_hash FROM campaigns WHERE id=1",
        ).fetchone()
    if row is None:
        raise TransportFaultHarnessError("campaign spec is missing from the isolated registry")
    return str(row[0]), str(row[1])


def _verify_campaign_deadline(child_root: Path, parent_root: Path, *, child_id: str,
                              parent_id: str, child_spec_hash: str, parent_spec_hash: str,
                              handoff_digest: str, seconds: int, deadline_epoch: float) -> None:
    """Verify the durable arm deadline, following immutable child lineage if needed."""
    from bananloop.evaluator_verification import _digest

    started_epoch = deadline_epoch - seconds

    def valid_record(path: Path, campaign_id: str, spec_hash: str) -> bool:
        if path.is_symlink() or not path.is_file():
            return False
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            return (isinstance(record, dict)
                    and record.get("schema") == "bananloop-campaign-deadline-v1"
                    and record.get("campaign_id") == campaign_id
                    and record.get("spec_hash") == spec_hash
                    and type(record.get("time_limit_seconds")) is int
                    and record.get("time_limit_seconds") == seconds
                    and record.get("deadline_epoch") == deadline_epoch
                    and record.get("started_epoch") == started_epoch)
        except (OSError, ValueError, TypeError):
            return False

    if deadline_epoch <= time.time():
        raise TransportFaultHarnessError("inherited campaign deadline has expired")
    if not valid_record(parent_root / "campaign-run-deadline.json", parent_id, parent_spec_hash):
        raise TransportFaultHarnessError("parent campaign deadline is not the unchanged inherited arm deadline")
    child_path = child_root / "campaign-run-deadline.json"
    if child_path.exists() or child_path.is_symlink():
        if not valid_record(child_path, child_id, child_spec_hash):
            raise TransportFaultHarnessError("child campaign deadline does not match the inherited arm deadline")
        return

    try:
        with sqlite3.connect((child_root / "campaign.sqlite3").resolve().as_uri() + "?mode=ro",
                             uri=True, timeout=5) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM evaluator_protocol_handoffs WHERE handoff_digest=? "
                "AND child_campaign_id=? AND parent_campaign_id=?",
                (handoff_digest, child_id, parent_id),
            ).fetchall()
        if len(rows) != 1:
            raise ValueError("missing or duplicate handoff")
        row = rows[0]
        payload = json.loads(row["payload_json"])
        if (not isinstance(payload, dict) or _digest(payload) != handoff_digest
                or row["handoff_digest"] != handoff_digest
                or row["child_spec_hash"] != child_spec_hash
                or row["parent_spec_hash"] != parent_spec_hash
                or payload.get("parent_campaign_id") != parent_id
                or payload.get("parent_spec_hash") != parent_spec_hash):
            raise ValueError("handoff binding mismatch")
    except Exception as exc:
        raise TransportFaultHarnessError("child deadline inheritance lacks its immutable protocol handoff") from exc


def _count_jobs(registry_db: Path, campaign_id: str, resource: str) -> int:
    uri = registry_db.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM worker_jobs WHERE campaign_id=? AND resource=?",
            (campaign_id, resource),
        ).fetchone()
    return int(row[0])


def _unknown_optimizer_job_ids(registry_db: Path, campaign_id: str) -> set[str]:
    uri = registry_db.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as conn:
        row = conn.execute(
            "SELECT job_id FROM worker_jobs WHERE campaign_id=? AND resource='agent_calls' "
            "AND state='UNKNOWN' AND action_id LIKE 'optimization:%'",
            (campaign_id,),
        ).fetchall()
    return {str(row[0]) for row in row}


def _unknown_optimizer_job(registry_db: Path, campaign_id: str,
                           job_ids: set[str]) -> dict[str, Any] | None:
    if len(job_ids) != 1:
        return None
    uri = registry_db.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT job_id,state,action_id,resource,upper_bound FROM worker_jobs "
            "WHERE campaign_id=? AND job_id=? AND state='UNKNOWN'",
            (campaign_id, next(iter(job_ids))),
        ).fetchone()
    return dict(row) if row is not None else None


def _write_private_report(path: Path, report: dict[str, Any]) -> None:
    encoded = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--role-registry", required=True)
    parser.add_argument("--visible-path", action="append", required=True)
    parser.add_argument("--write-path", action="append", required=True)
    parser.add_argument("--run-root", required=True)
    parser.add_argument("--seconds", type=int, choices=range(300, 601), required=True,
                        help="original inherited 300–600 second campaign arm ceiling")
    parser.add_argument("--deadline-epoch", type=float, required=True,
                        help="absolute deadline persisted by the parent campaign; it is never reset")
    parser.add_argument("--timeout-seconds", type=int, default=120)
    parser.add_argument("--approve-live-transport-fault", action="store_true",
                        help="authorize at most one real optimizer HTTP request")
    options = parser.parse_args()
    options.approve_up_to_calls = 1
    options.max_steps = 1
    options.benchmark_time_only = True
    options.approve_time_only_unlimited_calls = True
    options.task_deadline_epoch = options.deadline_epoch
    try:
        result = run_t2_transport_interruption(options, run_root=options.run_root,
                                               seconds=options.seconds)
    except TransportFaultHarnessError as exc:
        parser.exit(2, f"T2 blocked: {exc}\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
