"""Checks that a Harbor task config matches its frozen BananLoop child."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping

from bananloop.contracts import OptimizationCampaignSpecV2, parse_campaign_spec_document


def require_frozen_optimization_child(config: Mapping[str, Any]) -> OptimizationCampaignSpecV2:
    """Fail closed unless the persisted child actually funds the configured run.

    Ordinary tasks retain the five-candidate cap. The preregistered time-only
    mode instead binds an uncapped child and absolute deadline, with a disclosed
    1000-operation technical ceiling.
    """
    campaign_id = config.get("campaign_id")
    if not isinstance(campaign_id, str) or not re.fullmatch(r"c-[0-9a-f]{32}", campaign_id):
        raise ValueError("BananLoop campaign ID is malformed")
    try:
        benchmark_time_only = config.get("benchmark_time_only") is True
        candidate_cap = config.get("max_candidate_iterations", None if benchmark_time_only else 5)
        time_limit = config.get("time_limit_seconds", 3600)
        deadline_epoch = config.get("deadline_epoch")
        if benchmark_time_only:
            if candidate_cap is not None:
                raise ValueError("time-only child must not impose a candidate iteration cap")
            if (isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (float, int))
                    or not math.isfinite(deadline_epoch) or deadline_epoch <= time.time()
                    or deadline_epoch > time.time() + 3600.5):
                raise ValueError("time-only child must inherit a future absolute one-hour deadline")
            candidate_cap = 1000
        elif (isinstance(candidate_cap, bool) or not isinstance(candidate_cap, int)
                or not 1 <= candidate_cap <= 5):
            raise ValueError("candidate iteration cap must be from 1 to 5")
        if (isinstance(time_limit, bool) or not isinstance(time_limit, int)
                or not 1 <= time_limit <= 3600):
            raise ValueError("task time limit must be from 1 to 3600 seconds")
        state_root = Path(str(config["state_dir"])).expanduser().resolve(strict=True)
        campaign_dir = state_root / "campaigns" / campaign_id
        database = campaign_dir / "campaign.sqlite3"
        if campaign_dir.is_symlink() or database.is_symlink():
            raise ValueError("campaign state path must not contain symlinks")
        if not database.is_file() or not database.resolve().is_relative_to(state_root):
            raise ValueError("frozen BananLoop child database is missing or outside state_dir")
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10) as conn:
            rows = conn.execute("SELECT spec_json FROM campaigns ORDER BY id").fetchall()
        if len(rows) != 1 or not isinstance(rows[0][0], str):
            raise ValueError("campaign database must contain exactly one frozen spec")
        payload = json.loads(rows[0][0])
        try:
            spec = parse_campaign_spec_document(payload)
        except Exception as exc:
            raise ValueError("frozen BananLoop child spec is invalid") from exc
        if not isinstance(spec, OptimizationCampaignSpecV2):
            raise ValueError("Harbor requires a frozen Optimization campaign")
        # Children created by the legacy pivot path omit an explicit cap; the
        # scheduler executes one candidate cycle for those specs. Require the
        # Harbor job to pin that effective cap explicitly instead of treating
        # `None` as an unbounded series.
        if benchmark_time_only:
            finite_caps = (
                spec.budget.max_agent_calls,
                spec.budget.max_evaluator_calls,
                spec.budget.max_experiments,
                spec.budget.max_attempts,
            )
            if (spec.max_candidate_iterations is not None
                    or not 1 <= spec.budget.deadline_seconds <= 3600
                    or any(value is not None and value > 1000 for value in finite_caps)
                    or (spec.budget.max_agent_calls is not None
                        and spec.budget.max_agent_calls < 2)
                    or (spec.budget.max_experiments is not None
                        and spec.budget.max_experiments < 1)):
                raise ValueError("frozen BananLoop child differs from time-only technical ceilings")
        else:
            frozen_candidate_cap = (
                1 if spec.max_candidate_iterations is None
                else spec.max_candidate_iterations
            )
            if frozen_candidate_cap != candidate_cap:
                raise ValueError("frozen BananLoop child candidate cap differs from Harbor config")
            if (spec.budget.deadline_seconds is None
                    or spec.budget.deadline_seconds > time_limit):
                raise ValueError("frozen BananLoop child deadline exceeds the Harbor task limit")
            if (spec.budget.max_agent_calls < 2 * candidate_cap
                    or spec.budget.max_experiments < candidate_cap):
                raise ValueError("frozen BananLoop child budget cannot fund its candidate cap")
        if spec.evaluation is None or spec.evaluation.approval_digest is None:
            raise ValueError("frozen BananLoop child has no independently approved evaluator protocol")
        return spec
    except (OSError, sqlite3.Error, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("cannot validate the frozen BananLoop child against Harbor limits") from None
