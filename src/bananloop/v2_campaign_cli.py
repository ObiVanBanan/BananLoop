"""Owner-facing v2 Exploration campaign creation and deadline-governed execution."""
from __future__ import annotations

import hashlib
import base64
import importlib.util
import json
import math
import os
import re
import sqlite3
import subprocess
import time
import traceback
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .budget_ledger import BudgetLedger
from .chatgpt_plan import ChatGPTPlanAuth, SIWCError
from .chatgpt_responses import (
    ChatGPTPlanProtocolVerifier, ChatGPTPlanResearcher, INSTRUCTIONS,
    INTEGRATION_VERIFIER_INSTRUCTIONS, OPTIMIZER_INSTRUCTIONS,
    PROTOCOL_VERIFIER_INSTRUCTIONS,
)
from .contracts import (
    AutonomyScopeV2, ExplorationCampaignSpecV2, OptimizationCampaignSpecV2,
    OptimizationTaskV2,
    PivotExecutionPlanV2, PivotProposal, PivotResourceRequest, RuntimePaths, utc_now,
)
from .deadlines import remaining_seconds as deadline_remaining_seconds
from .evaluator_fixture import EvaluatorFixtureV1
from .graph_store import GraphRepository
from .migrations import create_v5_graph_schema
from .registry import CampaignRegistry
from .provider_observability import (
    ProviderDispatchDeadlineExpired, check_provider_dispatch_deadline,
    record_local_http_invocation, record_provider_dispatch,
)
from .roles import RoleDefinitionV1, RoleRegistryV1, TeamManifestAuthority
from .capabilities import CapabilityPolicyV2
from .v2_research_runtime import V2ResearchRuntime, V2RuntimeError, make_researcher_invoke
from .worker_queue import DurableWorkerQueue


class V2CampaignCLIError(ValueError):
    """A v2 campaign could not be safely prepared or advanced."""


def _required_optimization_evaluator_calls(
    repeatability_runs: int, *, has_holdout: bool = True,
    candidate_iterations: int | None = 1,
) -> int:
    """Minimum evaluator jobs for one candidate lifecycle.

    A public-only protocol uses DEV plus baseline/candidate VALIDATION and must
    not synthesize or invoke a HOLDOUT tier. Existing sealed protocols retain
    their final HOLDOUT reservation by default.
    """
    if (isinstance(repeatability_runs, bool) or not isinstance(repeatability_runs, int)
            or not 1 <= repeatability_runs <= 10):
        raise V2CampaignCLIError("approved protocol repeatability count is invalid")
    if not isinstance(has_holdout, bool):
        raise V2CampaignCLIError("approved protocol HOLDOUT declaration is invalid")
    if candidate_iterations is None:
        candidate_iterations = 1
    if (isinstance(candidate_iterations, bool) or not isinstance(candidate_iterations, int)
            or not 1 <= candidate_iterations <= 5):
        raise V2CampaignCLIError("candidate iteration cap must be from 1 to 5")
    # Candidate DEV, baseline/candidate VALIDATION, optional final HOLDOUT.
    return (3 + int(has_holdout)) * repeatability_runs * candidate_iterations


def _required_optimization_agent_calls(
    optimizer_call_budget: int, integration_call_budget: int,
    candidate_iterations: int,
) -> int:
    """Check role budgets cover every candidate, then return their aggregate."""
    values = (optimizer_call_budget, integration_call_budget, candidate_iterations)
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1
           for value in values) or candidate_iterations > 5:
        raise V2CampaignCLIError("Optimization role call vector is invalid")
    if (optimizer_call_budget < candidate_iterations
            or integration_call_budget < candidate_iterations):
        raise V2CampaignCLIError("Optimization role call vector cannot fund its candidate cap")
    return optimizer_call_budget + integration_call_budget


def _optimization_hypothesis_is_executable(selected: dict[str, Any]) -> bool:
    """Require either a registered experiment or a concrete child-run plan.

    Benchmark Optimization children are themselves the experiment runner: they
    edit the pinned candidate and Core evaluates it through the approved
    protocol. Those hypotheses have no registered ``experiment_id`` because
    no separate Researcher-side experiment executor exists. Protocol-only
    ideas still cannot start a child unless they contain a falsifiable,
    evidence-producing candidate plan.
    """
    if "experiment_id" not in selected:
        return True
    experiment_id = selected.get("experiment_id")
    if isinstance(experiment_id, str) and experiment_id.strip():
        return True
    if experiment_id not in (None, ""):
        return False
    required_plan_fields = (
        "hypothesis", "next_experiment", "expected_evidence", "falsification_condition",
    )
    return all(
        isinstance(selected.get(key), str)
        and bool(selected[key].strip())
        and len(selected[key]) <= 4000
        for key in required_plan_fields
    )


def _read_benchmark_binding(goal: str) -> dict[str, Any]:
    prefix = "BANANLOOP_BENCHMARK_BINDING_V1:"
    first, separator, _rest = goal.partition("\n")
    if not separator or not first.startswith(prefix):
        raise V2CampaignCLIError("benchmark auto-pivot requires a frozen task binding in the campaign goal")
    try:
        value = json.loads(first[len(prefix):])
    except ValueError as exc:
        raise V2CampaignCLIError("benchmark task binding is malformed JSON") from exc
    fields = {
        "schema",
        "manifest_sha256", "task_id", "task_sha256", "instruction_sha256",
        "adapter_id", "execution_backend_id", "evaluator_fixture_sha256", "evaluator_bundle_sha256",
        "candidate_path", "instruction_path", "public_output_path", "public_dev_image_id",
        "metric_field", "metric_direction", "model", "permissions",
        "deadline_seconds",
    }
    if (not isinstance(value, dict) or set(value) not in (fields, fields | {"pair_image_review"})
            or value.get("schema") != "bananloop-autonomous-v01-pivot-binding-v1"):
        raise V2CampaignCLIError("benchmark task binding does not match its frozen schema")
    if "pair_image_review" in value:
        review = value["pair_image_review"]
        if (value.get("task_id") != "carps-star-discrepancy-subset-select"
                or not isinstance(review, dict)
                or set(review) != {"schema", "pair_preflight_sha256", "audit_sha256",
                                   "review_material_sha256", "authority"}
                or review.get("schema") != "bananloop-carps-pair-review-binding-v1"
                or review.get("authority") != "operator_generated_local_content_review_not_publisher_authenticated"
                or any(not isinstance(review.get(key), str)
                       or not re.fullmatch(r"[0-9a-f]{64}", review[key])
                       for key in ("pair_preflight_sha256", "audit_sha256", "review_material_sha256"))):
            raise V2CampaignCLIError("benchmark image review binding is malformed")
    for field in ("manifest_sha256", "task_sha256", "instruction_sha256",
                  "evaluator_fixture_sha256", "evaluator_bundle_sha256", "public_dev_image_id"):
        raw = value.get(field)
        if not isinstance(raw, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", raw):
            raise V2CampaignCLIError(f"benchmark binding {field} is not a SHA-256 pin")
    if (not isinstance(value.get("task_id"), str) or not value["task_id"]
            or not isinstance(value.get("adapter_id"), str)
            or not isinstance(value.get("execution_backend_id"), str)
            or not isinstance(value.get("candidate_path"), str)
            or not isinstance(value.get("instruction_path"), str)
            or not isinstance(value.get("public_output_path"), str)
            or value.get("metric_direction") not in {"MAXIMIZE", "MINIMIZE"}
            or not isinstance(value.get("metric_field"), str)
            or not isinstance(value.get("model"), str)
            or value.get("permissions") != {"read": sorted([value.get("candidate_path"), value.get("instruction_path")]),
                                             "write": [value.get("candidate_path")],
                                             "network_access": False}
            or type(value.get("deadline_seconds")) is not int
            or not 1 <= value["deadline_seconds"] <= 3600):
        raise V2CampaignCLIError("benchmark binding task, permissions, metric, or deadline are invalid")
    return value


def _minimum_fixture_optimization_evaluator_calls(
    fixture: EvaluatorFixtureV1, *, candidate_iterations: int | None = 1,
) -> int:
    """Return the cheapest complete one-candidate lifecycle allowed by a fixture."""
    has_holdout = any(tier.tier == "holdout" for tier in fixture.tiers)
    return _required_optimization_evaluator_calls(
        1, has_holdout=has_holdout, candidate_iterations=candidate_iterations,
    )


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], stderr=subprocess.PIPE, text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise V2CampaignCLIError("source repository Git operation failed") from exc


def _read_paths(repo: Path, paths: list[str]) -> tuple[str, ...]:
    if not paths or len(paths) > 16:
        raise V2CampaignCLIError("supply 1 to 16 exact --read-path values")
    normalized: list[str] = []
    for value in paths:
        if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
            raise V2CampaignCLIError("read paths must be nonempty POSIX-relative files")
        path = PurePosixPath(value)
        if (path.is_absolute() or PureWindowsPath(value).drive
                or any(part in {".", ".."} for part in path.parts)
                or any(part.lower() == ".git" or part.lower().startswith(".env")
                       or any(marker in part.lower() for marker in (
                           "evaluator", "evaluation", "validation", "holdout",
                           "secret", "credential",
                       )) for part in path.parts)):
            raise V2CampaignCLIError("read path is absolute, protected, or traverses its repository")
        candidate = repo.joinpath(*path.parts)
        current = repo
        contains_symlink = False
        for part in path.parts:
            current = current / part
            contains_symlink = contains_symlink or current.is_symlink()
        if (contains_symlink or not candidate.is_file()
                or not candidate.resolve().is_relative_to(repo)):
            raise V2CampaignCLIError(f"read path is not a safe repository file: {value}")
        normalized.append(path.as_posix())
    if len(normalized) != len(set(normalized)):
        raise V2CampaignCLIError("read paths must be unique")
    return tuple(sorted(normalized))


def _researcher_input_fields(*, allow_registered_experiments: bool,
                             require_protocol_intent: bool = False) -> frozenset[str]:
    fields = {
        "protocol", "role_context", "visible_documents", "instruction",
        "available_research_memory",
    }
    if allow_registered_experiments:
        fields.add("registered_experiments")
    if require_protocol_intent:
        fields.add("requires_protocol_intent")
    return frozenset(fields)


