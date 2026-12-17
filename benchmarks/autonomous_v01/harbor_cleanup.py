"""Arm-scoped Docker ownership and bounded cleanup for Harbor Compose resources."""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable

PROJECT_LABEL = "com.docker.compose.project"
_PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_CONTAINER_ID = re.compile(r"[0-9a-fA-F]{12,64}\Z")
_RESOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}\Z")
_ARM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}\Z")
TOTAL_CLEANUP_SECONDS = 15.0
STOP_CLEANUP_SECONDS = 5.0


class CleanupUnknown(RuntimeError):
    """Cleanup could not be proven safe or complete."""


def arm_project_prefix(arm_id: str) -> str:
    """Return a Docker Compose task-name prefix uniquely scoped to one arm.

    Harbor derives every Docker Compose project name from the task directory
    name. Keeping this 26-hex digest at the beginning of that name means the
    Compose project label carries the arm identity on containers, networks,
    and volumes as they are created, without relying on Harbor output files.
    """
    if not isinstance(arm_id, str) or not _ARM_ID.fullmatch(arm_id):
        raise ValueError("invalid arm ID")
    return "bl-" + hashlib.sha256(arm_id.encode("utf-8")).hexdigest()[:26]


def _belongs_to_arm(project: str, prefix: str) -> bool:
    return project.startswith(prefix + "_") or project.startswith(prefix + "-")


