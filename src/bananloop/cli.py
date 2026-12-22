from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import sys
import uuid
from pathlib import Path

from .application import CampaignApplication
from .bootstrap import BootstrapError, bootstrap_campaign
from .bootstrap_state import bootstrap_status, write_bootstrap_status
from .agent_profiles import AgentProfileError, load_agent_profiles
from .contracts import AgentConfig, BudgetSpec, CampaignSpec, Direction, GuardrailSpec, MetricSpec, NonRegressionSpec, PairedComparison, PivotDecisionCommand, PivotProposal, RuntimePaths, utc_now
from .codex_hook import main as codex_hook_main
from .engine import ControlledInterruption, Engine, EngineError
from .export import export_champion
from .integrity import EvaluationIntegrityError, discover_evaluation_assets, evaluation_fingerprint
from .lock import CampaignLock, CampaignLockError
from .operator_control import reconcile_control
from .report import build_report, render_markdown
from .registry import CampaignRegistry, RegistryError, assert_safe_campaign_db
from .store import CampaignStore, StoreError, campaign_db_initialized
from .wizard import confirm_spec, discover_project, needs_interactive_init, run_init_wizard
from .workspace import WorkspaceError, WorkspaceManager, assert_clean_source, current_commit

MAX_FROZEN_PORTFOLIO_BYTES = 1024 * 1024