def _require_committed_pilot_inputs(repo: Path, paths: tuple[str, ...]) -> None:
    """Prevent executing mutable benchmark code/data outside the frozen Git base."""
    for relative in paths:
        candidate = repo / relative
        if (candidate.is_symlink() or not candidate.is_file()
                or not candidate.resolve().is_relative_to(repo)):
            raise V2CampaignCLIError(f"registered pilot input is missing or unsafe: {relative}")
        try:
            committed = subprocess.check_output(
                ["git", "-C", str(repo), "show", f"HEAD:{relative}"],
                stderr=subprocess.PIPE,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise V2CampaignCLIError(f"registered pilot input is not in the frozen Git base: {relative}") from exc
        if candidate.read_bytes() != committed:
            raise V2CampaignCLIError(f"registered pilot input differs from the frozen Git base: {relative}")


def _campaign_deadline(state_root: Path, *, campaign_id: str, spec_hash: str,
                       time_limit_seconds: int,
                       inherited_deadline_epoch: float | None = None) -> float:
    """Create once and reuse the active-run deadline across campaign resumes."""
    if inherited_deadline_epoch is not None and (
            isinstance(inherited_deadline_epoch, bool)
            or not isinstance(inherited_deadline_epoch, (int, float))
            or not math.isfinite(inherited_deadline_epoch)
            or inherited_deadline_epoch <= time.time()
            or inherited_deadline_epoch > time.time() + 3600.5):
        raise V2CampaignCLIError("inherited task deadline is expired or exceeds one hour")
    target = state_root / "campaign-run-deadline.json"
    if target.is_symlink():
        raise V2CampaignCLIError("campaign deadline record is a symlink")
    if target.exists():
        try:
            record = json.loads(target.read_text(encoding="utf-8"))
            if (record.get("schema") != "bananloop-campaign-deadline-v1"
                    or record.get("campaign_id") != campaign_id
                    or record.get("spec_hash") != spec_hash
                    or record.get("time_limit_seconds") != time_limit_seconds
                    or isinstance(record.get("started_epoch"), bool)
                    or not isinstance(record.get("started_epoch"), (float, int))
                    or isinstance(record.get("deadline_epoch"), bool)
                    or not isinstance(record.get("deadline_epoch"), (float, int))
                    or not math.isfinite(float(record["started_epoch"]))
                    or not math.isfinite(float(record["deadline_epoch"]))
                    or float(record["deadline_epoch"]) != float(record["started_epoch"]) + time_limit_seconds
                    or (inherited_deadline_epoch is not None
                        and float(record["deadline_epoch"]) != float(inherited_deadline_epoch))):
                raise ValueError
            return float(record["deadline_epoch"])
        except Exception as exc:
            raise V2CampaignCLIError("persisted campaign deadline record is invalid") from exc
    started = (float(inherited_deadline_epoch) - time_limit_seconds
               if inherited_deadline_epoch is not None else time.time())
    record = {
        "schema": "bananloop-campaign-deadline-v1", "campaign_id": campaign_id,
        "spec_hash": spec_hash, "time_limit_seconds": time_limit_seconds,
        "started_epoch": started, "deadline_epoch": started + time_limit_seconds,
    }
    raw = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _campaign_deadline(
            state_root, campaign_id=campaign_id, spec_hash=spec_hash,
            time_limit_seconds=time_limit_seconds,
            inherited_deadline_epoch=inherited_deadline_epoch,
        )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    return float(record["deadline_epoch"])


def _build_spec(repo: Path, goal: str, paths: tuple[str, ...], *,
                max_agent_calls: int, max_model_tokens: int, model: str,
                max_evaluator_calls: int = 16,
                max_iterations: int = 2,
                max_candidate_iterations: int | None = None,
                deadline_seconds: int = 3600,
                max_experiments: int | None = None,
                optimization_write_paths: tuple[str, ...] = (),
                evaluator_fixture_digest: str | None = None,
                benchmark_auto_pivot: bool = False,
                benchmark_time_only: bool = False):
    if (max_candidate_iterations is not None and (isinstance(max_candidate_iterations, bool)
            or not isinstance(max_candidate_iterations, int)
            or not 1 <= max_candidate_iterations <= 5)):
        raise V2CampaignCLIError("candidate iteration cap must be from 1 to 5")
    optimization_enabled = bool(optimization_write_paths)
    effective_candidate_iterations = max_candidate_iterations or 1
    effective_max_experiments = max_experiments if max_experiments is not None else (
        2 * effective_candidate_iterations
        if optimization_enabled and max_candidate_iterations is not None else 5
    )
    if (not benchmark_time_only and (isinstance(effective_max_experiments, bool)
            or not isinstance(effective_max_experiments, int)
            or not 1 <= effective_max_experiments <= 1000)):
        raise V2CampaignCLIError("max_experiments must be from 1 to 1000")
    minimum_calls = (2 + 2 * effective_candidate_iterations) if optimization_enabled else 2
    if not benchmark_time_only and max_agent_calls < minimum_calls:
        raise V2CampaignCLIError(
            "--max-agent-calls must fund Researcher and protocol review, plus the "
            "Optimizer/Integration Verifier pair when Optimization is enabled"
        )
    if not set(optimization_write_paths) <= set(paths):
        raise V2CampaignCLIError("optimization write paths must be included in the read-path allowlist")
    if not isinstance(benchmark_auto_pivot, bool):
        raise V2CampaignCLIError("benchmark auto-pivot mode must be a boolean")
    if benchmark_auto_pivot and not optimization_write_paths:
        raise V2CampaignCLIError("benchmark auto-pivot requires an exact Optimization write path")
    if benchmark_time_only and (not benchmark_auto_pivot or max_candidate_iterations is not None):
        raise V2CampaignCLIError("time-only mode requires benchmark pivot and no candidate cap")
    policy = {
        "policy_version": 1,
        "tools": ["read_file", "list_files", "write_artifact", "commit_candidate"],
        "read_paths": list(paths),
        "write_paths": ["**"],
        "backend": "LOCAL",
        "network_access": False,
    }
    if benchmark_auto_pivot:
        # The parent envelope must contain the optimizer's exact write capability;
        # researcher role permissions remain separately restricted below.
        policy["tools"].append("write_file")
        policy["write_paths"].extend(optimization_write_paths)
    # Every Exploration iteration needs one Researcher call and the frozen
    # protocol needs one independent review call. Reserve the Optimization
    # pair only when the campaign has an explicitly approved write scope;
    # otherwise unused Optimizer slots must not starve Researcher iterations.
    reserved_calls = 1 + (2 * effective_candidate_iterations if optimization_enabled else 0)
    if benchmark_time_only:
        # Time Only records usage but does not pre-allocate finite role quotas.
        researcher_calls = optimizer_calls = integration_calls = None
    else:
        researcher_calls = min(max_iterations, max_agent_calls - reserved_calls)
        optimization_pair_budget = (
            max_agent_calls - researcher_calls - 1 if optimization_enabled else 0
        )
    # Extra paired calls remain available for the existing bounded retry path;
    # max_candidate_iterations separately caps how many candidate snapshots
    # can enter the evaluator lifecycle.
    if not benchmark_time_only:
        optimizer_calls = optimization_pair_budget // 2 if optimization_enabled else 0
        integration_calls = optimizer_calls
    if (not benchmark_time_only and optimization_enabled and max_candidate_iterations is not None
            and optimizer_calls < max_candidate_iterations):
        raise V2CampaignCLIError(
            "--max-agent-calls does not fund the requested candidate iteration cap"
        )
    verifier_policy = CapabilityPolicyV2(
        tools=(), read_paths=(), write_paths=(), backend="ISOLATED", network_access=False,
    )
    role_definitions = [
        RoleDefinitionV1(
            role_id="researcher", adapter="codex", provider="openai", model=model,
            model_version="siwc-responses-v1",
            prompt_digest=hashlib.sha256(INSTRUCTIONS.encode("utf-8")).hexdigest(),
            capability_policy=policy,
            context_fields=("campaign_goal", "node_id", "node_phase", "public_task",
                            "evidence_refs", "dev_summary", "budget_remaining"),
            min_instances=0, max_instances=1, calls_per_instance=researcher_calls,
            tokens_per_instance=(None if benchmark_time_only else researcher_calls * max_model_tokens),
        ),
        RoleDefinitionV1(
            role_id="independent_verifier", adapter="codex", provider="openai", model=model,
            model_version="siwc-responses-v1",
            prompt_digest=hashlib.sha256(PROTOCOL_VERIFIER_INSTRUCTIONS.encode("utf-8")).hexdigest(),
            capability_policy=verifier_policy,
            context_fields=("campaign_goal", "public_task"),
            min_instances=0, max_instances=1, calls_per_instance=(None if benchmark_time_only else 1),
            tokens_per_instance=(None if benchmark_time_only else max_model_tokens),
        ),
    ]
    if optimization_enabled:
        optimizer_policy = CapabilityPolicyV2(
            tools=("read_file", "write_file", "commit_candidate"),
            read_paths=paths, write_paths=optimization_write_paths,
            backend="LOCAL", network_access=False,
        )
        role_definitions.extend((
            RoleDefinitionV1(
                role_id="optimizer", adapter="codex", provider="openai", model=model,
                model_version="siwc-responses-v1",
                prompt_digest=hashlib.sha256(OPTIMIZER_INSTRUCTIONS.encode("utf-8")).hexdigest(),
                capability_policy=optimizer_policy,
                context_fields=("campaign_goal", "node_id", "node_phase", "public_task",
                                "constraints", "evidence_refs", "dev_summary", "budget_remaining"),
                min_instances=0, max_instances=1, calls_per_instance=optimizer_calls,
                tokens_per_instance=(None if benchmark_time_only else optimizer_calls * max_model_tokens),
            ),
            RoleDefinitionV1(
                role_id="integration_verifier", adapter="codex", provider="openai", model=model,
                model_version="siwc-responses-v1",
                prompt_digest=hashlib.sha256(INTEGRATION_VERIFIER_INSTRUCTIONS.encode("utf-8")).hexdigest(),
                capability_policy=verifier_policy,
                context_fields=("campaign_goal", "public_task"),
                min_instances=0, max_instances=1, calls_per_instance=integration_calls,
                tokens_per_instance=(None if benchmark_time_only else integration_calls * max_model_tokens),
            ),
        ))
    roles = RoleRegistryV1(
        registry_id="bananloop-v2-owner-researcher", version=1,
        roles=tuple(role_definitions),
    )
    scope_digest = hashlib.sha256(json.dumps({
        "repo": str(repo), "goal": goal, "read_paths": paths,
        "model": model, "version": 1,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    autonomy_scope = None
    if benchmark_auto_pivot:
        autonomy_scope = AutonomyScopeV2(
            version=1, allowed_paths=optimization_write_paths,
            max_child_depth=1, max_child_campaigns=1,
        )
        scope_digest = autonomy_scope.content_digest()
    spec = ExplorationCampaignSpecV2.model_validate({
        "schema_version": 2, "mode": "EXPLORATION", "goal": goal,
        "source_repo": str(repo), "base_commit": _git(repo, "rev-parse", "HEAD"),
        "autonomy": {
            "mode": "FULL_AUTO" if benchmark_auto_pivot else "SUPERVISED",
            "scope_digest": scope_digest, "scope_version": 1,
            **({"scope": autonomy_scope.model_dump(mode="json")}
               if autonomy_scope is not None else {}),
            "capability_policy": policy,
        },
        "budget": {
            "max_experiments": None if benchmark_time_only else effective_max_experiments,
            "max_attempts": None if benchmark_time_only else effective_max_experiments,
            "max_agent_calls": None if benchmark_time_only else max_agent_calls,
            "max_evaluator_calls": None if benchmark_time_only else max_evaluator_calls,
            "deadline_seconds": deadline_seconds,
            "max_model_tokens": None if benchmark_time_only else max_agent_calls * max_model_tokens,
            "plateau_experiments": None if benchmark_time_only else 3,
            "model_token_reserve": None if benchmark_time_only else 300000,
        },
        "role_registry_digest": roles.digest(), "evaluation": None,
        "time_only": benchmark_time_only,
        "evaluator_fixture_digest": evaluator_fixture_digest,
        "max_candidate_iterations": max_candidate_iterations,
    })
    return spec, roles, policy


def _initialize_campaign(database: Path, spec: ExplorationCampaignSpecV2) -> None:
    existed = database.exists()
    conn = sqlite3.connect(database, timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'",
        )}
        if "campaigns" in names:
            rows = conn.execute("SELECT spec_json,spec_hash FROM campaigns ORDER BY id").fetchall()
            if (len(rows) != 1 or rows[0][1] != spec.approved_hash()
                    or ExplorationCampaignSpecV2.model_validate_json(rows[0][0]).approved_hash()
                    != spec.approved_hash()):
                raise V2CampaignCLIError("existing v2 campaign spec differs from this request")
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) != 5:
                raise V2CampaignCLIError("existing campaign schema version is not v5")
            conn.commit()
            return
        if existed and names:
            raise V2CampaignCLIError("campaign database is partially initialized; preserve it for recovery")
        conn.execute(
            "CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            "event_type TEXT NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL)"
        )
        create_v5_graph_schema(conn)
        conn.execute(
            "CREATE TABLE campaigns(id INTEGER PRIMARY KEY,spec_json TEXT NOT NULL,"
            "spec_hash TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)"
        )
        now = utc_now()
        conn.execute(
            "INSERT INTO campaigns VALUES(1,?,?,?,?,?)",
            (json.dumps(spec.model_dump(mode="json"), sort_keys=True,
                        separators=(",", ":"), ensure_ascii=False),
             spec.approved_hash(), "READY", now, now),
        )
        conn.execute("PRAGMA user_version=5")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def _write_live_report(state_root: Path, report: dict[str, Any]) -> str:
    reports = state_root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    target = reports / ("v2-owner-run-" + str(report["attempt_id"]) + ".json")
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return str(target)


def _persist_role_registry(state_root: Path, roles: RoleRegistryV1) -> Path:
    target = state_root / "role-registry.json"
    encoded = roles.model_dump_json(indent=2) + "\n"
    if target.exists():
        try:
            stored = RoleRegistryV1.load(target, expected_digest=roles.digest())
        except Exception as exc:
            raise V2CampaignCLIError("persisted role registry differs from the frozen campaign") from exc
        if stored.digest() != roles.digest():
            raise V2CampaignCLIError("persisted role registry differs from the frozen campaign")
        return target
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(encoded, encoding="utf-8")
    os.replace(temporary, target)
    return target


def _stage_protocol_review_attestation(
    *, repo: Path, state_root: Path, spec_hash: str, requested_path: str | None,
) -> tuple[str, ...]:
    """Pin an owner-selected public benchmark attestation for verifier context."""
    from urllib.parse import urlparse
    from .evaluator_verification import _MAX_PUBLIC_ATTESTATION_BYTES

    evidence_root = state_root / "rpdi05"
    published_root = evidence_root / "published"
    record_path = evidence_root / "trusted-public-review-evidence.json"
    evidence_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    published_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    requested_digest = None
    if requested_path:
        supplied = Path(requested_path).expanduser()
        source = supplied.resolve() if supplied.is_absolute() else (repo / supplied).resolve()
        if supplied.is_symlink() or not source.is_relative_to(repo.resolve()) or not source.is_file():
            raise V2CampaignCLIError("protocol review attestation must be a regular file inside --repo")
        raw = source.read_bytes()
        if len(raw) > _MAX_PUBLIC_ATTESTATION_BYTES:
            raise V2CampaignCLIError("protocol review attestation exceeds the review size bound")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise V2CampaignCLIError("protocol review attestation must be UTF-8 JSON") from None
        if not isinstance(payload, dict) or payload.get("schema") != "public-evaluator-attestation-v1":
            raise V2CampaignCLIError("protocol review attestation has an unsupported schema")
        sources = payload.get("sources")
        if not isinstance(payload.get("summary"), str) or not payload["summary"].strip() or not isinstance(sources, list) or not sources:
            raise V2CampaignCLIError("protocol review attestation lacks summary or pinned sources")
        for item in sources:
            if not isinstance(item, dict):
                raise V2CampaignCLIError("protocol review attestation source record is malformed")
            source_url = item.get("url")
            parsed = urlparse(source_url) if isinstance(source_url, str) else None
            if (parsed is None or parsed.scheme != "https"
                    or parsed.hostname not in {"github.com", "raw.githubusercontent.com"}
                    or not parsed.path.startswith("/bespokelabsai/")
                    or not isinstance(item.get("commit"), str)
                    or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", item["commit"])
                    or not isinstance(item.get("sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
                raise V2CampaignCLIError("protocol review attestation must pin official immutable source bytes")
        requested_digest = hashlib.sha256(raw).hexdigest()
        asset_path = published_root / requested_digest
        if asset_path.is_symlink():
            raise V2CampaignCLIError("protocol review attestation artifact is unsafe")
        if asset_path.exists():
            if not asset_path.is_file() or hashlib.sha256(asset_path.read_bytes()).hexdigest() != requested_digest:
                raise V2CampaignCLIError("persisted protocol review attestation failed integrity check")
        else:
            asset_path.write_bytes(raw)
            asset_path.chmod(0o400)

    existing = None
    if record_path.exists():
        if record_path.is_symlink() or not record_path.is_file():
            raise V2CampaignCLIError("persisted protocol review evidence record is unsafe")
        try:
            existing = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise V2CampaignCLIError("persisted protocol review evidence record is invalid") from None
        if (not isinstance(existing, dict)
                or existing.get("schema") != "trusted-public-review-evidence-v1"
                or existing.get("spec_hash") != spec_hash
                or not isinstance(existing.get("digests"), list)
                or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item)
                       for item in existing["digests"])):
            raise V2CampaignCLIError("persisted protocol review evidence differs from the frozen campaign")
    previous = tuple(existing["digests"]) if existing else ()
    if requested_digest and previous and previous != (requested_digest,):
        raise V2CampaignCLIError("protocol review attestation changed after the campaign was frozen")
    digests = previous or ((requested_digest,) if requested_digest else ())
    if digests and existing is None:
        encoded = json.dumps({
            "schema": "trusted-public-review-evidence-v1",
            "spec_hash": spec_hash,
            "digests": list(digests),
        }, sort_keys=True, separators=(",", ":")) + "\n"
        temporary = record_path.with_suffix(".json.tmp")
        temporary.write_text(encoded, encoding="utf-8")
        os.replace(temporary, record_path)
        record_path.chmod(0o400)
    for digest in digests:
        asset_path = published_root / digest
        if (asset_path.is_symlink() or not asset_path.is_file()
                or hashlib.sha256(asset_path.read_bytes()).hexdigest() != digest):
            raise V2CampaignCLIError("trusted public protocol-review evidence is missing or changed")
    return digests


def _stage_local_content_review_evidence(
    *, repo: Path, state_root: Path, spec_hash: str, requested_path: str | None,
) -> tuple[str, ...]:
    """Pin a separately typed local finding; never merge it into public attestations."""
    from .local_content_review import local_content_review_sha256

    evidence_root = state_root / "rpdi05"
    published_root = evidence_root / "published"
    record_path = evidence_root / "trusted-local-content-review-evidence.json"
    if record_path.is_symlink() or evidence_root.is_symlink() or published_root.is_symlink():
        raise V2CampaignCLIError("unsafe local review evidence path")
    if not requested_path:
        if not record_path.exists():
            return ()
        if not record_path.is_file():
            raise V2CampaignCLIError("persisted local content review evidence record is unsafe")
        try:
            existing = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise V2CampaignCLIError("persisted local content review evidence record is invalid") from exc
        digests = existing.get("digests") if isinstance(existing, dict) else None
        if (not isinstance(existing, dict)
                or existing.get("schema") != "trusted-local-content-review-evidence-v1"
                or existing.get("spec_hash") != spec_hash
                or not isinstance(digests, list) or len(digests) != 1
                or not isinstance(digests[0], str)):
            raise V2CampaignCLIError("persisted local content review evidence differs from frozen campaign")
        if not re.fullmatch(r"[0-9a-f]{64}", digests[0]):
            raise V2CampaignCLIError("invalid local review digest")
        target = published_root / digests[0]
        if target.is_symlink() or not target.is_file():
            raise V2CampaignCLIError("trusted local content review evidence is missing or unsafe")
        try:
            if local_content_review_sha256(target.read_bytes()) != digests[0]:
                raise V2CampaignCLIError("trusted local content review evidence is missing or changed")
        except ValueError as exc:
            raise V2CampaignCLIError(str(exc)) from exc
        return (digests[0],)

    supplied = Path(requested_path).expanduser()
    supplied = supplied if supplied.is_absolute() else repo / supplied
    source = supplied.resolve()
    if supplied.is_symlink() or not source.is_relative_to(repo.resolve()) or not source.is_file():
        raise V2CampaignCLIError("local content review evidence must be a regular file inside --repo")
    raw = source.read_bytes()
    try:
        requested_digest = local_content_review_sha256(raw)
    except ValueError as exc:
        raise V2CampaignCLIError(str(exc)) from exc

    evidence_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    published_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = published_root / requested_digest
    if target.is_symlink():
        raise V2CampaignCLIError("persisted local content review evidence is unsafe")
    if target.exists():
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != requested_digest:
            raise V2CampaignCLIError("persisted local content review evidence failed integrity check")
    else:
        target.write_bytes(raw)
        target.chmod(0o400)

    existing = None
    if record_path.exists():
        if record_path.is_symlink() or not record_path.is_file():
            raise V2CampaignCLIError("persisted local content review evidence record is unsafe")
        try:
            existing = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise V2CampaignCLIError("persisted local content review evidence record is invalid") from exc
        if (not isinstance(existing, dict)
                or existing.get("schema") != "trusted-local-content-review-evidence-v1"
                or existing.get("spec_hash") != spec_hash
                or existing.get("digests") != [requested_digest]):
            raise V2CampaignCLIError("local content review evidence changed after campaign freeze")
    else:
        encoded = json.dumps({
            "schema": "trusted-local-content-review-evidence-v1",
            "spec_hash": spec_hash,
            "digests": [requested_digest],
        }, sort_keys=True, separators=(",", ":")) + "\n"
        record_path.write_text(encoded, encoding="utf-8")
        record_path.chmod(0o400)
    return (requested_digest,)


def _selected_optimization_task(*, proposal: Any, graph: GraphRepository,
                                state_root: Path,
                                queue: DurableWorkerQueue,
                                campaign_id: str) -> OptimizationTaskV2 | None:
    """Load an executable Researcher hypothesis; protocol-only ideas cannot start a child."""
    job = queue.get_job(proposal.source_job_id)
    durable = queue.get_result(proposal.source_job_id)
    if (job.get("campaign_id") != campaign_id or job.get("state") != "COMPLETED"
            or int(durable.get("fence", -1)) != int(job.get("fence", -2))
            or durable.get("output_digest") != hashlib.sha256(json.dumps(
                durable.get("result"), sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            ).encode("utf-8")).hexdigest()):
        raise V2CampaignCLIError("approved protocol source Researcher job has no current durable receipt")
    result = durable.get("result")
    if not isinstance(result, dict):
        raise V2CampaignCLIError("approved protocol source Researcher output is missing")
    artifact = next((item for item in result.get("artifacts", ())
                     if item.get("path") == "research/hypothesis-portfolio.json"), None)
    if not isinstance(artifact, dict) or not isinstance(artifact.get("sha256"), str):
        raise V2CampaignCLIError("approved protocol source has no Core-ranked hypothesis portfolio")
    artifact_ref = f"artifact://sha256/{artifact['sha256']}"
    row = graph.conn.execute(
        "SELECT payload_json FROM events WHERE seq=? AND event_type='EXPLORATION_COMPLETED'",
        (proposal.source_event_cursor,),
    ).fetchone()
    if row is None:
        raise V2CampaignCLIError("Researcher portfolio has no committed completion event")
    graph_event = json.loads(row[0])
    if (graph_event.get("job_id") != proposal.source_job_id
            or artifact["sha256"] not in graph_event.get("artifact_digests", ())):
        raise V2CampaignCLIError("Researcher portfolio is absent from its committed evidence event")
    artifact_path = (state_root / "rpdi05" / "artifacts"
                     / f"{proposal.source_job_id}-f{durable['fence']}"
                     / "research" / "hypothesis-portfolio.json")
    if (artifact_path.is_symlink() or not artifact_path.is_file()
            or not artifact_path.resolve().is_relative_to(
                (state_root / "rpdi05" / "artifacts").resolve(),
            )):
        raise V2CampaignCLIError("Researcher hypothesis portfolio escaped its artifact root")
    raw = artifact_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != artifact["sha256"]:
        raise V2CampaignCLIError("Researcher hypothesis portfolio digest changed after completion")
    try:
        portfolio = json.loads(raw)
        selected_id = portfolio["core_selection"]["selected_hypothesis_id"]
        selected = next(item for item in portfolio["candidates"] if item["id"] == selected_id)
        if not _optimization_hypothesis_is_executable(selected):
            return None
        resolved_evidence_refs: set[str] = {artifact_ref}
        for evidence_id in selected.get("evidence_refs", ()):
            if isinstance(evidence_id, str) and evidence_id.startswith("artifact://sha256/"):
                resolved_evidence_refs.add(evidence_id)
                continue
            if not isinstance(evidence_id, str) or not re.fullmatch(r"[0-9a-f]{64}", evidence_id):
                raise V2CampaignCLIError("selected hypothesis cites an invalid research evidence id")
            evidence = graph.conn.execute(
                "SELECT campaign_id, source_job_id, source_fence, output_digest, event_cursor, "
                "evidence_refs_json, classification FROM research_evidence WHERE evidence_id=?",
                (evidence_id,),
            ).fetchone()
            if evidence is None or evidence["campaign_id"] != campaign_id or evidence["classification"] != "PUBLIC_DEV":
                raise V2CampaignCLIError("selected hypothesis cites evidence outside public DEV scope")
            evidence_job = queue.get_job(evidence["source_job_id"])
            evidence_result = queue.get_result(evidence["source_job_id"])
            if (evidence_job.get("campaign_id") != campaign_id
                    or evidence_job.get("state") != "COMPLETED"
                    or int(evidence_job.get("fence", -1)) != int(evidence["source_fence"])
                    or int(evidence_result.get("fence", -1)) != int(evidence["source_fence"])
                    or evidence_result.get("output_digest") != evidence["output_digest"]):
                raise V2CampaignCLIError("selected hypothesis evidence has no current durable job receipt")
            evidence_event_row = graph.conn.execute(
                "SELECT payload_json FROM events WHERE seq=? AND event_type='EXPLORATION_COMPLETED'",
                (evidence["event_cursor"],),
            ).fetchone()
            evidence_event = json.loads(evidence_event_row[0]) if evidence_event_row else None
            if (not isinstance(evidence_event, dict)
                    or evidence_event.get("job_id") != evidence["source_job_id"]
                    or evidence_event.get("output_digest") != evidence["output_digest"]):
                raise V2CampaignCLIError("selected hypothesis evidence is absent from committed graph history")
            evidence_result_body = evidence_result.get("result")
            if not isinstance(evidence_result_body, dict):
                raise V2CampaignCLIError("selected hypothesis evidence job has no durable result body")
            source_artifacts = {
                item.get("sha256"): item.get("path")
                for item in evidence_result_body.get("artifacts", ())
                if isinstance(item, dict)
            }
            evidence_refs = json.loads(evidence["evidence_refs_json"])
            if not isinstance(evidence_refs, list):
                raise V2CampaignCLIError("selected hypothesis evidence references are malformed")
            for evidence_ref in evidence_refs:
                match = re.fullmatch(r"artifact://sha256/([0-9a-f]{64})", evidence_ref)
                if not match or match.group(1) not in source_artifacts:
                    raise V2CampaignCLIError("selected hypothesis evidence does not resolve to a source artifact")
                evidence_job_id = evidence["source_job_id"]
                evidence_fence = evidence["source_fence"]
                source_path = (state_root / "rpdi05" / "artifacts"
                               / f"{evidence_job_id}-f{evidence_fence}"
                               / source_artifacts[match.group(1)])
                artifact_root = (state_root / "rpdi05" / "artifacts").resolve()
                if (source_path.is_symlink() or not source_path.is_file()
                        or not source_path.resolve().is_relative_to(artifact_root)
                        or hashlib.sha256(source_path.read_bytes()).hexdigest() != match.group(1)):
                    raise V2CampaignCLIError("selected hypothesis evidence artifact failed integrity check")
                resolved_evidence_refs.add(evidence_ref)
        task = OptimizationTaskV2(
            hypothesis_id=selected_id, hypothesis=selected["hypothesis"],
            source_campaign_id=campaign_id,
            source_node_id=proposal.source_node_id,
            source_job_id=proposal.source_job_id,
            source_snapshot_id=proposal.source_snapshot_id,
            source_artifact_sha256=artifact["sha256"],
            evidence_refs=tuple(resolved_evidence_refs),
        )
    except Exception as exc:
        raise V2CampaignCLIError("Core-ranked Researcher hypothesis portfolio is malformed") from exc
    return task


def _record_verified_optimization_pivot(*, repo: Path, state_root: Path,
                                        registry_root: Path,
                                        campaign_id: str, parent_spec: ExplorationCampaignSpecV2,
                                        graph: GraphRepository, queue: DurableWorkerQueue,
                                        roles: RoleRegistryV1,
                                        visible_paths: tuple[str, ...],
                                        write_paths: tuple[str, ...],
                                        approval_digest: str,
                                        deadline_epoch: float | None = None) -> dict[str, Any]:
    from .evaluator_verification import EvaluatorProtocolAuthority
    from .v2_pivot_saga import V2PivotSaga, _budget_caps

    if not write_paths:
        return {"status": "NEEDS_EXPLICIT_OPTIMIZATION_WRITE_PATH"}
    authority = EvaluatorProtocolAuthority(graph.conn)
    proposal, receipt = authority.approved_protocol(approval_digest)
    benchmark_time_only = parent_spec.time_only
    benchmark_binding = None
    if benchmark_time_only:
        benchmark_binding = _read_benchmark_binding(parent_spec.goal)
        if (deadline_epoch is None or deadline_epoch <= time.time()
                or parent_spec.budget.deadline_seconds != benchmark_binding["deadline_seconds"]
                or parent_spec.evaluator_fixture_digest != benchmark_binding["evaluator_fixture_sha256"]
                or tuple(visible_paths) != tuple(benchmark_binding["permissions"]["read"])
                or tuple(write_paths) != (benchmark_binding["candidate_path"],)):
            raise V2CampaignCLIError("benchmark pivot does not match the frozen task scope or inherited deadline")
        fixture_path = state_root / "trusted-evaluator-fixture.json"
        if fixture_path.is_symlink() or not fixture_path.is_file():
            raise V2CampaignCLIError("benchmark pivot is missing its frozen evaluator fixture")
        try:
            fixture = EvaluatorFixtureV1.load(fixture_path)
            bundle_bytes = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
            # Most ARE backends use an opaque ZIP bundle. Only the three
            # public-task backends define a JSON bundle manifest.
            bundle = (json.loads(bundle_bytes) if benchmark_binding["adapter_id"] in {
                "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
            } else {})
        except (ValueError, TypeError) as exc:
            raise V2CampaignCLIError("benchmark evaluator fixture or bundle is malformed") from exc
        expected_fields = {
            "task_id": "task_id", "task_sha256": "task_sha256",
            "instruction_sha256": "instruction_sha256", "adapter_id": "adapter_id",
            "candidate_path": "candidate_path", "public_output_path": "public_output_path",
            "public_dev_image_id": "dev_image_id", "metric_field": "metric_field",
            "metric_direction": "metric_direction",
        }
        if (fixture.content_digest() != benchmark_binding["evaluator_fixture_sha256"]
                or fixture.execution_backend_id != benchmark_binding["execution_backend_id"]
                or hashlib.sha256(bundle_bytes).hexdigest() != benchmark_binding["evaluator_bundle_sha256"]
                or proposal.protocol.evaluator_bundle_sha256 != benchmark_binding["evaluator_bundle_sha256"]
                or proposal.protocol.metric_field != benchmark_binding["metric_field"]
                or proposal.protocol.direction != benchmark_binding["metric_direction"]):
            raise V2CampaignCLIError("approved evaluator protocol differs from the frozen benchmark task bundle")
        if benchmark_binding["adapter_id"] in {
            "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
        } and any(bundle.get(key) != benchmark_binding[value]
                  for value, key in expected_fields.items()):
            raise V2CampaignCLIError("public task adapter bundle differs from its exact task and output pins")
        role_models = {roles.role(name).model for name in
                       ("researcher", "independent_verifier", "optimizer", "integration_verifier")}
        policy = parent_spec.autonomy.capability_policy
        scope = parent_spec.autonomy.scope
        if (role_models != {benchmark_binding["model"]}
                or policy is None or policy.network_access
                or policy.read_paths != tuple(benchmark_binding["permissions"]["read"])
                or scope is None or scope.allowed_paths != (benchmark_binding["candidate_path"],)
                or scope.max_child_depth != 1 or scope.max_child_campaigns != 1):
            raise V2CampaignCLIError("benchmark pivot model, permissions, or child scope changed")
    optimization_task = _selected_optimization_task(
        proposal=proposal, graph=graph, state_root=state_root, queue=queue,
        campaign_id=campaign_id,
    )
    if optimization_task is None:
        return {"status": "NO_EXECUTABLE_RESEARCH_HYPOTHESIS"}
    researcher_calls = roles.role("researcher").calls_per_instance
    optimizer_calls = roles.role("optimizer").calls_per_instance
    integration_calls = roles.role("integration_verifier").calls_per_instance
    frozen_candidate_iterations = parent_spec.max_candidate_iterations
    candidate_iterations = frozen_candidate_iterations or 1
    benchmark_time_only = (
        parent_spec.time_only
    )
    child_calls = (0 if benchmark_time_only else _required_optimization_agent_calls(
        optimizer_calls, integration_calls, candidate_iterations,
    ))
    if (not benchmark_time_only and researcher_calls + roles.role("independent_verifier").calls_per_instance + child_calls > parent_spec.budget.max_agent_calls):
        raise V2CampaignCLIError("frozen role call vector exceeds the parent budget")
    scope = AutonomyScopeV2(
        version=1, allowed_paths=write_paths, max_child_depth=0, max_child_campaigns=0,
    )
    child_policy = CapabilityPolicyV2(
        tools=("read_file", "write_file", "commit_candidate"),
        read_paths=visible_paths, write_paths=write_paths,
        backend="LOCAL", network_access=False,
    )
    payload = parent_spec.model_dump(mode="json")
    payload["mode"] = "OPTIMIZATION"
    if benchmark_time_only and tuple(t.tier for t in proposal.protocol.tiers) == ("dev",):
        payload["benchmark_integration_tier"] = "dev"
    payload["goal"] = (
        f"Optimize Researcher hypothesis {optimization_task.hypothesis_id}: "
        f"{optimization_task.hypothesis}"
    )[:4000]
    payload["optimization_task"] = optimization_task.model_dump(mode="json")
    payload["evaluation"] = {
        "protocol_id": proposal.protocol.protocol_id,
        "version": proposal.protocol.version,
        "content_sha256": proposal.protocol.content_digest(),
        "approval_digest": receipt.approval_digest,
    }
    payload["autonomy"] = {
        "mode": parent_spec.autonomy.mode,
        "scope_digest": scope.content_digest(), "scope_version": scope.version,
        "scope": scope.model_dump(mode="json"),
        "capability_policy": child_policy.model_dump(mode="json"),
    }
    payload["budget"]["max_agent_calls"] = None if benchmark_time_only else child_calls
    # One supervised pivot currently represents one candidate experiment. Fund
    # its complete trusted lifecycle: candidate DEV and baseline/candidate
    # VALIDATION, plus HOLDOUT only when the frozen protocol defines that tier.
    # Each receipt requires the protocol's fixed repeatability count.
    # The scheduler records the Optimization task itself and the single
    # candidate as separate experiment work, so reserve two slots here.
    if frozen_candidate_iterations is not None:
        payload["max_candidate_iterations"] = frozen_candidate_iterations
        payload["budget"]["max_experiments"] = 2 * candidate_iterations
    elif benchmark_time_only:
        payload.pop("max_candidate_iterations", None)
        payload["budget"]["max_experiments"] = None
        payload["budget"]["max_attempts"] = None
    else:
        payload.pop("max_candidate_iterations", None)
    has_holdout = any(item.tier == "holdout" for item in proposal.protocol.tiers)
    required_evaluator_calls = _required_optimization_evaluator_calls(
        proposal.protocol.repeatability_runs, has_holdout=has_holdout,
        candidate_iterations=candidate_iterations or 1,
    )
    if not benchmark_time_only and parent_spec.budget.max_evaluator_calls < required_evaluator_calls:
        raise V2CampaignCLIError(
            "parent evaluator budget cannot fund the approved one-candidate lifecycle: "
            f"requires {required_evaluator_calls} calls for repeatability="
            f"{proposal.protocol.repeatability_runs}, has "
            f"{parent_spec.budget.max_evaluator_calls}"
        )
    payload["budget"]["max_evaluator_calls"] = None if benchmark_time_only else required_evaluator_calls
    if parent_spec.budget.max_model_tokens is not None:
        per_call = parent_spec.budget.max_model_tokens // parent_spec.budget.max_agent_calls
        payload["budget"]["max_model_tokens"] = child_calls * per_call
    child = OptimizationCampaignSpecV2.model_validate(payload)
    plan = PivotExecutionPlanV2.build(
        child_spec=child.model_dump(mode="json"), changed_paths=write_paths,
        resource_vector=_budget_caps(child),
    )
    completed_count = sum(
        node.get("status") == "COMPLETED"
        for node in graph.scheduling_snapshot()["nodes"]
    )
    pivot = PivotProposal.build(
        spec_hash=parent_spec.approved_hash(),
        trigger_experiment_ordinal=max(1, completed_count),
        current_architecture="Exploration campaign without an Optimization child",
        proposed_architecture="Protocol-backed v2 Optimization child",
        rationale=("A distinct pinned independent_verifier approved the frozen public evaluator protocol "
                   f"with approval digest {receipt.approval_digest}. The child is bound to the "
                   f"Core-selected Researcher hypothesis {optimization_task.hypothesis_id}: "
                   f"{optimization_task.hypothesis}"),
        expected_effect="Run bounded candidate edits against the frozen trusted evaluator.",
        changed_scope=write_paths,
        resources=PivotResourceRequest(
            additional_agent_calls=child_calls,
            additional_evaluator_calls=0 if benchmark_time_only else child.budget.max_evaluator_calls,
            notes=("Child resource usage is observational; campaign deadline is inherited."
                   if benchmark_time_only else "Exact child limits are frozen in execution_plan."),
        ),
        execution_plan=plan,
    )
    benchmark_auto = parent_spec.autonomy.mode == "FULL_AUTO"
    if not benchmark_auto:
        queue.set_campaign_control(
            campaign_id, "PAUSED", reason=f"verified Optimization pivot {pivot.proposal_id} requires owner decision",
        )
    with sqlite3.connect(state_root / "campaign.sqlite3", timeout=30) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status FROM campaigns WHERE id=1").fetchone()
        allowed_statuses = {"READY", "PAUSED_NEEDS_INPUT"} if not benchmark_auto else {"READY"}
        if row is None or row[0] not in allowed_statuses:
            conn.rollback()
            raise V2CampaignCLIError("parent campaign cannot enter the benchmark pivot decision from its current status")
        if row[0] == "READY" and not benchmark_auto:
            conn.execute(
                "UPDATE campaigns SET status='PAUSED_NEEDS_INPUT',updated_at=? WHERE id=1",
                (utc_now(),),
            )
            conn.execute(
                "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
                ("V2_PIVOT_REVIEW_REQUIRED", json.dumps({
                    "campaign_id": campaign_id, "proposal_id": pivot.proposal_id,
                    "proposal_digest": pivot.digest,
                }, sort_keys=True, separators=(",", ":")), utc_now()),
            )
        conn.commit()
    saga = V2PivotSaga(repo=repo, parent_campaign_id=campaign_id, state_root=registry_root)
    saga.record_pivot_proposal(pivot)
    auto_child: dict[str, Any] | None = None
    if benchmark_auto:
        auto_child = saga.create_child(
            idempotency_key=f"benchmark-auto-{pivot.proposal_id}",
            proposal=pivot, child_spec=child,
        )
    roles_path = _persist_role_registry(state_root, roles)
    with sqlite3.connect(state_root / "campaign.sqlite3", timeout=30) as conn:
        pivot_status = conn.execute(
            "SELECT status FROM v2_pivot_proposals WHERE proposal_id=?", (pivot.proposal_id,),
        ).fetchone()
    if pivot_status is None:
        raise V2CampaignCLIError("durable Optimization pivot proposal disappeared after recording")
    status = {
        "PENDING": "PENDING_OWNER_PIVOT_DECISION",
        "APPROVED": "OWNER_APPROVED_CHILD_READY_TO_EXECUTE",
        "REJECTED": "OWNER_REJECTED_PIVOT",
        "STALE": "STALE_PIVOT_REQUIRES_REVIEW",
    }[pivot_status[0]]
    if auto_child is not None:
        status = _auto_child_pivot_status(auto_child)
    return {
        "status": status, "proposal_id": pivot.proposal_id,
        "proposal_digest": pivot.digest, "protocol_approval_digest": receipt.approval_digest,
        "child_spec_hash": child.approved_hash(), "changed_paths": list(write_paths),
        "child_agent_call_budget": child_calls, "role_registry_path": str(roles_path),
        **({"benchmark_binding": benchmark_binding,
            "benchmark_binding_sha256": hashlib.sha256(json.dumps(
                benchmark_binding, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest(),
            "inherited_deadline_epoch": deadline_epoch,
            "child_candidate_iteration_cap": child.max_candidate_iterations,
            "child_agent_call_ceiling": child.budget.max_agent_calls,
            "child_evaluator_call_ceiling": child.budget.max_evaluator_calls}
           if benchmark_binding is not None else {}),
        **({"child_campaign_id": auto_child["child_campaign_id"],
            "child_spec_hash": auto_child["child_spec_hash"], "allocation_id": auto_child["allocation_id"],
            "pivot_authorization": "FROZEN_BENCHMARK_FULL_AUTO_SCOPE",
            "child_replayed": auto_child.get("replayed", False)}
           if auto_child is not None else {}),
    }


def _auto_child_pivot_status(auto_child: dict[str, Any]) -> str:
    """Never turn an idempotent saga replay into a new run handoff."""
    if auto_child.get("replayed"):
        return "BENCHMARK_AUTO_CHILD_REPLAY_REQUIRES_DIRECT_RESUME"
    return ("BENCHMARK_AUTO_CHILD_CREATED" if auto_child.get("state") == "ACTIVE"
            else "BENCHMARK_AUTO_CHILD_PENDING")


def _record_current_run_pivot_handoffs(*, database: Path, campaign_id: str,
                                       attempt_id: str, request_id: str,
                                       pivots: list[dict[str, Any]], deadline_epoch: float,
                                       approved_calls: int | None) -> None:
    """Issue a single immutable grant at the fresh-child boundary."""
    from .v2_pivot_handoff import PivotHandoff

    for pivot in pivots:
        if pivot.get("status") != "BENCHMARK_AUTO_CHILD_CREATED" or pivot.get("child_replayed"):
            continue
        with sqlite3.connect(database, timeout=30) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT payload_json FROM events WHERE event_type='V2_PROVIDER_CALL' "
                "AND json_extract(payload_json,'$.attempt_id')=?", (attempt_id,),
            ).fetchall()
            history = _decode_provider_call_rows(rows)
            admitted = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='V2_PROVIDER_DISPATCH_ADMITTED' "
                "AND json_extract(payload_json,'$.attempt_id')=?", (attempt_id,),
            ).fetchone()[0]
            known = _model_token_budget_status(history, per_call_limit=None, campaign_limit=None)
            if admitted > len(history) or (history and not known["model_token_usage_known"]):
                raise V2CampaignCLIError("unresolved parent provider usage blocks Optimization handoff")
            grant = PivotHandoff(
                campaign_id=campaign_id, attempt_id=attempt_id, request_id=request_id,
                proposal_id=pivot["proposal_id"], proposal_digest=pivot["proposal_digest"],
                child_campaign_id=pivot["child_campaign_id"], child_spec_hash=pivot["child_spec_hash"],
                allocation_id=pivot["allocation_id"], deadline_epoch=deadline_epoch,
                approved_calls=approved_calls, parent_calls=len(history),
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS verified_pivot_child_once "
                "ON events(json_extract(payload_json,'$.child_campaign_id')) "
                "WHERE event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF'"
            )
            for operation in ("UPDATE", "DELETE"):
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS verified_pivot_no_{operation} BEFORE {operation} "
                    "ON events WHEN OLD.event_type='V2_RUN_VERIFIED_PIVOT_HANDOFF' "
                    "BEGIN SELECT RAISE(ABORT,'original pivot handoff is immutable'); END"
                )
            conn.execute(
                "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
                ("V2_RUN_VERIFIED_PIVOT_HANDOFF", grant.model_dump_json(), utc_now()),
            )
        pivot["run_attempt_id"] = attempt_id


def _decode_provider_call_rows(rows) -> list[dict[str, Any]]:
    """Decode the append-only provider call journal conservatively."""
    history: list[dict[str, Any]] = []
    for (payload_json,) in rows:
        try:
            receipt = json.loads(payload_json)
        except (TypeError, ValueError):
            # A corrupt provider-call journal entry cannot make a partial
            # history look complete or erase a known overrun.
            history.append({"dispatched": True, "usage": "UNKNOWN"})
            continue
        if not isinstance(receipt, dict):
            history.append({"dispatched": True, "usage": "UNKNOWN"})
        elif receipt.get("dispatched") is True:
            history.append(receipt)
    return history


def _read_durable_provider_calls(database: Path) -> list[dict[str, Any]]:
    """Read campaign-local dispatched receipts without treating absent usage as zero."""
    conn = sqlite3.connect(database, timeout=30)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_PROVIDER_CALL' ORDER BY rowid",
        ).fetchall()
        return _decode_provider_call_rows(rows)
    finally:
        conn.close()


