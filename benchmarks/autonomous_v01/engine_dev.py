"""Public DEV adapter for classic Engine. Launch with python -I /trusted/path/engine_dev.py."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from pathlib import Path


def engine_result(receipt: dict, task_id: str) -> dict:
    value = receipt.get("dev_score")
    cells = receipt.get("dev_cells")
    if (receipt.get("status") != "GRADED" or receipt.get("task_id") != task_id
            or type(value) not in (int, float) or not math.isfinite(value)
            or type(cells) is not int or cells < 1
            or (task_id == "carps-star-discrepancy-subset-select" and cells != 8)):
        raise ValueError("no complete public DEV grade")
    return {"status": "ok", "metrics": {"dev_score": {"value": value, "n": cells}}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_id")
    parser.add_argument("source_task", type=Path)
    parser.add_argument("--deadline", type=float, required=True)
    args = parser.parse_args()
    if not sys.flags.isolated:
        parser.error("use python -I to exclude candidate imports")
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root), str(root / "src")]
    from benchmarks.autoresearchexam.public_dev_cli import score

    tasks = json.loads(Path(__file__).with_name("task-catalogue.json").read_bytes())["tasks"]
    task, = [item for item in tasks if item["task_id"] == args.task_id]
    candidate = Path(task["adapter"]["candidate_path"])
    if candidate.is_symlink() or not candidate.resolve(strict=True).is_relative_to(Path.cwd()):
        raise ValueError("unsafe candidate")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    seconds = min(3600, int(args.deadline - time.time()))
    if seconds < 1:
        raise TimeoutError("arm deadline reached")
    receipt = score(task_id=args.task_id, candidate_path=candidate, source_task=args.source_task,
                    image=task["public_dev_image"], image_id=task["public_dev_image_id"],
                    timeout_seconds=seconds)
    if hashlib.sha256(candidate.read_bytes()).hexdigest() != digest:
        raise ValueError("candidate changed during evaluation")
    result = engine_result(receipt, args.task_id)
    result["diagnostics"] = {"candidate_sha256": digest,
                             "candidate_failures": receipt.get("candidate_failure_count", 0)}
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