def _read_frozen_portfolio(path: str | Path) -> tuple[str, str]:
    """Read a bounded UTF-8 portfolio and return its exact text and byte digest."""
    try:
        with Path(path).open("rb") as stream:
            portfolio_bytes = stream.read(MAX_FROZEN_PORTFOLIO_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read frozen portfolio: {exc}") from exc
    if len(portfolio_bytes) > MAX_FROZEN_PORTFOLIO_BYTES:
        raise ValueError(
            f"frozen portfolio exceeds the {MAX_FROZEN_PORTFOLIO_BYTES}-byte limit"
        )
    try:
        portfolio_json = portfolio_bytes.decode("utf-8")
        json.loads(portfolio_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("frozen portfolio must be valid UTF-8 JSON without a BOM") from exc
    return portfolio_json, hashlib.sha256(portfolio_bytes).hexdigest()


def _guard(value: str) -> GuardrailSpec:
    for op in ("<=", ">=", "==", "<", ">"):
        if op in value:
            name, bound = value.split(op, 1)
            return GuardrailSpec(metric=name.strip(), operator=op, bound=float(bound.strip()))
    raise argparse.ArgumentTypeError("guard must look like metric<=123")


def _non_regression(value: str) -> NonRegressionSpec:
    parts = [part.strip() for part in value.split(":")]
    if len(parts) not in {2, 3} or parts[1] not in {"maximize", "minimize"}:
        raise argparse.ArgumentTypeError(
            "non-regression must look like metric:maximize[:tolerance] or metric:minimize[:tolerance]"
        )
    tolerance = float(parts[2]) if len(parts) == 3 else 0.0
    return NonRegressionSpec(
        metric=parts[0],
        direction=Direction(parts[1]),
        tolerance=tolerance,
    )


def _paths(repo: Path, state_dir: str | None) -> RuntimePaths:
    paths = RuntimePaths.for_repo(repo, Path(state_dir) if state_dir else None)
    paths.ensure()
    assert_safe_campaign_db(paths.db)
    return paths


def _selected_paths(args: argparse.Namespace, *, create: bool = True) -> RuntimePaths:
    repo = Path(args.repo).resolve()
    state_dir = getattr(args, "state_dir", None)
    campaign_id = getattr(args, "campaign_id", None)
    if state_dir and campaign_id:
        raise RegistryError("--state-dir and --campaign-id cannot be used together")
    if state_dir:
        return _paths(repo, state_dir) if create else RuntimePaths.for_repo(repo, Path(state_dir))
    state_root, resolved_campaign_id = CampaignRegistry(repo).resolve(campaign_id)
    if resolved_campaign_id is not None and campaign_id is None:
        args.campaign_id = resolved_campaign_id
    paths = RuntimePaths.for_repo(repo, state_root)
    if create:
        paths.ensure()
    assert_safe_campaign_db(paths.db)
    return paths


def _display_campaign_id(args: argparse.Namespace, paths: RuntimePaths) -> str | None:
    campaign_id = getattr(args, "campaign_id", None)
    if campaign_id:
        return campaign_id
    if getattr(args, "state_dir", None):
        digest = hashlib.sha256(str(paths.root).encode("utf-8")).hexdigest()[:32]
        return "state-" + digest
    return None


def _operator_campaign_id(args: argparse.Namespace, paths: RuntimePaths) -> str:
    return _display_campaign_id(args, paths) or "state-" + hashlib.sha256(str(paths.root).encode("utf-8")).hexdigest()[:32]


def _agent_config(args: argparse.Namespace) -> AgentConfig:
    profiles = load_agent_profiles(Path(args.agent_profiles) if getattr(args, "agent_profiles", None) else None)
    agent_kind = args.agent or profiles["default"].get("kind") or "codex"
    extra_args: list[str] = []
    if agent_kind == "codex":
        extra_args = args.codex_arg or []
    elif agent_kind == "pi":
        extra_args += args.pi_arg or []
    base = {
        "kind": agent_kind,
        "command": shlex.split(args.agent_cmd) if args.agent_cmd else [],
        "model": args.model,
        "extra_args": extra_args,
        "provider": args.provider,
        "reasoning_effort": args.thinking if agent_kind == "pi" else None,
    }
    base.update({key: value for key, value in profiles["default"].items() if value is not None})
    # Explicit CLI options are more specific than the optional profile file.
    base.update({
        "kind": agent_kind,
        "model": args.model if args.model is not None else base.get("model"),
        "provider": args.provider if args.provider is not None else base.get("provider"),
        "reasoning_effort": args.thinking if args.thinking is not None else base.get("reasoning_effort"),
        "extra_args": extra_args if extra_args else base.get("extra_args", []),
    })
    return AgentConfig(
        **base,
        roles=profiles["roles"],
    )


def cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not args.allow_dirty:
        assert_clean_source(repo)
    base = current_commit(repo)

    interactive = needs_interactive_init(args)
    if interactive:
        if not args.interactive and not sys.stdin.isatty():
            raise ValueError(
                "missing required init fields in non-interactive mode; "
                "provide --goal/--eval-cmd/--metric/--target/--min-improvement or use --interactive"
            )
        run_init_wizard(args, repo, base)

    if args.direction is None:
        args.direction = "maximize"
    agent = _agent_config(args)
    evaluation_command = shlex.split(args.eval_cmd)
    validation_command = (
        shlex.split(args.validation_eval_cmd)
        if args.validation_eval_cmd
        else []
    )
    holdout_command = (
        shlex.split(args.holdout_eval_cmd)
        if args.holdout_eval_cmd
        else []
    )

    discovered_assets = {}
    for command in (evaluation_command, validation_command, holdout_command):
        if not command:
            continue
        for asset in discover_evaluation_assets(repo, command, args.eval_asset):
            discovered_assets[asset.path] = asset
    evaluation_assets = [
        discovered_assets[path] for path in sorted(discovered_assets)
    ]
    frozen_paths = [asset.path for asset in evaluation_assets]
    protected_paths = list(dict.fromkeys([*(args.protect or []), *frozen_paths]))
    frozen_portfolio_json = None
    frozen_portfolio_sha256 = None
    if getattr(args, "frozen_portfolio", None):
        frozen_portfolio_json, frozen_portfolio_sha256 = _read_frozen_portfolio(args.frozen_portfolio)
    spec = CampaignSpec(
        goal=args.goal,
        source_repo=str(repo),
        base_commit=base,
        evaluation_command=evaluation_command,
        evaluator_timeout_seconds=args.evaluator_timeout_seconds,
        validation_command=validation_command,
        validation_timeout_seconds=args.validation_timeout_seconds,
        holdout_command=holdout_command,
        holdout_timeout_seconds=args.holdout_timeout_seconds,
        evaluation_assets=evaluation_assets,
        agent_hidden_paths=args.agent_hide or [],
        agent_visible_metrics=args.agent_metric or [],
        agent_visible_diagnostics=args.agent_diagnostic or [],
        paired_comparison=PairedComparison.model_validate_json(Path(args.paired_policy).read_text()) if args.paired_policy else None,
        primary_metric=MetricSpec(
            name=args.metric,
            direction=Direction(args.direction),
            target=args.target,
            min_improvement=args.min_improvement,
            unit=args.unit,
            minimum=args.metric_min,
            maximum=args.metric_max,
        ),
        guardrails=args.guard or [],
        non_regression=args.non_regression or [],
        mandatory_checks=args.check or [],
        editable_scope=args.editable or ["**"],
        protected_paths=protected_paths,
        forbidden_diff_patterns=args.forbid_diff_regex or [],
        budget=BudgetSpec(
            max_evaluation_units=args.max_evaluation_units,
            evaluation_units_per_call=args.evaluation_units_per_call,
            max_experiments=args.max_experiments,
            max_attempts=args.max_attempts,
            max_agent_calls=args.max_agent_calls,
            max_model_tokens=args.max_model_tokens,
            model_token_reserve=args.model_token_reserve,
            model_token_stage_reserves=dict(entry.split("=", 1) for entry in (args.token_reserve or [])),
            max_evaluator_calls=args.max_evaluator_calls,
            deadline_seconds=args.deadline_seconds,
            plateau_experiments=args.plateau,
        ),
        agent=agent,
        selection_mode=getattr(args, "selector_mode", "deterministic"),
        frozen_portfolio_json=frozen_portfolio_json,
        frozen_portfolio_sha256=frozen_portfolio_sha256,
        replicate_label=getattr(args, "replicate_label", None),
    )
    if interactive and not args.yes:
        if not confirm_spec(spec.model_dump(mode="json")):
            print("Campaign not approved; no campaign state was created.")
            return 1

    paths = _paths(repo, args.state_dir)
    store = CampaignStore(paths.db)
    try:
        store.initialize(spec)
    finally:
        store.close()
    fingerprint = evaluation_fingerprint(evaluation_assets) or "-"
    print(
        f"Campaign initialized\nstate: {paths.root}\nbase: {base}"
        f"\nspec: {spec.approved_hash()}\nevaluator_fingerprint: {fingerprint}"
    )
    return 0



def cmd_doctor(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    discovery = discover_project(repo)
    registry = None
    active_campaign_id = None
    if args.state_dir:
        paths = RuntimePaths.for_repo(repo, Path(args.state_dir))
    else:
        registry = CampaignRegistry(repo)
        state_root, active_campaign_id = registry.resolve()
        paths = RuntimePaths.for_repo(repo, state_root)
    initialized = campaign_db_initialized(paths.db)
    payload = {
        "repo": str(repo),
        "base_commit": current_commit(repo) if (repo / ".git").exists() else None,
        "state": str(paths.root),
        "campaign_exists": initialized,
        "campaign_reserved": bool(active_campaign_id) and not initialized,
        "detected_agents": discovery["agents"],
        "detected_test_commands": discovery["test_commands"],
        "detected_python_runtimes": discovery["python_runtimes"],
        "detected_resources": discovery["resources"],
    }
    if registry is not None:
        entries = registry.list()
        payload["campaign_registry"] = str(registry.path)
        payload["active_campaign_id"] = active_campaign_id
        payload["active_campaign_status"] = (
            "INITIALIZED" if initialized else ("RESERVED" if active_campaign_id else None)
        )
        payload["campaign_count"] = len(entries)
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print("\n".join(f"{key}: {value}" for key, value in payload.items()))
    return 0


def cmd_codex_hook(args: argparse.Namespace) -> int:
    """Internal Stop-hook entry point; consumes Codex JSON from stdin."""
    return codex_hook_main()


def cmd_campaigns_list(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    registry = CampaignRegistry(repo)
    payload = []
    for entry, active in registry.list():
        state = registry._validate_state_path(entry.state_path, entry.origin)
        status = bootstrap_status(state)
        db = state / "campaign.sqlite3"
        if campaign_db_initialized(db):
            store = CampaignStore(db)
            try:
                status = store.campaign()["status"]
            finally:
                store.close()
        payload.append({
            "campaign_id": entry.campaign_id,
            "goal": entry.goal_summary,
            "goal_fingerprint": entry.goal_fingerprint,
            "origin": entry.origin,
            "status": status,
            "active": active,
        })
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for item in payload:
            marker = " *" if item["active"] else ""
            print(f"{item['campaign_id']}{marker}\t{item['status']}\t{item['origin']}\t{item['goal']}")
    return 0


def cmd_campaign_inspect(args: argparse.Namespace) -> int:
    """Print safe, application-backed read models for one selected campaign."""
    app = CampaignApplication(args.repo, campaign_id=args.campaign_id,
                              state_dir=getattr(args, "state_dir", None))
    snapshot = app.snapshot()
    campaign_id = snapshot["campaign_id"]
    project = CampaignApplication(args.repo)
    cursor = None
    campaign_summary = None
    for _ in range(1000):
        page = project.list_campaigns(limit=100, cursor=cursor)
        campaign_summary = next(
            (item for item in page["campaigns"] if item["campaign_id"] == campaign_id), None,
        )
        if campaign_summary is not None or page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    if campaign_summary is None:
        raise StoreError("campaign is not present in the safe project index")
    result = {
        "campaign_id": campaign_id,
        "campaign": campaign_summary,
        "snapshot": snapshot,
        "observability": app.observability(),
        "lifecycle": app.lifecycle_projection(),
    }
    if snapshot.get("schema_version") == 2:
        result["graph"] = app.graph_snapshot()
        result["research_scopes"] = app.research_scopes(limit=50)
    else:
        result["graph"] = None
        result["research_scopes"] = {
            "campaign_id": campaign_id, "scopes": [], "next_cursor": None,
            "as_of": snapshot.get("as_of"), "source": "PERSISTED",
        }
    if args.json:
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    else:
        print(f"campaign_id: {campaign_id}")
        print(f"mode: {campaign_summary['mode'] or 'Unavailable'}")
        print(f"profile: {campaign_summary['profile'] or 'Unavailable'}")
        print(f"status: {snapshot.get('status', 'UNKNOWN')}")
        if result["graph"] is not None:
            print(f"graph_revision: {result['graph']['graph_revision']}")
            print(f"research_scopes: {len(result['research_scopes']['scopes'])}")
        print(f"scheduler: {result['observability']['scheduler']['reason'] or 'Unavailable'}")
        print(f"lifecycle: {result['lifecycle']['source']}")
    return 0


def _start_should_resume(reused_campaign: bool, campaign_status: str | None) -> bool:
    return reused_campaign and campaign_status != "READY"


def cmd_start(args: argparse.Namespace) -> int:
    # The bootstrap budget belongs to the user's start request, so repository
    # discovery and safety checks consume it too (not just the agent phase).
    bootstrap_requested_at = utc_now()
    repo = Path(args.repo).resolve()
    discovery = discover_project(repo)
    print("[BananLoop] Inspecting repository", flush=True)
    resource_labels = {
        "readme_files": "README files",
        "benchmark_files": "benchmarks/evaluators",
        "csv_files": "CSV data",
        "compose_files": "Compose files",
        "config_files": "config files",
        "env_files": "environment files (values hidden)",
        "env_keys": "environment variable names (values hidden)",
    }
    for key, label in resource_labels.items():
        paths = discovery["resources"][key]
        if paths:
            shown = ", ".join(paths[:8])
            suffix = f" (+{len(paths) - 8} more)" if len(paths) > 8 else ""
            print(f"[BananLoop] Found {label}: {shown}{suffix}", flush=True)
    if not any(discovery["resources"].values()):
        print("[BananLoop] No benchmark/data/config resources discovered by filename", flush=True)
    if not args.allow_dirty:
        assert_clean_source(repo)
    bootstrap_started_at = bootstrap_requested_at
    new_reservation = True
    if args.state_dir:
        paths = _paths(repo, args.state_dir)
        if campaign_db_initialized(paths.db):
            raise StoreError(
                "campaign state already exists; use run/resume or choose a fresh --state-dir"
            )
    else:
        registry = CampaignRegistry(repo)
        entry, state_root, new_reservation = registry.reserve(args.goal, getattr(args, "request_id", None))
        paths = RuntimePaths.for_repo(repo, state_root)
        paths.ensure()
        args.campaign_id = entry.campaign_id
        bootstrap_started_at = entry.created_at

    reused_campaign = False
    if campaign_db_initialized(paths.db):
        reused_campaign = True
        store = CampaignStore(paths.db)
        try:
            spec = store.spec()
            campaign = store.campaign()
        finally:
            store.close()
        plan = None
        if not args.prepare_only and campaign["status"] in {"GOAL_MET", "STOPPED"}:
            print(json.dumps({"status": campaign["status"], "state": str(paths.root), "campaign_id": _display_campaign_id(args, paths)}, indent=2))
            return 0
    else:
        try:
            with CampaignLock(paths.root / "campaign.lock"):
                if campaign_db_initialized(paths.db):
                    reused_campaign = True
                    store = CampaignStore(paths.db)
                    try:
                        spec = store.spec()
                        campaign = store.campaign()
                    finally:
                        store.close()
                    plan = None
                    if not args.prepare_only and campaign["status"] in {"GOAL_MET", "STOPPED"}:
                        print(json.dumps({"status": campaign["status"], "state": str(paths.root), "campaign_id": _display_campaign_id(args, paths)}, indent=2))
                        return 0
                else:
                    state_path = paths.root / "bootstrap-state.json"
                    if (state_path.exists() or (paths.root / "bootstrap-plan.json").exists() or not new_reservation) and bootstrap_status(paths.root) != "PAUSED_NEEDS_INPUT":
                        raise BootstrapError("bootstrap outcome is UNKNOWN; refusing automatic retry")
                    write_bootstrap_status(paths.root, "STARTED")
                    plan, spec = bootstrap_campaign(
                        repo=repo,
                        goal=args.goal,
                        paths=paths,
                        agent_config=_agent_config(args),
                        agent_timeout_seconds=args.bootstrap_timeout_seconds,
                        max_experiments=args.max_experiments,
                        max_attempts=args.max_attempts,
                        max_agent_calls=args.max_agent_calls,
                        max_evaluator_calls=args.max_evaluator_calls,
                        deadline_seconds=args.deadline_seconds,
                        plateau_experiments=args.plateau,
                        selection_mode=getattr(args, "selector_mode", "deterministic"),
                        started_at=bootstrap_started_at,
                    )
                    if spec is None:
                        write_bootstrap_status(paths.root, "PAUSED_NEEDS_INPUT")
        except CampaignLockError as exc:
            print(f"BananLoop error: {exc}", file=sys.stderr)
            return 2
    if spec is None:
        print(json.dumps({
            "status": "PAUSED_NEEDS_INPUT",
            "summary": plan.summary,
            "needs_input": plan.needs_input,
            "bootstrap_plan": str(paths.root / "bootstrap-plan.json"),
            "campaign_id": _display_campaign_id(args, paths),
        }, indent=2, ensure_ascii=False))
        return 3

    plan_file = paths.root / "bootstrap-plan.json"
    bootstrap_record = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.exists() else {"bootstrap_attempts": []}
    last_attempt = bootstrap_record["bootstrap_attempts"][-1] if bootstrap_record["bootstrap_attempts"] else {}
    readiness = last_attempt.get("readiness")
    print(json.dumps({
        "status": "READY",
        "summary": plan.summary if plan else "Resuming reserved campaign",
        "primary_metric": spec.primary_metric.model_dump(mode="json"),
        "paired_comparison": spec.paired_comparison.model_dump(mode="json") if spec.paired_comparison else None,
        "preparation": {
            "attempts": len(bootstrap_record["bootstrap_attempts"]),
            "snapshot": last_attempt.get("snapshot"),
            "readiness": readiness,
        },
        "state": str(paths.root),
        "campaign_id": _display_campaign_id(args, paths),
        "spec": spec.approved_hash(),
    }, indent=2, ensure_ascii=False))
    if args.prepare_only:
        return 0
    # A supervised prepare creates a READY campaign database before Engine has
    # run. Its explicit confirmation is the first execution, not a resume; a
    # resume control would be rejected from READY and leave the launcher failed.
    return cmd_run(
        args,
        resume=_start_should_resume(reused_campaign, campaign["status"] if reused_campaign else None),
    )


def _open(args: argparse.Namespace) -> tuple[RuntimePaths, CampaignStore, Engine]:
    repo = Path(args.repo).resolve()
    paths = _selected_paths(args, create=False)
    if not campaign_db_initialized(paths.db):
        raise StoreError(
            "campaign is reserved but bootstrap is incomplete; rerun the same bananloop goal"
        )
    store = CampaignStore(paths.db)
    spec = store.spec()
    workspace = WorkspaceManager(Path(spec.source_repo), paths.workspace)
    progress = lambda message: print(f"[BananLoop] {message}", flush=True)
    return paths, store, Engine(store, workspace, progress=progress)


def cmd_run(args: argparse.Namespace, resume: bool = False) -> int:
    repo = Path(args.repo).resolve()
    paths = _selected_paths(args)
    try:
        with CampaignLock(paths.root / "campaign.lock"):
            _, store, engine = _open(args)
            try:
                control_request_id = getattr(args, "request_id", None) if resume else None
                if control_request_id:
                    app = CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None),
                                              state_dir=getattr(args, "state_dir", None))
                    receipt = app.control("resume", control_request_id, store=store)
                    if receipt["status"] == "COMPLETED":
                        print(json.dumps({"campaign_id": _operator_campaign_id(args, paths), "status": store.campaign()["status"], "request_id": control_request_id, "already_completed": True}))
                        return 0
                campaign = engine.run(
                    resume=resume,
                    retry_running_actions=bool(getattr(args, "retry_running_action", False)),
                    retry_failed_actions=bool(getattr(args, "retry_failed_action", False)),
                    agent_timeout_seconds=getattr(args, "agent_timeout_seconds", None),
                )
                if control_request_id:
                    reconcile_control(store, control_request_id)
                payload = {
                    k: campaign[k]
                    for k in (
                        "status", "stop_reason", "stage", "experiment_count",
                        "attempt_count", "agent_calls", "evaluator_calls",
                        "champion_snapshot",
                    )
                }
                payload["campaign_id"] = _display_campaign_id(args, paths)
                print(json.dumps(payload, indent=2))
                return 0 if campaign["status"] != "PAUSED_INFRA" else 2
            except ControlledInterruption as exc:
                print(str(exc), file=sys.stderr)
                return 130
            except KeyboardInterrupt:
                print("BananLoop interrupted by user. Active local agent process was cancelled.", file=sys.stderr)
                return 130
            except EngineError as exc:
                print(f"BananLoop error: {exc}", file=sys.stderr)
                return 2
            finally:
                store.close()
    except CampaignLockError as exc:
        print(f"BananLoop error: {exc}", file=sys.stderr)
        return 2


def cmd_status(args: argparse.Namespace) -> int:
    data = CampaignApplication(
        args.repo, campaign_id=getattr(args, "campaign_id", None),
        state_dir=getattr(args, "state_dir", None),
    ).status()
    print(json.dumps(data, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in data.items()))
    return 0


def cmd_operator_snapshot(args: argparse.Namespace) -> int:
    app = CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None),
                              state_dir=getattr(args, "state_dir", None))
    print(json.dumps(app.snapshot(), sort_keys=True))
    return 0