def cleanup_arm_resources(
    arm_id: str,
    *,
    creators_quiescent: bool = False,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    total_timeout: float = TOTAL_CLEANUP_SECONDS,
    stop_timeout: float = STOP_CLEANUP_SECONDS,
    arm_deadline_epoch: float | None = None,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, object]:
    """Stop and remove only Compose resources created under this arm's prefix.

    Docker inventory and each inspect/action call share a hard wall-clock
    budget. Containers must be confirmed stopped inside the first five seconds;
    the whole cleanup, including final verification, is capped at fifteen.
    The caller must prove the Harbor/Compose creator process group is gone
    before authorizing cleanup; empty inventories alone cannot prove that.
    Images and resources with any other project label are never changed.
    """
    started = time.monotonic()
    started_at_epoch = wall_clock()
    started_at_utc = datetime.fromtimestamp(started_at_epoch, timezone.utc).isoformat()
    if creators_quiescent is not True:
        return {"status": "UNKNOWN", "arm_id": arm_id, "found": [], "stopped": [],
                "removed": [], "error": "Harbor/Compose creators are not proven quiescent"}
    if (isinstance(total_timeout, bool) or not isinstance(total_timeout, (int, float))
            or not 0 < total_timeout <= TOTAL_CLEANUP_SECONDS
            or isinstance(stop_timeout, bool) or not isinstance(stop_timeout, (int, float))
            or not 0 < stop_timeout <= total_timeout
            or (arm_deadline_epoch is None and stop_timeout > STOP_CLEANUP_SECONDS)
            or (arm_deadline_epoch is not None
                and (type(arm_deadline_epoch) not in {float, int}
                     or not math.isfinite(arm_deadline_epoch)))):
        return {"status": "UNKNOWN", "found": [], "stopped": [], "removed": [],
                "error": "invalid cleanup timeout"}
    try:
        prefix = arm_project_prefix(arm_id)
    except ValueError as exc:
        return {"status": "UNKNOWN", "found": [], "stopped": [], "removed": [],
                "error": str(exc)}
    deadline = started + total_timeout
    stop_deadline_epoch = started_at_epoch + stop_timeout
    if arm_deadline_epoch is not None:
        stop_deadline_epoch = min(
            stop_deadline_epoch, float(arm_deadline_epoch) + STOP_CLEANUP_SECONDS,
        )
    stop_deadline = started + (stop_deadline_epoch - started_at_epoch)
    found: list[dict[str, str]] = []
    stopped: list[str] = []
    stopped_at: dict[str, str] = {}
    removed: list[dict[str, str]] = []

    def docker(*args: str, before: float = deadline) -> str:
        # Floating point subtraction near some monotonic clock values can
        # round a nominal 15-second remainder slightly above the configured
        # timeout. Keep the subprocess argument within the public bound.
        remaining = min(total_timeout, min(deadline, before) - time.monotonic())
        if remaining <= 0:
            raise CleanupUnknown("cleanup deadline exceeded")
        try:
            result = run(["docker", *args], capture_output=True, text=True,
                         check=False, timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise CleanupUnknown("Docker command timed out") from exc
        if result.returncode != 0:
            raise CleanupUnknown((result.stderr or "docker command failed").strip())
        return result.stdout

    def stop_container(object_id: str) -> str:
        docker("kill", object_id, before=stop_deadline)
        running = docker("inspect", "--format", "{{.State.Running}}",
                         object_id, before=stop_deadline).strip()
        confirmed_at = wall_clock()
        if time.monotonic() > stop_deadline or confirmed_at > stop_deadline_epoch:
            raise CleanupUnknown(f"container {object_id} stop was not confirmed in time")
        if running != "false":
            raise CleanupUnknown(f"container {object_id} is still running")
        return datetime.fromtimestamp(confirmed_at, timezone.utc).isoformat()

    def inventory() -> list[dict[str, object]]:
        objects: list[dict[str, object]] = []
        commands = (
            ("container", ("ps", "-aq", "--filter", f"label={PROJECT_LABEL}")),
            ("network", ("network", "ls", "-q", "--filter", f"label={PROJECT_LABEL}")),
            ("volume", ("volume", "ls", "-q", "--filter", f"label={PROJECT_LABEL}")),
        )
        for kind, args in commands:
            ids = [line.strip() for line in docker(*args).splitlines() if line.strip()]
            validator = _CONTAINER_ID if kind == "container" else _RESOURCE_ID
            if any(not validator.fullmatch(item) for item in ids) or len(ids) != len(set(ids)):
                raise CleanupUnknown(f"Docker returned an invalid {kind} ID")
            for offset in range(0, len(ids), 128):
                batch = ids[offset:offset + 128]
                template = ("{{json .Config.Labels}}|{{.State.Running}}" if kind == "container"
                            else "{{json .Labels}}")
                output = docker("inspect", "--format", template, *batch)
                rows = output.splitlines()
                if len(rows) != len(batch):
                    raise CleanupUnknown(f"incomplete {kind} inspection")
                for object_id, row in zip(batch, rows):
                    parts = row.strip().split("|", 1) if kind == "container" else [row.strip()]
                    try:
                        labels = json.loads(parts[0]) if parts[0] not in ("", "<no value>") else {}
                    except json.JSONDecodeError as exc:
                        raise CleanupUnknown(f"could not parse {kind} labels") from exc
                    if not isinstance(labels, dict):
                        raise CleanupUnknown(f"invalid {kind} labels")
                    project = labels.get(PROJECT_LABEL)
                    if not isinstance(project, str):
                        raise CleanupUnknown(f"{kind} is missing its Compose project label")
                    if not _belongs_to_arm(project, prefix):
                        continue
                    running = False
                    if kind == "container":
                        if len(parts) != 2 or parts[1].strip() not in {"true", "false"}:
                            raise CleanupUnknown("could not determine container running state")
                        running = parts[1].strip() == "true"
                    objects.append({"kind": kind, "id": object_id, "project": project,
                                    "running": running})
        return objects

    try:
        found_keys: set[tuple[str, str]] = set()
        removed_keys: set[tuple[str, str]] = set()
        while time.monotonic() < deadline:
            resources = inventory()
            for item in resources:
                key = (str(item["kind"]), str(item["id"]))
                if key not in found_keys:
                    found_keys.add(key)
                    found.append({"kind": key[0], "id": key[1], "project": str(item["project"])})
            containers = [item for item in resources if item["kind"] == "container"]
            running_ids = [str(item["id"]) for item in containers if item["running"]]
            if running_ids:
                # Each kill and its confirmation share the original stop
                # deadline. Removal starts only after all stops are confirmed.
                failures = []
                with ThreadPoolExecutor(max_workers=min(8, len(running_ids))) as pool:
                    pending = {object_id: pool.submit(stop_container, object_id)
                               for object_id in running_ids}
                    for object_id, task in pending.items():
                        try:
                            stopped_at[object_id] = task.result()
                        except CleanupUnknown as exc:
                            failures.append(str(exc))
                        else:
                            if object_id not in stopped:
                                stopped.append(object_id)
                if failures:
                    raise CleanupUnknown("; ".join(failures))
            for item in containers:
                object_id = str(item["id"])
                docker("rm", object_id)
                removed_keys.add(("container", object_id))
                removed.append({"kind": "container", "id": object_id})

            # Never force-remove attached networks or volumes. A Docker
            # "in use" response triggers a fresh label inventory and bounded
            # retry; uncertainty still ends as UNKNOWN at the deadline.
            if containers:
                continue
            try:
                for kind in ("network", "volume"):
                    for item in resources:
                        if item["kind"] != kind:
                            continue
                        object_id = str(item["id"])
                        if (kind, object_id) in removed_keys:
                            continue
                        command = (("network", "rm", object_id) if kind == "network"
                                   else ("volume", "rm", object_id))
                        docker(*command)
                        removed_keys.add((kind, object_id))
                        removed.append({"kind": kind, "id": object_id})
            except CleanupUnknown as exc:
                if "in use" not in str(exc).lower():
                    raise
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                continue

            remaining = inventory()
            if remaining:
                continue
            return {
                "status": "CLEANED", "arm_id": arm_id, "project_prefix": prefix,
                "creator_quiescence": "PROVEN", "found": found, "stopped": stopped,
                "removed": removed, "stop_timeout_seconds": stop_timeout,
                "total_timeout_seconds": total_timeout,
                "elapsed_seconds": round(time.monotonic() - started, 4),
                "started_at_utc": started_at_utc,
                "stop_deadline_epoch": stop_deadline_epoch,
                "finished_at_utc": datetime.fromtimestamp(wall_clock(), timezone.utc).isoformat(),
                "containers_confirmed_stopped_at_utc": stopped_at,
            }
        raise CleanupUnknown("cleanup deadline exceeded")
    except Exception as exc:
        return {"status": "UNKNOWN", "arm_id": arm_id, "project_prefix": prefix,
                "found": found, "stopped": stopped, "removed": removed,
                "stop_timeout_seconds": stop_timeout, "total_timeout_seconds": total_timeout,
                "error": str(exc) or type(exc).__name__,
                "elapsed_seconds": round(time.monotonic() - started, 4),
                "started_at_utc": started_at_utc,
                "stop_deadline_epoch": stop_deadline_epoch,
                "finished_at_utc": datetime.fromtimestamp(wall_clock(), timezone.utc).isoformat(),
                "containers_confirmed_stopped_at_utc": stopped_at}


def cleanup_compose_project(
    project_id: str,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, object]:
    """Remove only containers with the exact Compose project label.

    `project_id` must be a previously authenticated project ID. Every candidate
    is independently inspected immediately before removal, and removal is only
    reported as complete after Docker confirms that exact container is absent.
    Any command/parse/ownership uncertainty returns UNKNOWN without proceeding.
    """
    if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
        return {"status": "UNKNOWN", "removed": [], "error": "invalid project ID"}

    def docker(*args: str) -> subprocess.CompletedProcess[str]:
        result = run(["docker", *args], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise CleanupUnknown((result.stderr or "docker command failed").strip())
        return result

    removed: list[str] = []
    try:
        listed = docker("ps", "-aq", "--filter", f"label={PROJECT_LABEL}={project_id}")
        ids = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
        if any(not _CONTAINER_ID.fullmatch(container_id) for container_id in ids):
            raise CleanupUnknown("docker returned an invalid container ID")

        for container_id in ids:
            # Re-read ownership immediately before acting; list filters alone
            # are not trusted as authorization to delete.
            inspected = docker(
                "inspect", "--format",
                f'{{{{ index .Config.Labels "{PROJECT_LABEL}" }}}}', container_id,
            )
            if inspected.stdout.strip() != project_id:
                raise CleanupUnknown(f"container {container_id} has a different project label")
            docker("rm", "-f", container_id)
            # Exact object inspection must fail specifically because it is gone.
            check = run(["docker", "inspect", container_id], capture_output=True, text=True, check=False)
            if check.returncode == 0:
                raise CleanupUnknown(f"container {container_id} remains after removal")
            message = (check.stderr or "").strip()
            absent = re.fullmatch(
                rf"(?:error:\s*)?no such object:\s*{re.escape(container_id)}",
                message,
                flags=re.IGNORECASE,
            )
            if absent is None:
                raise CleanupUnknown("could not verify container absence")
            removed.append(container_id)
        remaining = docker("ps", "-aq", "--filter", f"label={PROJECT_LABEL}={project_id}")
        remaining_ids = [line.strip() for line in remaining.stdout.splitlines() if line.strip()]
        if remaining_ids:
            raise CleanupUnknown("project containers remain after cleanup")
        return {"status": "CLEANED", "removed": removed}
    except Exception as exc:
        return {"status": "UNKNOWN", "removed": removed, "error": str(exc) or type(exc).__name__}
