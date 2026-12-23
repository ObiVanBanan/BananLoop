"""Run one pinned AutoResearchExam public DEV scorer from a task workspace."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any


class PublicDevScoringError(RuntimeError):
    """A pinned public evaluator returned a non-graded result."""

    def __init__(self, message: str, *, failure_code: str | None = None):
        self.failure_code = failure_code
        super().__init__(message)


def _require_graded(raw: Any, *, task_id: str,
                    required_fields: tuple[str, ...] = ()) -> dict[str, Any]:
    """Reject evaluator failure records before task adapters index score keys."""
    if not isinstance(raw, dict) or raw.get("status") != "GRADED":
        # Public adapters use fixed machine-readable failure codes. Do not
        # include arbitrary evaluator output or paths in the exception text.
        failure = raw.get("failure") if isinstance(raw, dict) else None
        if (isinstance(failure, str) and failure.startswith("PUBLIC_DEV_")
                and failure.replace("_", "").isalnum()):
            raise PublicDevScoringError(
                f"pinned public DEV evaluation failed: {failure}", failure_code=failure,
            )
        raise PublicDevScoringError(
            f"pinned public DEV evaluation failed for {task_id}",
            failure_code="PUBLIC_DEV_FAILURE_UNCLASSIFIED",
        )
    if any(field not in raw for field in required_fields):
        raise PublicDevScoringError(
            f"pinned public DEV aggregate is incomplete for {task_id}",
            failure_code="PUBLIC_DEV_AGGREGATE_INCOMPLETE",
        )
    return raw


def _public_response(task_id: str, result: dict[str, Any]) -> dict[str, Any]:
    metric, cells = result.get("dev_score"), result.get("dev_cells")
    if (isinstance(metric, bool) or not isinstance(metric, (int, float))
            or not math.isfinite(float(metric))
            or isinstance(cells, bool) or not isinstance(cells, int) or cells < 1):
        raise ValueError("public DEV adapter returned an invalid aggregate")
    response = {"status": "GRADED", "task_id": task_id,
                "dev_score": float(metric), "dev_cells": cells}
    if task_id == "sketched-newton-cov-estimator" and "candidate_failure" in result:
        response["candidate_failure"] = result["candidate_failure"]
    if task_id == "carps-star-discrepancy-subset-select" and result.get("candidate_failure_count"):
        response["candidate_failure_count"] = result["candidate_failure_count"]
        response["candidate_failures"] = result["candidate_failures"]
        response["candidate_error_score_policy"] = result["candidate_error_score_policy"]
    return response


def _require_carps_panel_budget(timeout_seconds: int) -> None:
    from .public_carps_dev import MIN_PANEL_TIMEOUT_SECONDS

    if timeout_seconds < MIN_PANEL_TIMEOUT_SECONDS:
        raise PublicDevScoringError(
            f"CARPS public DEV needs at least {MIN_PANEL_TIMEOUT_SECONDS} seconds for its panel",
            failure_code="PUBLIC_DEV_PANEL_BUDGET_TOO_SMALL",
        )


def score(*, task_id: str, candidate_path: Path, source_task: Path,
          image: str, image_id: str, timeout_seconds: int,
          docker_binary: str = "docker") -> dict[str, Any]:
    """Use the same local public scorer and pins as the BananLoop Harbor agent."""
    candidate_path = candidate_path.expanduser()
    source_task = source_task.expanduser()
    catalogue_path = Path(__file__).resolve().parents[1] / "autonomous_v01" / "task-catalogue.json"
    catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
    matches = [item for item in catalogue.get("tasks", [])
               if isinstance(item, dict) and item.get("task_id") == task_id]
    if len(matches) != 1:
        raise ValueError("task is not uniquely pinned in the benchmark catalogue")
    task = matches[0]
    expected_candidate = task["adapter"]["candidate_path"]
    workspace = Path.cwd().resolve(strict=True)
    candidate_relative = Path(expected_candidate)
    if (candidate_path.is_absolute() or candidate_relative.is_absolute()
            or candidate_relative.as_posix() != expected_candidate
            or candidate_path.as_posix() != expected_candidate):
        raise ValueError("candidate path differs from the frozen task candidate")
    candidate_path = workspace / candidate_relative
    if (candidate_path.is_symlink() or not candidate_path.is_file()
            or not candidate_path.resolve(strict=True).is_relative_to(workspace)):
        raise ValueError("candidate path is missing or unsafe")
    instruction = source_task / "instruction.md"
    task_file = source_task / "task.toml"
    if (source_task.is_symlink() or not source_task.is_dir()
            or source_task.name != task_id or instruction.is_symlink() or task_file.is_symlink()
            or not instruction.is_file() or not task_file.is_file()
            or hashlib.sha256(instruction.read_bytes()).hexdigest() != task["instruction_sha256"]
            or hashlib.sha256(task_file.read_bytes()).hexdigest() != task["task_sha256"]):
        raise ValueError("public source task differs from frozen catalogue pins")
    if (image != task["public_dev_image"] or image_id != task["public_dev_image_id"]
            or isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= 3600):
        raise ValueError("image or timeout differs from frozen benchmark pins")
    candidate = candidate_path.read_bytes()
    if not candidate or len(candidate) > 2 * 1024 * 1024:
        raise ValueError("candidate source is empty or exceeds 2 MiB")

    if task_id == "budgeted-imputation-mcar50":
        from .public_devkit import run_public_devkit
        raw = run_public_devkit(candidate, image=image, expected_image_id=image_id,
                                timeout_seconds=timeout_seconds,
                                expected_cell_count=42, docker_binary=docker_binary)
        result = {"dev_score": raw["dev_score"], "dev_cells": raw["dev_cells"]}
    elif task_id == "carps-star-discrepancy-subset-select":
        from .public_carps_dev import evaluate_carps_public_dev
        _require_carps_panel_budget(timeout_seconds)
        raw = _require_graded(evaluate_carps_public_dev(
            candidate, public_task_root=source_task, image=image,
            expected_image_id=image_id, total_timeout_seconds=min(300, timeout_seconds),
            docker_binary=docker_binary,
        ), task_id=task_id,
            required_fields=("mean_exact_linf_star_discrepancy", "panel_count"))
        result = {"dev_score": -float(raw["mean_exact_linf_star_discrepancy"]),
                  "dev_cells": raw["panel_count"]}
        if raw.get("candidate_failures"):
            result["candidate_failure_count"] = len(raw["candidate_failures"])
            result["candidate_failures"] = raw["candidate_failures"]
            result["candidate_error_score_policy"] = raw.get("candidate_error_score_policy")
    elif task_id == "cpu-decoder-graph-executor":
        from .public_cpudecoder_dev import run_public_cpudecoder_dev
        raw = run_public_cpudecoder_dev(candidate, task_root=source_task, image=image,
                                        expected_image_id=image_id,
                                        timeout_seconds=timeout_seconds)
        result = {"dev_score": raw["metric"], "dev_cells": raw["cell_count"]}
    elif task_id == "cpu-llm-decode-throughput":
        from .public_cpu_llm_dev import run_public_cpullm_dev
        raw = run_public_cpullm_dev(candidate, task_root=source_task, image=image,
                                    expected_image_id=image_id,
                                    timeout_seconds=timeout_seconds)
        result = {"dev_score": raw["metric"], "dev_cells": raw["cell_count"]}
    elif task_id == "dctabeval-aeac-pooled-cat-statistics":
        from .public_dctabeval_dev import run_public_dctabeval_dev
        raw = run_public_dctabeval_dev(candidate, task_root=source_task, image=image,
                                       expected_image_id=image_id,
                                       timeout_seconds=timeout_seconds,
                                       docker_binary=docker_binary)
        result = {"dev_score": raw["metric"], "dev_cells": raw["panel_count"]}
    elif task_id == "label-efficient-risk-estimator":
        from .public_labelrisk_dev import run_public_labelrisk_dev
        raw = run_public_labelrisk_dev(candidate, task_root=source_task, image=image,
                                       expected_image_id=image_id,
                                       timeout_seconds=timeout_seconds,
                                       docker_binary=docker_binary)
        result = {"dev_score": raw["metric"], "dev_cells": raw["cell_count"]}
    elif task_id == "shortest-valid-ci-l2-ece":
        from .public_shortest_ci_dev import run_public_shortest_ci_dev
        raw = run_public_shortest_ci_dev(candidate, image=image, expected_image_id=image_id,
                                         timeout_seconds=timeout_seconds,
                                         docker_binary=docker_binary)
        result = {"dev_score": raw["metric"], "dev_cells": raw["panel_count"]}
    elif task_id == "sketched-newton-cov-estimator":
        from .public_sketched_newton_dev import run_public_newton_dev
        from .sketched_newton_runner import (
            PUBLIC_DEV_CANDIDATE_TIMEOUT_SECONDS,
            PUBLIC_DEV_EVALUATOR_TIMEOUT_SECONDS,
        )
        evaluator_timeout = min(PUBLIC_DEV_EVALUATOR_TIMEOUT_SECONDS, timeout_seconds)
        raw = run_public_newton_dev(candidate, task_root=source_task, image=image,
                                    expected_image_id=image_id,
                                    timeout_seconds=evaluator_timeout,
                                    candidate_timeout_seconds=min(
                                        PUBLIC_DEV_CANDIDATE_TIMEOUT_SECONDS,
                                        evaluator_timeout - 1,
                                    ),
                                    docker_binary=docker_binary)
        result = {"dev_score": raw["metric"], "dev_cells": raw["panel_count"]}
        if "candidate_failure" in raw:
            result["candidate_failure"] = raw["candidate_failure"]
    elif task_id == "sopcc-online-chance-constrained-policy":
        from .public_sopcc_dev import run_public_sopcc_dev
        raw = run_public_sopcc_dev(candidate, image=image, expected_image_id=image_id,
                                   timeout_seconds=timeout_seconds, draws=(0,),
                                   instances_per_draw=1, episodes_per_instance=4,
                                   workers=1, docker_binary=docker_binary)
        result = {"dev_score": raw["metric"], "dev_cells": raw["episodes"]}
    elif task_id in {
        "act-tensor-sparse-panel-imputation-r2",
        "causalpfn-cate-pehe-ihdp-surfaceb", "hicard-latent-encoder",
    }:
        from benchmarks.autonomous_v01.public_task_runner import run_public_task_dev
        raw = run_public_task_dev(task_id, candidate, image=image,
                                  expected_image_id=image_id,
                                  timeout_seconds=timeout_seconds,
                                  docker_binary=docker_binary)
        result = {"dev_score": raw["metric"], "dev_cells": raw["dev_cases"]}
    else:
        raise ValueError("task ID has no approved public DEV adapter")

    # The agent sees the task score, panel size, and any typed candidate-error
    # evidence that explains a worst-bound public DEV grade.
    return _public_response(task_id, result)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("score",))
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--source-task", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=3600)
    parser.add_argument("--docker-binary", default="docker")
    args = parser.parse_args()
    try:
        result = score(task_id=args.task_id, candidate_path=args.candidate,
                       source_task=args.source_task, image=args.image,
                       image_id=args.image_id, timeout_seconds=args.timeout_seconds,
                       docker_binary=args.docker_binary)
    except Exception as exc:
        failure_code = getattr(exc, "failure_code", None)
        response = {"status": "FAILED", "task_id": args.task_id,
                    "failure_type": type(exc).__name__}
        if (isinstance(failure_code, str)
                and re.fullmatch(r"PUBLIC_DEV_[A-Z0-9_]{1,72}", failure_code)):
            response["failure"] = failure_code
        print(json.dumps(response, sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