def cmd_operator_events(args: argparse.Namespace) -> int:
    app = CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None),
                              state_dir=getattr(args, "state_dir", None))
    print(json.dumps(app.events(args.after, args.limit), sort_keys=True))
    return 0


def cmd_graph_snapshot(args: argparse.Namespace) -> int:
    app = CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None))
    print(json.dumps(app.graph_snapshot(), sort_keys=True))
    return 0


def cmd_graph_mutate(args: argparse.Namespace) -> int:
    document = json.loads(Path(args.input).read_text(encoding="utf-8"))
    app = CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None))
    receipt = app.mutate_graph(document, args.idempotency_key)
    print(json.dumps(receipt, sort_keys=True))
    return 0


def cmd_graph_fork(args: argparse.Namespace) -> int:
    """Fork only hypotheses already present in a completed durable portfolio."""
    from .graph_store import GraphRepository
    from .research_tree import ResearchTree

    repo = Path(args.repo).resolve()
    registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, Path(args.state_dir)) if args.state_dir else None)
    state_root, campaign_id = registry.resolve_readonly(args.campaign_id)
    if campaign_id != args.campaign_id:
        raise StoreError("campaign identity does not match the requested graph")
    paths = RuntimePaths.for_repo(repo, state_root)
    assert_safe_campaign_db(paths.db)
    with CampaignLock(paths.root / "campaign.lock"):
        graph = GraphRepository.open(str(paths.db))
        queue = registry.worker_queue()
        try:
            tree = ResearchTree(graph=graph, queue=queue, campaign_id=campaign_id,
                                state_root=state_root)
            children = tree.fork(args.parent_node_id, candidate_ids=tuple(args.candidate),
                                 max_depth=args.max_depth)
            print(json.dumps({"campaign_id": campaign_id, "parent_node_id": args.parent_node_id,
                              "children": children, "graph_revision": graph.graph_revision()},
                             sort_keys=True))
        finally:
            queue.close()
            graph.close()
    return 0


