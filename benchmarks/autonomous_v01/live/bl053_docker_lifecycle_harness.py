#!/usr/bin/env python3
"""Live BL-053 acceptance harness using the production arm watchdog."""
from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from benchmarks.autonomous_v01.arm_watchdog import ArmDeadline, run_arm_command
from benchmarks.autonomous_v01.harbor_cleanup import arm_project_prefix, cleanup_arm_resources

HARBOR = os.environ.get("BL053_HARBOR", "/home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor")
IMAGE = "bananloop-are-hicard-public-dev:1.1.0"
RECEIPT_PATH = ROOT / "docs/reviews/docker-lifecycle-live-receipt.json"
LABEL = "com.docker.compose.project"


def run(command: list[str], timeout: float = 30, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    if check and result.returncode:
        raise RuntimeError(f"{command!r} failed rc={result.returncode}: {result.stderr[-2000:]}")
    return result


def project_objects(prefix: str) -> dict[str, list[list[str]]]:
    specs = {
        "container": (["docker", "ps", "-aq", "--filter", f"label={LABEL}"],
                      '{{.Id}}|{{index .Config.Labels "com.docker.compose.project"}}|{{.State.Running}}'),
        "network": (["docker", "network", "ls", "-q", "--filter", f"label={LABEL}"],
                    '{{.Id}}|{{index .Labels "com.docker.compose.project"}}'),
        "volume": (["docker", "volume", "ls", "-q", "--filter", f"label={LABEL}"],
                   '{{.Name}}|{{index .Labels "com.docker.compose.project"}}'),
    }
    answer: dict[str, list[list[str]]] = {}
    for kind, (command, template) in specs.items():
        ids = [line for line in run(command).stdout.splitlines() if line]
        details = run(["docker", "inspect", "--format", template, *ids]).stdout.splitlines() if ids else []
        answer[kind] = [row.split("|") for row in details if len(row.split("|")) >= 2
                        and row.split("|")[1].startswith(prefix)]
    return answer


def save_receipt(receipt: dict[str, Any]) -> None:
    RECEIPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = RECEIPT_PATH.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(RECEIPT_PATH)


def main() -> int:
    arm_id = "bl053-live-harbor-oracle-" + os.urandom(8).hex()
    other_arm_id = arm_id + "-parallel"
    prefix = arm_project_prefix(arm_id)
    other_prefix = arm_project_prefix(other_arm_id)
    receipt: dict[str, Any] = {
        "schema": "bananloop-bl053-live-acceptance-v1", "status": "NOT_PROVEN",
        "llm_calls": 0, "arm_id": arm_id, "project_prefix": prefix,
        "parallel_arm_id": other_arm_id, "parallel_project_prefix": other_prefix,
        "harness": "benchmarks/autonomous_v01/live/bl053_docker_lifecycle_harness.py",
        "command": "uv run --offline python benchmarks/autonomous_v01/live/bl053_docker_lifecycle_harness.py",
        "not_proven": [],
    }
    if not Path(HARBOR).is_file():
        receipt["not_proven"].append(f"Harbor executable unavailable: {HARBOR}")
        save_receipt(receipt)
        print(json.dumps(receipt, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="bl053-harbor-watchdog-") as temp:
        root = Path(temp)
        task = root / prefix
        environment = task / "environment"
        solution = task / "solution"
        environment.mkdir(parents=True)
        solution.mkdir()
        (task / "instruction.md").write_text("Keep the diagnostic operation active until the arm deadline.\n")
        (task / "task.toml").write_text(
            'schema_version = "1.4"\n[task]\nname = "bananloop/bl053-docker-lifecycle"\n'
            'version = "1.0.0"\n[agent]\ntimeout_sec = 900.0\n[verifier]\ndisable = true\n'
            '[environment]\nos = "linux"\ndocker_image = "' + IMAGE + '"\nbuild_timeout_sec = 60.0\n')
        compose = f'''services:\n  main:\n    image: {IMAGE}\n    command: ["sleep", "900"]\n    volumes:\n      - arm-data:/tmp/arm-data\nvolumes:\n  arm-data: {{}}\n'''
        (environment / "docker-compose.yaml").write_text(compose)
        (task / "tests").mkdir()
        (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
        (task / "tests/test.sh").chmod(0o755)
        (solution / "solve.sh").write_text("#!/bin/sh\nsleep 900\n")
        (solution / "solve.sh").chmod(0o755)
        config = root / "job.json"
        config.write_text(json.dumps({
            "job_name": "bl053-live-" + os.urandom(4).hex(), "jobs_dir": str(root / "jobs"),
            "n_attempts": 1, "n_concurrent_trials": 1, "retry": {"max_retries": 0},
            "tasks": [{"path": str(task)}], "agents": [{"name": "oracle"}],
            "verifier": {"disable": True},
        }))
        receipt["docker_version"] = run(["docker", "version", "--format", "{{.Server.Version}}"]
                                        ).stdout.strip()
        receipt["harbor_version"] = run([HARBOR, "--version"]).stdout.strip()
        images_before = set(run(["docker", "image", "ls", "-q", "--no-trunc"]).stdout.split())
        receipt["image_ids_before"] = sorted(images_before)

        parallel_yaml = root / "parallel-compose.yaml"
        parallel_yaml.write_text(compose)
        parallel_project = other_prefix + "__control__agent"
        parallel_result = run(["docker", "compose", "--project-name", parallel_project,
                               "-f", str(parallel_yaml), "up", "-d"], timeout=90, check=False)
        receipt["parallel_compose_returncode"] = parallel_result.returncode
        parallel_before = project_objects(other_prefix) if parallel_result.returncode == 0 else {}
        receipt["parallel_resources_before_cleanup"] = parallel_before

        arm_root = root / "watchdog-arm"
        arm_root.mkdir()
        deadline = ArmDeadline.start(45)
        receipt["deadline_epoch"] = deadline.epoch
        receipt["deadline_seconds"] = 45
        command = [HARBOR, "run", "--config", str(config), "--yes", "--disable-verification"]
        receipt["watchdog_command"] = command
        watchdog_result: dict[str, Any] = {}
        cleanup_result: dict[str, Any] = {}
        event_times: dict[str, float] = {}
        cleanup_commands: list[dict[str, Any]] = []
        active_observation: dict[str, Any] | None = None

        def timed_docker(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            started = time.monotonic()
            result = subprocess.run(command, **kwargs)
            cleanup_commands.append({"command": command[1:], "elapsed_seconds": round(time.monotonic() - started, 4),
                                     "returncode": result.returncode})
            return result

        def supervise() -> None:
            watchdog_result.update(run_arm_command(command, cwd=root, arm_root=arm_root, deadline=deadline))
            event_times["watchdog_return_monotonic"] = time.monotonic()
            process_group_id = watchdog_result.get("process_group_id")
            compose_processes = (active_observation or {}).get("oracle_compose_processes", [])
            group_match = bool(compose_processes) and all(
                row["pgid"] == process_group_id and row["sid"] == process_group_id
                for row in compose_processes)
            if watchdog_result.get("creator_quiescence") == "PROVEN" and group_match:
                event_times["cleanup_start_monotonic"] = time.monotonic()
                stop_budget = max(0.0, min(5.0, 5.0 + deadline.remaining()))
                receipt["cleanup_stop_budget_seconds"] = stop_budget
                cleanup_result.update(cleanup_arm_resources(
                    arm_id, creators_quiescent=True, stop_timeout=stop_budget, run=timed_docker))
                event_times["cleanup_complete_monotonic"] = time.monotonic()
            else:
                cleanup_result.update({"status": "UNKNOWN", "arm_id": arm_id, "found": [],
                                       "stopped": [], "removed": [],
                                       "error": "watchdog did not prove creator process group quiescence"})

        worker = threading.Thread(target=supervise, name="bl053-real-watchdog")
        worker.start()
        deadline_observation: dict[str, Any] = {}

        def observe_at_deadline_plus_five() -> None:
            time.sleep(max(0, deadline.monotonic + 3.5 - time.monotonic()))
            deadline_observation["observation_started_seconds_after_deadline"] = round(
                time.monotonic() - deadline.monotonic, 4)
            try:
                objects = project_objects(prefix)
                deadline_observation.update({
                    "observation_completed_seconds_after_deadline": round(
                        time.monotonic() - deadline.monotonic, 4),
                    "resources": objects,
                    "running_container_count": sum(1 for row in objects["container"]
                                                    if len(row) > 2 and row[2] == "true"),
                })
            except Exception as exc:
                deadline_observation["error"] = f"{type(exc).__name__}: {exc}"

        observer = threading.Thread(target=observe_at_deadline_plus_five, name="bl053-ac02-observer")
        observer.start()
        while worker.is_alive() and time.monotonic() < deadline.monotonic:
            objects = project_objects(prefix)
            active = [row for row in objects["container"] if len(row) > 2 and row[2] == "true"]
            if active and objects["network"] and objects["volume"]:
                cid = active[0][0]
                top = run(["docker", "top", cid, "-eo", "args"], check=False)
                processes = run(["ps", "-eo", "pid=,ppid=,pgid=,sid=,args="]).stdout
                process_rows = []
                for line in processes.splitlines():
                    parts = line.split(None, 4)
                    if len(parts) == 5 and "docker compose" in parts[4] and "--project-name" in parts[4] and prefix in parts[4]:
                        process_rows.append({"pid": int(parts[0]), "ppid": int(parts[1]),
                                             "pgid": int(parts[2]), "sid": int(parts[3]),
                                             "command": parts[4]})
                active_observation = {
                    "resources": objects, "container_id": cid, "docker_top": top.stdout,
                    "docker_top_error": top.stderr, "oracle_compose_processes": process_rows,
                    "oracle_operation_visible": "sleep 900" in top.stdout or any(
                        "/solution/solve.sh" in row["command"] for row in process_rows),
                }
                if active_observation["oracle_operation_visible"]:
                    break
            time.sleep(0.25)
        receipt["active_operation_observation"] = active_observation
        if not active_observation or not active_observation.get("oracle_operation_visible"):
            receipt["not_proven"].append("Oracle operation not observed before watchdog deadline")

        worker.join(timeout=max(0, deadline.monotonic - time.monotonic()) + 5)
        receipt["watchdog_result"] = watchdog_result or {"status": "UNKNOWN"}
        process_group_id = watchdog_result.get("process_group_id")
        compose_processes = (active_observation or {}).get("oracle_compose_processes", [])
        creators_in_watchdog_group = bool(compose_processes) and all(
            row["pgid"] == process_group_id and row["sid"] == process_group_id
            for row in compose_processes)
        creators_quiescent = (watchdog_result.get("creator_quiescence") == "PROVEN"
                              and creators_in_watchdog_group)
        receipt["creator_process_group_quiescent"] = creators_quiescent
        receipt["compose_creator_group_matches_watchdog"] = creators_in_watchdog_group
        receipt["watchdog_return_seconds_after_deadline"] = round(
            event_times.get("watchdog_return_monotonic", deadline.monotonic) - deadline.monotonic, 4)

        observer.join(timeout=max(0, deadline.monotonic + 5.25 - time.monotonic()))
        worker.join(timeout=max(0, deadline.monotonic + 16 - time.monotonic()))
        cleanup = cleanup_result or {"status": "UNKNOWN", "error": "cleanup receipt not returned"}
        receipt["cleanup"] = cleanup
        receipt["cleanup_started_seconds_after_deadline"] = round(
            event_times.get("cleanup_start_monotonic", deadline.monotonic) - deadline.monotonic, 4)
        receipt["cleanup_completed_seconds_after_deadline"] = round(
            event_times.get("cleanup_complete_monotonic", deadline.monotonic) - deadline.monotonic, 4)
        receipt["cleanup_elapsed_seconds"] = (
            round(event_times["cleanup_complete_monotonic"] - event_times["cleanup_start_monotonic"], 4)
            if "cleanup_complete_monotonic" in event_times and "cleanup_start_monotonic" in event_times
            else None)
        receipt["deadline_plus_five_observation"] = deadline_observation or None
        receipt["cleanup_docker_commands"] = cleanup_commands
        residual = project_objects(prefix)
        receipt["residual_resources_after_cleanup"] = residual
        parallel_after = project_objects(other_prefix) if parallel_result.returncode == 0 else {}
        receipt["parallel_resources_after_cleanup"] = parallel_after
        receipt["parallel_campaign_unchanged"] = bool(parallel_before) and parallel_before == parallel_after
        job_root = root / "jobs"
        receipt["harbor_output_files"] = sorted(
            str(path.relative_to(job_root)) for path in job_root.rglob("*") if path.is_file()
        ) if job_root.exists() else []
        result_summaries = []
        for relative in receipt["harbor_output_files"]:
            path = job_root / relative
            if path.name not in {"result.json", "report.json", "summary.json", "job_result.json"}:
                continue
            raw = path.read_bytes()
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            result_summaries.append({
                "path": relative, "sha256": hashlib.sha256(raw).hexdigest(),
                "size_bytes": len(raw), "json_keys": sorted(parsed) if isinstance(parsed, dict) else [],
                "status": parsed.get("status") if isinstance(parsed, dict) else None,
                "finished_at": parsed.get("finished_at") if isinstance(parsed, dict) else None,
            })
        receipt["harbor_result_files"] = result_summaries
        receipt["harbor_final_report_present"] = any(
            item.get("finished_at") and item.get("status") in {"COMPLETED", "SUCCEEDED", "FAILED"}
            for item in result_summaries)
        images_after = set(run(["docker", "image", "ls", "-q", "--no-trunc"]).stdout.split())
        receipt["images_unchanged"] = images_after == images_before
        receipt["preexisting_images_preserved"] = images_before <= images_after
        receipt["repeat_cleanup"] = cleanup_arm_resources(
            arm_id, creators_quiescent=True) if creators_quiescent else {"status": "UNKNOWN"}
        receipt["parallel_cleanup"] = cleanup_arm_resources(
            other_arm_id, creators_quiescent=True) if parallel_before else {"status": "UNKNOWN"}
        at_plus_five = deadline_observation.get("running_container_count") == 0
        observation_finished_in_budget = deadline_observation.get(
            "observation_completed_seconds_after_deadline", 99) <= 5
        all_gone = cleanup.get("status") == "CLEANED" and not any(residual.values())
        receipt["ac02_status"] = "PASS" if (at_plus_five and observation_finished_in_budget and
                                              creators_quiescent) else "NOT_PROVEN"
        checks = {
            "active_operation_before_deadline": bool(active_observation and active_observation.get("oracle_operation_visible")),
            "watchdog_timed_out": watchdog_result.get("status") == "TIMED_OUT",
            "harbor_killed_without_final_report": (watchdog_result.get("returncode") == -9
                                                    and not receipt["harbor_final_report_present"]),
                "creator_quiescence_proven": creators_quiescent,
            "cleanup_complete": all_gone,
            "cleanup_within_fifteen_second_budget": cleanup.get("elapsed_seconds", 99) <= 15,
            "zero_running_at_deadline_plus_five": at_plus_five,
            "running_containers_zero_within_five_seconds_of_deadline": observation_finished_in_budget and at_plus_five,
            "parallel_campaign_unchanged": receipt["parallel_campaign_unchanged"],
            "repeat_cleanup_idempotent": receipt["repeat_cleanup"].get("status") == "CLEANED" and not receipt["repeat_cleanup"].get("found"),
            "images_unchanged": receipt["images_unchanged"] and receipt["preexisting_images_preserved"],
            "llm_calls_zero": receipt["llm_calls"] == 0,
        }
        receipt["acceptance_checks"] = checks
        if receipt["ac02_status"] != "PASS":
            receipt["not_proven"].append("AC-02 was not proven relative to the actual ArmDeadline")
        receipt["status"] = "PASS" if all(checks.values()) else "NOT_PROVEN"

    save_receipt(receipt)
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
