"""Pinned, capability-gated v2 candidate creation for Optimization nodes.

The optimizer can propose bounded file contents only. Core writes those files
through ToolGateway, commits the candidate in a private snapshot repository,
and publishes the commit into the research graph after the durable queue result
has been verified. Evaluator execution remains a separate Core-owned lane.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import fnmatch
import sqlite3
import shutil
import subprocess
import tarfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .budget_ledger import BudgetLedger
from .capabilities import (
    BubblewrapBackend, CapabilityAuthority, CapabilityDenied, CapabilityGrantV1,
    LocalBackend, PermissionEngine, SandboxUnavailable, ToolGateway,
)
from .chatgpt_responses import CompletedInvalidModelResponse
from .contracts import OptimizationCampaignSpecV2, RuntimePaths, utc_now
from .evaluator_verification import EvaluatorProtocolAuthority
from .graph_store import AddEdge, AddNode, GraphStoreError, MutateGraph, TransitionNodeStatus
from .optimization_lifecycle import OptimizationAttemptCoordinator, OptimizationLifecycleError
from .process import ProcessError, run_process
from .roles import (
    PinnedRoleExecutorV1, RoleContextSourceV1, RoleContractError,
    RoleRegistryV1, TeamFactoryV1, TeamManifestAuthority, TeamRequestV1,
    build_role_context,
)
from .scheduler import HybridScheduler, SchedulerPlan
from .trusted_evaluator import EvaluatorDeadlineAdmissionClosed
from .worker_queue import (
    DurableWorkerQueue, WorkerAdmissionDeadlineError, WorkerBudgetError, WorkerQueueError,
)


class V2OptimizationError(RuntimeError):
    """A v2 candidate cannot safely be proposed, executed, or published."""


class CompletedInvalidOptimizerResponse(V2OptimizationError):
    """A conclusively completed invalid JSON response with a terminal job."""

    def __init__(self, job_id: str, node_id: str):
        super().__init__("optimizer completed with invalid JSON; original job is terminal")
        self.job_id = job_id
        self.node_id = node_id


class CampaignGenerationChanged(V2OptimizationError):
    """The durable campaign control generation changed during this invocation."""


@contextmanager
def _campaign_generation_guard(conn: sqlite3.Connection, campaign_id: str,
                               expected_revision: int, queue: DurableWorkerQueue):
    """Hold the durable PAUSE/STOP authority while projecting a graph transition."""
    main_path = conn.execute("PRAGMA database_list").fetchone()[2]
    queue_path = Path(queue.path).resolve()
    attached = Path(main_path).resolve() != queue_path
    if attached:
        conn.execute("ATTACH DATABASE ? AS campaign_control_db", (str(queue_path),))
    try:
        conn.execute("BEGIN IMMEDIATE")
        table = "campaign_control_db.worker_campaign_controls" if attached else "worker_campaign_controls"
        row = conn.execute(
            f"SELECT state,revision FROM {table} WHERE campaign_id=?", (campaign_id,),
        ).fetchone()
        state = row["state"] if row is not None else "RUNNING"
        revision = int(row["revision"]) if row is not None else 0
        if state != "RUNNING" or revision != expected_revision:
            raise CampaignGenerationChanged("campaign run generation was fenced before graph projection")
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if attached:
            conn.execute("DETACH DATABASE campaign_control_db")


def _require_campaign_generation(queue: DurableWorkerQueue, campaign_id: str,
                                 expected_revision: int | None) -> None:
    if expected_revision is None:
        return
    control = queue.campaign_control(campaign_id)
    if control["state"] != "RUNNING" or int(control["revision"]) != expected_revision:
        raise CampaignGenerationChanged("campaign run generation was fenced by operator control")


def _candidate_node_id(parent_node_id: str, job_id: str) -> str:
    """Build a stable candidate node ID within the graph's 200 character cap."""
    suffix = f"-candidate-{job_id.removeprefix('opt-')[:12]}"
    return f"{parent_node_id[:200 - len(suffix)]}{suffix}"