def _read_budget_breach_marker(database: Path) -> dict[str, Any] | None:
    conn = sqlite3.connect(database, timeout=30)
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE event_type='V2_MODEL_TOKEN_BUDGET_BREACHED' "
            "ORDER BY rowid LIMIT 1",
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        marker = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    return marker if isinstance(marker, dict) else {}


def _append_budget_breach_marker(
    conn: sqlite3.Connection, token_budget: dict[str, Any], receipt_event_seq: int,
    *, per_call_limit: int | None, campaign_limit: int | None,
) -> None:
    if conn.execute(
        "SELECT 1 FROM events WHERE event_type='V2_MODEL_TOKEN_BUDGET_BREACHED' LIMIT 1",
    ).fetchone() is not None:
        return
    conn.execute(
        "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
        ("V2_MODEL_TOKEN_BUDGET_BREACHED", json.dumps({
            "schema": "bananloop-model-token-budget-breach-v1",
            "receipt_event_seq": receipt_event_seq,
            "per_call_limit": per_call_limit,
            "campaign_limit": campaign_limit,
            "per_call_breached": token_budget[
                "per_call_model_token_limit_breached"],
            "campaign_breached": token_budget[
                "campaign_model_token_limit_breached"],
        }, sort_keys=True, separators=(",", ":")), utc_now()),
    )


