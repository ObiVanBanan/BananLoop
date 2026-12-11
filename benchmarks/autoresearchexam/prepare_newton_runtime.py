"""Rebuild the public Newton fixture and runtime descriptor from pinned inputs.

Only the selected public task, independently observed public MCP contract, the
current checkout's evaluator sources, and the task's public DEV image are read.
No grader-side or private evaluation material is used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from benchmarks.autonomous_v01.runner import read_json, validate_catalogue, validate_task_runtime_descriptors
from .build_sketched_newton_fixture import build_fixture
from .prepare_safe_harbor_task import prepare_overlay, validate_local_public_dev_overlay
from .public_mcp_contract import validate_public_mcp_contract

TASK_ID = "sketched-newton-cov-estimator"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def produce(*, repo: Path, source_task: Path, contract_path: Path,
            output_root: Path, expected_source_sha: str,
            image_inspector=None) -> dict[str, Any]:
    repo = repo.expanduser()
    if repo.is_symlink():
        raise ValueError("repository must not be a symlink")
    repo = repo.resolve(strict=True)
    for path in (source_task, contract_path, output_root):
        if path.is_symlink():
            raise ValueError("runtime inputs and output must not be symlinks")
    source_task = source_task.expanduser().resolve(strict=True)
    contract_path = contract_path.expanduser().resolve(strict=True)
    output_root = output_root.expanduser().absolute()
    if output_root.exists():
        raise ValueError("runtime output root must be new")
    if re.fullmatch(r"[0-9a-f]{40}", expected_source_sha or "") is None:
        raise ValueError("expected source SHA must be a full lowercase Git SHA")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all"],
                           check=True, capture_output=True, text=True).stdout.strip()
    if head != expected_source_sha or dirty:
        raise ValueError("repository must be clean at the explicit expected source SHA")
    catalogue = read_json(repo / "benchmarks/autonomous_v01/task-catalogue.json")
    validate_catalogue(catalogue)
    tasks = [item for item in catalogue["tasks"] if item.get("task_id") == TASK_ID]
    if len(tasks) != 1:
        raise ValueError("Newton task must occur exactly once in pinned catalogue")
    task = tasks[0]
    if source_task.name != TASK_ID:
        raise ValueError("source task path is not the selected public Newton task")
    if contract_path.is_symlink() or not contract_path.is_file():
        raise ValueError("observed public MCP contract is missing or unsafe")
    contract_raw = contract_path.read_bytes()
    contract = validate_public_mcp_contract(
        json.loads(contract_raw), task_id=TASK_ID, task_version=task["version"],
        task_sha256=task["task_sha256"], task_instruction_sha256=task["instruction_sha256"],
    )
    image = task["public_dev_image"]
    image_id = task["public_dev_image_id"]
    if image_inspector is not None and image_inspector(image) != image_id:
        raise ValueError("local Newton public DEV image differs from the catalogue pin")
    output_root.mkdir(parents=True, mode=0o700)
    fixture_path = output_root / "sketched-newton-fixture.json"
    fixture = build_fixture(repo=repo, source_task=source_task,
                            mcp_contract=contract_path, out=fixture_path,
                            dev_image=image, dev_image_id=image_id)
    overlay_path = output_root / "overlays" / TASK_ID
    overlay = prepare_overlay(source_task.parent, TASK_ID, overlay_path,
                              local_public_dev_only=True)
    adapter = task["adapter"]
    validate_local_public_dev_overlay(source_task, overlay_path, task_id=TASK_ID,
                                      public_output_path=adapter["public_output_path"])
    descriptor = {
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": TASK_ID,
        "adapter_id": adapter["adapter_id"], "candidate_path": adapter["candidate_path"],
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "source_task_root": str(source_task), "fixture_path": str(fixture_path),
        "fixture_sha256": fixture["fixture_sha256"], "overlay_path": str(overlay_path),
        "overlay_task_sha256": overlay["overlay_task_sha256"],
        "public_dev_image": image, "public_dev_image_id": image_id,
        "dev_command": ["python", "-m", "benchmarks.autoresearchexam.public_dev_cli",
                        "score", "--task-id", TASK_ID, "--candidate", adapter["candidate_path"],
                        "--source-task", str(source_task), "--image", image,
                        "--image-id", image_id, "--timeout-seconds", "3600"],
        "mcp_contract_path": str(contract_path),
        "mcp_contract_file_sha256": sha(contract_raw),
        "mcp_contract_sha256": contract["contract_sha256"],
        "source_mcp_contract_path": str(contract_path),
        "source_mcp_contract_file_sha256": sha(contract_raw),
        "config_builder_command": ["{python}", "-m", "benchmarks.autoresearchexam.prepare_autonomous_task_job",
            "--repo", "{repo}", "--state-dir", "{state_dir}", "--campaign-id", "{campaign_id}",
            "--role-registry", "{role_registry}", "--source-task", "{source_task}",
            "--fixture-path", "{fixture}", "--overlay", "{overlay}",
            "--mcp-contract-path", "{mcp_contract_path}", "--jobs-dir", "{jobs_dir}",
            "--output-dir", "{output_dir}", "--task-id", TASK_ID,
            "--deadline-epoch", "{deadline_epoch}"],
    }
    descriptor_path = output_root / f"{TASK_ID}.json"
    descriptor_path.write_text(json.dumps(descriptor, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    blockers = validate_task_runtime_descriptors(output_root, [task])
    if blockers:
        raise ValueError("fresh Newton runtime descriptor failed validation: " + "; ".join(blockers))
    receipt = {
        "schema": "bananloop-autonomous-v01-newton-runtime-rebuild-v1",
        "source_commit": head, "task_id": TASK_ID,
        "task_source_revision": subprocess.run(["git", "-C", str(source_task), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip(),
        "contract_file_sha256": sha(contract_raw), "contract_sha256": contract["contract_sha256"],
        "fixture_sha256": fixture["fixture_sha256"],
        "descriptor_sha256": sha(descriptor_path.read_bytes()),
        "overlay_task_sha256": overlay["overlay_task_sha256"],
        "private_grader_accessed": False, "model_started": False,
        "harbor_campaign_started": False,
    }
    (output_root / "runtime-production-receipt.json").write_text(
        json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--expected-source-sha", required=True)
    parser.add_argument("--source-task", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = produce(repo=args.repo, source_task=args.source_task,
                         contract_path=args.contract, output_root=args.output_root,
                         expected_source_sha=args.expected_source_sha)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError,
            subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