def _optimizer_role_allocation(manifest: Any, member: Any) -> dict[str, Any]:
    """Map nullable Time Only role quotas onto the queue's zero=unlimited sentinel."""
    calls = member.role.calls_per_instance
    tokens = member.role.tokens_per_instance
    return {
        "manifest_digest": manifest.manifest_digest,
        "role_instance_id": member.instance_id,
        "role_id": "optimizer",
        "calls_limit": calls or 0,
        "tokens_limit": tokens or 0,
        # Role bindings encode an unlimited per-call ceiling as None; the
        # queue's immutable allocation uses 1 as its no-additional-cap marker.
        "token_upper_bound": max(1, tokens // calls) if tokens is not None and calls is not None else 1,
    }


def _iteration_schedule_command_id(candidate_node_id: str, receipt_digest: str) -> str:
    """Build a compact, deterministic mutation key from the full schedule identity."""
    identity = hashlib.sha256(
        f"{candidate_node_id}\0{receipt_digest}".encode("utf-8")
    ).hexdigest()
    return f"schedule-optimization-iteration:{identity}"


def _settle_completed_invalid_optimizer_response(
    queue: DurableWorkerQueue, *, job_id: str, worker_id: str,
    lease: dict[str, Any], node_id: str, error: CompletedInvalidModelResponse,
) -> dict[str, Any]:
    """Persist a known terminal response as a failed, charged, non-replayable job."""
    usage = error.usage
    total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    if (isinstance(total_tokens, bool) or not isinstance(total_tokens, int)
            or total_tokens < 0 or not isinstance(error.response_sha256, str)
            or len(error.response_sha256) != 64):
        raise V2OptimizationError("completed provider response lacks complete settlement evidence")
    actual_usage: dict[str, int] = {}
    for resource in lease["resource_bounds"]:
        if resource in {"agent_calls", "experiments", "attempts"}:
            actual_usage[resource] = 1
        elif resource == "model_tokens":
            actual_usage[resource] = total_tokens
        else:
            raise V2OptimizationError(
                f"completed provider response has unsupported usage resource {resource!r}"
            )
    failed_result = {
        "schema": "v2-optimization-failure-v1",
        "node_id": node_id,
        "status": "COMPLETED_INVALID_MODEL_RESPONSE",
        "failure_type": type(error).__name__,
        "message": str(error)[:300],
        "provider_request_id": error.request_id,
        "provider_response_sha256": error.response_sha256,
        "usage": usage,
    }
    output_digest = _sha256(_canonical(failed_result).encode())
    receipt_digest = _sha256(_canonical({
        "job_id": job_id, "fence": int(lease["fence"]),
        "request_hash": lease["request_hash"],
        "provider_request_id": error.request_id,
        "provider_response_sha256": error.response_sha256,
        "output_digest": output_digest,
    }).encode())
    return queue.complete(
        job_id, worker_id, int(lease["fence"]), output_digest=output_digest,
        receipt_digest=receipt_digest,
        actual_amount=actual_usage[queue.get_job(job_id)["resource"]],
        actual_usage=actual_usage, result_payload=failed_result,
    )


def _format_report_metric(metric: dict[str, Any] | None) -> str:
    if not isinstance(metric, dict) or metric.get("value") is None:
        return "UNKNOWN"
    value = metric["value"]
    unit = metric.get("unit")
    return f"{value} {unit}" if unit else str(value)


def _validate_optimizer_paths(spec: Any, paths: tuple[str, ...],
                              writes: tuple[str, ...]) -> None:
    """Keep read visibility governed by the read policy and edits by write scope."""
    policy = spec.autonomy.capability_policy
    scope = getattr(spec.autonomy, "scope", None)
    for path in paths:
        if not any(fnmatch.fnmatchcase(path, pattern) for pattern in policy.read_paths):
            raise V2OptimizationError("source visibility exceeds the campaign read policy")
    for path in writes:
        if not any(fnmatch.fnmatchcase(path, pattern) for pattern in policy.write_paths):
            raise V2OptimizationError("candidate writes exceed the campaign write policy")
        if scope is not None and not any(
            path == prefix or path.startswith(prefix.rstrip("/") + "/")
            for prefix in scope.allowed_paths
        ):
            raise V2OptimizationError("candidate writes exceed the approved autonomy scope")


def _provider_call_summaries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    calls = []
    for row in conn.execute(
        "SELECT payload_json FROM events WHERE event_type='V2_PROVIDER_CALL' ORDER BY seq"
    ):
        receipt = json.loads(row[0])
        raw_usage = receipt.get("usage")
        usage = ({key: raw_usage.get(key) for key in
                  ("input_tokens", "output_tokens", "total_tokens")}
                 if isinstance(raw_usage, dict) else "UNKNOWN")
        calls.append({
            "role_id": receipt.get("role_id"),
            "request_id": receipt.get("request_id"),
            "status": receipt.get("status", "UNKNOWN"),
            "dispatched": receipt.get("dispatched") is True,
            "usage": usage,
        })
    return calls


def _render_final_report_markdown(report: dict[str, Any]) -> str:
    """Render a public, owner-readable campaign summary beside the JSON report."""
    optimization = report.get("optimization_report", report)
    comparison = optimization.get("baseline_candidate_delta", {})
    comparison_label = "DEV" if comparison.get("tier") == "dev" else "Validation"
    lines = [
        f"# BananLoop campaign {report.get('campaign_id', optimization.get('campaign_id', 'unknown'))}",
        "",
        f"- Status: `{report.get('status', optimization.get('status', 'UNKNOWN'))}`",
        f"- Goal: {optimization.get('goal', 'Not recorded.')}",
        "",
        f"## {comparison_label} baseline / candidate / delta",
        "",
    ]
    rows = comparison.get("comparison_table", []) if isinstance(comparison, dict) else []
    if comparison.get("status") == "VERIFIED" and rows:
        lines.extend([
            "| Tier | Metric | Baseline | Candidate | Delta | Directional improvement |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ])
        for row in rows:
            baseline = row.get("baseline")
            candidate = row.get("candidate")
            delta = row.get("delta")
            directional = row.get("directional_improvement")
            lines.append(
                f"| {row.get('tier', 'VALIDATION')} | {row.get('metric_id', 'unknown')} "
                f"| {baseline} | {candidate} | {delta:+} | {directional:+} |"
            )
    else:
        lines.append(
            f"Comparison `{comparison.get('status', 'INCOMPLETE')}`: "
            f"{comparison.get('reason', 'comparison receipts are unavailable.')}"
        )
    holdout = optimization.get("holdout")
    if isinstance(holdout, dict):
        lines.extend([
            "", "## Trusted HOLDOUT", "",
            f"- Status: `{holdout.get('status', 'UNKNOWN')}`",
            f"- Metric: {_format_report_metric(holdout.get('metric'))}",
            f"- Cases: {holdout.get('case_count', 'UNKNOWN')}",
            f"- Repeatability runs: {holdout.get('repeatability_runs', 'UNKNOWN')}",
        ])
    provider_calls = report.get("provider_calls", optimization.get("provider_calls", []))
    if provider_calls:
        lines.extend([
            "", "## Provider calls", "",
            "| Role | Request ID | Status | Input tokens | Output tokens | Total tokens |",
            "| --- | --- | --- | ---: | ---: | ---: |",
        ])
        for call in provider_calls:
            usage = call.get("usage") if isinstance(call.get("usage"), dict) else {}
            lines.append(
                f"| {call.get('role_id', 'unknown')} | `{call.get('request_id') or 'UNKNOWN'}` "
                f"| {call.get('status', 'UNKNOWN')} | {usage.get('input_tokens', 'UNKNOWN')} "
                f"| {usage.get('output_tokens', 'UNKNOWN')} "
                f"| {usage.get('total_tokens', 'UNKNOWN')} |"
            )
    limitations = report.get("limitations", optimization.get("limitations", []))
    if limitations:
        lines.extend(["", "## Limitations", ""])
        lines.extend(f"- {item}" for item in limitations)
    lines.append("")
    return "\n".join(lines)


def _atomic_write_report(path: Path, raw: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class OptimizationCandidateProposalV1(BaseModel):
    """Untrusted optimizer output: complete file replacements, never commands."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    hypothesis_id: str = Field(min_length=1, max_length=120)
    rationale: str = Field(min_length=1, max_length=4000)
    changes: dict[str, str] = Field(min_length=1, max_length=16)
    limitations: tuple[str, ...] = Field(default=(), max_length=32)

    @field_validator("limitations", mode="before")
    @classmethod
    def normalize_single_limitation(cls, value: Any) -> Any:
        # LLMs occasionally serialize one optional limitation as a scalar
        # string. This has an unambiguous lossless interpretation; malformed
        # non-string values remain rejected by the typed contract.
        return (value,) if isinstance(value, str) else value

    @field_validator("limitations")
    @classmethod
    def bounded_limitations(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() or len(item) > 2000 for item in value):
            raise ValueError("candidate limitations must be nonempty bounded text")
        return tuple(sorted(set(value)))

    @model_validator(mode="after")
    def bounded_changes(self) -> "OptimizationCandidateProposalV1":
        if sum(len(text.encode("utf-8")) for text in self.changes.values()) > 4_000_000:
            raise ValueError("candidate changes exceed the 4 MB response limit")
        if any(not text for text in self.changes.values()):
            raise ValueError("candidate file replacements cannot be empty")
        return self


OptimizerModelReply = Callable[..., dict[str, Any]]
def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _candidate_iteration_limit_reached(limit: int | None, iteration: int) -> bool:
    return limit is not None and iteration >= limit


def _validate_decision_trace_coverage(nodes: list[dict[str, Any]],
                                      trace: list[dict[str, Any]]) -> None:
    """Require one report row for every durable candidate decision."""
    expected = {
        item.get("node_id") for item in nodes
        if isinstance(item.get("candidate_snapshot_id"), str)
    }
    actual = [item.get("node_id") for item in trace]
    if (None in expected or len(actual) != len(set(actual)) or set(actual) != expected):
        raise V2OptimizationError("decision trace does not cover every durable candidate exactly once")


def _validate_decision_trace_references(
    trace: list[dict[str, Any]], *, campaign_id: str, conn: sqlite3.Connection,
) -> None:
    """Resolve every reference on an AVAILABLE research decision trace row."""
    for item in trace:
        if item.get("trace_status") != "AVAILABLE":
            continue
        research_decision = item.get("research_decision")
        if not isinstance(research_decision, dict) or research_decision.get("status") != "AVAILABLE":
            raise V2OptimizationError("available decision trace has no resolved research decision")
        research_refs = {
            ref for alternative in research_decision.get("alternatives", ())
            for ref in alternative.get("resolved_evidence_refs", ())
        }
        portfolio_digest = research_decision.get("portfolio_sha256")
        if isinstance(portfolio_digest, str):
            research_refs.add("artifact://sha256/" + portfolio_digest)
        receipt_refs = {
            "evaluator://receipt/" + row["receipt_digest"]
            for row in item.get("evaluation_receipts", ())
        }
        transition = item.get("last_phase_transition")
        transition_refs = (
            set(transition.get("evidence_refs", ()))
            if isinstance(transition, dict) else set()
        )
        required_refs = research_refs | receipt_refs | transition_refs
        present_refs = set(item.get("evidence_refs", ()))
        for ref in item.get("evidence_refs", ()):
            if not isinstance(ref, str):
                raise V2OptimizationError("decision trace contains a malformed evidence reference")
            if ref.startswith("artifact://sha256/"):
                resolved = ref in research_refs
            elif ref.startswith("evaluator://receipt/"):
                resolved = ref in receipt_refs and conn.execute(
                    "SELECT 1 FROM evaluator_run_receipts WHERE campaign_id=? AND receipt_digest=?",
                    (campaign_id, ref.rsplit("/", 1)[-1]),
                ).fetchone() is not None
            elif ref.startswith("integration://receipt/"):
                table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='evaluator_integration_receipts'",
                ).fetchone()
                resolved = bool(table and conn.execute(
                    "SELECT 1 FROM evaluator_integration_receipts "
                    "WHERE campaign_id=? AND receipt_digest=? AND candidate_snapshot_id=?",
                    (campaign_id, ref.rsplit("/", 1)[-1], item.get("candidate_snapshot_id")),
                ).fetchone())
            else:
                resolved = False
            if not resolved:
                raise V2OptimizationError(
                    "decision trace contains an unresolved evidence reference: " + ref
                )
        missing_refs = required_refs - present_refs
        if missing_refs:
            missing = sorted(missing_refs)[0]
            raise V2OptimizationError(
                "decision trace is missing a required evidence reference: " + missing
            )


def _safe_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise V2OptimizationError("candidate paths must be nonempty POSIX relative paths")
    path = PurePosixPath(value)
    windows = PureWindowsPath(value)
    parts = tuple(part.lower() for part in path.parts)
    protected = {".git", ".bananloop_eval"}
    if (path.is_absolute() or windows.drive or path.as_posix() in {"", "."}
            or any(part in {"", ".", ".."} for part in path.parts)
            or any(part in protected or part.startswith(".env")
                   or any(marker in part for marker in (
                       "evaluator", "evaluation", "validation", "holdout",
                       "secret", "credential",
                   )) for part in parts)):
        raise V2OptimizationError("candidate path is absolute, protected, or traverses its workspace")
    return path.as_posix()


def make_optimizer_invoke(model_reply: OptimizerModelReply) -> Callable[..., dict[str, Any]]:
    """Create a one-call adapter that exposes only allowlisted public source.

    ``model_reply`` is expected to be the official provider broker. It receives
    no queue request, capability grant, filesystem path, evaluator asset, or
    credential. Every write is performed by Core through ToolGateway.
    """
    if not callable(model_reply):
        raise TypeError("a trusted one-shot optimizer transport is required")

    def invoke(request: dict[str, Any], gateway: Any, *, adapter: str, provider: str,
               model: str, model_version: str, prompt_digest: str,
               max_model_tokens: int) -> dict[str, Any]:
        if adapter != "codex" or provider != "openai":
            raise V2OptimizationError("v2 Optimization accepts only its pinned OpenAI role")
        binding = request.get("role_binding")
        if (not isinstance(binding, dict) or binding.get("role_id") != "optimizer"
                or any(binding.get(key) != value for key, value in (
                    ("adapter", adapter), ("provider", provider), ("model", model),
                    ("model_version", model_version), ("prompt_digest", prompt_digest)))):
            raise V2OptimizationError("model request differs from its pinned optimizer role")
        manifest = request.get("capability_manifest")
        paths = manifest.get("visible_paths") if isinstance(manifest, dict) else None
        write_paths = (manifest.get("write_paths", paths)
                       if isinstance(manifest, dict) else None)
        if (not isinstance(paths, list) or not paths or len(paths) > 16
                or any(not isinstance(path, str) for path in paths)
                or not isinstance(write_paths, list) or not write_paths
                or len(write_paths) > 16 or any(not isinstance(path, str) for path in write_paths)):
            raise V2OptimizationError("optimizer has no bounded source visibility allowlist")
        paths = [_safe_path(path) for path in paths]
        write_paths = [_safe_path(path) for path in write_paths]
        if len(paths) != len(set(paths)) or len(write_paths) != len(set(write_paths)):
            raise V2OptimizationError("optimizer source path allowlists must be unique")
        if not set(write_paths) <= set(paths):
            raise V2OptimizationError("candidate write paths must also be visible to the optimizer")
        documents: dict[str, str] = {}
        total = 0
        for raw_path in paths:
            path = _safe_path(raw_path)
            content = gateway.read_file(path)
            if len(content) > 64_000:
                raise V2OptimizationError("optimizer source file exceeds the 64 KB prompt limit")
            total += len(content)
            if total > 160_000:
                raise V2OptimizationError("optimizer source context exceeds the 160 KB prompt limit")
            documents[path] = content
        context = request.get("role_context")
        if not isinstance(context, dict):
            raise V2OptimizationError("pinned optimizer context is missing")
        public_input = {
            "protocol": "v2-optimizer-one-shot-v2",
            "role_context": context,
            "selected_hypothesis_id": request["hypothesis_id"],
            "visible_documents": documents,
            "writable_paths": write_paths,
            "instruction": (
                "Return complete replacement text for only writable_paths. "
                "Do not return shell commands, scores, evaluator claims, or private test data. "
                "The trusted Core will run the frozen DEV evaluator after committing this candidate."
            ),
        }
        raw = model_reply(
            public_input, provider=provider, model=model,
            model_version=model_version, prompt_digest=prompt_digest,
            max_model_tokens=max_model_tokens,
        )
        provider_usage = getattr(model_reply, "last_usage", None)
        model_tokens = (provider_usage.get("total_tokens")
                        if isinstance(provider_usage, dict) else None)
        if (isinstance(model_tokens, bool) or not isinstance(model_tokens, int)
                or model_tokens < 0):
            model_tokens = None
        proposal = OptimizationCandidateProposalV1.model_validate(raw)
        if proposal.hypothesis_id != request.get("hypothesis_id"):
            raise V2OptimizationError("optimizer changed the selected hypothesis identity")
        changed: list[str] = []
        for raw_path, content in sorted(proposal.changes.items()):
            path = _safe_path(raw_path)
            if path not in write_paths:
                raise V2OptimizationError("candidate change is outside the task's exact write allowlist")
            gateway.write_file(path, content)
            changed.append(path)
        return {
            "schema": "v2-optimization-candidate-v1",
            "hypothesis_id": proposal.hypothesis_id,
            "rationale": proposal.rationale,
            "changed_paths": changed,
            "limitations": list(proposal.limitations),
            "model_tokens": model_tokens,
        }

    return invoke


def _run_git(args: list[str], cwd: Path, *, timeout: int = 60) -> str:
    try:
        return run_process(
            ["git", "-C", str(cwd), "-c", "core.longpaths=true", *args],
            cwd=cwd, timeout=timeout,
        ).stdout.strip()
    except (OSError, ProcessError, UnicodeError) as exc:
        detail = str(exc)
        detail = " ".join(detail.split())[:500]
        raise V2OptimizationError(
            f"trusted Core Git snapshot operation failed "
            f"(git {args[0] if args else 'operation'}; target_is_directory={cwd.is_dir()}; "
            f"{type(exc).__name__}: {detail})"
        ) from None


def _safe_mkdir(root: Path, *parts: str) -> Path:
    trusted = root.resolve()
    trusted.mkdir(parents=True, exist_ok=True, mode=0o700)
    current = trusted
    for part in parts:
        current = current / part
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            pass
        if current.is_symlink() or not current.is_dir() or not current.resolve().is_relative_to(trusted):
            raise V2OptimizationError("Optimization state path is unsafe")
    return current


class V2OptimizationCandidateAdapter:
    """Durable optimizer dispatch and graph projection for one candidate."""

    def __init__(self, *, graph: Any, queue: DurableWorkerQueue, campaign_id: str,
                 state_root: str | Path, role_registry: RoleRegistryV1):
        self.graph, self.queue, self.campaign_id = graph, queue, campaign_id
        self.graph.bind_campaign_id(campaign_id)
        self.state_root = Path(state_root).resolve()
        self.role_registry = role_registry

    def _pinned(self, node_id: str, visible_paths: list[str] | tuple[str, ...],
                hypothesis_id: str,
                write_paths: list[str] | tuple[str, ...] | None = None
                ) -> tuple[dict[str, Any], dict[str, Any]]:
        spec = self.graph.campaign_spec()
        if not isinstance(spec, OptimizationCampaignSpecV2):
            raise V2OptimizationError("v2 optimizer requires a persisted Optimization campaign")
        if spec.feature_flags.profile != "FULL" or self.role_registry.digest() != spec.role_registry_digest:
            raise V2OptimizationError("campaign is not bound to this complete pinned role registry")
        try:
            role = self.role_registry.role("optimizer")
        except RoleContractError as exc:
            raise V2OptimizationError("pinned role registry has no optimizer role") from exc
        protocol_authority = EvaluatorProtocolAuthority(self.graph.conn)
        try:
            protocol_proposal, _ = protocol_authority.approved_protocol(spec.evaluation.approval_digest)
            protocol_authority.require_frozen_reference(
                spec.evaluation.protocol_id, spec.evaluation.version,
                spec.evaluation.content_sha256, spec.evaluation.approval_digest,
                campaign_id=self.campaign_id,
            )
        except Exception as exc:
            raise V2OptimizationError("campaign evaluator protocol is not independently frozen") from exc
        source_snapshot_id = protocol_proposal.protocol.source_snapshot_id
        snapshot = self.graph.scheduling_snapshot()
        node = next((item for item in snapshot["nodes"] if item["node_id"] == node_id), None)
        if (node is None or node["phase"] != "OPTIMIZATION"
                or node["status"] not in {"PENDING", "READY"} or not node["ready"]
                or (node["payload"].get("candidate_snapshot_id") is not None
                    and node["payload"].get("last_phase_transition", {}).get("guard") != "REGRESSION_FAILED")):
            raise V2OptimizationError("optimizer job requires an unblocked candidate-proposal node")
        if not hypothesis_id or len(hypothesis_id) > 120:
            raise V2OptimizationError("selected hypothesis identity is invalid")
        paths = tuple(sorted({_safe_path(item) for item in visible_paths}))
        if not paths or len(paths) > 16:
            raise V2OptimizationError("optimizer requires 1 to 16 exact visible source paths")
        writes = tuple(sorted({_safe_path(item) for item in
                               (visible_paths if write_paths is None else write_paths)}))
        if (not writes or len(writes) > 16 or not set(writes) <= set(paths)):
            raise V2OptimizationError("optimizer write paths must be a nonempty subset of visible paths")
        repo = Path(spec.source_repo).resolve()
        if not repo.is_dir() or repo.is_symlink():
            raise V2OptimizationError("approved source repository is unavailable")
        if _run_git(["rev-parse", "--verify", "--end-of-options",
                     f"{source_snapshot_id}^{{commit}}"], repo).lower() != source_snapshot_id:
            raise V2OptimizationError("approved evaluator source snapshot is unavailable")
        _validate_optimizer_paths(spec, paths, writes)

        spec_hash = spec.approved_hash()
        budget = BudgetLedger(self.queue.path)
        try:
            budget_snapshot = budget.snapshot(self.campaign_id)
        finally:
            budget.close()
        scheduler = HybridScheduler(self.graph)
        plan = scheduler.plan(budget=budget_snapshot)
        item = next((candidate for candidate in plan.candidates
                     if candidate.node_id == node_id and candidate.phase == "OPTIMIZATION"
                     and candidate.lane == "OPTIMIZATION_WORKER"), None)
        if item is None:
            raise V2OptimizationError(f"candidate is not schedulable: {plan.reason}")
        if node["status"] == "PENDING":
            ready = scheduler.mark_ready(
                node_id, expected_node_revision=int(node["revision"]), expected_phase="OPTIMIZATION",
            )
            node_revision = int(ready["node_revision"])
        else:
            node_revision = int(node["revision"])

        team_request = TeamRequestV1(
            campaign_id=self.campaign_id, spec_hash=spec_hash,
            requested_instances={"optimizer": 1, "integration_verifier": 1},
            available_agent_calls=spec.budget.max_agent_calls,
            available_model_tokens=spec.budget.max_model_tokens,
        )
        try:
            built = TeamFactoryV1.build(
                self.role_registry, team_request,
                expected_registry_digest=spec.role_registry_digest,
            )
            authority = TeamManifestAuthority(self.queue.path)
            try:
                try:
                    manifest = authority.load(
                        self.campaign_id, spec_hash=spec_hash,
                        registry_digest=spec.role_registry_digest,
                    )
                except RoleContractError as exc:
                    if "has no pinned" not in str(exc):
                        raise
                    manifest = authority.pin(built)
                if manifest.manifest_digest != built.manifest_digest:
                    raise RoleContractError("pinned optimizer manifest changed")
            finally:
                authority.close()
        except RoleContractError as exc:
            raise V2OptimizationError(str(exc)) from exc
        member = next((item for item in manifest.members if item.role.role_id == "optimizer"), None)
        if member is None:
            raise V2OptimizationError("pinned team manifest has no optimizer instance")
        if any(getattr(member.role, field) != getattr(role, field) for field in (
            "role_id", "adapter", "provider", "model", "model_version",
            "prompt_digest", "capability_policy", "context_fields",
        )):
            raise V2OptimizationError("resolved optimizer role differs from the pinned registry")

        payload = node["payload"]
        context_values = {
            "node_id": {"value": node_id, "classification": "PUBLIC_NODE",
                        "source_ref": f"graph://nodes/{node_id}"},
            "node_phase": {"value": "OPTIMIZATION", "classification": "PUBLIC_NODE",
                           "source_ref": f"graph://nodes/{node_id}"},
            "public_task": {"value": spec.goal, "classification": "PUBLIC_SPEC",
                            "source_ref": "campaign://spec/goal"},
            "constraints": {"value": tuple(
                                item[:2000] for item in self._optimizer_constraints(payload)
                            )[:128],
                            "classification": "PUBLIC_NODE", "source_ref": f"graph://nodes/{node_id}"},
            "evidence_refs": {"value": tuple(str(ref) for ref in (
                                  *payload.get("evidence_refs", ()),
                                  *payload.get("last_phase_transition", {}).get("evidence_refs", ()),
                              ))[:64],
                              "classification": "PUBLIC_NODE", "source_ref": f"graph://nodes/{node_id}"},
            "dev_summary": {"value": str(payload.get("dev_summary", ""))[:12000],
                            "classification": "DEV_AGGREGATE", "source_ref": f"research://optimization/{node_id}"},
        }
        role_context = build_role_context(
            member,
            RoleContextSourceV1(
                campaign_goal={"value": spec.goal, "classification": "PUBLIC_SPEC",
                               "source_ref": "campaign://spec/goal"},
                fields=context_values,
            ),
        )
        binding = manifest.job_binding(
            member.instance_id,
            action_id="optimization:" + _sha256(f"{node_id}\0{hypothesis_id}".encode())[:32],
            context_digest=role_context.digest(),
        )
        task_policy = spec.autonomy.capability_policy.model_copy(
            update={"read_paths": paths, "write_paths": writes},
        )
        role_policy = role.capability_policy
        role_binding_digest = _sha256(_canonical(binding).encode())
        capability_manifest = {
            "visible_paths": list(paths), "write_paths": list(writes),
            "source_snapshot_id": source_snapshot_id,
            "node_revision": node_revision,
            "team_manifest_digest": manifest.manifest_digest,
            "role_binding_digest": role_binding_digest,
            "context_digest": role_context.digest(),
        }
        identity = _sha256(_canonical({
            "campaign_id": self.campaign_id, "node_id": node_id,
            "hypothesis_id": hypothesis_id, "source_snapshot_id": source_snapshot_id,
            "spec_hash": spec_hash, "team_manifest_digest": manifest.manifest_digest,
            "node_revision": node_revision, "visible_paths": paths,
            "write_paths": writes,
        }).encode())
        job_id = f"opt-{identity[:40]}"
        final_grant = PermissionEngine.derive(
            campaign_id=self.campaign_id, job_id=job_id, spec_hash=spec_hash,
            scope_digest=spec.autonomy.scope_digest,
            campaign=spec.autonomy.capability_policy, role=role_policy, task=task_policy,
        )
        if (any(not final_grant.allows_path("read", path) for path in paths)
                or any(not final_grant.allows_path("write", path) for path in writes)):
            raise V2OptimizationError("the intersected capability grant rejects the requested file scope")
        authority = CapabilityAuthority(self.queue.path)
        try:
            authority.issue(final_grant)
        finally:
            authority.close()
        capability_manifest["grant_digest"] = final_grant.grant_digest
        # Do not put the candidate repo path in any model-visible field. This
        # request is trusted Core queue state and never forwarded wholesale.
        request = {
            "schema": "v2-optimization-attempt-v1", "campaign_id": self.campaign_id,
            "node_id": node_id, "hypothesis_id": hypothesis_id,
            "source_snapshot_id": source_snapshot_id, "source_repo": str(repo),
            "spec_hash": spec_hash, "node_revision": node_revision,
            "capability_manifest": capability_manifest,
            "capability_digest": final_grant.grant_digest,
            "capability_grant": final_grant.model_dump(mode="json"),
            "role_binding": binding,
            "role_context": role_context.model_dump(mode="json", exclude_unset=True),
            "team_manifest_digest": manifest.manifest_digest,
            "role_registry_digest": manifest.registry_digest,
        }
        return request, {
            "member": member, "manifest": manifest, "role": role,
            "spec": spec, "paths": paths, "write_paths": writes,
            "source_snapshot_id": source_snapshot_id,
            "grant": final_grant,
        }

    @staticmethod
    def _optimizer_constraints(payload: dict[str, Any]) -> tuple[str, ...]:
        parts = [str(payload.get("hypothesis", ""))]
        prior_guard = payload.get("last_phase_transition", {}).get("guard")
        if prior_guard == "REGRESSION_FAILED":
            parts.append(
                "The previous candidate did not pass independent verification. "
                "Use the persisted research evidence to form a distinct next candidate."
            )
        return tuple(item for item in parts if item)

    def enqueue(self, *, node_id: str, visible_paths: list[str] | tuple[str, ...],
                hypothesis_id: str,
                write_paths: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
        request, pinned = self._pinned(node_id, visible_paths, hypothesis_id, write_paths)
        member = pinned["member"]
        return self.queue.enqueue(
            job_id=self._job_id(request), enqueue_key=self._job_id(request),
            campaign_id=self.campaign_id,
            action_id=request["role_binding"]["action_id"],
            resource="agent_calls", upper_bound=1,
            resource_bounds=self._resource_bounds(pinned),
            request=request,
            role_allocation=_optimizer_role_allocation(pinned["manifest"], member),
        )

    @staticmethod
    def _resource_bounds(pinned: dict[str, Any]) -> dict[str, int]:
        bounds = {"agent_calls": 1, "experiments": 1, "attempts": 1}
        spec = pinned["spec"]
        if spec.budget.max_model_tokens is not None:
            role = pinned["role"]
            bounds["model_tokens"] = max(
                1, role.tokens_per_instance // role.calls_per_instance,
            )
        return bounds

    @staticmethod
    def _job_id(request: dict[str, Any]) -> str:
        digest = _sha256(_canonical({
            "campaign_id": request["campaign_id"], "node_id": request["node_id"],
            "hypothesis_id": request["hypothesis_id"], "source_snapshot_id": request["source_snapshot_id"],
            "spec_hash": request["spec_hash"], "team_manifest_digest": request["team_manifest_digest"],
            "node_revision": request["node_revision"],
            "visible_paths": request["capability_manifest"]["visible_paths"],
            "write_paths": request["capability_manifest"]["write_paths"],
        }).encode())
        return f"opt-{digest[:40]}"

    def run_one(self, *, node_id: str, visible_paths: list[str] | tuple[str, ...],
                hypothesis_id: str, model_reply: OptimizerModelReply,
                write_paths: list[str] | tuple[str, ...] | None = None,
                worker_id: str = "v2-optimizer", lease_seconds: int = 300,
                control_revision: int | None = None) -> dict[str, Any]:
        _require_campaign_generation(self.queue, getattr(self, "campaign_id", ""), control_revision)
        job = self.enqueue(node_id=node_id, visible_paths=visible_paths,
                           hypothesis_id=hypothesis_id, write_paths=write_paths)
        if job["state"] == "COMPLETED":
            return self.publish_completed(job["job_id"], control_revision=control_revision)
        if job["state"] != "READY":
            raise V2OptimizationError(
                f"optimizer job is {job['state']}; uncertain work is never dispatched twice"
            )
        spec = self.graph.campaign_spec()
        manifest_authority = TeamManifestAuthority(self.queue.path)
        try:
            manifest = manifest_authority.load(
                self.campaign_id, spec_hash=spec.approved_hash(),
                registry_digest=spec.role_registry_digest,
            )
        finally:
            manifest_authority.close()
        member = manifest.member(job["request"]["role_binding"]["role_instance_id"])
        invoke = make_optimizer_invoke(model_reply)
        executor = PinnedRoleExecutorV1.from_manifest(manifest, member.instance_id, invoke)
        lease = self.queue.claim(job["job_id"], worker_id, lease_seconds=lease_seconds,
                                 campaign_id=self.campaign_id,
                                 expected_control_revision=control_revision)
        fence = int(lease["fence"])
        try:
            workspace, artifacts = self._workspace(lease)
            self.queue.mark_dispatched(job["job_id"], worker_id, fence,
                                       campaign_id=self.campaign_id,
                                       expected_control_revision=control_revision)
            grant = CapabilityGrantV1.model_validate(lease["request"]["capability_grant"])
            authority = CapabilityAuthority(self.queue.path)
            try:
                backend = LocalBackend() if grant.backend == "LOCAL" else BubblewrapBackend()
                gateway = ToolGateway(
                    queue=self.queue, authority=authority, grant=grant, fence=fence,
                    workspace=workspace, artifacts=artifacts, backend=backend,
                )
                with self.queue.process_guard(job["job_id"], worker_id, fence,
                                              campaign_id=self.campaign_id):
                    output = executor.dispatch(dict(lease["request"]), gateway)
                    proposal = self._validate_output(output, job["request"], workspace)
                    _require_campaign_generation(
                        self.queue, self.campaign_id, control_revision,
                    )
                    candidate_id = self._commit_candidate_with_generation_fence(
                        lambda: gateway.commit_candidate(
                            proposal["changed_paths"],
                            lambda paths: self._commit_candidate(
                                job["request"], workspace, paths,
                                build_id=f"{job['job_id']}-f{fence}",
                            ),
                        ),
                        control_revision=control_revision,
                    )
            finally:
                authority.close()
            result = {
                "schema": "v2-optimization-result-v1", "node_id": node_id,
                "hypothesis_id": proposal["hypothesis_id"],
                "rationale": proposal["rationale"],
                "limitations": proposal["limitations"],
                "source_snapshot_id": job["request"]["source_snapshot_id"],
                "candidate_snapshot_id": candidate_id,
                "changed_paths": proposal["changed_paths"],
                "model_tokens": proposal["model_tokens"],
                "model_token_usage_quality": "actual" if proposal["model_tokens"] is not None else "UNKNOWN",
            }
            output_digest = _sha256(_canonical(result).encode())
            receipt_digest = _sha256(_canonical({
                "job_id": job["job_id"], "fence": fence,
                "request_hash": lease["request_hash"], "output_digest": output_digest,
            }).encode())
            actual_usage: dict[str, int | None] = {
                "agent_calls": 1, "experiments": 1, "attempts": 1,
            }
            if "model_tokens" in lease["resource_bounds"]:
                actual_usage["model_tokens"] = proposal["model_tokens"]
            self.queue.complete(
                job["job_id"], worker_id, fence, output_digest=output_digest,
                receipt_digest=receipt_digest, actual_amount=1,
                actual_usage=actual_usage,
                result_payload=result,
                campaign_id=self.campaign_id,
                expected_control_revision=control_revision,
            )
        except CompletedInvalidModelResponse as exc:
            try:
                _settle_completed_invalid_optimizer_response(
                    self.queue, job_id=job["job_id"], worker_id=worker_id,
                    lease=lease, node_id=node_id, error=exc,
                )
            except V2OptimizationError:
                # Incomplete usage or a resource we do not understand remains
                # UNKNOWN; never guess a settlement or permit a replay.
                try:
                    self.queue.cancel(job["job_id"], reason="completed response not fully settleable")
                except WorkerQueueError:
                    pass
                raise
            raise CompletedInvalidOptimizerResponse(job["job_id"], node_id) from exc
        except Exception as exc:
            # Once dispatched, preserve the reservation as UNKNOWN. In
            # particular, never replay a possibly billed provider request.
            try:
                self.queue.cancel(
                    job["job_id"], reason=f"optimizer failed: {type(exc).__name__}",
                    expected_fence=fence, campaign_id=self.campaign_id,
                )
            except WorkerQueueError:
                pass
            raise
        return self.publish_completed(job["job_id"], control_revision=control_revision)

    @staticmethod
    def _validate_output(raw: Any, request: dict[str, Any], workspace: Path) -> dict[str, Any]:
        if (not isinstance(raw, dict) or raw.get("schema") != "v2-optimization-candidate-v1"
                or raw.get("hypothesis_id") != request["hypothesis_id"]):
            raise V2OptimizationError("optimizer result does not match its durable request")
        paths = raw.get("changed_paths")
        if (not isinstance(paths, list) or not paths or len(paths) > 16
                or len(paths) != len(set(paths))):
            raise V2OptimizationError("optimizer result has no unique changed path set")
        allowed = set(request["capability_manifest"]["write_paths"])
        for path in paths:
            normalized = _safe_path(path)
            if normalized not in allowed:
                raise V2OptimizationError("optimizer changed a path outside its pinned task scope")
            file = workspace.joinpath(*PurePosixPath(normalized).parts)
            if file.is_symlink() or not file.is_file() or not file.resolve().is_relative_to(workspace.resolve()):
                raise V2OptimizationError("candidate change is missing or escaped the worker workspace")
        limitations = raw.get("limitations", [])
        if (not isinstance(raw.get("rationale"), str) or not raw["rationale"].strip()
                or len(raw["rationale"]) > 4000 or not isinstance(limitations, list)
                or len(limitations) > 32 or any(not isinstance(item, str) or not item.strip()
                                                or len(item) > 2000 for item in limitations)):
            raise V2OptimizationError("optimizer narrative fields are malformed or oversized")
        model_tokens = raw.get("model_tokens")
        if (model_tokens is not None and
                (isinstance(model_tokens, bool) or not isinstance(model_tokens, int) or model_tokens < 0)):
            raise V2OptimizationError("provider usage receipt is malformed")
        return {
            "hypothesis_id": request["hypothesis_id"],
            "rationale": raw["rationale"], "limitations": sorted(set(limitations)),
            "changed_paths": sorted(paths),
            "model_tokens": model_tokens,
        }

    def _commit_candidate(self, request: dict[str, Any], workspace: Path,
                          paths: tuple[str, ...], *, build_id: str) -> str:
        source_repo = Path(request["source_repo"]).resolve()
        builds = _safe_mkdir(self.state_root, "v2o", "b")
        # The durable state root can be deeply nested (notably under Windows
        # pytest temp roots). Keep transient clone path components short so
        # subprocess cwd and Git's internal hook paths remain below MAX_PATH.
        build = builds / hashlib.sha256(build_id.encode("utf-8")).hexdigest()[:24]
        if build.exists():
            raise V2OptimizationError("candidate build workspace already exists")
        # Keep the durable repository path short too: publish_completed later
        # asks Git to open it, and Git for Windows rejects deep paths even
        # when `core.longpaths` is enabled for the transient clone.
        snapshots = _safe_mkdir(self.state_root, "s", self.campaign_id)
        try:
            # pytest and user campaign state can be nested deeply on Windows;
            # Git for Windows otherwise fails while materializing template
            # hook files below .git/hooks once the full path exceeds MAX_PATH.
            run_process(["git", "-c", "core.longpaths=true", "clone",
                         "--no-hardlinks", "--quiet",
                         str(source_repo), str(build)],
                        cwd=source_repo.parent, timeout=120)
            _run_git(["checkout", "--detach", request["source_snapshot_id"]], build)
            for relative in paths:
                safe = _safe_path(relative)
                source = workspace.joinpath(*PurePosixPath(safe).parts)
                target = build.joinpath(*PurePosixPath(safe).parts)
                if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(workspace.resolve()):
                    raise V2OptimizationError("candidate file is not a regular worker-produced file")
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if target.is_symlink() or (target.exists() and not target.is_file()):
                    raise V2OptimizationError("candidate target is not a regular file")
                shutil.copyfile(source, target)
            _run_git(["add", "--", *paths], build)
            staged = tuple(sorted(filter(None, _run_git(
                ["diff", "--cached", "--name-only", "--"], build,
            ).splitlines())))
            if staged != tuple(sorted(paths)):
                if not staged:
                    raise V2OptimizationError(
                        "optimizer produced no effective file changes; the candidate matches its source snapshot"
                    )
                raise V2OptimizationError(
                    "staged candidate paths differ from the authorized change set "
                    f"(staged={list(staged)!r}, authorized={list(sorted(paths))!r})"
                )
            _run_git(["-c", "user.name=BananLoop v2 Core",
                      "-c", "user.email=bananloop-v2@example.invalid",
                      "commit", "--quiet", "-m", f"v2 candidate {request['hypothesis_id'][:60]}"], build)
            candidate_id = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], build).lower()
            if len(candidate_id) not in {40, 64} or any(c not in "0123456789abcdef" for c in candidate_id):
                raise V2OptimizationError("Git returned a noncanonical candidate commit ID")
            _run_git(["merge-base", "--is-ancestor", request["source_snapshot_id"], candidate_id], build)
            final = snapshots / hashlib.sha256(candidate_id.encode("ascii")).hexdigest()[:16]
            if final.exists():
                raise V2OptimizationError("candidate snapshot ID is already registered")
            os.replace(build, final)
            return candidate_id
        except V2OptimizationError:
            raise
        except (OSError, ProcessError) as exc:
            detail = getattr(exc, "stderr", None)
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", errors="replace")
            if not isinstance(detail, str) or not detail.strip():
                detail = str(exc)
            detail = " ".join(detail.split())[:500]
            raise V2OptimizationError(
                f"trusted Core could not commit the candidate snapshot "
                f"({type(exc).__name__}: {detail})"
            ) from exc

    def _discard_candidate_snapshot(self, candidate_id: str) -> None:
        if (not isinstance(candidate_id, str) or len(candidate_id) not in {40, 64}
                or any(char not in "0123456789abcdef" for char in candidate_id)):
            raise V2OptimizationError("cannot discard a noncanonical candidate snapshot")
        snapshot = self.state_root / "s" / self.campaign_id / hashlib.sha256(
            candidate_id.encode("ascii")
        ).hexdigest()[:16]
        if snapshot.exists():
            shutil.rmtree(snapshot)

    def _commit_candidate_with_generation_fence(
            self, commit: Callable[[], str], *, control_revision: int | None) -> str:
        candidate_id = commit()
        try:
            _require_campaign_generation(self.queue, getattr(self, "campaign_id", ""), control_revision)
        except CampaignGenerationChanged:
            self._discard_candidate_snapshot(candidate_id)
            raise
        return candidate_id

    def publish_completed(self, job_id: str, *,
                          control_revision: int | None = None) -> dict[str, Any]:
        _require_campaign_generation(self.queue, getattr(self, "campaign_id", ""), control_revision)
        job = self.queue.get_job(job_id)
        durable = self.queue.get_result(job_id)
        result = durable.get("result")
        if job["state"] != "COMPLETED" or not isinstance(result, dict):
            raise V2OptimizationError("optimizer job has no durable completed result")
        if result.get("schema") == "v2-optimization-failure-v1":
            raise V2OptimizationError(
                "optimizer job has a durable completed failure; provider work will not be replayed"
            )
        if (_sha256(_canonical(result).encode()) != durable["output_digest"]
                or int(durable["fence"]) != int(job["fence"])
                or result.get("schema") != "v2-optimization-result-v1"
                or result.get("node_id") != job["request"].get("node_id")
                or result.get("source_snapshot_id") != job["request"].get("source_snapshot_id")):
            raise V2OptimizationError("durable optimizer result failed integrity or scope validation")
        candidate_id = result.get("candidate_snapshot_id")
        snapshot_key = hashlib.sha256(str(candidate_id).encode("ascii")).hexdigest()[:16]
        snapshot_repo = (self.state_root / "s" / self.campaign_id / snapshot_key).resolve()
        expected_root = (self.state_root / "s" / self.campaign_id).resolve()
        if (not snapshot_repo.is_relative_to(expected_root) or snapshot_repo.is_symlink()
                or not snapshot_repo.is_dir()):
            raise V2OptimizationError("durable candidate repository is unavailable")
        if _run_git(["rev-parse", "HEAD^{commit}"], snapshot_repo).lower() != candidate_id:
            raise V2OptimizationError("candidate repository HEAD differs from its durable result")

        node_id = result["node_id"]
        child_id = _candidate_node_id(node_id, job_id)
        key = f"publish-optimization:{job_id}:{durable['output_digest']}"
        replay = self.graph.command_response(key)
        if replay is not None:
            return {"status": "CANDIDATE_CREATED", "job_id": job_id,
                    "candidate_node_id": child_id, "candidate_snapshot_id": candidate_id,
                    "replayed": True}
        snapshot = self.graph.scheduling_snapshot()
        parent = next((item for item in snapshot["nodes"] if item["node_id"] == node_id), None)
        if (parent is None or parent["phase"] != "OPTIMIZATION" or parent["status"] != "READY"
                or int(parent["revision"]) != int(job["request"]["node_revision"])):
            raise V2OptimizationError("optimizer parent node changed before candidate publication")
        candidate_payload = {
            "source_snapshot_id": result["source_snapshot_id"],
            "candidate_snapshot_id": candidate_id,
            "hypothesis_id": result["hypothesis_id"],
            "hypothesis": parent["payload"].get("hypothesis"),
            "candidate_rationale": result["rationale"],
            "changed_paths": result["changed_paths"],
            "evidence_refs": list(parent["payload"].get("evidence_refs", ())),
            "research_source": parent["payload"].get("research_source"),
            "parent_node_id": node_id,
            "candidate_limitations": result["limitations"],
            "candidate_iteration": 1 + sum(
                isinstance(item.get("payload"), dict)
                and isinstance(item["payload"].get("candidate_snapshot_id"), str)
                for item in snapshot["nodes"]
            ),
            "scheduler": {"priority": int(parent["payload"].get("scheduler", {}).get("priority", 0)),
                          "upper_bound": 1},
        }
        guard = (_campaign_generation_guard(
            self.graph.conn, self.campaign_id, control_revision, self.queue,
        ) if control_revision is not None else nullcontext())
        with guard:
            self.graph.mutate(MutateGraph(
                command_id=key, idempotency_key=key,
                expected_graph_revision=self.graph.graph_revision(),
                changes=(
                    AddNode(type="AddNode", node_id=child_id, phase="OPTIMIZATION",
                            payload=candidate_payload),
                    AddEdge(type="AddEdge", source_id=child_id, target_id=node_id,
                            edge_type="DERIVED_FROM"),
                    TransitionNodeStatus(
                        type="TransitionNodeStatus", node_id=node_id,
                        expected_node_revision=int(parent["revision"]),
                        expected_status="READY", to_status="COMPLETED",
                        guard="VERIFIED_COMPLETION", actor="CORE",
                        evidence_refs=(f"git://candidate/{candidate_id}",),
                    ),
                ),
            ))
        return {"status": "CANDIDATE_CREATED", "job_id": job_id,
                "candidate_node_id": child_id, "candidate_snapshot_id": candidate_id,
                "changed_paths": result["changed_paths"], "replayed": False}

    def _workspace(self, job: dict[str, Any]) -> tuple[Path, Path]:
        request = job["request"]
        roots = _safe_mkdir(self.state_root, "v2_optimization", "workers")
        artifacts_root = _safe_mkdir(self.state_root, "v2_optimization", "artifacts")
        workspace = roots / f"{job['job_id']}-f{job['fence']}"
        artifacts = artifacts_root / f"{job['job_id']}-f{job['fence']}"
        workspace.mkdir(mode=0o700)
        artifacts.mkdir(mode=0o700)
        archive_file = tempfile.TemporaryFile()
        try:
            subprocess.run(
                ["git", "-C", request["source_repo"], "archive", "--format=tar",
                 request["source_snapshot_id"], "--", *request["capability_manifest"]["visible_paths"]],
                check=True, stdout=archive_file, stderr=subprocess.PIPE, timeout=60,
            )
            archive_file.seek(0)
            with tarfile.open(fileobj=archive_file, mode="r:") as archive:
                for item in archive.getmembers():
                    relative = _safe_path(item.name)
                    if not (item.isfile() or item.isdir()):
                        raise V2OptimizationError("approved source archive contains a link or special file")
                    target = workspace.joinpath(*PurePosixPath(relative).parts)
                    if not target.resolve().is_relative_to(workspace.resolve()):
                        raise V2OptimizationError("source archive member escapes the workspace")
                    if item.isdir():
                        target.mkdir(parents=True, exist_ok=True, mode=0o700)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        source = archive.extractfile(item)
                        if source is None:
                            raise V2OptimizationError("source archive file could not be read")
                        target.write_bytes(source.read())
                        target.chmod(0o600)
        except V2OptimizationError:
            raise
        except (OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
            raise V2OptimizationError("approved source workspace could not be materialized") from exc
        finally:
            archive_file.close()
        return workspace, artifacts


class V2OptimizationRuntime:
    """Drive candidate creation, trusted DEV evaluation and independent verification.

    The caller supplies the already-approved one-shot optimizer transport and
    the separately pinned tool-free integration-verifier executor. This class
    never invokes the legacy Engine and never dispatches a model during DEV or
    VALIDATION evaluation.
    """

    def __init__(self, *, graph: Any, queue: DurableWorkerQueue, campaign_id: str,
                 state_root: str | Path, role_registry: RoleRegistryV1,
                 trusted_evaluator: Any, integration_verifier: Any):
        self.graph, self.queue, self.campaign_id = graph, queue, campaign_id
        self.graph.bind_campaign_id(campaign_id)
        self.state_root = Path(state_root).resolve()
        self.role_registry = role_registry
        self.trusted_evaluator = trusted_evaluator
        self.candidate_adapter = V2OptimizationCandidateAdapter(
            graph=graph, queue=queue, campaign_id=campaign_id,
            state_root=state_root, role_registry=role_registry,
        )
        self.lifecycle = OptimizationAttemptCoordinator(
            graph=graph, trusted_evaluator=trusted_evaluator,
            integration_verifier=integration_verifier,
        )

    def plan(self):
        spec = self.graph.campaign_spec()
        if not isinstance(spec, OptimizationCampaignSpecV2):
            raise V2OptimizationError("v2 Optimization runtime requires a persisted Optimization campaign")
        if (spec.feature_flags.profile != "FULL"
                or spec.role_registry_digest != self.role_registry.digest()):
            raise V2OptimizationError("campaign is not bound to the full pinned Optimization role registry")
        control = self.queue.campaign_control(self.campaign_id)
        if control["state"] == "PAUSED":
            return SchedulerPlan((), "PAUSED", self.graph.graph_revision())
        if control["state"] == "STOPPED":
            return SchedulerPlan((), "STOP_REQUESTED", self.graph.graph_revision())
        budget = BudgetLedger(self.queue.path)
        try:
            snapshot = budget.snapshot(self.campaign_id)
        finally:
            budget.close()
        graph_snapshot = self.graph.scheduling_snapshot()
        candidate_count = sum(
            isinstance(item.get("payload"), dict)
            and isinstance(item["payload"].get("candidate_snapshot_id"), str)
            for item in graph_snapshot["nodes"]
        )
        if (spec.max_candidate_iterations is not None
                and candidate_count >= spec.max_candidate_iterations and any(
            item.get("phase") == "OPTIMIZATION"
            and item.get("status") in {"PENDING", "READY"}
            and isinstance(item.get("payload"), dict)
            and isinstance(item["payload"].get("candidate_snapshot_id"), str)
            and item["payload"].get("last_phase_transition", {}).get("guard") == "REGRESSION_FAILED"
            for item in graph_snapshot["nodes"]
        )):
            return SchedulerPlan((), "CANDIDATE_ITERATION_LIMIT", self.graph.graph_revision())
        retired_nodes = self.queue.terminal_unknown_candidate_node_ids(self.campaign_id)
        retired_nodes.update(
            self.queue.completed_invalid_optimizer_retired_node_ids(self.campaign_id)
        )
        return HybridScheduler(self.graph).plan(
            budget=snapshot, active_node_ids=retired_nodes,
        )

    def pause(self, *, reason: str = "owner requested pause") -> dict[str, Any]:
        return self.queue.set_campaign_control(self.campaign_id, "PAUSED", reason=reason)

    def resume(self) -> dict[str, Any]:
        return self.queue.set_campaign_control(self.campaign_id, "RUNNING")

    def stop(self, *, reason: str = "owner requested stop") -> dict[str, Any]:
        return self.queue.set_campaign_control(self.campaign_id, "STOPPED", reason=reason)

    def run_one(
        self, *, visible_paths: list[str] | tuple[str, ...],
        write_paths: list[str] | tuple[str, ...] | None = None,
        model_reply: OptimizerModelReply | None = None,
        integration_verifier_executor: Any | None = None,
        hypothesis_id: str | None = None,
        worker_id: str = "v2-optimization",
        control_revision: int | None = None,
    ) -> dict[str, Any]:
        """Advance one scheduler-selected v2 Optimization or Verification node."""
        if control_revision is None and hasattr(self.queue, "campaign_control"):
            control_revision = int(self.queue.campaign_control(self.campaign_id)["revision"])
        finalized = self.graph.conn.execute(
            "SELECT receipt_json FROM evaluator_run_receipts WHERE campaign_id=?",
            (self.campaign_id,),
        ).fetchall()
        if any(json.loads(row[0]).get("tier") == "holdout" for row in finalized):
            raise V2OptimizationError("campaign is finalized; no work may follow HOLDOUT")
        plan = self.plan()
        if not plan.candidates:
            return {"status": plan.reason, "campaign_id": self.campaign_id}
        selected = plan.candidates[0]
        scheduler = HybridScheduler(self.graph)
        node = next(item for item in self.graph.scheduling_snapshot()["nodes"]
                    if item["node_id"] == selected.node_id)
        if selected.lane == "OPTIMIZATION_WORKER":
            candidate_id = node["payload"].get("candidate_snapshot_id")
            last_guard = node["payload"].get("last_phase_transition", {}).get("guard")
            if candidate_id is None or last_guard == "REGRESSION_FAILED":
                if model_reply is None:
                    raise V2OptimizationError("a one-shot pinned optimizer transport is required for candidate creation")
                next_hypothesis = hypothesis_id or node["payload"].get("hypothesis_id")
                if not isinstance(next_hypothesis, str) or not next_hypothesis:
                    next_hypothesis = "hyp-" + _sha256(
                        f"{selected.node_id}\0{selected.node_revision}".encode(),
                    )[:24]
                return self.candidate_adapter.run_one(
                    node_id=selected.node_id, visible_paths=visible_paths,
                    write_paths=write_paths,
                    hypothesis_id=next_hypothesis, model_reply=model_reply,
                    worker_id=worker_id, control_revision=control_revision,
                )
            if node["status"] == "PENDING":
                scheduler.mark_ready(
                    selected.node_id, expected_node_revision=int(node["revision"]),
                    expected_phase="OPTIMIZATION",
                )
            receipt = self.lifecycle.evaluate_candidate(
                node_id=selected.node_id, worker_id=worker_id,
            )
            return {"status": "DEV_EVALUATED", "campaign_id": self.campaign_id,
                    "node_id": selected.node_id, "candidate_snapshot_id": candidate_id,
                    "evaluator_receipt_digest": receipt.receipt_digest,
                    "tier": receipt.tier}

        if selected.lane != "INDEPENDENT_VERIFIER" or selected.phase != "VERIFICATION":
            raise V2OptimizationError(f"scheduler selected unsupported v2 lane {selected.lane!r}")
        if integration_verifier_executor is None:
            raise V2OptimizationError("a separate pinned integration-verifier executor is required")
        if node["status"] == "PENDING":
            scheduler.mark_ready(
                selected.node_id, expected_node_revision=int(node["revision"]),
                expected_phase="VERIFICATION",
            )
        baseline = self._baseline_validation_receipt(worker_id=worker_id)
        receipt = self.lifecycle.verify_candidate(
            node_id=selected.node_id,
            baseline_run_receipt_digest=baseline.receipt_digest,
            executor=integration_verifier_executor, worker_id=worker_id,
        )
        promotion = None
        followup = None
        if receipt.decision == "PASS":
            spec = self.graph.campaign_spec()
            from .champion_promotion import ChampionPromotionService

            champion = ChampionPromotionService(self.graph.conn, self.graph.evaluator_protocols)
            current = champion.initialize(
                campaign_id=self.campaign_id,
                source_snapshot_id=receipt.source_snapshot_id,
            )
            try:
                self.lifecycle.anchor_candidate_baseline(
                    node_id=selected.node_id,
                    expected_champion_snapshot_id=current["snapshot_id"],
                    expected_champion_revision=current["revision"],
                )
                guard = (_campaign_generation_guard(
                    self.graph.conn, self.campaign_id, control_revision, self.queue,
                ) if control_revision is not None else nullcontext())
                with guard:
                    promotion = self.lifecycle.promote_candidate(
                        node_id=selected.node_id,
                        expected_champion_snapshot_id=current["snapshot_id"],
                        expected_champion_revision=current["revision"],
                    )
            except OptimizationLifecycleError as exc:
                if "strictly improve current champion" not in str(exc):
                    raise
                # PASS proves the candidate against the pinned baseline. The
                # promotion CAS still rejects a tie or a worse current score;
                # continue the search from the unchanged Champion.
                latest = champion.current()
                promotion = {
                    **latest, "promoted": False,
                    "reason": "CANDIDATE_NOT_STRICTLY_BETTER",
                }
            followup = self._schedule_followup_candidate(
                candidate_node_id=selected.node_id, receipt=receipt,
                promotion=promotion,
            )
        return {"status": "INDEPENDENT_VERIFICATION_" + receipt.decision,
                "campaign_id": self.campaign_id, "node_id": selected.node_id,
                "integration_receipt_digest": receipt.receipt_digest,
                "champion": promotion, "next_candidate": followup}

    def _schedule_followup_candidate(self, *, candidate_node_id: str,
                                     receipt: Any, promotion: dict[str, Any]) -> dict[str, Any] | None:
        """Create the next bounded optimizer task from the promoted snapshot and public DEV evidence."""
        spec = self.graph.campaign_spec()
        if not isinstance(spec, OptimizationCampaignSpecV2):
            raise V2OptimizationError("follow-up iteration requires a frozen Optimization campaign")
        snapshot = self.graph.scheduling_snapshot()
        candidate = next((item for item in snapshot["nodes"]
                          if item["node_id"] == candidate_node_id), None)
        if candidate is None or not isinstance(candidate.get("payload"), dict):
            raise V2OptimizationError("promoted candidate node disappeared before follow-up scheduling")
        candidate_payload = candidate["payload"]
        iteration = candidate_payload.get("candidate_iteration")
        if isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 1:
            raise V2OptimizationError("candidate iteration index is invalid")
        if _candidate_iteration_limit_reached(spec.max_candidate_iterations, iteration):
            return None

        ledger = BudgetLedger(self.queue.path)
        try:
            remaining = ledger.snapshot(self.campaign_id)
        finally:
            ledger.close()
        spec_protocol, _ = EvaluatorProtocolAuthority(
            self.graph.conn,
        ).approved_protocol(spec.evaluation.approval_digest)
        evaluator_jobs = 3 * spec_protocol.protocol.repeatability_runs
        required = {"agent_calls": 2, "evaluator_calls": evaluator_jobs, "experiments": 2}
        for resource, amount in required.items():
            account = remaining.get(resource)
            if (account is None or (account["cap"] is not None and account["cap"] - account["spent"]
                    - account["reserved"] - account["unknown"] < amount)):
                return {"status": "BUDGET_EXHAUSTED", "resource": resource,
                        "required": amount}

        nodes_by_id = {item["node_id"]: item for item in snapshot["nodes"]}
        parent_id = candidate_payload.get("parent_node_id")
        task_payload = None
        visited: set[str] = set()
        while isinstance(parent_id, str) and parent_id not in visited:
            visited.add(parent_id)
            task_node = nodes_by_id.get(parent_id)
            if task_node is None or not isinstance(task_node.get("payload"), dict):
                break
            parent_payload = task_node["payload"]
            if (isinstance(parent_payload.get("hypothesis_id"), str)
                    and isinstance(parent_payload.get("hypothesis"), str)):
                task_payload = parent_payload
                break
            parent_id = parent_payload.get("parent_node_id")
        if task_payload is None:
            raise V2OptimizationError("approved Optimization task root is missing")
        champion_id = promotion.get("snapshot_id") or promotion.get("candidate_snapshot_id")
        if not isinstance(champion_id, str) or len(champion_id) not in {40, 64}:
            service = __import__("bananloop.champion_promotion", fromlist=["ChampionPromotionService"]).ChampionPromotionService(
                self.graph.conn, self.graph.evaluator_protocols,
            )
            champion_id = service.current()["snapshot_id"]

        dev_rows = self.graph.conn.execute(
            "SELECT receipt_json FROM evaluator_run_receipts "
            "WHERE campaign_id=? AND candidate_snapshot_id=? ORDER BY rowid DESC",
            (self.campaign_id, candidate_payload.get("candidate_snapshot_id")),
        ).fetchall()
        dev_receipt = next((json.loads(row[0]) for row in dev_rows
                            if json.loads(row[0]).get("tier") == "dev"), None)
        if not isinstance(dev_receipt, dict):
            raise V2OptimizationError("promoted candidate has no durable public DEV receipt")
        from .trusted_evaluator import EvaluatorRunReceiptV1
        public_dev = self.trusted_evaluator.public_dev_metric_summary(
            EvaluatorRunReceiptV1.model_validate(dev_receipt),
        )
        evidence_ref = f"evaluator://receipt/{dev_receipt['receipt_digest']}"
        dev_summary = json.dumps({
            "previous_candidate_iteration": iteration,
            "public_dev_metric": public_dev,
            "previous_candidate_rationale": candidate_payload.get("candidate_rationale", ""),
            "limitations": candidate_payload.get("candidate_limitations", []),
            "only_public_dev_evidence": True,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        next_iteration = iteration + 1
        next_node_id = f"optimization-task-{task_payload['hypothesis_id']}-iteration-{next_iteration}"
        legacy_command_id = (
            f"schedule-optimization-iteration:{candidate_node_id}:{receipt.receipt_digest}"
        )
        # Successful pre-bounded schedules used the full candidate ID and receipt.
        # Keep their replay lookup so retries do not create a second iteration.
        if self.graph.command_response(legacy_command_id) is not None:
            return {"status": "SCHEDULED", "node_id": next_node_id, "replayed": True}
        command_id = _iteration_schedule_command_id(
            candidate_node_id, receipt.receipt_digest,
        )
        if self.graph.command_response(command_id) is not None:
            return {"status": "SCHEDULED", "node_id": next_node_id, "replayed": True}
        self.graph.mutate(MutateGraph(
            command_id=command_id, idempotency_key=command_id,
            expected_graph_revision=self.graph.graph_revision(),
            changes=(
                AddNode(type="AddNode", node_id=next_node_id, phase="OPTIMIZATION",
                        payload={
                            "source_snapshot_id": champion_id,
                            "hypothesis_id": task_payload["hypothesis_id"],
                            "hypothesis": task_payload["hypothesis"],
                            "evidence_refs": [evidence_ref],
                            "research_source": candidate_payload.get("research_source"),
                            "dev_summary": dev_summary,
                            "owner_approved_task": False,
                            "candidate_iteration": next_iteration,
                        }),
                AddEdge(type="AddEdge", source_id=next_node_id,
                        target_id=candidate_node_id, edge_type="DERIVED_FROM"),
            ),
        ))
        return {"status": "SCHEDULED", "node_id": next_node_id,
                "candidate_iteration": next_iteration, "replayed": False}

    def run_campaign(
        self, *, visible_paths: list[str] | tuple[str, ...],
        write_paths: list[str] | tuple[str, ...] | None = None,
        model_reply: OptimizerModelReply | None = None,
        integration_verifier_executor: Any | None = None,
        max_steps: int | None = 20,
        benchmark_time_only: bool = False,
        worker_id: str = "v2-optimization",
        deadline_stop_requested: Callable[[], bool] | None = None,
        deadline_epoch: float | None = None,
        deadline_cleanup_handoff: bool = False,
        promotion_handoff: Callable[[], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Run scheduler-selected Optimization/evaluation/verification steps.

        Every step is committed through the durable queue before the scheduler
        is consulted again. The caller supplies pinned role transports but
        cannot select a lane or bypass the trusted evaluator.
        """
        if not isinstance(benchmark_time_only, bool):
            raise V2OptimizationError("benchmark_time_only must be a boolean")
        control_revision = (
            int(self.queue.campaign_control(self.campaign_id)["revision"])
            if hasattr(self.queue, "campaign_control") else None
        )
        if benchmark_time_only and deadline_epoch is None:
            raise V2OptimizationError("Time Only requires its inherited deadline for authority admission fencing")
        if deadline_epoch is not None:
            if (isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float))
                    or not math.isfinite(deadline_epoch) or deadline_epoch <= 0):
                raise V2OptimizationError("deadline_epoch must be a positive finite timestamp")
            self.graph.set_admission_deadline(self.campaign_id, float(deadline_epoch))
            self.queue.set_campaign_admission_deadline(self.campaign_id, float(deadline_epoch))
        step_ceiling = 100 if not benchmark_time_only else None
        if (max_steps is None and not benchmark_time_only) or (
            max_steps is not None and (isinstance(max_steps, bool)
                or not isinstance(max_steps, int) or max_steps < 1
                or (step_ceiling is not None and max_steps > step_ceiling))
        ):
            raise V2OptimizationError("max_steps must be a positive integer outside Time Only")
        steps: list[dict[str, Any]] = []
        while max_steps is None or len(steps) < max_steps:
            plan = self.plan()
            if ((deadline_epoch is not None and time.time() >= deadline_epoch)
                    or (deadline_stop_requested is not None and deadline_stop_requested())):
                if not benchmark_time_only:
                    raise V2OptimizationError("deadline stop is only supported in Time Only")
                self.stop(reason="campaign deadline reached")
                return self._finish_campaign_run({
                    "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                    "steps_this_call": len(steps), "steps": steps,
                    "graph_revision": plan.graph_revision,
                })
            if promotion_handoff is not None:
                checkpoint = promotion_handoff()
                if checkpoint is not None:
                    if not isinstance(checkpoint, dict):
                        raise V2OptimizationError("promotion handoff checkpoint is malformed")
                    handoff_step = {"status": "T2_PROMOTION_HANDOFF",
                                    "promotion": checkpoint}
                    steps.append(handoff_step)
                    return self._finish_campaign_run({
                        "status": "T2_PROMOTION_HANDOFF",
                        "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": plan.graph_revision,
                        "t2_promotion_handoff": checkpoint,
                    })
            # A disposition is committed before its graph follow-up. Repair the
            # second half after a crash only while the inherited deadline lives.
            if benchmark_time_only and deadline_epoch is not None:
                try:
                    self._repair_completed_invalid_optimizer_followups(
                        deadline_epoch=deadline_epoch,
                    )
                    self._repair_unknown_candidate_followups(deadline_epoch=deadline_epoch)
                except (GraphStoreError, WorkerAdmissionDeadlineError):
                    if time.time() < deadline_epoch:
                        raise
                    self.stop(reason="campaign deadline reached during graph admission")
                    return self._finish_campaign_run({
                        "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": self.graph.graph_revision(),
                    })
                plan = self.plan()
            if not plan.candidates:
                if plan.reason in {"ALL_NODES_COMPLETE", "CANDIDATE_ITERATION_LIMIT"}:
                    result = {
                        "status": plan.reason, "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": plan.graph_revision,
                    }
                    result["holdout"] = self._finalize_holdout(worker_id=worker_id)
                    return self._finish_campaign_run(result)
                return self._finish_campaign_run({
                    "status": plan.reason, "campaign_id": self.campaign_id,
                    "steps_this_call": len(steps), "steps": steps,
                    "graph_revision": plan.graph_revision,
                })
            try:
                result = self.run_one(
                    visible_paths=visible_paths, write_paths=write_paths,
                    model_reply=model_reply,
                    integration_verifier_executor=integration_verifier_executor,
                    worker_id=worker_id, control_revision=control_revision,
                )
            except EvaluatorDeadlineAdmissionClosed:
                if not benchmark_time_only or deadline_epoch is None:
                    raise
                steps.append({
                    "status": "EVALUATOR_REFUSED_BEFORE_DISPATCH",
                    "reason": "INSUFFICIENT_TIME_FOR_APPROVED_DEV_WINDOW_AND_CLEANUP",
                    "deadline_epoch": deadline_epoch,
                })
                if deadline_cleanup_handoff:
                    self.stop(reason="DEV admission closed; launcher owns deadline finalization")
                    return self._finish_campaign_run({
                        "status": "DEADLINE_DRAINING", "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": self.graph.graph_revision(),
                    })
                while (remaining := deadline_epoch - time.time()) > 0:
                    time.sleep(min(remaining, 1.0))
                self.stop(reason="campaign deadline reached")
                return self._finish_campaign_run({
                    "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                    "steps_this_call": len(steps), "steps": steps,
                    "graph_revision": self.graph.graph_revision(),
                })
            except CompletedInvalidOptimizerResponse as exc:
                if not benchmark_time_only or deadline_epoch is None:
                    raise
                if time.time() >= deadline_epoch:
                    steps.append({
                        "status": "OPTIMIZER_INVALID_OUTPUT_TERMINAL",
                        "scoring": False, "job_id": exc.job_id,
                        "node_id": exc.node_id,
                        "followup": {"status": "NOT_SCHEDULED", "reason": "DEADLINE_REACHED"},
                    })
                    self.stop(reason="completed invalid optimizer response at campaign deadline")
                    return self._finish_campaign_run({
                        "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": self.graph.graph_revision(),
                    })
                try:
                    self._repair_completed_invalid_optimizer_followups(
                        deadline_epoch=deadline_epoch,
                    )
                except (GraphStoreError, WorkerAdmissionDeadlineError):
                    if time.time() < deadline_epoch:
                        raise
                    steps.append({
                        "status": "OPTIMIZER_INVALID_OUTPUT_TERMINAL",
                        "scoring": False, "job_id": exc.job_id,
                        "node_id": exc.node_id,
                        "followup": {"status": "NOT_SCHEDULED", "reason": "DEADLINE_REACHED"},
                    })
                    self.stop(reason="campaign deadline reached during invalid-output continuation admission")
                    return self._finish_campaign_run({
                        "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": self.graph.graph_revision(),
                    })
                followup = next((item for item in self.queue.completed_invalid_optimizer_followup_intents(
                    self.campaign_id) if item["job_id"] == exc.job_id), None)
                if followup is None or self.graph.command_response(followup["graph_command_id"]) is None:
                    raise V2OptimizationError(
                        "completed invalid optimizer response could not be safely continued"
                    ) from exc
                steps.append({
                    "status": "OPTIMIZER_INVALID_OUTPUT_CONTINUED",
                    "scoring": False, "job_id": exc.job_id, "node_id": exc.node_id,
                    "followup": {"status": "SCHEDULED", "node_id": followup["followup_node_id"]},
                })
                continue
            except WorkerBudgetError:
                current = self.plan()
                return self._finish_campaign_run({
                    "status": "BUDGET_EXHAUSTED", "campaign_id": self.campaign_id,
                    "steps_this_call": len(steps), "steps": steps,
                    "graph_revision": current.graph_revision,
                })
            except OptimizationLifecycleError as exc:
                unknown = exc.unknown_attempt
                if not benchmark_time_only or not isinstance(unknown, dict):
                    raise
                if deadline_epoch is None or time.time() >= deadline_epoch:
                    # Preserve UNKNOWN without inventing a deadline or a follow-up.
                    stop_status = ("DEADLINE_REACHED" if deadline_epoch is not None
                                   else "UNKNOWN_WITHOUT_INHERITED_DEADLINE")
                    stop_reason = ("DEADLINE_REACHED" if deadline_epoch is not None
                                   else "MISSING_INHERITED_DEADLINE")
                    self.queue.record_unknown_terminal_without_followup(
                        campaign_id=self.campaign_id,
                        candidate_node_id=unknown["candidate_node_id"],
                        candidate_snapshot_id=unknown["candidate_snapshot_id"],
                        job_id=unknown["job_id"], cleanup_receipt=unknown["cleanup_receipt"],
                        reason=stop_reason,
                    )
                    steps.append({
                        "status": "EVALUATOR_OUTCOME_UNKNOWN_TERMINAL",
                        "scoring": False, "candidate_node_id": unknown["candidate_node_id"],
                        "job_id": unknown["job_id"], "attempt_trace": unknown,
                        "followup": {"status": "NOT_SCHEDULED", "reason": stop_reason},
                    })
                    self.stop(reason="evaluator UNKNOWN; " + stop_reason.lower())
                    return self._finish_campaign_run({
                        "status": stop_status, "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": self.graph.graph_revision(),
                    })
                followup = self._retire_unknown_and_schedule(
                    unknown_attempt=unknown, deadline_epoch=deadline_epoch,
                )
                steps.append({
                    "status": "EVALUATOR_OUTCOME_UNKNOWN_RETIRED",
                    "scoring": False, "candidate_node_id": unknown["candidate_node_id"],
                    "job_id": unknown["job_id"], "attempt_trace": unknown,
                    "followup": followup,
                })
                continue
            except GraphStoreError:
                if deadline_epoch is None or time.time() < deadline_epoch:
                    raise
                self.stop(reason="campaign deadline reached during graph admission")
                return self._finish_campaign_run({
                    "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                    "steps_this_call": len(steps), "steps": steps,
                    "graph_revision": self.graph.graph_revision(),
                })
            except WorkerQueueError as exc:
                if (deadline_epoch is not None and time.time() >= deadline_epoch
                        and isinstance(exc, WorkerAdmissionDeadlineError)):
                    self.stop(reason="campaign deadline reached at worker dispatch admission")
                    return self._finish_campaign_run({
                        "status": "DEADLINE_REACHED", "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": self.graph.graph_revision(),
                    })
                current = self.plan()
                if current.reason in {"PAUSED", "STOP_REQUESTED"}:
                    return self._finish_campaign_run({
                        "status": current.reason, "campaign_id": self.campaign_id,
                        "steps_this_call": len(steps), "steps": steps,
                        "graph_revision": current.graph_revision,
                    })
                raise V2OptimizationError("durable Optimization worker failed") from exc
            steps.append(result)
            if result.get("status") == "BUDGET_EXHAUSTED":
                return self._finish_campaign_run({
                    "status": result["status"], "campaign_id": self.campaign_id,
                    "steps_this_call": len(steps), "steps": steps,
                    "graph_revision": self.graph.graph_revision(),
                })
        current = self.plan()
        if current.reason == "ALL_NODES_COMPLETE":
            result = {
                "status": current.reason, "campaign_id": self.campaign_id,
                "steps_this_call": len(steps), "steps": steps,
                "graph_revision": current.graph_revision,
            }
            result["holdout"] = self._finalize_holdout(worker_id=worker_id)
            return self._finish_campaign_run(result)
        return self._finish_campaign_run({
            "status": current.reason if not current.candidates else "STEP_LIMIT",
            "campaign_id": self.campaign_id,
            "steps_this_call": len(steps), "steps": steps,
            "graph_revision": current.graph_revision,
        })

    def _retire_unknown_and_schedule(self, *, unknown_attempt: dict[str, Any],
                                     deadline_epoch: float) -> dict[str, Any]:
        """Persist non-scoring UNKNOWN and create one fresh task from Champion."""
        from .champion_promotion import ChampionPromotionService

        if time.time() >= deadline_epoch:
            raise V2OptimizationError("deadline elapsed before UNKNOWN follow-up scheduling")
        candidate_node_id = unknown_attempt["candidate_node_id"]
        snapshot = self.graph.scheduling_snapshot()
        candidate = next((n for n in snapshot["nodes"] if n["node_id"] == candidate_node_id), None)
        if candidate is None or not isinstance(candidate.get("payload"), dict):
            raise V2OptimizationError("UNKNOWN candidate graph node is missing")
        payload = candidate["payload"]
        iteration = payload.get("candidate_iteration")
        if isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 1:
            raise V2OptimizationError("UNKNOWN candidate iteration is invalid")
        spec = self.graph.campaign_spec()
        if _candidate_iteration_limit_reached(spec.max_candidate_iterations, iteration):
            raise V2OptimizationError("UNKNOWN attempt exhausted candidate iteration limit")
        champion = ChampionPromotionService(
            self.graph.conn, EvaluatorProtocolAuthority(self.graph.conn),
        ).current()
        if champion["campaign_id"] != self.campaign_id:
            raise V2OptimizationError("verified Champion belongs to another campaign")
        champion_id = champion["snapshot_id"]
        git_object = _run_git(["-C", str(self.state_root / "s" / self.campaign_id /
                                           hashlib.sha256(champion_id.encode()).hexdigest()[:16]),
                              "rev-parse", "--verify", "HEAD^{commit}"], self.state_root).lower()
        if git_object != champion_id:
            raise V2OptimizationError("verified Champion Git snapshot is unavailable or mismatched")
        nodes = {n["node_id"]: n for n in snapshot["nodes"]}
        parent_id = payload.get("parent_node_id")
        visited: set[str] = set()
        task = None
        while isinstance(parent_id, str) and parent_id not in visited:
            visited.add(parent_id)
            ancestor = nodes.get(parent_id)
            if not ancestor or not isinstance(ancestor.get("payload"), dict):
                break
            ap = ancestor["payload"]
            if isinstance(ap.get("hypothesis_id"), str) and isinstance(ap.get("hypothesis"), str):
                task = ap
                break
            parent_id = ap.get("parent_node_id")
        if task is None:
            raise V2OptimizationError("approved Optimization task root is missing")
        next_iteration = iteration + 1
        new_node_id = f"optimization-task-{task['hypothesis_id']}-iteration-{next_iteration}-unknown-{unknown_attempt['job_id'][-8:]}"
        command_id = "retire-unknown-followup:" + _sha256(
            f"{self.campaign_id}\0{unknown_attempt['job_id']}\0{champion_id}".encode(),
        )
        follow_payload = {
            "source_snapshot_id": champion_id,
            "hypothesis_id": task["hypothesis_id"], "hypothesis": task["hypothesis"],
            "evidence_refs": [f"evaluator-attempt://unknown/{unknown_attempt['job_id']}"],
            "dev_summary": json.dumps({"prior_candidate_snapshot_id": unknown_attempt["candidate_snapshot_id"],
                "prior_outcome": "UNKNOWN", "scoring": False}, sort_keys=True, separators=(",", ":")),
            "owner_approved_task": False, "candidate_iteration": next_iteration,
        }
        self.queue.record_unknown_candidate_disposition(
            campaign_id=self.campaign_id, candidate_node_id=candidate_node_id,
            candidate_snapshot_id=unknown_attempt["candidate_snapshot_id"],
            job_id=unknown_attempt["job_id"], cleanup_receipt=unknown_attempt["cleanup_receipt"],
            champion_snapshot_id=champion_id, champion_revision=int(champion["revision"]),
            followup_node_id=new_node_id, graph_command_id=command_id,
            followup_payload=follow_payload, deadline_epoch=deadline_epoch,
            related_jobs=unknown_attempt.get("related_jobs", []),
        )
        try:
            self._repair_unknown_candidate_followups(deadline_epoch=deadline_epoch)
        except GraphStoreError:
            if time.time() < deadline_epoch:
                raise
        scheduled = self.graph.command_response(command_id) is not None
        return {"status": "SCHEDULED" if scheduled else "PENDING_DEADLINE_REPAIR",
                "node_id": new_node_id, "replayed": False}

    def _repair_completed_invalid_optimizer_followups(self, *, deadline_epoch: float) -> None:
        """Continue only a fully receipted invalid-JSON job, never an uncertain dispatch."""
        from .champion_promotion import ChampionPromotionError, ChampionPromotionService

        intents = {item["job_id"]: item for item in
                   self.queue.completed_invalid_optimizer_followup_intents(self.campaign_id)}
        for durable in self.queue.completed_invalid_optimizer_jobs(self.campaign_id):
            job_id = durable["job_id"]
            request = self.queue.get_job(job_id)["request"]
            failure = durable.get("result")
            node_id = failure.get("node_id") if isinstance(failure, dict) else None
            if not isinstance(node_id, str) or request.get("node_id") != node_id:
                raise V2OptimizationError("completed invalid optimizer job scope is corrupt")
            graph_command_id = intents.get(job_id, {}).get("graph_command_id")
            if graph_command_id and self.graph.command_response(graph_command_id) is not None:
                continue
            if time.time() >= deadline_epoch:
                return
            if job_id not in intents:
                spec = self.graph.campaign_spec()
                snapshot = self.graph.scheduling_snapshot()
                node = next((item for item in snapshot["nodes"]
                             if item["node_id"] == node_id), None)
                if (node is None or node["phase"] != "OPTIMIZATION"
                        or node["status"] != "READY" or not isinstance(node.get("payload"), dict)
                        or node["payload"].get("candidate_snapshot_id") is not None):
                    raise V2OptimizationError(
                        "invalid optimizer response has no side-effect-free READY task to continue"
                    )
                payload = node["payload"]
                iteration = payload.get("candidate_iteration", 1)
                if (isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 1
                        or _candidate_iteration_limit_reached(spec.max_candidate_iterations, iteration)):
                    raise V2OptimizationError("invalid optimizer response exhausted the iteration limit")
                hypothesis_id = payload.get("hypothesis_id")
                hypothesis = payload.get("hypothesis")
                if not isinstance(hypothesis_id, str) or not hypothesis_id or not isinstance(hypothesis, str):
                    raise V2OptimizationError("invalid optimizer task lacks its pinned hypothesis")
                champion_service = ChampionPromotionService(
                    self.graph.conn, EvaluatorProtocolAuthority(self.graph.conn),
                )
                try:
                    champion = champion_service.current()
                except ChampionPromotionError:
                    # A fresh Optimization child has a pinned source snapshot
                    # before it has any scored candidate, so it may not yet
                    # have a Champion row. A conclusively settled invalid
                    # response can continue non-scoring from that exact
                    # durable source; never seed from a candidate or recover
                    # a missing pointer when promotion evidence already exists.
                    history_count = self.graph.conn.execute(
                        "SELECT COUNT(*) FROM champion_promotion_history",
                    ).fetchone()[0]
                    metric_count = self.graph.conn.execute(
                        "SELECT COUNT(*) FROM champion_metric_state",
                    ).fetchone()[0]
                    integration_count = self.graph.conn.execute(
                        "SELECT COUNT(*) FROM evaluator_integration_receipts",
                    ).fetchone()[0]
                    source_snapshot_id = request.get("source_snapshot_id")
                    if (history_count or metric_count or integration_count
                            or not isinstance(source_snapshot_id, str)
                            or len(source_snapshot_id) not in {40, 64}
                            or any(ch not in "0123456789abcdef" for ch in source_snapshot_id)
                            or payload.get("source_snapshot_id") != source_snapshot_id):
                        raise V2OptimizationError(
                            "completed invalid optimizer response has no safe initial Champion baseline"
                        )
                    source_root = (self.state_root / "s" / self.campaign_id /
                                   hashlib.sha256(source_snapshot_id.encode()).hexdigest()[:16])
                    if _run_git(
                            ["-C", str(source_root), "rev-parse", "--verify", "HEAD^{commit}"],
                            self.state_root).lower() != source_snapshot_id:
                        raise V2OptimizationError(
                            "completed invalid optimizer source snapshot is unavailable or mismatched"
                        )
                    champion = champion_service.initialize(
                        campaign_id=self.campaign_id,
                        source_snapshot_id=source_snapshot_id,
                    )
                if champion["campaign_id"] != self.campaign_id:
                    raise V2OptimizationError("verified Champion belongs to another campaign")
                champion_id = champion["snapshot_id"]
                champion_root = (self.state_root / "s" / self.campaign_id /
                                 hashlib.sha256(champion_id.encode()).hexdigest()[:16])
                if _run_git(["-C", str(champion_root), "rev-parse", "--verify", "HEAD^{commit}"],
                            self.state_root).lower() != champion_id:
                    raise V2OptimizationError("verified Champion Git snapshot is unavailable or mismatched")
                identity = _sha256(
                    f"{self.campaign_id}\0{job_id}\0{champion_id}\0{champion['revision']}".encode(),
                )
                followup_node_id = "optimization-invalid-followup-" + _sha256(job_id.encode())[:24]
                command_id = "completed-invalid-followup:" + identity
                followup_payload = {
                    "source_snapshot_id": champion_id,
                    "hypothesis_id": hypothesis_id, "hypothesis": hypothesis,
                    "evidence_refs": [f"optimizer-response://completed-invalid/{job_id}"],
                    "dev_summary": json.dumps({
                        "prior_job_id": job_id,
                        "prior_outcome": "COMPLETED_INVALID_MODEL_RESPONSE",
                        "scoring": False,
                    }, sort_keys=True, separators=(",", ":")),
                    "owner_approved_task": False,
                    "candidate_iteration": iteration + 1,
                }
                intent = self.queue.record_completed_invalid_optimizer_followup(
                    campaign_id=self.campaign_id, job_id=job_id, node_id=node_id,
                    champion_snapshot_id=champion_id,
                    champion_revision=int(champion["revision"]),
                    followup_node_id=followup_node_id, graph_command_id=command_id,
                    followup_payload=followup_payload, deadline_epoch=deadline_epoch,
                )
                intents[job_id] = intent
            intent = intents[job_id]
            if time.time() >= deadline_epoch:
                return
            current = ChampionPromotionService(
                self.graph.conn, EvaluatorProtocolAuthority(self.graph.conn),
            ).current()
            if (current["campaign_id"] != self.campaign_id
                    or current["snapshot_id"] != intent["champion_snapshot_id"]
                    or int(current["revision"]) != int(intent["champion_revision"])):
                raise V2OptimizationError("verified Champion changed before invalid-output follow-up repair")
            command_id = intent["graph_command_id"]
            if self.graph.command_response(command_id) is None:
                self.graph.mutate(MutateGraph(
                    command_id=command_id, idempotency_key=command_id,
                    expected_graph_revision=self.graph.graph_revision(),
                    changes=(
                        AddNode(type="AddNode", node_id=intent["followup_node_id"],
                                phase="OPTIMIZATION", payload=intent["followup_payload"]),
                        AddEdge(type="AddEdge", source_id=intent["followup_node_id"],
                                target_id=node_id, edge_type="DERIVED_FROM"),
                    ),
                ))

    def _repair_unknown_candidate_followups(self, *, deadline_epoch: float) -> None:
        # Register the same immutable authority fence even when repair is
        # invoked directly during recovery, before considering any intent.
        self.graph.set_admission_deadline(self.campaign_id, deadline_epoch)
        self.queue.set_campaign_admission_deadline(self.campaign_id, deadline_epoch)
        for disposition in self.queue.candidate_dispositions(self.campaign_id):
            if self.graph.command_response(disposition["graph_command_id"]) is not None:
                continue
            if time.time() >= deadline_epoch:
                return
            if hasattr(self.graph, "conn"):
                from .champion_promotion import ChampionPromotionService

                current = ChampionPromotionService(
                    self.graph.conn, EvaluatorProtocolAuthority(self.graph.conn),
                ).current()
                if (current["campaign_id"] != self.campaign_id
                        or current["snapshot_id"] != disposition["champion_snapshot_id"]
                        or int(current["revision"]) != int(disposition["champion_revision"])):
                    raise V2OptimizationError("verified Champion changed before UNKNOWN follow-up repair")
            champion_root = (self.state_root / "s" / self.campaign_id /
                             hashlib.sha256(disposition["champion_snapshot_id"].encode()).hexdigest()[:16])
            if _run_git(["-C", str(champion_root), "rev-parse", "--verify", "HEAD^{commit}"],
                        self.state_root).lower() != disposition["champion_snapshot_id"]:
                raise V2OptimizationError("UNKNOWN follow-up Champion Git snapshot is unavailable")
            self.graph.mutate(MutateGraph(
                command_id=disposition["graph_command_id"],
                idempotency_key=disposition["graph_command_id"],
                expected_graph_revision=self.graph.graph_revision(),
                changes=(
                    AddNode(type="AddNode", node_id=disposition["followup_node_id"],
                            phase="OPTIMIZATION", payload=disposition["followup_payload"]),
                    AddEdge(type="AddEdge", source_id=disposition["followup_node_id"],
                            target_id=disposition["candidate_node_id"], edge_type="DERIVED_FROM"),
                ),
            ))

    def _finalize_holdout(self, *, worker_id: str) -> dict[str, Any]:
        """Run trusted HOLDOUT once the scheduler has completed every node.

        HOLDOUT receipts are returned only in the owner report. They never
        become graph evidence or feed a scheduler, verifier, or agent context.
        Deterministic evaluator job IDs make a retry after a process restart
        reuse completed work; an indeterminate job fails closed.
        """
        from .champion_promotion import ChampionPromotionError, ChampionPromotionService
        from .trusted_evaluator import EvaluatorRunReceiptV1, TrustedEvaluatorError

        spec = self.graph.campaign_spec()
        authority = EvaluatorProtocolAuthority(self.graph.conn)
        proposal, _ = authority.approved_protocol(spec.evaluation.approval_digest)
        if not any(item.tier == "holdout" for item in proposal.protocol.tiers):
            # Public-only evaluators (for example a Harbor validation MCP
            # service) must never be relabeled as HOLDOUT. Record the explicit
            # absence in the owner report without dispatching another evaluator
            # job or touching Harbor's private verifier.
            return {
                "status": "NOT_CONFIGURED", "tier": "holdout",
                "protocol_digest": proposal.protocol.content_digest(),
                "reason": "The independently approved evaluator protocol has no HOLDOUT tier; none was run.",
            }
        source_snapshot_id = proposal.protocol.source_snapshot_id
        champion_service = ChampionPromotionService(self.graph.conn, authority)
        try:
            champion = champion_service.current()
        except ChampionPromotionError:
            champion = champion_service.initialize(
                campaign_id=self.campaign_id, source_snapshot_id=source_snapshot_id,
            )
        if champion["campaign_id"] != self.campaign_id:
            raise V2OptimizationError("HOLDOUT champion belongs to a different campaign")
        try:
            existing = self.graph.conn.execute(
                "SELECT receipt_json FROM evaluator_run_receipts "
                "WHERE campaign_id=? AND candidate_snapshot_id=? ORDER BY rowid DESC",
                (self.campaign_id, champion["snapshot_id"]),
            ).fetchall()
            receipt = next((json.loads(row[0]) for row in existing
                            if json.loads(row[0]).get("tier") == "holdout"), None)
            if receipt is not None:
                receipt_model = EvaluatorRunReceiptV1.model_validate(receipt)
                return {
                    "status": "VERIFIED", "tier": "holdout",
                    "candidate_snapshot_id": receipt["candidate_snapshot_id"],
                    "receipt_digest": receipt["receipt_digest"],
                    "case_count": receipt["case_count"],
                    "repeatability_runs": receipt["repeatability_runs"],
                    "tier_manifest_sha256": receipt["tier_manifest_sha256"],
                    "metric": self.trusted_evaluator.owner_metric_summary(receipt_model),
                    "replayed": True,
                }
            job_ids = self.trusted_evaluator.enqueue_repeatability(
                candidate_snapshot_id=champion["snapshot_id"], tier="holdout",
            )
            for job_id in job_ids:
                job = self.queue.get_job(job_id)
                if job["state"] == "READY":
                    self.trusted_evaluator.run_one(job_id, worker_id=worker_id)
                elif job["state"] != "COMPLETED":
                    raise V2OptimizationError(
                        f"HOLDOUT job is {job['state']}; result is indeterminate"
                    )
            receipt = self.trusted_evaluator.finalize_repeatability(job_ids)
        except (TrustedEvaluatorError, WorkerQueueError) as exc:
            raise V2OptimizationError(
                f"trusted HOLDOUT finalization failed closed: {exc}"
            ) from exc
        if receipt.tier != "holdout" or receipt.candidate_snapshot_id != champion["snapshot_id"]:
            raise V2OptimizationError("HOLDOUT receipt is outside the final champion scope")
        return {
            "status": "VERIFIED", "tier": "holdout",
            "candidate_snapshot_id": receipt.candidate_snapshot_id,
            "receipt_digest": receipt.receipt_digest,
            "case_count": receipt.case_count,
            "repeatability_runs": receipt.repeatability_runs,
            "tier_manifest_sha256": receipt.tier_manifest_sha256,
            "metric": self.trusted_evaluator.owner_metric_summary(receipt),
        }

    def _finish_campaign_run(self, result: dict[str, Any]) -> dict[str, Any]:
        """Persist a bounded public Optimization outcome after each run call."""
        snapshot = self.graph.scheduling_snapshot()
        nodes = []
        for node in snapshot["nodes"]:
            payload = node["payload"]
            transition = payload.get("last_phase_transition", {})
            nodes.append({
                "node_id": node["node_id"], "phase": node["phase"],
                "status": node["status"],
                "candidate_snapshot_id": payload.get("candidate_snapshot_id"),
                "source_snapshot_id": payload.get("source_snapshot_id"),
                "hypothesis_id": payload.get("hypothesis_id"),
                "hypothesis": payload.get("hypothesis"),
                "rationale": payload.get("candidate_rationale"),
                "changed_paths": list(payload.get("changed_paths", ())),
                "candidate_iteration": payload.get("candidate_iteration"),
                "research_source": payload.get("research_source"),
                "guard": transition.get("guard"),
                "evidence_refs": list(dict.fromkeys((*payload.get("evidence_refs", ()),
                                                     *transition.get("evidence_refs", ())))),
            })
        spec = self.graph.campaign_spec()
        from .champion_promotion import ChampionPromotionError, ChampionPromotionService

        try:
            champion_report = ChampionPromotionService(
                self.graph.conn, EvaluatorProtocolAuthority(self.graph.conn),
            ).current()
        except ChampionPromotionError:
            champion_report = None
        current_champion = champion_report
        if result["status"] == "DEADLINE_FINALIZED":
            champion_report = self._best_verified_dev_promotion()
            if champion_report is None:
                result["status"] = "DEADLINE_NO_VERIFIED_CHAMPION"
        baseline_candidate_delta = self._build_baseline_candidate_delta(champion_report)
        if result["status"] == "DEADLINE_FINALIZED" and baseline_candidate_delta.get("status") != "VERIFIED":
            raise V2OptimizationError("deadline-selected promotion lacks verified DEV comparison")
        evaluation_receipts = []
        for row in self.graph.conn.execute(
            "SELECT receipt_digest,candidate_snapshot_id,receipt_json "
            "FROM evaluator_run_receipts WHERE campaign_id=? ORDER BY rowid",
            (self.campaign_id,),
        ):
            receipt = json.loads(row["receipt_json"])
            if receipt.get("tier") not in {"dev", "validation"}:
                continue
            from .trusted_evaluator import EvaluatorRunReceiptV1
            durable_receipt = EvaluatorRunReceiptV1.model_validate(receipt)
            evaluation_receipts.append({
                "receipt_digest": row["receipt_digest"],
                "candidate_snapshot_id": row["candidate_snapshot_id"],
                "tier": receipt["tier"], "result_digest": receipt["result_digest"],
                "metric": (self.trusted_evaluator.public_dev_metric_summary(durable_receipt)
                           if receipt["tier"] == "dev" else None),
                "budget_proofs": [{"receipt_digest": proof.receipt_digest,
                                   "actual_amount": proof.actual_amount,
                                   "actual_usage": proof.actual_usage}
                                  for proof in durable_receipt.budget_proofs],
            })
        integration_evidence = [
            {"evidence_digest": row["evidence_digest"], "decision": row["decision"],
             "baseline_run_receipt_digest": row["baseline_run_receipt_digest"],
             "candidate_run_receipt_digest": row["candidate_run_receipt_digest"]}
            for row in self.graph.conn.execute(
                "SELECT evidence_digest,decision,baseline_run_receipt_digest,"
                "candidate_run_receipt_digest FROM evaluator_integration_evidence "
                "WHERE campaign_id=? ORDER BY rowid", (self.campaign_id,),
            )
        ]
        research_decision = None
        source_task = getattr(spec, "optimization_task", None)
        if spec.parent is not None and source_task is not None:
            from .graph_store import GraphRepository
            from .registry import CampaignRegistry, assert_safe_campaign_db
            from .research_tree import ResearchTree

            task = source_task
            if task.source_campaign_id != spec.parent.parent_campaign_id:
                raise V2OptimizationError("research task source differs from child lineage")
            source_repo = Path(spec.source_repo)
            registry = CampaignRegistry(source_repo, RuntimePaths.for_repo(source_repo, Path(self.queue.path).parent))
            try:
                parent_state, parent_id = registry.resolve_readonly(task.source_campaign_id)
                if parent_id != task.source_campaign_id:
                    raise V2OptimizationError("research source campaign identity changed")
                parent_db = parent_state / "campaign.sqlite3"
                assert_safe_campaign_db(parent_db)
                if not parent_db.is_file():
                    raise V2OptimizationError("research source campaign database is missing")
                parent_graph = GraphRepository.open(str(parent_db))
                try:
                    if (parent_graph.campaign_id != task.source_campaign_id
                            or (spec.parent.parent_spec_hash is not None
                                and parent_graph.campaign_spec().approved_hash() != spec.parent.parent_spec_hash)):
                        raise V2OptimizationError("research source campaign spec differs from child lineage")
                    tree = ResearchTree(graph=parent_graph, queue=self.queue,
                                        campaign_id=task.source_campaign_id, state_root=parent_state)
                    source = next((node for node in parent_graph.scheduling_snapshot()["nodes"]
                                   if node["node_id"] == task.source_node_id), None)
                    if source is None or source["payload"].get("completion_evidence", {}).get("job_id") != task.source_job_id:
                        raise V2OptimizationError("research source job differs from child task")
                    research_decision = tree.research_decision(task.source_node_id)
                    selected = next((item for item in research_decision["alternatives"]
                                     if item["id"] == task.hypothesis_id), None)
                    if (research_decision["portfolio_sha256"] != task.source_artifact_sha256
                            or research_decision["selected_hypothesis_id"] != task.hypothesis_id
                            or selected is None or selected.get("hypothesis") != task.hypothesis):
                        raise V2OptimizationError("research portfolio differs from the frozen child task")
                    # Attach only a committed independent verifier transition;
                    # ordinary DEV and UNKNOWN outcomes are not approvals.
                    for candidate_node in snapshot["nodes"]:
                        transition = candidate_node["payload"].get("last_phase_transition", {})
                        if transition.get("guard") not in {"VERIFIED_RESULT", "REGRESSION_FAILED"}:
                            continue
                        integration_refs = [ref for ref in transition.get("evidence_refs", ())
                                            if isinstance(ref, str) and ref.startswith("integration://receipt/")]
                        for ref in integration_refs:
                            tree.record_evaluation(task.source_node_id, self.campaign_id,
                                                   ref.removeprefix("integration://receipt/"))
                finally:
                    parent_graph.close()
            except V2OptimizationError:
                raise
            except Exception as exc:
                raise V2OptimizationError("research decision provenance cannot be rebuilt") from exc
        decision_trace = []
        for item in nodes:
            candidate_id = item.get("candidate_snapshot_id")
            if candidate_id is None:
                continue
            receipts = [row for row in evaluation_receipts if row["candidate_snapshot_id"] == candidate_id]
            receipt_ids = {row["receipt_digest"] for row in receipts}
            evaluations = [row for row in integration_evidence
                           if row["candidate_run_receipt_digest"] in receipt_ids]
            # Core integration evidence alone is not independent verification.
            decision = ("ACCEPTED" if item["guard"] == "VERIFIED_RESULT" else
                        "REJECTED" if item["guard"] == "REGRESSION_FAILED" else "PENDING")
            refs = list(item["evidence_refs"])
            refs.extend("evaluator://receipt/" + row["receipt_digest"] for row in receipts)
            source = item.get("research_source")
            if isinstance(source, dict) and isinstance(source.get("portfolio_sha256"), str):
                refs.append("artifact://sha256/" + source["portfolio_sha256"])
            item_decision = (research_decision if source_task is not None
                             and item.get("hypothesis_id") == source_task.hypothesis_id else None)
            if item_decision is not None:
                refs.append("artifact://sha256/" + item_decision["portfolio_sha256"])
                refs.extend(ref for alternative in item_decision["alternatives"]
                            for ref in alternative["resolved_evidence_refs"])
            has_dev_outcome = any(row["tier"] == "dev" and row["metric"] is not None
                                  and row["budget_proofs"] for row in receipts)
            complete = (all((item["hypothesis_id"], item["rationale"], item["source_snapshot_id"], refs))
                        and item_decision is not None and has_dev_outcome
                        and (decision != "ACCEPTED" or bool(evaluations)))
            trace_status = ("PENDING_EVALUATION" if decision == "PENDING" else
                            "AVAILABLE" if complete else "UNAVAILABLE_LEGACY_FIELDS")
            decision_trace.append({**item, "decision": decision, "evidence_refs": list(dict.fromkeys(refs)),
                                   "evaluation_receipts": receipts, "integration_evidence": evaluations,
                                   "trace_status": trace_status,
                                   "research_decision": (item_decision or {
                                       "status": "UNAVAILABLE", "alternatives": [],
                                       "unavailable_reason": "Legacy child has no frozen Researcher task"})})
        _validate_decision_trace_coverage(nodes, decision_trace)
        _validate_decision_trace_references(
            decision_trace, campaign_id=self.campaign_id,
            conn=self.graph.conn,
        )
        provider_calls = _provider_call_summaries(self.graph.conn)
        report = {
            "schema_version": 1, "campaign_id": self.campaign_id,
            "mode": "OPTIMIZATION", "goal": spec.goal,
            "status": result["status"], "graph_revision": snapshot["graph_revision"],
            "steps": result.get("steps", []), "nodes": nodes,
            "decision_trace": decision_trace,
            "evaluation_receipts": evaluation_receipts,
            "baseline_candidate_delta": baseline_candidate_delta,
            "integration_evidence": integration_evidence,
            "provider_calls": provider_calls,
            "terminal_unknown_attempts": self.queue.candidate_dispositions(self.campaign_id),
            "parent": spec.parent.model_dump(mode="json") if spec.parent else None,
            "champion": champion_report,
            **({"current_champion": current_champion,
                "selection_policy": "BEST_VERIFIED_PUBLIC_DEV_PROMOTION"}
               if result["status"].startswith("DEADLINE_") else {}),
            "verification": [step for step in result.get("steps", [])
                             if str(step.get("status", "")).startswith("INDEPENDENT_VERIFICATION_")],
            "limitations": [
                "Exploration evidence remains unverified PUBLIC_DEV evidence.",
                "This report contains public receipt references and no private evaluator data.",
            ],
            "as_of": utc_now(),
        }
        if result.get("holdout") is not None:
            report["holdout"] = result["holdout"]
        reports = self.state_root / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        target = reports / f"v2-optimization-{self.campaign_id}.json"
        raw = (json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        _atomic_write_report(target, raw)
        markdown_target = target.with_suffix(".md")
        _atomic_write_report(
            markdown_target, _render_final_report_markdown(report).encode("utf-8"),
        )
        result["report_markdown_path"] = str(markdown_target)
        if spec.parent is not None:
            from .registry import CampaignRegistry, RegistryError

            source_repo = Path(spec.source_repo)
            # The worker queue points at the exact project registry selected by
            # the CLI, including an operator-supplied --state-dir. Reconstruct
            # RuntimePaths from that registry so parent lookup stays inside the
            # same durable campaign store as this child.
            registry_root = Path(self.queue.path).resolve().parent
            registry_paths = RuntimePaths.for_repo(source_repo, registry_root)
            parent_campaign_id = spec.parent.parent_campaign_id
            try:
                parent_state, _ = CampaignRegistry(
                    source_repo, paths=registry_paths,
                ).resolve_readonly(parent_campaign_id)
            except RegistryError:
                # Direct runtime integrations can place the child queue outside
                # the project registry (for example, a prepared benchmark
                # campaign). Preserve the CLI-selected registry as first choice,
                # then resolve an existing parent from the repository default.
                default_paths = RuntimePaths.for_repo(source_repo)
                if default_paths.root == registry_paths.root:
                    raise
                parent_state, _ = CampaignRegistry(
                    source_repo, paths=default_paths,
                ).resolve_readonly(parent_campaign_id)
            parent_db = parent_state / "campaign.sqlite3"
            parent_provider_calls = []
            verifier_row = None
            owner_row = None
            if parent_db.is_symlink():
                raise V2OptimizationError("parent campaign database is unsafe")
            if parent_db.is_file():
                parent_conn = sqlite3.connect(parent_db.resolve().as_uri() + "?mode=ro", uri=True)
                parent_conn.row_factory = sqlite3.Row
                try:
                    parent_identity = parent_conn.execute(
                        "SELECT spec_hash FROM campaigns WHERE id=1",
                    ).fetchone()
                    parent_spec_hash = getattr(spec.parent, "parent_spec_hash", None)
                    if (parent_identity is None or (parent_spec_hash is not None
                            and parent_identity["spec_hash"] != parent_spec_hash)):
                        raise V2OptimizationError(
                            "parent campaign spec identity does not match frozen child lineage",
                        )
                    parent_provider_calls = _provider_call_summaries(parent_conn)
                    tables = {row[0] for row in parent_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'",
                    )}
                    verifier_row = (parent_conn.execute(
                        "SELECT proposal_digest,protocol_digest,approval_digest,decision,receipt_digest "
                        "FROM evaluator_verifier_receipts WHERE campaign_id=? "
                        "ORDER BY rowid DESC LIMIT 1", (spec.parent.parent_campaign_id,),
                    ).fetchone() if "evaluator_verifier_receipts" in tables else None)
                    pivot_decision_id = getattr(spec.parent, "pivot_decision_id", None)
                    if pivot_decision_id and "v2_pivot_decisions" in tables:
                        owner_row = parent_conn.execute(
                            "SELECT proposal_id,digest,decision,status FROM v2_pivot_decisions "
                            "WHERE request_id=?", (pivot_decision_id,),
                        ).fetchone()
                finally:
                    parent_conn.close()
            parent_report_path = (parent_state / "reports" /
                                  f"v2-exploration-{spec.parent.parent_campaign_id}.json")
            exploration_report = None
            if parent_report_path.is_file():
                exploration_report = json.loads(parent_report_path.read_text(encoding="utf-8"))
            else:
                parent_db = parent_state / "campaign.sqlite3"
                if parent_db.is_file():
                    from .graph_store import GraphRepository

                    parent_conn = sqlite3.connect(parent_db.resolve().as_uri() + "?mode=ro", uri=True)
                    try:
                        parent_graph = GraphRepository(parent_conn)
                        if parent_graph.campaign_id != spec.parent.parent_campaign_id:
                            raise V2OptimizationError("parent graph campaign identity does not match frozen child lineage")
                        parent_snapshot = parent_graph.scheduling_snapshot()
                        parent_spec = parent_graph.campaign_spec()
                        exploration_report = {
                            "schema_version": 1,
                            "campaign_id": spec.parent.parent_campaign_id,
                            "goal": parent_spec.goal,
                            "status": "PERSISTED_GRAPH_SNAPSHOT",
                            "scientific_conclusion": (
                                "No verified scientific conclusion is asserted; parent findings are unverified PUBLIC_DEV evidence."
                            ),
                            "completed_experiments": [
                                {
                                    "node_id": node["node_id"],
                                    "evidence_refs": node["payload"].get("completion_evidence", {}).get("evidence_refs", []),
                                    "limitations": node["payload"].get("completion_evidence", {}).get("limitations", []),
                                }
                                for node in parent_snapshot["nodes"]
                                if node["status"] == "COMPLETED"
                                and isinstance(node["payload"].get("completion_evidence"), dict)
                            ],
                            "graph_revision": parent_snapshot["graph_revision"],
                            "source": "READ_ONLY_CAMPAIGN_GRAPH",
                        }
                    finally:
                        parent_conn.close()
            if (isinstance(exploration_report, dict)
                    and exploration_report.get("status") == "PROTOCOL_REVIEW_PENDING"
                    and verifier_row is not None
                    and verifier_row["decision"] == "APPROVE"):
                exploration_report = dict(exploration_report)
                exploration_report["status_at_exploration_stop"] = "PROTOCOL_REVIEW_PENDING"
                exploration_report["status"] = "PROTOCOL_APPROVED"
                exploration_report["protocol_review"] = {
                    "status": "APPROVED",
                    "proposal_digest": verifier_row["proposal_digest"],
                    "protocol_digest": verifier_row["protocol_digest"],
                    "approval_digest": verifier_row["approval_digest"],
                    "receipt_digest": verifier_row["receipt_digest"],
                }
            if isinstance(exploration_report, dict) and owner_row is not None:
                exploration_report = dict(exploration_report)
                exploration_report["owner_pivot"] = {
                    "status": owner_row["status"],
                    "decision": owner_row["decision"],
                    "proposal_id": owner_row["proposal_id"],
                    "proposal_digest": owner_row["digest"],
                }
            final_report = {
                "schema_version": 1,
                "campaign_id": spec.parent.parent_campaign_id,
                "status": result["status"],
                "exploration_campaign_id": spec.parent.parent_campaign_id,
                "optimization_campaign_id": self.campaign_id,
                "campaign_terminal_status": "PENDING_PARENT_FINALIZATION",
                "exploration_report": exploration_report,
                "optimization_report": report,
                "provider_calls": [
                    {"campaign_id": spec.parent.parent_campaign_id, **call}
                    for call in parent_provider_calls
                ] + [
                    {"campaign_id": self.campaign_id, **call}
                    for call in provider_calls
                ],
                "limitations": report["limitations"] + ([] if exploration_report else [
                    "Parent Exploration report was unavailable when this Optimization run completed.",
                ]),
                "as_of": utc_now(),
            }
            parent_reports = parent_state / "reports"
            parent_reports.mkdir(parents=True, exist_ok=True)
            final_target = parent_reports / f"v2-final-{spec.parent.parent_campaign_id}.json"
            final_raw = (json.dumps(final_report, sort_keys=True, indent=2,
                                    ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_report(final_target, final_raw)
            final_markdown_target = final_target.with_suffix(".md")
            _atomic_write_report(
                final_markdown_target,
                _render_final_report_markdown(final_report).encode("utf-8"),
            )
            result["final_report_path"] = str(final_target)
            result["final_report_markdown_path"] = str(final_markdown_target)
        return {**result, "report_path": str(target),
                "report_markdown_path": str(markdown_target)}

    def _best_verified_dev_promotion(self) -> dict[str, Any] | None:
        """Rank only durable promoted PASS candidates, without new evaluation.

        The integration policy compares with the original baseline. The most
        recent promotion is therefore not necessarily the best measured one.
        """
        from .trusted_evaluator import EvaluatorRunReceiptV1

        spec = self.graph.campaign_spec()
        authority = EvaluatorProtocolAuthority(self.graph.conn)
        proposal, _ = authority.approved_protocol(spec.evaluation.approval_digest)
        protocol = proposal.protocol
        if spec.benchmark_integration_tier != "dev" or tuple(t.tier for t in protocol.tiers) != ("dev",):
            raise V2OptimizationError("deadline selection requires frozen DEV-only scope")
        rows = self.graph.conn.execute(
            "SELECT h.revision,h.promoted_snapshot_id,h.integration_receipt_digest,"
            "e.candidate_run_receipt_digest,e.baseline_run_receipt_digest "
            "FROM champion_promotion_history h JOIN evaluator_integration_receipts v "
            "ON v.receipt_digest=h.integration_receipt_digest AND v.campaign_id=h.campaign_id "
            "AND v.candidate_snapshot_id=h.promoted_snapshot_id AND v.decision='PASS' "
            "JOIN evaluator_integration_evidence e ON e.evidence_digest=v.core_evidence_digest "
            "WHERE h.campaign_id=? ORDER BY h.revision", (self.campaign_id,),
        ).fetchall()
        best = None
        best_rank = None
        for revision, candidate, integration_digest, candidate_digest, baseline_digest in rows:
            authority.require_integration_decision(
                integration_digest, decision="PASS", campaign_id=self.campaign_id,
                approval_digest=spec.evaluation.approval_digest, spec_hash=spec.approved_hash(),
                source_snapshot_id=protocol.source_snapshot_id,
                protocol_digest=protocol.content_digest(), candidate_snapshot_id=candidate,
            )
            receipt = authority.require_run_receipt(
                candidate_digest, campaign_id=self.campaign_id, spec_hash=spec.approved_hash(),
                approval_digest=spec.evaluation.approval_digest,
                protocol_digest=protocol.content_digest(), candidate_snapshot_id=candidate,
            )
            baseline = authority.require_run_receipt(
                baseline_digest, campaign_id=self.campaign_id, spec_hash=spec.approved_hash(),
                approval_digest=spec.evaluation.approval_digest,
                protocol_digest=protocol.content_digest(), candidate_snapshot_id=protocol.source_snapshot_id,
            )
            if (not isinstance(receipt, EvaluatorRunReceiptV1) or receipt.tier != "dev"
                    or baseline.tier != "dev"
                    or receipt.tier_manifest_sha256 != baseline.tier_manifest_sha256
                    or receipt.case_count != baseline.case_count):
                raise V2OptimizationError("deadline promotion has inconsistent DEV scope")
            metric = self.trusted_evaluator.public_dev_metric_summary(receipt)
            rank = metric["value"] if protocol.direction == "MAXIMIZE" else -metric["value"]
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best = {"campaign_id": self.campaign_id, "snapshot_id": candidate,
                        "revision": revision, "candidate_run_receipt_digest": candidate_digest,
                        "baseline_run_receipt_digest": baseline_digest,
                        "integration_receipt_digest": integration_digest}
        return best

    def _build_baseline_candidate_delta(self, champion_report: dict[str, Any] | None) -> dict[str, Any]:
        """Build an owner-only comparison using the frozen integration tier."""
        spec = self.graph.campaign_spec()
        integration_tier = getattr(spec, "benchmark_integration_tier", None) or "validation"
        incomplete = {
            "status": "INCOMPLETE", "tier": integration_tier,
            "comparison_table": [],
        }
        if not isinstance(champion_report, dict):
            return {**incomplete, "reason": "campaign has no pinned champion"}
        champion_id = champion_report.get("snapshot_id")
        if not isinstance(champion_id, str):
            return {**incomplete, "reason": "champion snapshot identity is unavailable"}

        from .evaluator_verification import EvaluatorProtocolAuthority
        from .trusted_evaluator import EvaluatorRunReceiptV1

        authority = EvaluatorProtocolAuthority(self.graph.conn)
        proposal, _ = authority.approved_protocol(spec.evaluation.approval_digest)
        protocol = proposal.protocol
        if champion_id != protocol.source_snapshot_id:
            self.trusted_evaluator._snapshot_files(
                spec, protocol.source_snapshot_id, champion_id,
            )
        receipt_rows = self.graph.conn.execute(
            "SELECT receipt_json FROM evaluator_run_receipts "
            "WHERE campaign_id=? ORDER BY rowid",
            (self.campaign_id,),
        ).fetchall()
        receipts = []
        for row in receipt_rows:
            try:
                receipt = EvaluatorRunReceiptV1.model_validate_json(row["receipt_json"])
            except Exception:
                raise V2OptimizationError("durable evaluator receipt is malformed while building final comparison") from None
            if receipt.tier == integration_tier:
                receipts.append(receipt)
        baseline = next((item for item in reversed(receipts)
                         if item.candidate_snapshot_id == protocol.source_snapshot_id
                         and (not champion_report.get("baseline_run_receipt_digest")
                              or item.receipt_digest == champion_report["baseline_run_receipt_digest"])), None)
        candidate = next((item for item in reversed(receipts)
                          if item.candidate_snapshot_id == champion_id
                          and (not champion_report.get("candidate_run_receipt_digest")
                               or item.receipt_digest == champion_report["candidate_run_receipt_digest"])), None)
        if baseline is None or candidate is None:
            missing = []
            if baseline is None:
                missing.append(f"baseline {integration_tier.upper()} receipt")
            if candidate is None:
                missing.append(f"champion {integration_tier.upper()} receipt")
            return {**incomplete, "reason": " and ".join(missing) + " unavailable"}

        summarize = (self.trusted_evaluator.public_dev_metric_summary if integration_tier == "dev"
                     else self.trusted_evaluator.owner_validation_metric_summary)
        baseline_metric = summarize(baseline)
        candidate_metric = summarize(candidate)
        if (baseline.tier_manifest_sha256 != candidate.tier_manifest_sha256
                or baseline.case_count != candidate.case_count
                or baseline.protocol_digest != candidate.protocol_digest
                or baseline_metric["metric_id"] != candidate_metric["metric_id"]
                or baseline_metric["direction"] != candidate_metric["direction"]
                or baseline_metric["unit"] != candidate_metric["unit"]):
            raise V2OptimizationError("baseline and champion integration receipts have different frozen scopes")
        absolute_delta = candidate_metric["value"] - baseline_metric["value"]
        directional_improvement = (
            absolute_delta if candidate_metric["direction"] == "MAXIMIZE" else -absolute_delta
        )
        relative_improvement = (
            directional_improvement / abs(baseline_metric["value"]) * 100
            if baseline_metric["value"] != 0 else None
        )
        row = {
            "tier": integration_tier.upper(),
            "metric_id": candidate_metric["metric_id"],
            "metric_field": candidate_metric["metric_field"],
            "unit": candidate_metric["unit"],
            "direction": candidate_metric["direction"],
            "baseline": baseline_metric["value"],
            "candidate": candidate_metric["value"],
            "delta": absolute_delta,
            "directional_improvement": directional_improvement,
        }
        return {
            "status": "VERIFIED",
            "tier": integration_tier,
            "protocol_digest": protocol.content_digest(),
            "tier_manifest_sha256": baseline.tier_manifest_sha256,
            "case_count": baseline.case_count,
            "repeatability_runs": {
                "baseline": baseline.repeatability_runs,
                "candidate": candidate.repeatability_runs,
            },
            "baseline_receipt_digest": baseline.receipt_digest,
            "candidate_receipt_digest": candidate.receipt_digest,
            "baseline_snapshot_id": baseline.candidate_snapshot_id,
            "candidate_snapshot_id": candidate.candidate_snapshot_id,
            "baseline_metric": baseline_metric,
            "candidate_metric": candidate_metric,
            "delta": {
                "absolute": absolute_delta,
                "directional_improvement": directional_improvement,
                "relative_improvement_percent": relative_improvement,
            },
            "comparison_table": [row],
        }

    def _baseline_validation_receipt(self, *, worker_id: str):
        spec = self.graph.campaign_spec()
        if not isinstance(spec, OptimizationCampaignSpecV2):
            raise V2OptimizationError("baseline validation requires the frozen Optimization protocol")
        authority = EvaluatorProtocolAuthority(self.graph.conn)
        proposal, _ = authority.approved_protocol(spec.evaluation.approval_digest)
        source_snapshot_id = proposal.protocol.source_snapshot_id
        integration_tier = spec.benchmark_integration_tier or "validation"
        if integration_tier == "dev" and tuple(t.tier for t in proposal.protocol.tiers) != ("dev",):
            raise V2OptimizationError("DEV integration requires a DEV-only approved protocol")
        job_ids = self.trusted_evaluator.enqueue_repeatability(
            candidate_snapshot_id=source_snapshot_id, tier=integration_tier,
        )
        for job_id in job_ids:
            job = self.queue.get_job(job_id)
            if job["state"] == "READY":
                self.trusted_evaluator.run_one(job_id, worker_id=worker_id)
            elif job["state"] != "COMPLETED":
                raise V2OptimizationError(
                    f"baseline validation job is {job['state']}; result is indeterminate"
                )
        receipt = self.trusted_evaluator.finalize_repeatability(job_ids)
        if (receipt.tier != integration_tier or receipt.candidate_snapshot_id != source_snapshot_id):
            raise V2OptimizationError("baseline VALIDATION receipt is outside its frozen source scope")
        return receipt