def cmd_graph_record_evaluation(args: argparse.Namespace) -> int:
    """Record an existing independent evaluator receipt without running a job."""
    from .graph_store import GraphRepository
    from .research_tree import ResearchTree

    repo = Path(args.repo).resolve()
    registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, Path(args.state_dir)) if args.state_dir else None)
    state_root, campaign_id = registry.resolve_readonly(args.campaign_id)
    if campaign_id != args.campaign_id:
        raise StoreError("campaign identity does not match the requested graph")
    paths = RuntimePaths.for_repo(repo, state_root)
    assert_safe_campaign_db(paths.db)
    with CampaignLock(paths.root / "campaign.lock"):
        graph = GraphRepository.open(str(paths.db))
        queue = registry.worker_queue()
        try:
            tree = ResearchTree(graph=graph, queue=queue, campaign_id=campaign_id,
                                state_root=state_root)
            result = tree.record_evaluation(args.research_node_id, args.child_campaign_id,
                                            args.receipt_digest)
            print(json.dumps(result, sort_keys=True))
        finally:
            queue.close()
            graph.close()
    return 0


def cmd_v2_explore(args: argparse.Namespace) -> int:
    from .v2_campaign_cli import run_v2_explore

    result = run_v2_explore(args)
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("status") not in {"BUDGET_EXHAUSTED", "STOP_REQUESTED", "RUN_FAILED"} else 2


def cmd_v2_run(args: argparse.Namespace) -> int:
    from .v2_run_cli import run_v2_campaign

    result = run_v2_campaign(
        args, evaluator_runner_factory=getattr(args, "evaluator_runner_factory", None),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("status") not in {
        "BUDGET_EXHAUSTED", "BUDGET_BREACHED", "STOP_REQUESTED", "RUN_FAILED",
        "PENDING_OWNER_PIVOT_DECISION",
    } else 2


def cmd_v2_optimize(args: argparse.Namespace) -> int:
    from .v2_optimization_cli import run_v2_optimize

    result = run_v2_optimize(args)
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("status") not in {"BUDGET_EXHAUSTED", "STOP_REQUESTED", "RUN_FAILED"} else 2


def _status_evaluation_summary(measurements: list[dict]) -> list[dict]:
    """Keep status output aggregate-only; full reports have a separate command."""
    return [{
        "experiment_id": item.get("experiment_id"),
        "tier": item.get("tier"),
        "metrics": {
            name: metric.get("value")
            for name, metric in ((item.get("result") or {}).get("metrics") or {}).items()
        },
        "checks": {
            name: check.get("passed")
            for name, check in ((item.get("result") or {}).get("checks") or {}).items()
        },
    } for item in measurements]


def cmd_pivot_decision(args: argparse.Namespace) -> int:
    """Record one explicit local pivot decision; this never resumes or runs a campaign."""
    if args.decision == "reject" and not args.on_reject:
        raise StoreError("pivot rejection requires --on-reject continue_old_plan, change_conditions, or end_campaign")
    app = CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None),
                              state_dir=getattr(args, "state_dir", None))
    with app.open_store() as (store, campaign_id):
        receipt = app.pivot_decision(PivotDecisionCommand(
            campaign_id=campaign_id,
            request_id=args.request_id,
            proposal_id=args.proposal_id,
            digest=args.digest,
            decision=args.decision,
            rejection_action=args.on_reject,
        ))
        print(json.dumps(CampaignApplication.pivot_receipt(campaign_id, receipt, store), sort_keys=True))
    return 0