def _record_provider_call(
    database: Path, receipt: dict[str, Any], *, per_call_limit: int | None,
    campaign_limit: int | None,
) -> None:
    conn = sqlite3.connect(database, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        provider_event = conn.execute(
            "INSERT INTO events(event_type,payload_json,created_at) VALUES(?,?,?)",
            ("V2_PROVIDER_CALL", json.dumps(receipt, sort_keys=True, separators=(",", ":")),
             utc_now()),
        )
        if per_call_limit is not None or campaign_limit is not None:
            rows = conn.execute(
                "SELECT payload_json FROM events WHERE event_type='V2_PROVIDER_CALL' ORDER BY rowid",
            ).fetchall()
            token_budget = _model_token_budget_status(
                _decode_provider_call_rows(rows),
                per_call_limit=per_call_limit, campaign_limit=campaign_limit,
            )
            if token_budget["budget_breached"]:
                _append_budget_breach_marker(
                    conn, token_budget, int(provider_event.lastrowid),
                    per_call_limit=per_call_limit, campaign_limit=campaign_limit,
                )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def _recover_budget_breach_marker(database: Path, token_budget: dict[str, Any]) -> None:
    conn = sqlite3.connect(database, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT rowid FROM events WHERE event_type='V2_PROVIDER_CALL' ORDER BY rowid DESC LIMIT 1",
        ).fetchone()
        if row is not None:
            _append_budget_breach_marker(
                conn, token_budget, int(row[0]),
                per_call_limit=token_budget["per_call_model_token_limit"],
                campaign_limit=token_budget["campaign_model_token_limit"],
            )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def _complete_pending_protocol_reviews(*, graph: GraphRepository, queue: DurableWorkerQueue,
                                       campaign_id: str, published_root: Path,
                                       auth: ChatGPTPlanAuth, model: str, timeout_seconds: int,
                                       remaining_calls: int | None,
                                       call_observer: Any,
                                       dispatch_observer: Any = None,
                                       dispatch_guard: Any = None,
                                       http_invocation_observer: Any = None,
                                       deadline_epoch: float | None = None,
                                       trusted_public_evidence_digests: tuple[str, ...] = (),
                                       trusted_local_content_review_digests: tuple[str, ...] = ()) -> dict[str, Any]:
    """Recover proposal records and spend only the explicitly available verifier calls."""
    from .evaluator_verification import EvaluatorProtocolAuthority, EvaluatorVerificationAdapter

    authority = EvaluatorProtocolAuthority(graph.conn)
    for row in queue.conn.execute(
        "SELECT job_id FROM worker_jobs WHERE campaign_id=? AND state='COMPLETED' ORDER BY job_id",
        (campaign_id,),
    ):
        job_id = row[0]
        try:
            durable = queue.get_result(job_id)
        except Exception:
            continue
        output = durable.get("result") if isinstance(durable, dict) else None
        if isinstance(output, dict) and output.get("protocol_draft") is not None:
            authority.record_completed_proposal(graph, queue, job_id)

    adapter = EvaluatorVerificationAdapter(
        graph=graph, queue=queue, campaign_id=campaign_id,
        published_artifact_root=published_root,
        trusted_public_evidence_digests=trusted_public_evidence_digests,
        trusted_local_content_review_digests=trusted_local_content_review_digests,
    )
    verifier = ChatGPTPlanProtocolVerifier(
        auth, approved_model=model, timeout_seconds=timeout_seconds,
        call_observer=call_observer,
    )
    if dispatch_observer is not None and hasattr(verifier, "dispatch_observer"):
        verifier.dispatch_observer = dispatch_observer
    if dispatch_guard is not None and hasattr(verifier, "dispatch_guard"):
        verifier.dispatch_guard = dispatch_guard
    if http_invocation_observer is not None and hasattr(verifier, "http_invocation_observer"):
        verifier.http_invocation_observer = http_invocation_observer
    results: list[dict[str, Any]] = []
    used_calls = 0
    for proposal in authority.pending_proposals(campaign_id):
        job = adapter.enqueue_verifier(proposal.proposal_digest)
        verifier_job_id = job["job_id"]
        if job["state"] == "COMPLETED":
            receipt = authority.record_completed_verifier_job(queue, verifier_job_id)
            results.append({"proposal_digest": proposal.proposal_digest,
                            "verifier_job_id": verifier_job_id, "decision": receipt.decision,
                            "approval_digest": receipt.approval_digest,
                            "checks": receipt.checks, "rationale": receipt.rationale,
                            "public_diagnostics": receipt.public_diagnostics})
            continue
        if job["state"] != "READY":
            results.append({"proposal_digest": proposal.proposal_digest,
                            "verifier_job_id": verifier_job_id, "status": job["state"]})
            continue
        if remaining_calls is not None and used_calls >= remaining_calls:
            results.append({"proposal_digest": proposal.proposal_digest,
                            "verifier_job_id": verifier_job_id,
                            "status": "AWAITING_OWNER_CALL_APPROVAL"})
            continue
        if deadline_epoch is not None:
            remaining_seconds = deadline_remaining_seconds(deadline_epoch)
            if remaining_seconds < 1:
                results.append({"proposal_digest": proposal.proposal_digest,
                                "verifier_job_id": verifier_job_id,
                                "status": "DEADLINE_REACHED"})
                break
            verifier.timeout_seconds = min(timeout_seconds, remaining_seconds)
        binding = job["request"].get("role_binding")
        manifest_authority = TeamManifestAuthority(queue.path)
        try:
            manifest = manifest_authority.load(
                campaign_id, spec_hash=binding["spec_hash"],
                registry_digest=binding["role_registry_digest"],
            )
        finally:
            manifest_authority.close()
        executor = verifier.executor(manifest, binding["role_instance_id"])
        history_before = len(verifier.request_history)
        receipt = adapter.run_verifier_one(
            verifier_job_id=verifier_job_id, worker_id="v2-protocol-verifier",
            executor=executor,
        )
        used_calls += sum(
            bool(item.get("dispatched")) for item in verifier.request_history[history_before:]
        )
        results.append({"proposal_digest": proposal.proposal_digest,
                        "verifier_job_id": verifier_job_id, "decision": receipt.decision,
                        "approval_digest": receipt.approval_digest,
                        "checks": receipt.checks, "rationale": receipt.rationale,
                        "public_diagnostics": receipt.public_diagnostics})
    return {"calls_used": used_calls, "reviews": results,
            "pending_proposal_digests": [item.proposal_digest
                                          for item in authority.pending_proposals(campaign_id)],
            "approved_protocols": [
                {"proposal_digest": row[0],
                 "approval_digest": json.loads(row[1])["approval_digest"]}
                for row in graph.conn.execute(
                    "SELECT proposal_digest,receipt_json FROM evaluator_verifier_receipts "
                    "WHERE campaign_id=? AND decision='APPROVE' ORDER BY proposal_digest",
                    (campaign_id,),
                )
            ]}


def _remaining_researcher_calls(queue: DurableWorkerQueue, campaign_id: str,
                                capacity: int | None) -> int | None:
    used = queue.conn.execute(
        "SELECT COALESCE(SUM(t.upper_bound),0) FROM team_role_call_jobs t "
        "JOIN worker_jobs j USING(job_id) "
        "WHERE t.campaign_id=? AND t.role_id='researcher' AND j.state!='READY' "
        "AND t.job_id NOT IN (SELECT job_id FROM team_role_allocation_releases)",
        (campaign_id,),
    ).fetchone()[0]
    return None if capacity is None else max(0, capacity - int(used))


def _aggregate_reported_usage(call_history: list[dict[str, Any]]) -> dict[str, int | str] | str:
    """Sum known scalar token counters while ignoring provider-specific nested detail."""
    records = [item.get("usage") for item in call_history if item.get("dispatched")]
    if not records or any(not isinstance(item, dict) or not item for item in records):
        return "UNKNOWN"
    totals: dict[str, int | str] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        values = [item.get(key) for item in records]
        if all(type(value) is int and value >= 0 for value in values):
            totals[key] = sum(values)
        else:
            totals[key] = "UNKNOWN"
    if all(value == "UNKNOWN" for value in totals.values()):
        return "UNKNOWN"
    return totals


def _model_token_budget_status(
    call_history: list[dict[str, Any]], *, per_call_limit: int | None,
    campaign_limit: int | None,
) -> dict[str, Any]:
    """Report observed provider-token overruns, which SIWC cannot prevent before dispatch."""
    records = [item for item in call_history if item.get("dispatched")]
    token_counts = [
        item.get("usage", {}).get("total_tokens")
        if isinstance(item.get("usage"), dict) else None
        for item in records
    ]
    known_values = [value for value in token_counts if type(value) is int and value >= 0]
    known = bool(records) and len(known_values) == len(token_counts)
    total = sum(known_values) if known else None
    per_call_overrun = None
    if records and per_call_limit is not None:
        if any(value > per_call_limit for value in known_values):
            per_call_overrun = True
        elif known:
            per_call_overrun = False
    campaign_overrun = None
    if records and campaign_limit is not None:
        if sum(known_values) > campaign_limit:
            campaign_overrun = True
        elif known:
            campaign_overrun = False
    breached = (per_call_overrun is True or campaign_overrun is True)
    return {
        "model_token_usage_known": known,
        "model_tokens_observed": total,
        "per_call_model_token_limit": per_call_limit,
        "campaign_model_token_limit": campaign_limit,
        "per_call_model_token_limit_breached": per_call_overrun,
        "campaign_model_token_limit_breached": campaign_overrun,
        "budget_breached": breached,
    }


def _protocol_review_terminal_status(
    *, pending: list[str], reviews: list[dict[str, Any]],
    approved_protocols: list[dict[str, Any]], has_write_scope: bool,
) -> str | None:
    """Derive the owner-facing status from durable verifier receipts."""
    if pending:
        return "PROTOCOL_REVIEW_PENDING"
    if approved_protocols:
        return (
            "PROTOCOL_APPROVED_AWAITING_OWNER_PIVOT_DECISION"
            if has_write_scope else "PROTOCOL_APPROVED_AWAITING_OPTIMIZATION_SCOPE"
        )
    if any(item.get("decision") == "REJECT" for item in reviews):
        return "PROTOCOL_REJECTED"
    return None


def _safe_failure_diagnostics(exc: Exception) -> list[dict[str, Any]]:
    """Return schema locations/messages without copying untrusted response values."""
    from .provider_diagnostics import safe_chatgpt_failure_diagnostics
    provider_diagnostics = safe_chatgpt_failure_diagnostics(exc)
    if provider_diagnostics:
        return provider_diagnostics
    if isinstance(exc, V2RuntimeError):
        # V2RuntimeError messages are fixed Core contract failures; they never
        # interpolate model-authored text, source contents, or provider bodies.
        return [{"location": [], "type": "v2_runtime_contract",
                 "message": str(exc)[:400]}]
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        repo_root = Path(__file__).resolve().parents[2]
        safe_frames = []
        for frame in traceback.extract_tb(exc.__traceback__ or None)[-8:]:
            try:
                relative_file = Path(frame.filename).resolve().relative_to(repo_root).as_posix()
            except (OSError, ValueError):
                continue
            safe_frames.append({
                "file": relative_file[:240], "line": int(frame.lineno),
                "function": str(frame.name)[:120],
            })
        return ([{"location": [], "type": "python_exception",
                  "message": "exception message omitted", "frames": safe_frames}]
                if safe_frames else [])
    try:
        records = errors(include_input=False, include_context=False, include_url=False)
    except TypeError:
        records = errors()
    return [{
        "location": [str(part)[:120] for part in item.get("loc", ())[:12]],
        "type": str(item.get("type", "unknown"))[:120],
        "message": str(item.get("msg", "validation failed"))[:400],
    } for item in records[:12] if isinstance(item, dict)]


def run_v2_explore(args: Any) -> dict[str, Any]:
    """Create/reopen one frozen Full v2 Exploration campaign and advance it."""
    goal = args.goal
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 4000 or "\x00" in goal:
        raise V2CampaignCLIError("--goal must contain 1 to 4000 non-NUL characters")
    benchmark_time_only = getattr(args, "benchmark_time_only", False)
    if not isinstance(benchmark_time_only, bool):
        raise V2CampaignCLIError("benchmark_time_only must be a boolean")
    approve_time_only_unlimited_calls = getattr(
        args, "approve_time_only_unlimited_calls", False,
    )
    if not isinstance(approve_time_only_unlimited_calls, bool):
        raise V2CampaignCLIError("approve_time_only_unlimited_calls must be a boolean")
    if approve_time_only_unlimited_calls and not benchmark_time_only:
        raise V2CampaignCLIError(
            "unlimited call approval is only valid for the exact Time Only benchmark scope"
        )
    max_budget = 100 if not benchmark_time_only else None
    iteration_ceiling = 100 if not benchmark_time_only else None
    if ((not benchmark_time_only and (isinstance(args.max_agent_calls, bool)
             or not 4 <= args.max_agent_calls <= max_budget))
            or isinstance(getattr(args, "max_evaluator_calls", 16), bool)
            or (not benchmark_time_only and not 1 <= getattr(args, "max_evaluator_calls", 16) <= 1000)
            or (not benchmark_time_only and (isinstance(args.max_model_tokens, bool)
                or not 1 <= args.max_model_tokens <= 100_000))
            or isinstance(getattr(args, "deadline_seconds", 3600), bool)
            or not 1 <= getattr(args, "deadline_seconds", 3600) <= 86_400
            or (not benchmark_time_only and (isinstance(args.approve_up_to_calls, bool)
                or not 0 <= args.approve_up_to_calls <= args.max_agent_calls))
            or (not benchmark_time_only and (isinstance(args.max_iterations, bool)
                or not 1 <= args.max_iterations <= iteration_ceiling))
            or isinstance(args.timeout_seconds, bool)
            or not 1 <= args.timeout_seconds <= (3600 if benchmark_time_only else 300)
            or (getattr(args, "task_deadline_epoch", None) is not None
                and (isinstance(args.task_deadline_epoch, bool)
                     or not isinstance(args.task_deadline_epoch, (int, float))
                     or not math.isfinite(args.task_deadline_epoch)
                     or args.task_deadline_epoch <= time.time()))
            or not isinstance(args.model, str) or not args.model.strip() or len(args.model) > 200):
        raise V2CampaignCLIError("v2 call, token, or iteration bounds are invalid")
    if not benchmark_time_only and args.approve_up_to_calls > args.max_agent_calls:
        raise V2CampaignCLIError("--approve-up-to-calls cannot exceed --max-agent-calls")
    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir() or repo.is_symlink():
        raise V2CampaignCLIError("--repo must be a real local Git repository directory")
    paths = _read_paths(repo, args.read_path)
    experiment_executor = None
    experiment_catalog: tuple[dict[str, str], ...] = ()
    boardgames_task_id = getattr(args, "boardgames_task_id", None)
    if boardgames_task_id is not None:
        if args.max_iterations > 5 or getattr(args, "deadline_seconds", 3600) > 3600:
            raise V2CampaignCLIError(
                "Board Games pilot is capped at five iterations and one hour per campaign"
            )
        _require_committed_pilot_inputs(repo, (
            "benchmarks/discoverybench_boardgames/runner.py",
            "benchmarks/discoverybench_boardgames/pilot_manifest.json",
            "examples/exploration_diagnostic_v1/discoverybench_boardgames/data.csv",
        ))
        runner_path = repo / "benchmarks" / "discoverybench_boardgames" / "runner.py"
        if runner_path.is_symlink() or not runner_path.is_file() or not runner_path.resolve().is_relative_to(repo):
            raise V2CampaignCLIError("registered Board Games experiment runner is missing or unsafe")
        runner_spec = importlib.util.spec_from_file_location(
            "bananloop_boardgames_registered_runner", runner_path,
        )
        if runner_spec is None or runner_spec.loader is None:
            raise V2CampaignCLIError("registered Board Games experiment runner cannot be loaded")
        runner_module = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner_module)
        try:
            experiment_executor = runner_module.BoardGamesExperimentExecutor(repo, boardgames_task_id)
        except (OSError, ValueError) as exc:
            raise V2CampaignCLIError(f"--boardgames-task-id is invalid: {exc}") from exc
        experiment_catalog = experiment_executor.catalog
    requested_write_paths = list(getattr(args, "optimization_write_path", ()) or ())
    write_paths = _read_paths(repo, requested_write_paths) if requested_write_paths else ()
    benchmark_auto_pivot = getattr(args, "benchmark_auto_pivot", False)
    fixture_path_arg = getattr(args, "evaluator_fixture", None)
    if not isinstance(benchmark_auto_pivot, bool):
        raise V2CampaignCLIError("benchmark auto-pivot mode must be a boolean")
    if benchmark_time_only and (not benchmark_auto_pivot or fixture_path_arg is None
                                or not write_paths):
        raise V2CampaignCLIError(
            "time-only budgets require benchmark auto-pivot, an evaluator fixture, and exact write scope"
        )
    if benchmark_time_only and getattr(args, "max_candidate_iterations", None) is not None:
        raise V2CampaignCLIError("time-only benchmark cannot set a candidate iteration cap")
    if not set(write_paths) <= set(paths):
        raise V2CampaignCLIError("--optimization-write-path values must also appear in --read-path")
    fixture = None
    if fixture_path_arg:
        try:
            fixture = EvaluatorFixtureV1.load(fixture_path_arg)
        except ValueError as exc:
            raise V2CampaignCLIError(f"--evaluator-fixture is invalid: {exc}") from exc
    if fixture is not None and write_paths:
        candidate_iterations = getattr(args, "max_candidate_iterations", None if benchmark_time_only else 1)
        minimum_evaluator_calls = _minimum_fixture_optimization_evaluator_calls(
            fixture, candidate_iterations=candidate_iterations,
        )
        configured_evaluator_calls = getattr(args, "max_evaluator_calls", 16)
        if configured_evaluator_calls < minimum_evaluator_calls:
            raise V2CampaignCLIError(
                "--max-evaluator-calls is too low for a complete one-candidate lifecycle "
                f"with the selected evaluator fixture; minimum is {minimum_evaluator_calls} "
                f"at repeatability=1 and candidate_iterations={candidate_iterations}"
            )
    spec, roles, _policy = _build_spec(
        repo, goal, paths, max_agent_calls=args.max_agent_calls,
        max_model_tokens=args.max_model_tokens, model=args.model,
        max_evaluator_calls=getattr(args, "max_evaluator_calls", 16),
        max_iterations=(None if benchmark_time_only else args.max_iterations),
        max_candidate_iterations=(None if benchmark_time_only else
                                  getattr(args, "max_candidate_iterations", 1)),
        deadline_seconds=getattr(args, "deadline_seconds", 3600),
        max_experiments=None,
        optimization_write_paths=write_paths,
        evaluator_fixture_digest=fixture.content_digest() if fixture else None,
        benchmark_auto_pivot=benchmark_auto_pivot,
        benchmark_time_only=benchmark_time_only,
    )
    runtime_paths = RuntimePaths.for_repo(
        repo, Path(args.state_dir).expanduser() if args.state_dir else None,
    )
    registry = CampaignRegistry(repo, paths=runtime_paths)
    entry, state_root, _created = registry.reserve(goal, args.request_id, activate=False)
    owner_request_id = args.request_id if args.request_id is not None else entry.request_key
    database = state_root / "campaign.sqlite3"
    _initialize_campaign(database, spec)
    attempt_id = "a-" + hashlib.sha256(
        f"{entry.campaign_id}:{args.request_id}:{utc_now()}".encode(),
    ).hexdigest()[:24]
    durable_breach_marker = _read_budget_breach_marker(database)
    durable_per_call_limit = (
        durable_breach_marker.get(
            "per_call_limit", None if benchmark_time_only else args.max_model_tokens,
        ) if durable_breach_marker is not None else
        None if benchmark_time_only else args.max_model_tokens
    )
    durable_campaign_limit = (
        durable_breach_marker.get("campaign_limit", spec.budget.max_model_tokens)
        if durable_breach_marker is not None else spec.budget.max_model_tokens
    )
    durable_call_history = (
        _read_durable_provider_calls(database)
        if durable_breach_marker is not None
        or durable_per_call_limit is not None or durable_campaign_limit is not None
        else []
    )
    durable_token_budget = _model_token_budget_status(
        durable_call_history,
        per_call_limit=durable_per_call_limit,
        campaign_limit=durable_campaign_limit,
    )
    if durable_breach_marker is not None:
        if type(durable_breach_marker.get("per_call_breached")) is bool:
            durable_token_budget["per_call_model_token_limit_breached"] = (
                durable_breach_marker["per_call_breached"]
            )
        if type(durable_breach_marker.get("campaign_breached")) is bool:
            durable_token_budget["campaign_model_token_limit_breached"] = (
                durable_breach_marker["campaign_breached"]
            )
        durable_token_budget["budget_breached"] = True
    if durable_token_budget["budget_breached"]:
        if durable_breach_marker is None:
            _recover_budget_breach_marker(database, durable_token_budget)
        report = {
            "attempt_id": attempt_id, "campaign_id": entry.campaign_id,
            "status": "BUDGET_BREACHED", "mode": "EXPLORATION", "profile": "FULL",
            "spec_hash": spec.approved_hash(), "base_commit": spec.base_commit,
            "read_paths": list(paths), "optimization_write_paths": list(write_paths),
            "provider": "chatgpt_plan", "model": args.model,
            "request_id": args.request_id, "request_history": [],
            "usage": _aggregate_reported_usage([]), "live_model_called": False,
            "automatic_replay": False, "optimization_pivot": [],
            **durable_token_budget,
        }
        report["report_path"] = _write_live_report(state_root, report)
        return {**report, "state_dir": str(state_root)}
    trusted_public_evidence_digests = _stage_protocol_review_attestation(
        repo=repo, state_root=state_root, spec_hash=spec.approved_hash(),
        requested_path=getattr(args, "protocol_review_attestation", None),
    )
    trusted_local_content_review_digests = _stage_local_content_review_evidence(
        repo=repo, state_root=state_root, spec_hash=spec.approved_hash(),
        requested_path=getattr(args, "local_content_review_evidence", None),
    )
    if fixture is not None:
        fixture_bytes = fixture.canonical_bytes()
        fixture_digest = fixture.content_digest()
        fixture_dir = state_root / "rpdi05" / "published"
        fixture_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fixture_asset = fixture_dir / fixture_digest
        if fixture_asset.is_symlink():
            raise V2CampaignCLIError("persisted evaluator fixture asset is a symlink")
        if fixture_asset.exists():
            if not fixture_asset.is_file() or hashlib.sha256(fixture_asset.read_bytes()).hexdigest() != fixture_digest:
                raise V2CampaignCLIError("persisted evaluator fixture asset failed integrity check")
        else:
            fixture_asset.write_bytes(fixture_bytes)
            fixture_asset.chmod(0o400)
        fixture_copy = state_root / "trusted-evaluator-fixture.json"
        if fixture_copy.is_symlink():
            raise V2CampaignCLIError("persisted evaluator fixture copy is a symlink")
        if fixture_copy.exists():
            try:
                if EvaluatorFixtureV1.load(fixture_copy).content_digest() != fixture_digest:
                    raise V2CampaignCLIError("evaluator fixture differs from the frozen campaign digest")
            except ValueError as exc:
                raise V2CampaignCLIError("persisted evaluator fixture is invalid") from exc
        else:
            fixture_copy.write_bytes(fixture_bytes)
            fixture_copy.chmod(0o600)
    roles_path = _persist_role_registry(state_root, roles)

    ledger = registry.budget_ledger()
    try:
        root_caps: dict[str, int | None] = {
            "agent_calls": spec.budget.max_agent_calls,
            "evaluator_calls": spec.budget.max_evaluator_calls,
            "evaluation_units": spec.budget.max_evaluation_units,
            "experiments": spec.budget.max_experiments,
            "attempts": spec.budget.max_attempts,
            "model_tokens": spec.budget.max_model_tokens,
        }
        ledger.create_root(entry.campaign_id, root_caps)
    finally:
        ledger.close()

    graph = GraphRepository.open(str(database), campaign_id=entry.campaign_id)
    queue = registry.worker_queue(recover=True)
    try:
        if not graph.scheduling_snapshot()["nodes"]:
            graph.mutate({
                "command_id": "owner-initial-exploration-" + entry.campaign_id,
                "idempotency_key": "owner-initial-exploration-" + entry.campaign_id,
                "expected_graph_revision": graph.graph_revision(),
                "changes": [{
                    "type": "AddNode", "node_id": "explore-initial", "phase": "EXPLORATION",
                    "payload": {"hypothesis": goal, "iteration": 0},
                }],
            })
        runtime = V2ResearchRuntime(
            graph=graph, queue=queue, campaign_id=entry.campaign_id,
            state_root=state_root, role_registry=roles,
            trusted_artifact_digests=(
                *((fixture.content_digest(),) if fixture else ()),
            ),
        )
        if args.approve_up_to_calls == 0 and not approve_time_only_unlimited_calls:
            return {
                "status": "READY_FOR_OWNER_APPROVAL", "mode": "EXPLORATION",
                "profile": "FULL", "campaign_id": entry.campaign_id,
                "spec_hash": spec.approved_hash(), "base_commit": spec.base_commit,
                "read_paths": list(paths), "state_dir": str(state_root),
                "role_registry_path": str(roles_path),
                "protocol_review_evidence_digests": list(trusted_public_evidence_digests),
                "local_content_review_evidence_digests": list(trusted_local_content_review_digests),
                "live_model_called": False,
            }

        auth = ChatGPTPlanAuth()
        if not auth.status()["connected"]:
            raise V2CampaignCLIError("ChatGPT is not connected; use bananloop-chatgpt status first")
        call_history: list[dict[str, Any]] = []

        def observe_call(role_id: str, receipt: dict[str, Any]) -> None:
            recorded = {"attempt_id": attempt_id, "role_id": role_id, **receipt}
            call_history.append(recorded)
            _record_provider_call(
                database, recorded,
                per_call_limit=None if benchmark_time_only else args.max_model_tokens,
                campaign_limit=spec.budget.max_model_tokens,
            )

        def observe_dispatch(role_id: str, deadline: float | None = None):
            def record(receipt: dict[str, Any]) -> None:
                recorded = {"attempt_id": attempt_id, "role_id": role_id, **receipt}
                active_deadline = (runtime.adapter.campaign_deadline_epoch
                                   if deadline is None else deadline)
                try:
                    record_provider_dispatch(
                        database, recorded, deadline_epoch=active_deadline,
                    )
                except ProviderDispatchDeadlineExpired as exc:
                    raise V2CampaignCLIError(str(exc)) from exc
            return record

        def guard_dispatch(deadline: float | None = None) -> None:
            token_budget = _model_token_budget_status(
                call_history,
                per_call_limit=None if benchmark_time_only else args.max_model_tokens,
                campaign_limit=spec.budget.max_model_tokens,
            )
            if token_budget["budget_breached"]:
                raise V2CampaignCLIError(
                    "known model-token budget overrun; stopping before another dispatch",
                )
            active_deadline = (runtime.adapter.campaign_deadline_epoch
                               if deadline is None else deadline)
            try:
                check_provider_dispatch_deadline(active_deadline)
            except ProviderDispatchDeadlineExpired as exc:
                raise V2CampaignCLIError(str(exc)) from exc

        def observe_http_invocation(role_id: str, deadline: float | None = None):
            def record(event: dict[str, Any]) -> None:
                recorded = {"attempt_id": attempt_id, "role_id": role_id, **event}
                active_deadline = (runtime.adapter.campaign_deadline_epoch
                                   if deadline is None else deadline)
                try:
                    record_local_http_invocation(
                        database, recorded, deadline_epoch=active_deadline,
                    )
                except ProviderDispatchDeadlineExpired as exc:
                    raise V2CampaignCLIError(str(exc)) from exc
            return record

        # Core inserts this exact registered catalog after reading the frozen
        # Board Games task config; it is not worker-selected data.
        researcher = ChatGPTPlanResearcher(
            auth, approved_model=args.model, timeout_seconds=args.timeout_seconds,
            call_observer=lambda receipt: observe_call("researcher", receipt),
            input_fields=_researcher_input_fields(
                allow_registered_experiments=experiment_executor is not None,
                require_protocol_intent=fixture is not None,
            ),
        )
        if hasattr(researcher, "dispatch_observer"):
            researcher.dispatch_observer = observe_dispatch("researcher")
        if hasattr(researcher, "dispatch_guard"):
            researcher.dispatch_guard = guard_dispatch
        if hasattr(researcher, "http_invocation_observer"):
            researcher.http_invocation_observer = observe_http_invocation("researcher")
        try:
            researcher.check_model()
        except SIWCError as exc:
            raise V2CampaignCLIError(str(exc)) from exc
        deadline_epoch = _campaign_deadline(
            state_root, campaign_id=entry.campaign_id, spec_hash=spec.approved_hash(),
            time_limit_seconds=spec.budget.deadline_seconds,
            inherited_deadline_epoch=getattr(args, "task_deadline_epoch", None),
        )
        runtime.adapter.campaign_deadline_epoch = deadline_epoch
        try:
            verifier_calls = 0
            reviews_before = _complete_pending_protocol_reviews(
                graph=graph, queue=queue, campaign_id=entry.campaign_id,
                published_root=state_root / "rpdi05" / "published", auth=auth,
                trusted_public_evidence_digests=trusted_public_evidence_digests,
                trusted_local_content_review_digests=trusted_local_content_review_digests,
                model=args.model, timeout_seconds=args.timeout_seconds,
                remaining_calls=None if benchmark_time_only else args.approve_up_to_calls,
                call_observer=lambda receipt: observe_call("independent_verifier", receipt),
                dispatch_observer=observe_dispatch(
                    "independent_verifier", runtime.adapter.campaign_deadline_epoch,
                ),
                dispatch_guard=lambda: guard_dispatch(runtime.adapter.campaign_deadline_epoch),
                http_invocation_observer=observe_http_invocation(
                    "independent_verifier", runtime.adapter.campaign_deadline_epoch,
                ),
                deadline_epoch=runtime.adapter.campaign_deadline_epoch,
            )
            verifier_calls += int(reviews_before["calls_used"])
            remaining_approved = (None if benchmark_time_only else
                                  max(0, args.approve_up_to_calls - verifier_calls))
            researcher_capacity = _remaining_researcher_calls(
                queue, entry.campaign_id,
                None if benchmark_time_only else args.max_agent_calls - 1,
            )
            protocol_gate_closed = bool(
                reviews_before["pending_proposal_digests"]
                or (fixture is not None and reviews_before["approved_protocols"])
            )
            iterations = (0 if protocol_gate_closed else (
                None if benchmark_time_only else min(
                    args.max_iterations, remaining_approved, researcher_capacity,
                )
            ))
            if iterations is None or iterations > 0:
                result = runtime.run_campaign(
                    visible_paths=paths, invoke=make_researcher_invoke(
                        researcher,
                        protocol_binder=(
                            (lambda intent, source: fixture.bind(
                                intent, source_snapshot_id=source,
                            )) if fixture else None
                        ),
                        experiment_executor=experiment_executor,
                        experiment_catalog=experiment_catalog,
                    ),
                    max_iterations=iterations,
                )
            else:
                result = {
                    "status": (
                        "PROTOCOL_REVIEW_PENDING" if reviews_before["pending_proposal_digests"]
                        else "PROTOCOL_APPROVED_AWAITING_OWNER" if protocol_gate_closed
                        else "CALL_ALLOWANCE_EXHAUSTED" if remaining_approved == 0
                        else "RESEARCH_ROLE_ALLOCATION_EXHAUSTED"
                    ),
                    "campaign_id": entry.campaign_id, "iterations_this_call": 0,
                    "completed": [],
                }
            researcher_calls = sum(
                bool(item.get("dispatched")) for item in call_history
                if item.get("role_id") == "researcher"
            )
            reviews_after = _complete_pending_protocol_reviews(
                graph=graph, queue=queue, campaign_id=entry.campaign_id,
                published_root=state_root / "rpdi05" / "published", auth=auth,
                trusted_public_evidence_digests=trusted_public_evidence_digests,
                trusted_local_content_review_digests=trusted_local_content_review_digests,
                model=args.model, timeout_seconds=args.timeout_seconds,
                remaining_calls=(None if benchmark_time_only else
                    max(0, args.approve_up_to_calls - verifier_calls - researcher_calls)),
                call_observer=lambda receipt: observe_call("independent_verifier", receipt),
                dispatch_observer=observe_dispatch(
                    "independent_verifier", runtime.adapter.campaign_deadline_epoch,
                ),
                dispatch_guard=lambda: guard_dispatch(runtime.adapter.campaign_deadline_epoch),
                http_invocation_observer=observe_http_invocation(
                    "independent_verifier", runtime.adapter.campaign_deadline_epoch,
                ),
                deadline_epoch=runtime.adapter.campaign_deadline_epoch,
            )
            result["protocol_reviews"] = reviews_after["reviews"]
            result["pending_protocol_proposals"] = reviews_after["pending_proposal_digests"]
            terminal_protocol_status = _protocol_review_terminal_status(
                pending=result["pending_protocol_proposals"],
                reviews=reviews_after["reviews"],
                approved_protocols=reviews_after["approved_protocols"],
                has_write_scope=bool(write_paths),
            )
            if terminal_protocol_status is not None:
                result["status"] = terminal_protocol_status
            result["optimization_pivot"] = []
            approval_digests = {
                item["approval_digest"]
                for source in (reviews_before, reviews_after)
                for item in source.get("approved_protocols", ())
            }
            token_budget = _model_token_budget_status(
                call_history,
                per_call_limit=None if benchmark_time_only else args.max_model_tokens,
                campaign_limit=spec.budget.max_model_tokens,
            )
            if token_budget["budget_breached"]:
                result["status"] = "BUDGET_BREACHED"
                approval_digests.clear()
            for approval_digest in sorted(approval_digests):
                result["optimization_pivot"].append(_record_verified_optimization_pivot(
                    repo=repo, state_root=state_root, campaign_id=entry.campaign_id,
                    registry_root=runtime_paths.root,
                    parent_spec=spec, graph=graph, queue=queue, roles=roles,
                    visible_paths=paths, write_paths=write_paths,
                    approval_digest=approval_digest, deadline_epoch=deadline_epoch,
                ))
            if any(item.get("status") == "NO_EXECUTABLE_RESEARCH_HYPOTHESIS"
                   for item in result["optimization_pivot"]):
                result["status"] = "PROTOCOL_APPROVED_AWAITING_OPTIMIZATION_HYPOTHESIS"
            if any(item.get("status") == "PENDING_OWNER_PIVOT_DECISION"
                   for item in result["optimization_pivot"]):
                result["status"] = "PENDING_OWNER_PIVOT_DECISION"
            if any(item.get("status") == "BENCHMARK_AUTO_CHILD_REPLAY_REQUIRES_DIRECT_RESUME"
                   for item in result["optimization_pivot"]):
                result["status"] = "BENCHMARK_AUTO_CHILD_REPLAY_REQUIRES_DIRECT_RESUME"
            elif any(item.get("status") == "BENCHMARK_AUTO_CHILD_CREATED"
                   for item in result["optimization_pivot"]):
                result["status"] = "BENCHMARK_AUTO_CHILD_CREATED"
            _record_current_run_pivot_handoffs(
                database=database, campaign_id=entry.campaign_id,
                attempt_id=attempt_id, request_id=owner_request_id,
                pivots=result.get("optimization_pivot", []), deadline_epoch=deadline_epoch,
                approved_calls=None if benchmark_time_only else args.approve_up_to_calls,
            )
        except Exception as exc:
            token_budget = _model_token_budget_status(
                call_history,
                per_call_limit=None if benchmark_time_only else args.max_model_tokens,
                campaign_limit=spec.budget.max_model_tokens,
            )
            report = {
                "attempt_id": attempt_id, "campaign_id": entry.campaign_id,
                "status": "BUDGET_BREACHED" if token_budget["budget_breached"] else "RUN_FAILED",
                "provider": "chatgpt_plan", "model": args.model,
                "request_history": call_history,
                "usage": _aggregate_reported_usage(call_history),
                "failure_type": type(exc).__name__,
                "automatic_replay": False,
                **token_budget,
            }
            diagnostics = _safe_failure_diagnostics(exc)
            if diagnostics:
                report["failure_diagnostics"] = diagnostics
            report["report_path"] = _write_live_report(state_root, report)
            return {
                **report, "state_dir": str(state_root),
                "live_model_called": bool(report["request_history"]),
            }
        token_budget = _model_token_budget_status(
            call_history,
            per_call_limit=None if benchmark_time_only else args.max_model_tokens,
            campaign_limit=spec.budget.max_model_tokens,
        )
        if token_budget["budget_breached"]:
            result["status"] = "BUDGET_BREACHED"
        response = {
            **result, "mode": "EXPLORATION", "profile": "FULL",
            "spec_hash": spec.approved_hash(), "base_commit": spec.base_commit,
            "read_paths": list(paths), "optimization_write_paths": list(write_paths),
            "role_registry_path": str(roles_path), "state_dir": str(state_root),
            "protocol_review_evidence_digests": list(trusted_public_evidence_digests),
            "local_content_review_evidence_digests": list(trusted_local_content_review_digests),
            "provider": "chatgpt_plan", "model": args.model,
            "live_model_called": any(item.get("dispatched") for item in call_history),
            "usage": _aggregate_reported_usage(call_history),
            "owner_request_id": owner_request_id,
            "request_id": researcher.last_request_id,
            "request_history": call_history,
            "attempt_id": attempt_id,
            "automatic_replay": False,
            **token_budget,
        }
        response["report_path"] = _write_live_report(state_root, {
            **response, "status": response.get("status", "UNKNOWN"),
        })
        return response
    finally:
        queue.close()
        graph.close()