def cmd_v2_pivot_proposal(args: argparse.Namespace) -> int:
    proposal = PivotProposal.model_validate_json(
        Path(args.input).read_text(encoding="utf-8")
    )
    app = CampaignApplication(args.repo, campaign_id=args.campaign_id,
                              state_dir=getattr(args, "state_dir", None))
    print(json.dumps(app.v2_record_pivot_proposal(proposal), sort_keys=True))
    return 0


def cmd_v2_pivot_decision(args: argparse.Namespace) -> int:
    command = PivotDecisionCommand(
        campaign_id=args.campaign_id,
        request_id=args.request_id,
        proposal_id=args.proposal_id,
        digest=args.digest,
        decision=args.decision,
        rejection_action=args.on_reject,
    )
    receipt = CampaignApplication(
        args.repo, campaign_id=args.campaign_id,
        state_dir=getattr(args, "state_dir", None),
    ).v2_pivot_decision(command)
    print(json.dumps(receipt, sort_keys=True))
    return 0


def cmd_v2_pivot_execute(args: argparse.Namespace) -> int:
    receipt = CampaignApplication(
        args.repo, campaign_id=args.campaign_id,
        state_dir=getattr(args, "state_dir", None),
    ).v2_execute_pivot(args.proposal_id, args.digest, args.idempotency_key)
    print(json.dumps(receipt, sort_keys=True))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    paths = _selected_paths(args)
    store = CampaignStore(paths.db)
    try:
        campaign = store.campaign()  # Fail clearly if the state directory is uninitialized.
        if campaign["status"] in {"STOPPED", "GOAL_MET"}:
            print("Campaign is already terminal.")
            return 0
        request_id = getattr(args, "request_id", None) or uuid.uuid4().hex
        CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None),
                            state_dir=getattr(args, "state_dir", None)).control("end", request_id, store=store)
        try:
            with CampaignLock(paths.root / "campaign.lock"):
                # No live owner: reconcile a stop without launching an agent.
                spec = store.spec()
                workspace = WorkspaceManager(Path(spec.source_repo), paths.workspace)
                Engine(store, workspace).run()
                reconcile_control(store, request_id)
        except CampaignLockError:
            print("Stop requested. The running supervisor will cancel its local process and preserve the champion.")
            return 0
    finally:
        store.close()
    print("Campaign is terminal. Durable state and champion were preserved.")
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    paths = _selected_paths(args)
    store = CampaignStore(paths.db)
    final_status = None
    try:
        campaign = store.campaign()
        if campaign["status"] == "PAUSED_USER":
            print("Campaign is already paused and can be resumed.")
            return 0
        if campaign["status"] in {"STOPPED", "GOAL_MET"}:
            raise StoreError("terminal campaign cannot be paused")
        request_id = getattr(args, "request_id", None) or uuid.uuid4().hex
        CampaignApplication(args.repo, campaign_id=getattr(args, "campaign_id", None),
                            state_dir=getattr(args, "state_dir", None)).control("pause", request_id, store=store)
        try:
            with CampaignLock(paths.root / "campaign.lock"):
                spec = store.spec()
                workspace = WorkspaceManager(Path(spec.source_repo), paths.workspace)
                final_status = Engine(store, workspace).run()["status"]
                reconcile_control(store, request_id)
        except CampaignLockError:
            print("Pause requested. The running supervisor will cancel its local process.")
            return 0
    finally:
        store.close()
    if final_status == "PAUSED_USER":
        print("Campaign paused. Durable state is available for explicit resume.")
        return 0
    print(f"Pause request did not finish as PAUSED_USER; observed status: {final_status}.", file=sys.stderr)
    return 2


def cmd_report(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    paths = _selected_paths(args)
    store = CampaignStore(paths.db)
    try:
        report = build_report(store)
    finally:
        store.close()
    output = json.dumps(report, indent=2) if args.json else render_markdown(report)
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(args.output)
    else:
        print(output)
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    paths = _selected_paths(args)
    try:
        with CampaignLock(paths.root / "campaign.lock"):
            store = CampaignStore(paths.db)
            try:
                output = export_champion(store, paths.workspace, Path(args.output))
            finally:
                store.close()
    except CampaignLockError as exc:
        raise StoreError("stop or pause the campaign before exporting its champion") from exc
    print(f"Champion patch, manifest and operator reports exported to {output}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .api import create_server

    repo = args.repo
    if getattr(args, "studio", False):
        if args.repo != ".":
            raise ValueError("--studio and --repo are mutually exclusive")
        from .ui_studio import ensure_studio_repo, studio_path
        repo = str(ensure_studio_repo(studio_path()))
    token = args.token or os.environ.get("BANANLOOP_API_TOKEN")
    server = create_server(repo, args.host, args.port, token=token,
                           studio_mode=bool(getattr(args, "studio", False)))
    print(f"BananLoop API listening on {server.server_address[0]}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bananloop")
    sub = p.add_subparsers(dest="command", required=True)

    goal = sub.add_parser(
        "goal",
        help="chat-first autopilot: repo + one human goal",
    )
    goal.add_argument(
        "goal",
        help="human-language improvement goal",
    )
    goal.add_argument("--repo", default=".")
    goal.add_argument("--state-dir")
    goal.add_argument("--request-id", help="idempotency key; use a new value to intentionally repeat a goal")
    goal.add_argument("--agent-profiles", help="TOML profile file for default and role-specific agent settings")
    goal.add_argument("--selector-mode", choices=["deterministic", "llm"], default="deterministic",
                      help="opt-in LLM comparison of admissible proposals")
    goal.add_argument(
        "--prepare-only",
        action="store_true",
        help="prepare and freeze the evaluator contract without starting optimization",
    )
    goal.set_defaults(
        func=cmd_start,
        agent=None,
        agent_cmd=None,
        model=None,
        provider=None,
        thinking=None,
        codex_arg=None,
        pi_arg=None,
        bootstrap_timeout_seconds=1200,
        agent_timeout_seconds=None,
        max_experiments=4,
        max_attempts=7,
        max_agent_calls=18,
        max_evaluator_calls=16,
        deadline_seconds=14400,
        plateau=3,
        selector_mode="deterministic",
        allow_dirty=False,
    )

    doctor = sub.add_parser(
        "doctor",
        help="show the environment BananLoop will use before bootstrap",
    )
    doctor.add_argument("--repo", default=".")
    doctor.add_argument("--state-dir")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(func=cmd_doctor)

    codex_hook = sub.add_parser("codex-hook", help=argparse.SUPPRESS)
    codex_hook.set_defaults(func=cmd_codex_hook)

    start = sub.add_parser(
        "start",
        help="autonomously turn repo + goal into a campaign and run it",
    )
    start.add_argument("--repo", default=".")
    start.add_argument("--state-dir")
    start.add_argument("--request-id", help="idempotency key; use a new value to intentionally repeat a goal")
    start.add_argument("--goal", required=True)
    start.add_argument("--agent", choices=["codex", "command", "pi"])
    start.add_argument("--agent-cmd")
    start.add_argument("--model")
    start.add_argument("--agent-profiles", help="TOML profile file for default and role-specific agent settings")
    start.add_argument("--provider", help="Pi provider, e.g. ollama-cloud")
    start.add_argument(
        "--thinking",
        choices=["off", "minimal", "low", "medium", "high", "xhigh", "max"],
        help="Pi thinking level",
    )
    start.add_argument("--codex-arg", action="append")
    start.add_argument("--pi-arg", action="append")
    start.add_argument(
        "--bootstrap-timeout-seconds",
        type=int,
        default=1200,
        help="maximum time for repository discovery and evaluator construction",
    )
    start.add_argument(
        "--agent-timeout-seconds",
        type=int,
        help="override per-agent-call wall time during the optimization loop",
    )
    start.add_argument("--max-experiments", type=int, default=4)
    start.add_argument("--max-attempts", type=int, default=7)
    start.add_argument("--max-agent-calls", type=int, default=18)
    start.add_argument("--max-evaluator-calls", type=int, default=16)
    start.add_argument("--deadline-seconds", type=int, default=14400)
    start.add_argument("--plateau", type=int, default=3)
    start.add_argument("--selector-mode", choices=["deterministic", "llm"], default="deterministic",
                       help="portfolio ranking: heuristic default or opt-in LLM semantic selection")
    start.add_argument("--allow-dirty", action="store_true")
    start.add_argument(
        "--prepare-only",
        action="store_true",
        help="build and persist CampaignSpec but do not start optimization",
    )
    start.set_defaults(func=cmd_start)

    prepare = sub.add_parser(
        "prepare",
        help="prepare a repository, verify its evaluator, and stop before experiments",
    )
    prepare.add_argument("--repo", default=".")
    prepare.add_argument("--goal", required=True)
    prepare.add_argument("--state-dir")
    prepare.add_argument("--agent-profiles", help="optional agent settings TOML")
    prepare.add_argument("--selector-mode", choices=["deterministic", "llm"], default="deterministic",
                         help="opt-in LLM comparison after preparation")
    prepare.add_argument("--request-id", help="idempotency key for preparation")
    prepare.set_defaults(
        func=cmd_start,
        prepare_only=True,
        agent=None,
        agent_cmd=None,
        model=None,
        provider=None,
        thinking=None,
        codex_arg=None,
        pi_arg=None,
        bootstrap_timeout_seconds=1200,
        agent_timeout_seconds=None,
        max_experiments=4,
        max_attempts=7,
        max_agent_calls=18,
        max_evaluator_calls=16,
        deadline_seconds=14400,
        plateau=3,
        selector_mode="deterministic",
        allow_dirty=False,
    )

    init = sub.add_parser("init", help="approve and persist a campaign specification")
    init.add_argument("--repo", default=".")
    init.add_argument("--state-dir")
    init.add_argument("--goal")
    init.add_argument(
        "--eval-cmd",
        help="development evaluator command; runs on baseline and every candidate",
    )
    init.add_argument(
        "--validation-eval-cmd",
        help="blind validation evaluator; runs on baseline and dev-accepted candidates only",
    )
    init.add_argument(
        "--holdout-eval-cmd",
        help="final-only holdout evaluator; runs once on the terminal champion",
    )
    init.add_argument(
        "--evaluator-timeout-seconds",
        type=int,
        default=900,
        help="maximum wall time for each evaluator invocation (default: 900)",
    )
    init.add_argument(
        "--validation-timeout-seconds",
        type=int,
        help="wall time for validation evaluator; defaults to --evaluator-timeout-seconds",
    )
    init.add_argument(
        "--holdout-timeout-seconds",
        type=int,
        help="wall time for final holdout evaluator; defaults to --evaluator-timeout-seconds",
    )
    init.add_argument(
        "--eval-asset",
        action="append",
        help="additional evaluator/scoring/config file to freeze; repeatable",
    )
    init.add_argument(
        "--agent-hide",
        action="append",
        help="path/glob hidden from the agent workspace; repeatable",
    )
    init.add_argument(
        "--agent-metric",
        action="append",
        help="metric name visible to the agent in baseline/champion/history; repeatable",
    )
    init.add_argument(
        "--agent-diagnostic",
        action="append",
        help="aggregate DEV diagnostic key visible to adaptive planning; repeatable",
    )
    init.add_argument("--metric")
    init.add_argument("--direction", choices=["maximize", "minimize"])
    init.add_argument("--target", type=float)
    init.add_argument("--min-improvement", type=float)
    init.add_argument("--unit")
    init.add_argument("--metric-min", type=float)
    init.add_argument("--metric-max", type=float)
    init.add_argument("--guard", type=_guard, action="append")
    init.add_argument(
        "--non-regression",
        type=_non_regression,
        action="append",
        help="require candidate metric not to regress vs champion; metric:minimize|maximize[:tolerance]",
    )
    init.add_argument("--check", action="append")
    init.add_argument("--editable", action="append")
    init.add_argument("--protect", action="append")
    init.add_argument(
        "--forbid-diff-regex",
        action="append",
        help=(
            "reject a candidate before evaluation when a newly added diff line "
            "matches this regex; repeatable anti-gaming/leakage guard"
        ),
    )
    init.add_argument("--agent", choices=["codex", "command", "pi"])
    init.add_argument("--agent-cmd")
    init.add_argument("--model")
    init.add_argument("--agent-profiles", help="TOML profile file for default and role-specific agent settings")
    init.add_argument("--provider", help="Pi provider, e.g. ollama-cloud")
    init.add_argument(
        "--thinking",
        choices=["off", "minimal", "low", "medium", "high", "xhigh", "max"],
        help="Pi thinking level",
    )
    init.add_argument("--codex-arg", action="append")
    init.add_argument("--pi-arg", action="append")
    init.add_argument("--paired-policy", help="JSON file with domain-neutral paired comparison policy")
    init.add_argument("--max-evaluation-units", type=int)
    init.add_argument("--evaluation-units-per-call", type=int)
    init.add_argument("--max-experiments", type=int, default=5)
    init.add_argument("--max-attempts", type=int, default=8)
    init.add_argument("--max-agent-calls", type=int, default=20)
    init.add_argument("--max-model-tokens", type=int, help="opt-in charged input+output model tokens (Codex)")
    init.add_argument("--model-token-reserve", type=int, default=300000, help="default pre-call token reservation")
    init.add_argument("--token-reserve", action="append", metavar="STAGE=TOKEN_COUNT",
                      help="override PROPOSE/EXECUTE/ANALYZE reservation, e.g. EXECUTE=300000")
    init.add_argument("--max-evaluator-calls", type=int, default=10)
    init.add_argument("--deadline-seconds", type=int, default=3600)
    init.add_argument("--plateau", type=int, default=3)
    init.add_argument("--selector-mode", choices=["deterministic", "llm"], default="deterministic",
                      help="portfolio ranking: heuristic default or opt-in LLM semantic selection")
    init.add_argument(
        "--frozen-portfolio",
        help="freeze a schema-v1 candidate portfolio JSON in CampaignSpec and skip proposer calls",
    )
    init.add_argument(
        "--replicate-label",
        help="record a bounded replicate identifier alongside an opt-in frozen portfolio",
    )
    init.add_argument("--allow-dirty", action="store_true")
    init.add_argument("--interactive", action="store_true", help="run the interactive init wizard")
    init.add_argument("--yes", action="store_true", help="approve an interactive CampaignSpec without confirmation")
    init.set_defaults(func=cmd_init)

    for name in ("run", "resume", "status", "operator-snapshot", "operator-events", "pivot-decision", "pause", "stop", "report", "export"):
        sp = sub.add_parser(name)
        sp.add_argument("--repo", default=".")
        sp.add_argument("--state-dir")
        sp.add_argument("--campaign-id")
        if name in {"run", "resume"}:
            sp.add_argument(
                "--agent-timeout-seconds",
                type=int,
                help="override per-agent-call wall time for this run/resume",
            )
        if name == "status":
            sp.add_argument("--json", action="store_true")
            sp.set_defaults(func=cmd_status)
        elif name == "operator-snapshot":
            sp.set_defaults(func=cmd_operator_snapshot)
        elif name == "operator-events":
            sp.add_argument("--after", type=int, default=0)
            sp.add_argument("--limit", type=int, default=100)
            sp.set_defaults(func=cmd_operator_events)
        elif name == "pivot-decision":
            sp.add_argument("--decision", required=True, choices=["approve", "reject"])
            sp.add_argument("--proposal-id", required=True)
            sp.add_argument("--digest", required=True)
            sp.add_argument("--request-id", required=True, help="idempotency key for this explicit operator decision")
            sp.add_argument(
                "--on-reject", choices=["continue_old_plan", "change_conditions", "end_campaign"],
                help="required for rejection; records the operator's next-step choice without executing it",
            )
            sp.set_defaults(func=cmd_pivot_decision)
        elif name == "stop":
            sp.add_argument("--request-id", help="idempotency key for an operator command")
            sp.set_defaults(func=cmd_stop)
        elif name == "pause":
            sp.add_argument("--request-id", help="idempotency key for an operator command")
            sp.set_defaults(func=cmd_pause)
        elif name == "report":
            sp.add_argument("--json", action="store_true")
            sp.add_argument("--output")
            sp.set_defaults(func=cmd_report)
        elif name == "export":
            sp.add_argument("--output", required=True, help="new directory for champion.patch, manifest and reports")
            sp.set_defaults(func=cmd_export)
        elif name == "resume":
            sp.add_argument("--request-id", help="idempotency key for an operator command")
            sp.add_argument(
                "--retry-running-action",
                action="store_true",
                help="retry an orphaned RUNNING action after confirming the previous local process is gone",
            )
            sp.add_argument(
                "--retry-failed-action",
                action="store_true",
                help="retry a known FAILED action; consumes a new action reservation/call",
            )
            sp.set_defaults(func=lambda a: cmd_run(a, resume=True))
        else:
            sp.set_defaults(func=lambda a: cmd_run(a, resume=False))

    campaigns = sub.add_parser("campaigns", help="list repository campaigns")
    campaign_sub = campaigns.add_subparsers(dest="campaign_command", required=True)
    list_cmd = campaign_sub.add_parser("list", help="list indexed campaigns")
    list_cmd.add_argument("--repo", default=".")
    list_cmd.add_argument("--json", action="store_true")
    list_cmd.set_defaults(func=cmd_campaigns_list)
    inspect_cmd = campaign_sub.add_parser("inspect", help="show safe persisted read models for one campaign")
    inspect_cmd.add_argument("--repo", default=".")
    inspect_cmd.add_argument("--campaign-id", required=True)
    inspect_cmd.add_argument("--json", action="store_true")
    inspect_cmd.set_defaults(func=cmd_campaign_inspect)

    graph = sub.add_parser("graph", help="inspect or mutate a v2 research graph")
    graph_sub = graph.add_subparsers(dest="graph_command", required=True)
    graph_snapshot = graph_sub.add_parser("snapshot", help="show redacted node readiness state")
    graph_snapshot.add_argument("--repo", default=".")
    graph_snapshot.add_argument("--campaign-id", required=True)
    graph_snapshot.set_defaults(func=cmd_graph_snapshot)
    graph_mutate = graph_sub.add_parser("mutate", help="apply one typed, idempotent graph command")
    graph_mutate.add_argument("--repo", default=".")
    graph_mutate.add_argument("--campaign-id", required=True)
    graph_mutate.add_argument("--input", required=True, help="JSON file containing one canonical graph command")
    graph_mutate.add_argument("--idempotency-key", required=True)
    graph_mutate.set_defaults(func=cmd_graph_mutate)
    graph_fork = graph_sub.add_parser("fork", help="fork completed portfolio candidates into research branches")
    graph_fork.add_argument("--repo", default=".")
    graph_fork.add_argument("--state-dir")
    graph_fork.add_argument("--campaign-id", required=True)
    graph_fork.add_argument("--parent-node-id", required=True)
    graph_fork.add_argument("--candidate", action="append", required=True)
    graph_fork.add_argument("--max-depth", type=int, default=4)
    graph_fork.set_defaults(func=cmd_graph_fork)
    graph_evaluation = graph_sub.add_parser("record-evaluation", help="bind an existing verifier receipt to its research source")
    graph_evaluation.add_argument("--repo", default=".")
    graph_evaluation.add_argument("--state-dir")
    graph_evaluation.add_argument("--campaign-id", required=True)
    graph_evaluation.add_argument("--research-node-id", required=True)
    graph_evaluation.add_argument("--child-campaign-id", required=True)
    graph_evaluation.add_argument("--receipt-digest", required=True)
    graph_evaluation.set_defaults(func=cmd_graph_record_evaluation)

    v2 = sub.add_parser("v2", help="create and run a v2 Full campaign without the legacy Engine")
    v2_sub = v2.add_subparsers(dest="v2_command", required=True)
    v2_explore = v2_sub.add_parser(
        "explore", help="create or resume a frozen v2 Exploration campaign through SIWC",
    )
    v2_explore.add_argument("--repo", default=".")
    v2_explore.add_argument("--state-dir")
    v2_explore.add_argument("--request-id", help="stable campaign identity used to resume this goal")
    v2_explore.add_argument("--goal", required=True)
    v2_explore.add_argument("--read-path", action="append", required=True,
                            help="exact public source file path visible to the researcher; repeat as needed")
    v2_explore.add_argument("--optimization-write-path", action="append", default=[],
                            help="exact file eligible for an Optimization child; must also be a read path")
    v2_explore.add_argument("--benchmark-auto-pivot", action="store_true",
                            help="preauthorize one frozen in-scope Optimization pivot for a benchmark run")
    v2_explore.add_argument("--benchmark-time-only", action="store_true",
                            help="remove resource and candidate-count caps; use only the campaign deadline")
    v2_explore.add_argument("--evaluator-fixture",
                            help="owner-controlled evaluator bundle and tier inputs; pass the same fixture on every resume")
    v2_explore.add_argument("--boardgames-task-id",
                            help="execute one preregistered public Board Games analysis after each selected hypothesis")
    v2_explore.add_argument("--protocol-review-attestation",
                            help="pin a small owner-selected official public evaluator attestation into verifier context")
    v2_explore.add_argument("--model", default="gpt-6-luna")
    v2_explore.add_argument("--max-agent-calls", type=int, default=8,
                            help="total model calls budgeted across Exploration, verification, and a child run")
    v2_explore.add_argument("--max-evaluator-calls", type=int, default=16,
                            help="trusted evaluator call budget; one candidate needs four repeatability receipts")
    v2_explore.add_argument("--max-model-tokens", type=int, default=2048,
                            help="per-call ledger ceiling; SIWC may not enforce this provider-side")
    v2_explore.add_argument("--max-iterations", type=int, default=2)
    v2_explore.add_argument("--idea-breadth", type=int, choices=(2, 3, 4),
                            help="pin opt-in research portfolio branching width for this campaign")
    v2_explore.add_argument("--idea-max-depth", type=int,
                            help="maximum research branch depth (default 2 when branching is enabled)")
    v2_explore.add_argument("--idea-stagnation-patience", type=int,
                            help="pin consecutive non-improving verified DEV outcomes before stopping a branch")
    v2_explore.add_argument("--idea-min-improvement", type=float,
                            help="minimum DEV score improvement for the configured convergence policy")
    v2_explore.add_argument("--idea-probe-limit", type=int,
                            help="maximum number of bounded deterministic stagnation probes")
    v2_explore.add_argument("--max-candidate-iterations", type=int,
                            help="maximum candidate Optimization iterations (1-5); omitted uses the legacy budget-limited behavior")
    v2_explore.add_argument("--deadline-seconds", type=int, default=3600,
                            help="absolute campaign time limit; defaults to one hour")
    v2_explore.add_argument("--task-deadline-epoch", type=float,
                            help="inherit an absolute arm deadline; never reset during Exploration-to-Optimization")
    v2_explore.add_argument("--approve-up-to-calls", type=int, default=0,
                            help="explicit consent to spend up to this many ChatGPT plan requests now")
    v2_explore.add_argument("--approve-time-only-unlimited-calls", action="store_true",
                            help="explicit consent to model calls without a numeric cap in the exact scoped Time Only benchmark")
    v2_explore.add_argument("--timeout-seconds", type=int, default=120)
    v2_explore.set_defaults(func=cmd_v2_explore)

    v2_run = v2_sub.add_parser("run", parents=[v2_explore], add_help=False,
        help="run one frozen Exploration-to-Optimization campaign",
        description="Compose the existing v2 stages; unattended child execution requires --benchmark-auto-pivot.")
    v2_run.add_argument("--max-optimization-steps", type=int, default=100)
    v2_run.set_defaults(func=cmd_v2_run)

    v2_optimize = v2_sub.add_parser(
        "optimize", help="run an approved v2 Optimization child through SIWC and trusted evaluation",
    )
    v2_optimize.add_argument("--repo", default=".")
    v2_optimize.add_argument("--state-dir")
    v2_optimize.add_argument("--campaign-id", required=True,
                             help="child campaign id returned by the approved v2 pivot handoff")
    v2_optimize.add_argument("--role-registry", required=True,
                             help="JSON/TOML role registry whose digest is frozen in the child spec")
    v2_optimize.add_argument("--visible-path", action="append", required=True,
                             help="exact candidate-visible source path; repeat as needed")
    v2_optimize.add_argument("--write-path", action="append", required=True,
                             help="exact candidate-writable path; repeat as needed")
    v2_optimize.add_argument("--max-steps", type=int, default=8)
    v2_optimize.add_argument(
        "--task-deadline-epoch", type=float,
        help="absolute end-to-end deadline inherited from the paired task arm; never resets at child start",
    )
    v2_optimize.add_argument("--benchmark-time-only", action="store_true",
                             help="use benchmark-only 1000-step/call technical ceilings without an iteration cap")
    v2_optimize.add_argument("--approve-up-to-calls", type=int,
                             help="approve calls for this invocation; a Full Auto resume defaults to its saved remainder")
    v2_optimize.add_argument("--resume", action="store_true",
                             help="resume a durably paused Optimization campaign after this invocation is approved")
    v2_optimize.add_argument("--single-full-claim-path",
                             help=argparse.SUPPRESS)
    v2_optimize.add_argument("--single-full-claim-token",
                             help=argparse.SUPPRESS)
    v2_optimize.add_argument("--timeout-seconds", type=int, default=120)
    v2_optimize.set_defaults(func=cmd_v2_optimize)

    v2_pivot = sub.add_parser("v2-pivot", help="record a v2 pivot proposal or supervised operator decision")
    v2_pivot_sub = v2_pivot.add_subparsers(dest="v2_pivot_command", required=True)
    proposal_cmd = v2_pivot_sub.add_parser("proposal", help="persist one immutable v2 pivot proposal")
    proposal_cmd.add_argument("--repo", default=".")
    proposal_cmd.add_argument("--state-dir")
    proposal_cmd.add_argument("--campaign-id", required=True)
    proposal_cmd.add_argument("--input", required=True, help="JSON file containing one PivotProposal")
    proposal_cmd.set_defaults(func=cmd_v2_pivot_proposal)
    decision_cmd = v2_pivot_sub.add_parser("decision", help="record one Supervised decision over an exact proposal digest")
    decision_cmd.add_argument("--repo", default=".")
    decision_cmd.add_argument("--state-dir")
    decision_cmd.add_argument("--campaign-id", required=True)
    decision_cmd.add_argument("--request-id", required=True)
    decision_cmd.add_argument("--proposal-id", required=True)
    decision_cmd.add_argument("--digest", required=True)
    decision_cmd.add_argument("--decision", choices=("approve", "reject"), required=True)
    decision_cmd.add_argument("--on-reject", choices=("continue_old_plan", "change_conditions", "end_campaign"))
    decision_cmd.set_defaults(func=cmd_v2_pivot_decision)
    execute_cmd = v2_pivot_sub.add_parser("execute", help="execute or resume the exact persisted approved pivot plan")
    execute_cmd.add_argument("--repo", default=".")
    execute_cmd.add_argument("--state-dir")
    execute_cmd.add_argument("--campaign-id", required=True)
    execute_cmd.add_argument("--proposal-id", required=True)
    execute_cmd.add_argument("--digest", required=True)
    execute_cmd.add_argument("--idempotency-key", required=True)
    execute_cmd.set_defaults(func=cmd_v2_pivot_execute)

    serve = sub.add_parser("serve", help="serve the loopback-first REST, OpenAPI and SSE API")
    serve.add_argument("--repo", default=".")
    serve.add_argument("--studio", action="store_true", help="start without a project directory; use a managed local Studio workspace")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--token", help="bearer token; required when binding outside loopback (or BANANLOOP_API_TOKEN)")
    serve.set_defaults(func=cmd_serve)
    return p


def main() -> None:
    try:
        code = parser().parse_args()
        raise SystemExit(code.func(code))
    except (BootstrapError, StoreError, WorkspaceError, EvaluationIntegrityError, RegistryError, CampaignLockError, ValueError) as exc:
        print(f"BananLoop error: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
