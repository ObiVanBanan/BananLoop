#!/usr/bin/env python3
"""Offline-first paired ARE runner primitives.

This module deliberately does not start models or Harbor. A live backend must
be supplied by a separately authorized launcher after ``preflight`` is READY.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import inspect
import io
import json
import math
import os
import random
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

ROOT = Path(__file__).resolve().parents[2]
if not __package__ and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.autonomous_v01.arm_watchdog import (
    ARM_SECONDS,
    ArmDeadline,
    inherited_arm_deadline,
    run_arm_command,
    terminate_arm_process as _terminate_arm_process,
)

CATALOGUE = Path(__file__).with_name("task-catalogue.json")
SOURCE_ACCESS_DECLARATION = Path(__file__).with_name("source-access-declaration.json")
CODEX_STDOUT_LOG_MAX_BYTES = 8 * 1024 * 1024
CODEX_STDERR_LOG_MAX_BYTES = 1 * 1024 * 1024
_CODEX_LOG_CHUNK_BYTES = 64 * 1024
DOCKER_ENDPOINT_ENVIRONMENT = (
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
)


def _drain_capped_process_stream(pipe, target: Path, limit: int,
                                 output_limited: threading.Event,
                                 result: dict[str, Any], stream_name: str) -> None:
    """Drain a child pipe while writing at most its configured byte limit."""
    written = 0
    with target.open("wb") as stream:
        while True:
            chunk = pipe.read(_CODEX_LOG_CHUNK_BYTES)
            if not chunk:
                break
            available = max(0, limit - written)
            if available:
                keep = chunk[:available]
                stream.write(keep)
                written += len(keep)
            if len(chunk) > available:
                output_limited.set()
                result[f"{stream_name}_truncated"] = True
        stream.flush()
    result[f"{stream_name}_bytes_written"] = written


def inventory_output_files(root: Path) -> tuple[list[tuple[Path, str]], list[str]]:
    """Inventory candidate output without following symlinks.

    Shared by artifact production and read-only provenance diagnosis so both
    agree on the complete regular-file set and safety limits.
    """
    root = Path(root)
    # A missing output directory means the worker produced no deliverable. Keep
    # that distinct from an unsafe root (symlink/non-directory), which remains
    # an invalid archive input.
    if not root.exists() and not root.is_symlink():
        return [], []
    if root.is_symlink() or not root.is_dir():
        return [], ["output_root_missing_or_unsafe"]
    files: list[tuple[Path, str]] = []
    violations: list[str] = []
    entries_seen = 0
    total_bytes = 0

    def visit(directory: Path) -> None:
        nonlocal entries_seen, total_bytes
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            violations.append(f"unreadable_directory:{directory.relative_to(root).as_posix()}")
            return
        for entry in entries:
            entries_seen += 1
            rel = Path(entry.path).relative_to(root).as_posix()
            if entries_seen > 256:
                violations.append("too_many_output_entries")
                return
            if "\\" in rel:
                violations.append(f"unsafe_path:{rel}")
                continue
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError:
                violations.append(f"unreadable:{rel}")
                continue
            if stat.S_ISLNK(metadata.st_mode) or _is_windows_reparse_point(metadata):
                violations.append(f"symlink:{rel}")
            elif stat.S_ISDIR(metadata.st_mode):
                visit(Path(entry.path))
            elif not _is_regular_single_link_file(metadata):
                violations.append(f"nonregular_or_hardlinked:{rel}")
            elif metadata.st_size > 64_000_000 or total_bytes + metadata.st_size > 128_000_000:
                violations.append(f"oversized:{rel}")
            else:
                files.append((Path(entry.path), rel))
                total_bytes += metadata.st_size

    visit(root)
    return files, violations


def _is_windows_reparse_point(metadata: os.stat_result) -> bool:
    """Treat Windows junctions and other reparse entries as links."""
    attributes = getattr(metadata, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _is_regular_single_link_file(metadata: os.stat_result) -> bool:
    return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
HARBOR_BINARY = Path("/home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor")
EXPECTED_TASK_COUNT = 12
LEGACY_SERIES_PROFILE_ID = "ARE-12x2-3600s-v1"
BL043_SHORT_PROFILE_ID = "BL-043-12x2-600s-v1"
SERIES_PROFILE_SECONDS = {LEGACY_SERIES_PROFILE_ID: ARM_SECONDS,
                          BL043_SHORT_PROFILE_ID: 600}
TASK_IDS = (
    "budgeted-imputation-mcar50", "carps-star-discrepancy-subset-select",
    "cpu-decoder-graph-executor", "cpu-llm-decode-throughput",
    "dctabeval-aeac-pooled-cat-statistics", "label-efficient-risk-estimator",
    "shortest-valid-ci-l2-ece", "sketched-newton-cov-estimator",
    "sopcc-online-chance-constrained-policy",
    "act-tensor-sparse-panel-imputation-r2",
    "causalpfn-cate-pehe-ihdp-surfaceb", "hicard-latent-encoder",
)
CARPS_TASK_ID = "carps-star-discrepancy-subset-select"
CARPS_PUBLIC_DEV_PROXY_COMMAND = (
    "python", "-m", "benchmarks.autoresearchexam.public_dev_cli", "score",
)


def _carps_uses_required_host_proxy(dev_command: Any) -> bool:
    """Accept only the PATH-routed command intercepted by HostEvaluatorProxy.

    The proxy installs a ``python`` wrapper ahead of PATH. An absolute venv
    interpreter bypasses that wrapper even though its module and arguments
    look otherwise identical, so CARPS pins the executable spelling too.
    """
    return (isinstance(dev_command, list) and len(dev_command) >= len(CARPS_PUBLIC_DEV_PROXY_COMMAND)
            and tuple(dev_command[:len(CARPS_PUBLIC_DEV_PROXY_COMMAND)]) == CARPS_PUBLIC_DEV_PROXY_COMMAND
            and all(isinstance(item, str) and item for item in dev_command))


def _validate_carps_host_proxy_command(task_id: Any, dev_command: Any) -> None:
    """Fail closed when a CARPS task cannot reach the trusted host proxy."""
    if task_id == CARPS_TASK_ID and not _carps_uses_required_host_proxy(dev_command):
        raise ValueError(
            "CARPS public DEV command must begin exactly with "
            "python -m benchmarks.autoresearchexam.public_dev_cli score "
            "so HostEvaluatorProxy can intercept it"
        )


def canonical_sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def manifest_profile(manifest: dict[str, Any]) -> tuple[str, int]:
    """Resolve explicit short profile or preserve legacy unpinned manifests."""
    profile_id = manifest.get("execution_profile_id", LEGACY_SERIES_PROFILE_ID)
    seconds = SERIES_PROFILE_SECONDS.get(profile_id) if isinstance(profile_id, str) else None
    if seconds is None:
        raise ValueError("unsupported series execution profile")
    if manifest.get("seconds_per_arm") != seconds:
        raise ValueError("manifest execution profile and arm deadline disagree")
    return profile_id, seconds


def host_capacity_report() -> dict[str, Any]:
    logical_cpus = os.cpu_count()
    total_memory_mb = available_memory_mb = None
    try:
        memory = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            name, raw = line.split(":", 1)
            if name in {"MemTotal", "MemAvailable"}:
                memory[name] = int(raw.strip().split()[0]) // 1024
        total_memory_mb = memory.get("MemTotal")
        available_memory_mb = memory.get("MemAvailable")
    except (OSError, ValueError, IndexError):
        pass
    cpu_slots = logical_cpus // 8 if isinstance(logical_cpus, int) else 0
    memory_slots = available_memory_mb // 14336 if isinstance(available_memory_mb, int) else 0
    slots = min(cpu_slots, memory_slots) if memory_slots else cpu_slots
    return {
        "logical_cpus": logical_cpus, "total_memory_mb": total_memory_mb,
        "available_memory_mb": available_memory_mb,
        "per_task_requested_cpus": 8, "per_task_requested_memory_mb": 14336,
        "cpu_bound_arm_slots": cpu_slots, "currently_memory_bound_arm_slots": memory_slots,
        "conservative_arm_slots": slots,
        "minimum_series_wall_hours_at_one_slot": 24,
        "disk_free_bytes": shutil.disk_usage(ROOT).free,
    }


def inspect_docker_image(image: str, docker_binary: str = "docker") -> str | None:
    try:
        result = subprocess.run([docker_binary, "image", "inspect", "--format", "{{.Id}}", image],
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value if re.fullmatch(r"sha256:[0-9a-f]{64}", value) else None


def inspect_harbor(binary: Path = HARBOR_BINARY) -> str | None:
    if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
        return None
    try:
        result = subprocess.run([str(binary), "--version"], capture_output=True,
                                text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected regular JSON file: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def validate_catalogue(catalogue: dict[str, Any]) -> None:
    """Validate the content address and required source/evaluator pins."""
    declared = catalogue.get("catalogue_sha256")
    body = {key: value for key, value in catalogue.items() if key != "catalogue_sha256"}
    actual = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()
    if not isinstance(declared, str) or declared != actual:
        raise ValueError("task catalogue content digest does not match its contents")
    tasks = catalogue.get("tasks")
    if not isinstance(tasks, list):
        raise ValueError("task catalogue has no tasks list")
    ids = [item.get("task_id") for item in tasks if isinstance(item, dict)]
    if len(ids) != EXPECTED_TASK_COUNT or set(ids) != set(TASK_IDS):
        raise ValueError("task catalogue must contain exactly 12 distinct curated tasks")
    for item in tasks:
        adapter, resources = item.get("adapter", {}), item.get("resources", {})
        storage = resources.get("storage_mb")
        if (not all(isinstance(item.get(key), str) and len(item[key]) == 64
                    for key in ("task_sha256", "instruction_sha256", "dockerfile_sha256"))
                or not adapter.get("adapter_id")
                or adapter.get("direction") not in {"MAXIMIZE", "MINIMIZE"}
                or resources.get("cpus") != 8 or resources.get("memory_mb") != 14336
                or resources.get("gpus") != 0 or isinstance(storage, bool)
                or not isinstance(storage, int)):
            raise ValueError(f"task catalogue pins are incomplete or malformed: {item.get('task_id')}")


def validate_source_access_declaration(path: Path = SOURCE_ACCESS_DECLARATION) -> dict[str, Any]:
    declaration = read_json(path)
    expected_affected = {
        "act-tensor-sparse-panel-imputation-r2",
        "causalpfn-cate-pehe-ihdp-surfaceb",
        "hicard-latent-encoder",
    }
    if (declaration.get("schema") != "bananloop-autonomous-v01-source-access-disclosure-v1"
            or declaration.get("decision") != "ACCEPTED_FOR_INTERNAL_NON_RPDI14_DIAGNOSTIC_WITH_LIMITATION"
            or set(declaration.get("affected_task_ids", ())) != expected_affected
            or declaration.get("candidate_or_scorer_execution") is not False
            or declaration.get("model_or_harbor_evaluation_calls") is not False):
        raise ValueError("source-access disclosure is missing, changed, or does not match the owner disposition")
    return declaration


def _read_protocol_review_attestation(descriptor: dict[str, Any]) -> bytes | None:
    if "protocol_review_attestation_path" not in descriptor and "protocol_review_attestation_sha256" not in descriptor:
        return None
    path = Path(descriptor["protocol_review_attestation_path"]).expanduser()
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("public protocol review attestation is missing, unsafe, or over 4 KiB")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != descriptor["protocol_review_attestation_sha256"]:
        raise ValueError("public protocol review attestation SHA differs from descriptor")
    return raw


def _read_local_content_review_evidence(descriptor: dict[str, Any]) -> bytes | None:
    """Read exact local-review bytes without treating them as public attestation."""
    path_key = "local_content_review_evidence_path"
    digest_key = "local_content_review_evidence_sha256"
    if path_key not in descriptor and digest_key not in descriptor:
        return None
    if path_key not in descriptor or digest_key not in descriptor:
        raise ValueError("local content review evidence path and SHA must be pinned together")
    from bananloop.local_content_review import local_content_review_sha256

    path = Path(descriptor[path_key]).expanduser()
    if path.is_symlink() or not path.is_file():
        raise ValueError("local content review evidence is missing or unsafe")
    raw = path.read_bytes()
    if local_content_review_sha256(raw) != descriptor[digest_key]:
        raise ValueError("local content review evidence SHA differs from descriptor")
    return raw


def _validate_fixture_runtime_sources(adapter_id: str, fixture: dict[str, Any],
                                     *, expected_task: dict[str, Any] | None = None) -> None:
    """Reject pinned fixtures whose bundled runtime code is stale for this checkout."""
    if adapter_id == "shortest-ci-public-v1":
        if not isinstance(expected_task, dict):
            raise ValueError("shortest-CI fixture validation requires frozen catalogue pins")
        try:
            encoded = fixture["evaluator_bundle_base64"]
            if not isinstance(encoded, str):
                raise ValueError
            bundle = base64.b64decode(encoded, validate=True)
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
                manifest = json.loads(archive.read("are-public-shortest-ci-backend.json"))
            dev_cases = [case for tier in fixture["tiers"]
                         if isinstance(tier, dict) and tier.get("tier") == "dev"
                         for case in tier.get("cases", []) if isinstance(case, dict)]
            if len(dev_cases) != 1:
                raise ValueError
            dev_input = json.loads(base64.b64decode(dev_cases[0]["input_base64"], validate=True))
            expected = {
                "task_id": expected_task.get("task_id"),
                "task_version": expected_task.get("version"),
                "task_sha256": expected_task.get("task_sha256"),
                "public_dev_image": expected_task.get("public_dev_image"),
                "public_dev_image_id": expected_task.get("public_dev_image_id"),
            }
            if (any(not isinstance(value, str) or not value for value in expected.values())
                    or any(manifest.get(key) != value for key, value in expected.items())
                    or dev_input.get("task_id") != expected["task_id"]
                    or dev_input.get("task_version") != expected["task_version"]
                    or dev_input.get("public_dev_image_id") != expected["public_dev_image_id"]
                    or manifest.get("public_dev_panel_count") != 24
                    or manifest.get("replications_per_setting") != 32):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError,
                zipfile.BadZipFile):
            raise ValueError(
                "shortest-CI evaluator fixture task/image pins differ from the frozen catalogue; "
                "rebuild the fixture",
            ) from None
        return
    if adapter_id != "sketched-newton-public-v1":
        return
    from benchmarks.autoresearchexam.sketched_newton_runner import _RUNTIME_FILES

    try:
        encoded = fixture["evaluator_bundle_base64"]
        if not isinstance(encoded, str):
            raise ValueError
        bundle = base64.b64decode(encoded, validate=True)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            for name, source_path in _RUNTIME_FILES.items():
                if archive.read(name) != source_path.read_bytes():
                    raise ValueError
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        raise ValueError(
            "evaluator fixture bundle runtime sources differ from this checkout; rebuild the fixture",
        ) from None


def validate_task_runtime_descriptors(runtime_root: Path, tasks: list[dict[str, Any]]) -> list[str]:
    """Verify per-task source, fixture, overlay, and launch pins without running them."""
    from benchmarks.autoresearchexam.prepare_safe_harbor_task import validate_local_public_dev_overlay

    blockers: list[str] = []
    root_unsafe = runtime_root.is_symlink() or not runtime_root.is_dir()
    for task in tasks:
        task_id = task.get("task_id", "<unknown>")
        path = runtime_root / f"{task_id}.json"
        if root_unsafe or path.is_symlink() or not path.is_file():
            blockers.append(f"{task_id}: task runtime descriptor is missing: {path}")
            continue
        try:
            descriptor = read_json(path)
            _read_protocol_review_attestation(descriptor)
            adapter = task.get("adapter", {})
            if (descriptor.get("schema") != "bananloop-autonomous-v01-task-runtime-v1"
                    or descriptor.get("task_id") != task_id
                    or descriptor.get("adapter_id") != adapter.get("adapter_id")
                    or descriptor.get("candidate_path") != adapter.get("candidate_path")
                    or descriptor.get("task_sha256") != task.get("task_sha256")
                    or descriptor.get("instruction_sha256") != task.get("instruction_sha256")
                    or descriptor.get("public_dev_image_id") != task.get("public_dev_image_id")):
                raise ValueError("descriptor does not match the frozen catalogue pins")
            source = Path(descriptor["source_task_root"]).expanduser()
            fixture = Path(descriptor["fixture_path"]).expanduser()
            overlay = Path(descriptor["overlay_path"]).expanduser()
            for location in (source, fixture, overlay):
                if location.is_symlink():
                    raise ValueError("source, fixture, or overlay path is a symlink")
            instruction_path, task_path = source / "instruction.md", source / "task.toml"
            overlay_task = overlay / "task.toml"
            if (not instruction_path.is_file() or instruction_path.is_symlink()
                    or hashlib.sha256(instruction_path.read_bytes()).hexdigest() != task["instruction_sha256"]
                    or not task_path.is_file() or task_path.is_symlink()
                    or hashlib.sha256(task_path.read_bytes()).hexdigest() != task["task_sha256"]):
                raise ValueError("source task instruction/task.toml SHA differs from catalogue")
            if (not fixture.is_file() or fixture.is_symlink()
                    or hashlib.sha256(fixture.read_bytes()).hexdigest() != descriptor.get("fixture_sha256")):
                raise ValueError("evaluator fixture is missing or its SHA differs from descriptor")
            _validate_fixture_runtime_sources(
                adapter.get("adapter_id", ""), read_json(fixture), expected_task=task,
            )
            local_review = _read_local_content_review_evidence(descriptor)
            if local_review is not None:
                from bananloop.local_content_review import parse_local_content_review

                local_binding = parse_local_content_review(local_review)["binding"]
                if (local_binding.get("task_id") != task_id
                        or local_binding.get("pinned_image_id") != task.get("public_dev_image_id")):
                    raise ValueError("local content review evidence task/image pin differs from catalogue")
            if (not overlay.is_dir() or not overlay_task.is_file() or overlay_task.is_symlink()
                    or hashlib.sha256(overlay_task.read_bytes()).hexdigest()
                    != descriptor.get("overlay_task_sha256")):
                raise ValueError("safe Harbor overlay task.toml is missing or changed")
            validate_local_public_dev_overlay(
                source, overlay, task_id=task_id, public_output_path=adapter["public_output_path"],
            )
            dev_command = descriptor.get("dev_command")
            if (not isinstance(dev_command, list) or not dev_command
                    or any(not isinstance(item, str) or not item for item in dev_command)):
                raise ValueError("task-specific public DEV command is missing")
            _validate_carps_host_proxy_command(task_id, dev_command)
            if adapter.get("adapter_id") not in {
                "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
            }:
                contract_path = Path(descriptor["mcp_contract_path"]).expanduser()
                if (contract_path.is_symlink() or not contract_path.is_file()
                        or hashlib.sha256(contract_path.read_bytes()).hexdigest()
                        != descriptor.get("mcp_contract_file_sha256")):
                    raise ValueError("public MCP contract is missing or its SHA differs")
                contract = read_json(contract_path)
                if contract.get("contract_sha256") != descriptor.get("mcp_contract_sha256"):
                    raise ValueError("public MCP contract content digest differs")
                from benchmarks.autoresearchexam.prepare_autonomous_task_job import require_embedded_mcp_contract
                from benchmarks.autoresearchexam.public_mcp_contract import validate_public_mcp_contract
                validate_public_mcp_contract(
                    contract, task_id=task_id, task_version=task["version"],
                    task_sha256=task["task_sha256"],
                    task_instruction_sha256=task["instruction_sha256"],
                )
                require_embedded_mcp_contract(
                    read_json(fixture)["evaluator_bundle_base64"], contract_path.read_bytes(),
                )
                builder = descriptor.get("config_builder_command")
                if (not isinstance(builder, list) or not builder
                        or any(not isinstance(item, str) or not item for item in builder)):
                    raise ValueError("task-specific Harbor child config builder is missing")
                if not any("{overlay}" in item for item in builder):
                    raise ValueError("task-specific Harbor config builder must consume the arm-scoped overlay")
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            blockers.append(f"{task_id}: invalid task runtime descriptor: {exc}")
    return blockers


def _bind_continuation_image_review(binding: dict[str, Any], approved: Any) -> dict[str, Any]:
    """Preserve a validated review binding without changing the frozen task scope."""
    if not isinstance(approved, dict) or "pair_image_review" not in approved:
        return binding
    from bananloop.v2_campaign_cli import _read_benchmark_binding
    validated = _read_benchmark_binding(
        "BANANLOOP_BENCHMARK_BINDING_V1:"
        + json.dumps(approved, sort_keys=True, separators=(",", ":"))
        + "\nvalidated continuation")
    if {key: value for key, value in validated.items() if key != "pair_image_review"} != binding:
        raise ValueError("review binding changes frozen benchmark scope")
    return validated


def authorize_benchmark_pivot(*, binding: dict[str, Any], pivot: dict[str, Any],
                              arm_deadline_epoch: float, now_epoch: float | None = None) -> bool:
    """Fail closed unless the Core-created child exactly matches this frozen arm."""
    now = time.time() if now_epoch is None else now_epoch
    if not isinstance(binding, dict) or not isinstance(pivot, dict):
        return False
    def within_benchmark_ceiling(value: Any) -> bool:
        # Time Only deliberately inherits no call quota; the immutable arm
        # deadline remains the stopping boundary. Finite caps stay bounded.
        return value is None or (type(value) is int and 0 <= value <= 1000)

    if (pivot.get("status") != "BENCHMARK_AUTO_CHILD_CREATED"
            or pivot.get("benchmark_binding") != binding
            or pivot.get("benchmark_binding_sha256") != canonical_sha(binding)
            or pivot.get("inherited_deadline_epoch") != arm_deadline_epoch
            or now >= arm_deadline_epoch
            or pivot.get("child_candidate_iteration_cap") is not None
            or not within_benchmark_ceiling(pivot.get("child_agent_call_ceiling", 0))
            or not within_benchmark_ceiling(pivot.get("child_evaluator_call_ceiling", 0))
            or pivot.get("changed_paths") != [binding.get("candidate_path")]
            or not pivot.get("child_campaign_id")
            or pivot.get("pivot_authorization") != "FROZEN_BENCHMARK_FULL_AUTO_SCOPE"):
        return False
    return True


def approved_child_deadline(*, arm_deadline_epoch: float,
                            original_grant_deadline_epoch: float | None,
                            now_epoch: float | None = None) -> float:
    """Clamp a Full child's execution to both the arm and its original grant."""
    values = (arm_deadline_epoch,)
    if original_grant_deadline_epoch is not None:
        values += (original_grant_deadline_epoch,)
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) for value in values):
        raise ValueError("approved child deadlines must be finite epochs")
    selected = min(values)
    if selected <= (time.time() if now_epoch is None else now_epoch):
        raise ValueError("approved Optimization child grant is expired")
    return float(selected)


def _series_protocol_approval_matches(authority: Any, approval_digest: str,
                                      requirement: Mapping[str, Any]) -> bool:
    """Require the actual Full pivot approval to implement its admitted arm protocol."""
    try:
        proposal, receipt = authority.approved_protocol(approval_digest)
        protocol = proposal.protocol
        return bool(
            receipt.decision == "APPROVE"
            and receipt.approval_digest == approval_digest
            and receipt.approval_digest == requirement.get("approval_digest")
            and receipt.receipt_digest == requirement.get("receipt_digest")
            and proposal.proposal_digest == requirement.get("proposal_digest")
            and protocol.protocol_id == requirement.get("protocol_id")
            and protocol.version == requirement.get("protocol_version")
            and protocol.content_digest() == requirement.get("protocol_digest")
            and protocol.source_snapshot_id == requirement.get("source_snapshot_id")
            and protocol.evaluator_bundle_sha256 == requirement.get("evaluator_bundle_sha256")
        )
    except Exception:
        return False


def carps_timeout_guidance() -> str:
    from benchmarks.autoresearchexam.public_carps_dev import MIN_PANEL_TIMEOUT_SECONDS

    return (
        " Set timeout_seconds=300 in the CARPS evaluator protocol intent. "
        "One DEV evaluation covers all eight public examples in Docker. "
        f"The panel needs at least {MIN_PANEL_TIMEOUT_SECONDS} seconds of available budget "
        "including container startup and cleanup. The 10-second select() limit applies "
        "per example only. The absolute arm deadline remains unchanged."
    )


def shortest_ci_timeout_guidance() -> str:
    """Keep the deterministic call-time floor separate from the full evaluation budget."""
    return (
        " The frozen shortest-CI DEV aggregate has 24 settings × 32 replications = "
        "768 isolated candidate subprocess calls with a 2-second per-call cap, so its serial "
        "candidate-call ceiling is 1536 seconds before setup, panel generation, and "
        "aggregation. A 600-second evaluator timeout is therefore infeasible. Any "
        "proposed timeout must fit within the remaining shared arm deadline and include "
        "independent evidence for a finite full-evaluator work bound; a timeout above "
        "1536 seconds alone does not establish that bound. Bind the evaluator bundle, "
        "DEV image tag, and image ID to the frozen catalogue. Keep the 24 × 32 panel, "
        "replication count, and 2-second candidate-call cap unchanged; do not use the "
        "validation tier or claim a comparative outcome. If the bound or pins cannot "
        "be verified, the independent protocol review must reject the proposal."
    )


def sketched_newton_timeout_guidance() -> str:
    """Keep the candidate-run cap distinct from evaluator wall time."""
    return (
        " Set evaluator timeout_seconds=120 and repeatability_runs=1 for the single "
        "sketched-Newton DEV evaluation. The adapter applies the task's 90-second "
        "candidate-run cap (min(90, evaluator timeout)) inside that evaluator wall "
        "timeout; these are distinct limits, so keep the protocol wall timeout at 120. "
        "The frozen public "
        "baseline completed in 21.734 seconds on this host. This is the evaluator "
        "wall timeout, while the shared campaign deadline remains authoritative and "
        "clips any remaining evaluator time."
    )


def sketched_newton_hypothesis_guidance() -> str:
    """Provide a measured public-DEV hypothesis lead without claiming a result."""
    return (
        " A separate, temporary public-DEV feasibility prototype (not this campaign, "
        "not a model-authored candidate, and not Champion evidence) scored -0.382543549852931 "
        "against the recorded source baseline -1.0 on one fixed 300,000-step DEV panel. "
        "It used the task's documented record keys g and H, accumulated the final 20% of "
        "the stream online, and tried a half-sandwich covariance estimate. Treat this only "
        "as a falsifiable hypothesis lead: inspect the public instruction and source yourself, "
        "make and explain an independent model-authored candidate edit, and rely only on this "
        "campaign's own frozen DEV evaluator and independent Integration Verifier receipts "
        "for any score or Champion decision. Do not copy the prototype score into campaign "
        "evidence or claim that it proves a general improvement."
    )


def _implementation_gates() -> dict[str, bool]:
    """Check for linked implementation surfaces required before READY is possible."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from benchmarks.autoresearchexam.campaign_binding import require_frozen_optimization_child
    from benchmarks.autoresearchexam.public_grader import PublicAREGrader
    from benchmarks.autonomous_v01.host_evaluator_proxy import HostEvaluatorProxy

    public_grader_parameters = set(inspect.signature(PublicAREGrader).parameters)
    from benchmarks.autonomous_v01 import production_series

    return {
        "codex_direct_backend": callable(globals().get("CodexDirectBackend")),
        "codex_final_artifact_export": callable(
            getattr(globals().get("CodexDirectBackend"), "snapshot_final_artifacts", None)
        ),
        "bananloop_full_backend": callable(globals().get("BananLoopFullBackend")),
        "benchmark_bound_pivot_authorizer": (
            callable(globals().get("BananLoopFullBackend"))
            and callable(globals().get("authorize_benchmark_pivot", None))
        ),
        "inherited_deadline_public_grader": (
            callable(require_frozen_optimization_child)
            and {"deadline_epoch", "max_candidate_iterations"} <= public_grader_parameters
        ),
        "24_arm_result_archiver": callable(globals().get("archive_series_results", None)),
        "signed_production_series_dispatcher": (
            callable(production_series.execute_production_cli)
            and callable(production_series.real_arm_dispatcher)
        ),
        "global_freeze_postrun_scoring_archive_reindex": (
            callable(production_series.run_authorized_series)
            and callable(production_series.verify_archive_index)
            and callable(production_series.public_dev_scorer)
        ),
        "isolated_host_public_dev_evaluator": os.name == "posix" and callable(HostEvaluatorProxy),
    }


def build_manifest(*, catalogue: dict[str, Any], seed: int,
                   model: str, reasoning: str, codex_version: str,
                   full_feature_flags: dict[str, Any],
                   execution_profile_id: str = LEGACY_SERIES_PROFILE_ID) -> dict[str, Any]:
    """Freeze the owner-curated 12 tasks and reproducibly randomize arm order."""
    validate_catalogue(catalogue)
    access_declaration = validate_source_access_declaration()
    tasks_in = catalogue["tasks"]
    task_map = {item.get("task_id"): item for item in tasks_in if isinstance(item, dict)}
    if set(task_map) != set(TASK_IDS):
        raise ValueError("catalogue must contain exactly the 12 owner-curated ARE tasks")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("selection seed must be an integer")
    if not model or not reasoning or not codex_version or not full_feature_flags:
        raise ValueError("model, reasoning, Codex version, and Full flags are required")
    seconds = SERIES_PROFILE_SECONDS.get(execution_profile_id)
    if seconds is None:
        raise ValueError("unsupported series execution profile")
    rng = random.Random(seed)
    tasks = []
    for index, task_id in enumerate(TASK_IDS, start=1):
        task = task_map[task_id]
        adapter = task.get("adapter", {})
        if (not all(task.get(key) for key in ("task_sha256", "instruction_sha256", "dockerfile_sha256"))
                or not adapter.get("adapter_id") or adapter.get("direction") not in {"MAXIMIZE", "MINIMIZE"}):
            raise ValueError(f"task lacks source pins or scorer contract: {task_id}")
        arms = ["bananloop_full", "codex_direct"]
        rng.shuffle(arms)
        tasks.append({"pair_id": f"are-{index:02d}", "task": dict(task),
                      "arm_order": arms,
                      "arms": [{"system": system, "deadline_seconds": seconds,
                                "usage_policy": "OBSERVE_ONLY"}
                               for system in arms]})
    ordered_arm_ids = [
        f"{pair['task']['task_id']}--{arm['system']}"
        for pair in tasks for arm in pair["arms"]
    ]
    # Short series admission reserves complete pairs. Legacy manifests retain
    # their existing 3-arm partition and hash semantics.
    batch_size = 2 if execution_profile_id == BL043_SHORT_PROFILE_ID else 3
    batches = [ordered_arm_ids[offset:offset + batch_size]
               for offset in range(0, len(ordered_arm_ids), batch_size)]
    manifest = {
        "schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "kind": "ARE_PRIMARY_ONLY",
        "seed": seed,
        "catalogue_sha256": catalogue.get("catalogue_sha256"),
        "source_revision": catalogue.get("source_revision"),
        "model": model,
        "reasoning": reasoning,
        "codex_version": codex_version,
        "full_feature_flags": full_feature_flags,
        "seconds_per_arm": seconds,
        "call_limit_policy": "OBSERVE_ONLY",
        "judge_policy": "after_all_24_arms_terminal_and_frozen",
        "integrity_note": (
            "Local are-grader-ctx source snippets for the three new tasks were inspected during offline contract research. "
            "Owner accepted continued use for an internal non-RPDI-14 diagnostic with disclosure; no blind/independent holdout claim is permitted."
        ),
        "operator_private_source_exposure": True,
        "source_access_declaration_sha256": hashlib.sha256(
            SOURCE_ACCESS_DECLARATION.read_bytes()).hexdigest(),
        "source_access_affected_task_ids": sorted(access_declaration["affected_task_ids"]),
        "tasks": tasks,
        "dispatch_plan": {
            "schema": "bananloop-autonomous-v01-24-arm-batch-plan-v1",
            "batch_size": batch_size,
            "batch_count": len(batches),
            "ordered_arm_ids": ordered_arm_ids,
            "batches": [{"batch_index": index, "arm_ids": arms}
                        for index, arms in enumerate(batches, start=1)],
            "unlaunched_status": "NOT_LAUNCHED",
            "scoring_barrier": "after_all_24_terminal_results_and_global_freeze",
        },
        "board_games": "separate_secondary_experiment_requires_separate_approval_and_budget",
    }
    if execution_profile_id != LEGACY_SERIES_PROFILE_ID:
        manifest["execution_profile_id"] = execution_profile_id
    manifest["manifest_sha256"] = canonical_sha(
        {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    )
    return manifest


def offline_preflight(*, catalogue_path: Path = CATALOGUE,
                      codex_auth_status: str | None = None,
                      codex_version: str | None = None,
                      harbor_version: str | None = None,
                      image_inspector: Callable[[str], str | None] | None = None,
                      runtime_root: Path | None = None,
                      execution_profile_id: str = LEGACY_SERIES_PROFILE_ID) -> dict[str, Any]:
    """Check frozen task inputs and local runtime pins without running any agent."""
    catalogue = read_json(catalogue_path)
    deadline_seconds = SERIES_PROFILE_SECONDS.get(execution_profile_id)
    if deadline_seconds is None:
        raise ValueError("unsupported series execution profile")
    try:
        validate_catalogue(catalogue)
    except ValueError as exc:
        return {
            "schema": "bananloop-autonomous-v01-preflight-v1",
            "status": "PREP_BLOCKED",
            "catalogue_sha256": catalogue.get("catalogue_sha256"),
            "catalogue_file_sha256": hashlib.sha256(catalogue_path.read_bytes()).hexdigest(),
            "planned_distinct_tasks": EXPECTED_TASK_COUNT,
            "arms": EXPECTED_TASK_COUNT * 2,
            "arm_deadline_seconds": deadline_seconds,
            "execution_profile_id": execution_profile_id,
            "capacity": host_capacity_report(),
            "call_limit_policy": "OBSERVE_ONLY",
            "blockers": [f"PREP_BLOCKED_CATALOGUE_INTEGRITY: {exc}"],
            "live_models_started": False, "harbor_started": False,
            "ai_judge_started": False,
        }
    tasks = catalogue.get("tasks", [])
    blockers: list[str] = []
    docker_endpoint_override = any(os.environ.get(name) for name in DOCKER_ENDPOINT_ENVIRONMENT)
    if docker_endpoint_override:
        blockers.append("PREP_BLOCKED_DOCKER_ENDPOINT_OVERRIDE: use the default local Docker daemon")
    try:
        access_declaration = validate_source_access_declaration()
        access_declaration_sha256 = hashlib.sha256(SOURCE_ACCESS_DECLARATION.read_bytes()).hexdigest()
    except ValueError as exc:
        access_declaration = None
        access_declaration_sha256 = None
        blockers.append(f"PREP_BLOCKED_SOURCE_ACCESS_DISCLOSURE: {exc}")
    implementation_gates = _implementation_gates()
    for gate, ready in implementation_gates.items():
        if not ready:
            blockers.append(f"PREP_BLOCKED_IMPLEMENTATION: {gate} is not implemented and linked to the series runner")
    ids = [item.get("task_id") for item in tasks if isinstance(item, dict)]
    if set(ids) != set(TASK_IDS) or len(ids) != EXPECTED_TASK_COUNT:
        blockers.append("PREP_BLOCKED_TASK_CATALOGUE: curated 12 task set/pins are incomplete")
    if catalogue.get("source_revision") != "23c0d92e11af1dea821f972b5f0a739060958002":
        blockers.append("PREP_BLOCKED_SOURCE_REVISION: AutoResearchExam source pin changed")
    resolved_runtime_root = runtime_root or Path(os.environ.get(
        "BANANLOOP_AUTONOMOUS_V01_RUNTIME_ROOT",
        "/home/sonik/bananloop-benchmark-env/autonomous-v01-task-runtime-v1",
    ))
    blockers.extend(validate_task_runtime_descriptors(resolved_runtime_root, tasks))
    for item in tasks:
        if not isinstance(item, dict):
            continue
        adapter = item.get("adapter", {})
        if not adapter.get("adapter_id"):
            blockers.append(f"{item.get('task_id')}: task-specific adapter is missing")
        image, image_id = item.get("public_dev_image"), item.get("public_dev_image_id")
        if not image or not image_id:
            blockers.append(f"{item.get('task_id')}: public DEV image has not been content-pinned")
        else:
            observed = (image_inspector(image)
                        if image_inspector is not None and not docker_endpoint_override else None)
            if not isinstance(observed, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", observed):
                blockers.append(f"{item.get('task_id')}: local public DEV image ID could not be verified")
            elif observed != image_id:
                blockers.append(f"{item.get('task_id')}: local public DEV image ID differs from catalogue pin")
    if codex_auth_status != "Logged in using ChatGPT":
        blockers.append("Codex Direct subscription authentication has not been verified")
    if not codex_version:
        blockers.append("Codex CLI version is not frozen")
    if not harbor_version:
        blockers.append("Pinned Harbor executable is unavailable or its version could not be read")
    block_unique = list(dict.fromkeys(blockers))
    blockers = block_unique
    return {
        "schema": "bananloop-autonomous-v01-preflight-v1",
        "status": "PREP_BLOCKED" if blockers else "READY_NON_RPDI_DIAGNOSTIC",
        "catalogue_sha256": catalogue.get("catalogue_sha256"),
        "catalogue_file_sha256": hashlib.sha256(catalogue_path.read_bytes()).hexdigest(),
        "eligible_task_ids": sorted(ids),
        "planned_distinct_tasks": EXPECTED_TASK_COUNT,
        "arms": EXPECTED_TASK_COUNT * 2,
        "arm_deadline_seconds": deadline_seconds,
        "execution_profile_id": execution_profile_id,
        "capacity": host_capacity_report(),
        "implementation_gates": implementation_gates,
        "call_limit_policy": "OBSERVE_ONLY",
        "codex_version": codex_version,
        "codex_auth_status": codex_auth_status,
        "operator_private_source_exposure": {
            "accepted_for_internal_diagnostic": True,
            "affected_task_ids": [
                "act-tensor-sparse-panel-imputation-r2",
                "causalpfn-cate-pehe-ihdp-surfaceb",
                "hicard-latent-encoder",
            ],
            "pristine_blind_or_independent_holdout_claim_allowed": False,
            "disclosure_path": "benchmarks/autonomous_v01/source-access-declaration.json",
            "disclosure_sha256": access_declaration_sha256,
            "disclosure_valid": access_declaration is not None,
        },
        "integrity_note": (
            "Local are-grader-ctx source snippets for the three new tasks were inspected during offline contract research. "
            "Owner accepted continued use for an internal non-RPDI-14 diagnostic with disclosure; no blind/independent holdout claim is permitted."
        ),
        "source_access_declaration_sha256": access_declaration_sha256,
        "source_access_affected_task_ids": (
            sorted(access_declaration["affected_task_ids"]) if access_declaration is not None else []
        ),
        "harbor_binary": str(HARBOR_BINARY),
        "task_runtime_root": str(resolved_runtime_root),
        "harbor_version": harbor_version,
        "blockers": blockers,
        "live_models_started": False,
        "harbor_started": False,
        "ai_judge_started": False,
    }


class UsageLedger:
    """Durable observed usage log; it records, but never caps, provider calls."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS usage_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "arm_id TEXT NOT NULL, source TEXT NOT NULL, event_json TEXT NOT NULL, recorded_at REAL NOT NULL)")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def record(self, arm_id: str, source: str, event: dict[str, Any]) -> int:
        if not arm_id or not source or not isinstance(event, dict):
            raise ValueError("usage event requires arm, source, and object payload")
        payload = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self._connect() as db:
            cursor = db.execute("INSERT INTO usage_events(arm_id,source,event_json,recorded_at) VALUES(?,?,?,?)",
                                (arm_id, source, payload, time.time()))
            return int(cursor.lastrowid)

    def summary(self) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute("SELECT source,event_json FROM usage_events ORDER BY seq").fetchall()
        summary: dict[str, Any] = {"observed_events": len(rows), "model_turns_observed": 0,
                                   "input_tokens": 0, "output_tokens": 0,
                                   "unknown_usage_events": 0, "by_source": {}}
        for source, raw in rows:
            event = json.loads(raw)
            stats = summary["by_source"].setdefault(source, {"events": 0, "model_turns_observed": 0,
                "input_tokens": 0, "output_tokens": 0, "unknown_usage_events": 0})
            stats["events"] += 1
            turns = event.get("model_turns_observed", event.get("model_calls", 1 if event.get("dispatched") else 0))
            if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0:
                stats["model_turns_observed"] += turns
                summary["model_turns_observed"] += turns
            usage = event.get("usage")
            if not isinstance(usage, dict):
                unknown = bool(turns) or event.get("usage_unknown") is True
                stats["unknown_usage_events"] += int(unknown)
                summary["unknown_usage_events"] += int(unknown)
                continue
            unknown_event = event.get("usage_unknown") is True
            for key in ("input_tokens", "output_tokens"):
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    stats[key] += value
                    summary[key] += value
                else:
                    unknown_event = True
            if unknown_event:
                stats["unknown_usage_events"] += 1
                summary["unknown_usage_events"] += 1
        return summary


def _exploration_usage_observation(report: dict[str, Any], dispatched_calls: int
                                  ) -> tuple[dict[str, Any] | None, bool]:
    """Return usage and whether it is unknown, using explicit no-call evidence."""
    usage = report.get("usage")
    if isinstance(usage, dict):
        return usage, False
    if dispatched_calls == 0 and report.get("live_model_called") is False:
        return {"input_tokens": 0, "output_tokens": 0}, False
    return None, True


@dataclass(frozen=True)
class VerifiedCandidate:
    arm_id: str
    source: bytes
    score: float
    verified_at_epoch: float
    evaluator_receipt: dict[str, Any]
    direction: str = "higher"


class CandidateArchive:
    """Immutable source+receipt checkpoints; chooses best verified in-deadline result."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, candidate: VerifiedCandidate, *, deadline_epoch: float) -> dict[str, Any]:
        if candidate.verified_at_epoch > deadline_epoch:
            raise ValueError("candidate verification completed after arm deadline")
        if not isinstance(candidate.score, (int, float)):
            raise ValueError("verified score must be numeric")
        if candidate.direction not in {"higher", "lower"}:
            raise ValueError("direction must be higher or lower")
        source_sha = hashlib.sha256(candidate.source).hexdigest()
        receipt = dict(candidate.evaluator_receipt)
        if receipt.get("candidate_sha256") != source_sha:
            raise ValueError("evaluator receipt does not bind the candidate source bytes")
        checkpoint_id = f"{candidate.arm_id}-{source_sha}"
        directory = self.root / checkpoint_id
        directory.mkdir(mode=0o700)
        (directory / "candidate.bin").write_bytes(candidate.source)
        (directory / "evaluator-receipt.json").write_text(
            json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        manifest = {"arm_id": candidate.arm_id, "candidate_sha256": source_sha,
                    "score": candidate.score, "direction": candidate.direction,
                    "verified_at_epoch": candidate.verified_at_epoch,
                    "evaluator_receipt_sha256": hashlib.sha256(
                        (directory / "evaluator-receipt.json").read_bytes()).hexdigest()}
        (directory / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2)+"\n")
        return manifest

    def best(self, arm_id: str) -> dict[str, Any] | None:
        candidates = []
        for path in self.root.glob(f"{arm_id}-*/manifest.json"):
            item = read_json(path)
            candidate = path.parent / "candidate.bin"
            receipt_path = path.parent / "evaluator-receipt.json"
            if hashlib.sha256(candidate.read_bytes()).hexdigest() != item["candidate_sha256"]:
                raise ValueError(f"candidate bytes changed: {path.parent}")
            if hashlib.sha256(receipt_path.read_bytes()).hexdigest() != item["evaluator_receipt_sha256"]:
                raise ValueError(f"evaluator receipt changed: {path.parent}")
            receipt = read_json(receipt_path)
            if receipt.get("candidate_sha256") != item["candidate_sha256"]:
                raise ValueError(f"evaluator receipt is not bound to candidate: {path.parent}")
            candidates.append(item)
        if not candidates:
            return None
        directions = {item.get("direction") for item in candidates}
        if len(directions) != 1 or next(iter(directions)) not in {"higher", "lower"}:
            raise ValueError("candidate checkpoints have incompatible metric directions")
        return (max if next(iter(directions)) == "higher" else min)(
            candidates, key=lambda item: item["score"])


class ArmBackend(Protocol):
    def run(self, arm_id: str, task: dict[str, Any], arm_root: Path,
            deadline_epoch: float, usage: UsageLedger) -> dict[str, Any]: ...


def _atomic_json(path: Path, value: dict[str, Any], *, replace: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def run_fake_series(tasks: list[dict[str, Any]], root: Path,
                    backend_factory: Callable[[str], ArmBackend] | None = None,
                    *, catalogue_sha256: str | None = None,
                    resume: bool = False) -> dict[str, Any]:
    """Run the frozen 24-arm dry run, optionally substituting an offline backend."""
    if len(tasks) != EXPECTED_TASK_COUNT or {t.get("task_id") for t in tasks} != set(TASK_IDS):
        raise ValueError("offline acceptance run requires exactly 12 distinct tasks")
    if backend_factory is None and os.name != "posix":
        raise ValueError("offline command-arm supervision requires POSIX")
    if resume and backend_factory is not None:
        raise ValueError("resume requires the built-in offline command worker")

    systems = ("bananloop_full", "codex_direct")
    arms = []
    for task in tasks:
        order = task.get("arm_order", systems)
        if not isinstance(order, (tuple, list)) or tuple(order) not in (systems, systems[::-1]):
            raise ValueError("each task must schedule both systems exactly once")
        for system in order:
            arms.append((f"{task['task_id']}--{system}", task, system))

    if resume:
        if root.is_symlink() or not root.is_dir():
            raise ValueError("resume requires an existing nonsymlink dry-run directory")
    else:
        if root.exists() or root.is_symlink():
            raise ValueError("offline fake-series state root must be new")
        root.mkdir(parents=True, mode=0o700)
    manifest = {
        "schema": "bananloop-autonomous-v01-fake-manifest-v1",
        "kind": "OFFLINE_FAKE_ONLY",
        "seconds_per_arm": ARM_SECONDS,
        "task_ids": sorted(TASK_IDS),
        "arm_ids": sorted(arm_id for arm_id, _, _ in arms),
        "arm_order": [arm_id for arm_id, _, _ in arms],
        **({"catalogue_sha256": catalogue_sha256} if catalogue_sha256 is not None else {}),
    }
    manifest["manifest_sha256"] = canonical_sha(manifest)
    if backend_factory is not None:
        return _complete_fake_series(root, arms, manifest, backend_factory, resume=False)

    import fcntl

    lock_path = root / ".dry-run.lock"
    if lock_path.is_symlink():
        raise ValueError("dry-run lock must be a nonsymlink file")
    with lock_path.open("rb" if resume else "xb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("dry-run directory is already locked by another launcher") from exc
        return _complete_fake_series(root, arms, manifest, backend_factory, resume=resume)


def _complete_fake_series(root: Path, arms: list[tuple[str, dict[str, Any], str]],
                          manifest: dict[str, Any],
                          backend_factory: Callable[[str], ArmBackend] | None,
                          *, resume: bool) -> dict[str, Any]:
    manifest_path = root / "experiment-manifest.json"
    archive = root / "final-archive"
    if resume:
        if read_json(manifest_path) != manifest:
            raise ValueError("existing dry-run manifest differs from the requested inputs")
        if archive.exists() or archive.is_symlink():
            raise ValueError("dry-run series is already archived")
    else:
        _atomic_json(manifest_path, manifest)

    usage = UsageLedger(root / "observed-usage.sqlite3")
    runs = []
    for arm_id, task, system in arms:
        arm_root = root / arm_id
        result_path = arm_root / "result.json"
        identity = {"arm_id": arm_id, "task_id": task["task_id"], "system": system}
        if resume and (arm_root.exists() or arm_root.is_symlink()):
            if arm_root.is_symlink() or not arm_root.is_dir():
                raise ValueError(f"unsafe existing dry-run arm: {arm_id}")
            if result_path.exists() or result_path.is_symlink():
                record = read_json(result_path)
                if (any(record.get(key) != value for key, value in identity.items())
                        or not isinstance(record.get("result"), dict)
                        or not isinstance(record["result"].get("status"), str)):
                    raise ValueError(f"invalid saved dry-run result: {arm_id}")
            else:
                start_path = arm_root / "started.json"
                started = read_json(start_path) if start_path.exists() or start_path.is_symlink() else {}
                if started and any(started.get(key) != value for key, value in identity.items()):
                    raise ValueError(f"invalid saved dry-run start: {arm_id}")
                record = {
                    **identity, "deadline_epoch": started.get("deadline_epoch"),
                    "result": {"status": "INTERRUPTED_UNKNOWN", "usage_unknown": True,
                               "final_artifact": {"status": "UNKNOWN", "files": []}},
                }
                _atomic_json(result_path, record)
        else:
            arm_root.mkdir(mode=0o700)
            deadline = ArmDeadline.start()
            if backend_factory is None:
                _atomic_json(arm_root / "started.json", {**identity, "deadline_epoch": deadline.epoch})
            try:
                if backend_factory is None:
                    result = _run_offline_command_arm(arm_id, task, arm_root, deadline)
                else:
                    result = backend_factory(system).run(arm_id, task, arm_root, deadline.epoch, usage)
            except Exception as exc:
                result = {"status": "BACKEND_EXCEPTION",
                          "failure_type": type(exc).__name__,
                          "detail": str(exc)[:300]}
            record = {**identity, "deadline_epoch": deadline.epoch, "result": result}
            _atomic_json(result_path, record)
        runs.append(record)
    arm_statuses = [record["result"].get("status") for record in runs]
    clean_success = all(status in {"COMPLETED", "FAKE_COMPLETE"} for status in arm_statuses)
    report = {"status": ("OFFLINE_FAKE_COMPLETE" if clean_success else
                         "OFFLINE_FAKE_COMPLETED_WITH_NON_SUCCESS_ARMS"), "runs": runs,
              "usage": usage.summary(), "model_calls": 0,
              "harbor_evaluations": 0, "ai_judge_calls": 0}
    _atomic_json(root / "summary.json", report)
    with tempfile.TemporaryDirectory(prefix=".dry-archive-", dir=root) as staging:
        staged_archive = Path(staging) / "archive"
        archive_series_results(manifest=manifest, run_records=runs, result_root=root,
                               archive_root=staged_archive, usage_summary=report["usage"])
        staged_archive.rename(archive)
    return report


def _run_offline_command_arm(arm_id: str, task: dict[str, Any], arm_root: Path,
                             deadline: ArmDeadline) -> dict[str, Any]:
    """Exercise the real watchdog and artifact recovery with a synthetic worker."""
    workspace_root = arm_root.parent / ".workspaces"
    if workspace_root.is_symlink():
        raise ValueError("dry-run workspace root is a symlink")
    repo = workspace_root / arm_id
    candidate_path = task["adapter"]["candidate_path"]
    output = Path(candidate_path)
    if not output.parts or output.is_absolute() or ".." in output.parts or "\\" in candidate_path:
        raise ValueError("dry-run candidate path must stay inside its workspace")
    repo.mkdir(parents=True, mode=0o700)
    command = [
        sys.executable, "-I", "-S", "-c",
        "from pathlib import Path; import sys; path = Path(sys.argv[1]); "
        "path.parent.mkdir(parents=True, exist_ok=True); "
        "path.write_text(sys.argv[2], encoding='utf-8')",
        str(output), f"# Offline fake worker output for {arm_id}\n",
    ]
    status = run_arm_command(command, cwd=repo, arm_root=arm_root, deadline=deadline)
    artifact = CodexDirectBackend.snapshot_final_artifacts(task=task, repo=repo, arm_root=arm_root)
    return {**status, "final_artifact": artifact}


def archive_series_results(*, manifest: dict[str, Any], run_records: list[dict[str, Any]],
                           result_root: Path, archive_root: Path,
                           usage_summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """Freeze all terminal arm records and artifacts into a hash-indexed archive.

    This function is intentionally agnostic to model/evaluator execution. It
    refuses incomplete or duplicate series so a partial archive cannot be
    mistaken for a complete 24-arm result.
    """
    if archive_root.exists() or archive_root.is_symlink():
        raise ValueError("series archive root must be new")
    if not isinstance(manifest, dict) or not isinstance(run_records, list):
        raise ValueError("series archive requires manifest and run records")
    digest = manifest.get("manifest_sha256")
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    if not isinstance(digest, str) or digest != canonical_sha(body):
        raise ValueError("series manifest digest does not match its contents")
    task_entries = manifest.get("tasks", ())
    if task_entries and all(isinstance(item, dict) for item in task_entries):
        expected_pairs: dict[str, set[str]] = {}
        for entry in task_entries:
            task = entry.get("task", {})
            task_id = task.get("task_id") if isinstance(task, dict) else None
            arms = entry.get("arms", ())
            if not isinstance(task_id, str) or not isinstance(arms, list):
                raise ValueError("series manifest task/arm records are malformed")
            expected_pairs[task_id] = {arm.get("system") for arm in arms if isinstance(arm, dict)}
        expected_task_ids = set(expected_pairs)
        expected = {f"{task_id}--{system}" for task_id, systems in expected_pairs.items()
                    for system in systems}
    else:
        expected_task_ids = set(manifest.get("task_ids", ()))
        expected = set(manifest.get("arm_ids", ()))
        expected_pairs = {task_id: {"bananloop_full", "codex_direct"}
                          for task_id in expected_task_ids}
    observed = [record.get("arm_id") for record in run_records if isinstance(record, dict)]
    observed_pairs: dict[str, set[str]] = {}
    for record in run_records:
        if not isinstance(record, dict):
            continue
        task_id, system = record.get("task_id"), record.get("system")
        if not isinstance(task_id, str) or system not in {"bananloop_full", "codex_direct"}:
            raise ValueError("every series arm must identify its task and system")
        observed_pairs.setdefault(task_id, set()).add(system)
    if (len(expected) != EXPECTED_TASK_COUNT * 2 or len(observed) != EXPECTED_TASK_COUNT * 2
            or set(observed) != expected or len(set(observed)) != len(observed)
            or expected_task_ids != set(TASK_IDS) or expected_pairs != {
                task_id: {"bananloop_full", "codex_direct"} for task_id in TASK_IDS}
            or observed_pairs != expected_pairs):
        raise ValueError("series archive requires exactly the 24 unique manifest arms")
    if any(not isinstance(record.get("result"), dict)
           or not isinstance(record["result"].get("status"), str)
           for record in run_records):
        raise ValueError("every archived arm must have a terminal result status")
    if result_root.is_symlink() or not result_root.is_dir():
        raise ValueError("result root must be a regular directory")
    secret_pattern = re.compile(
        rb"(?:sk-[A-Za-z0-9]{32,}|gh[pousr]_[A-Za-z0-9]{30,}|"
        rb"(?i:OPENAI_API_KEY|AZURE_OPENAI_API_KEY|ANTHROPIC_API_KEY)\s*[:=]\s*\S+|"
        rb"(?i:authorization\s*:\s*bearer\s+)\S+)"
    )
    archive_root.mkdir(parents=True, mode=0o700)
    try:
        for record in run_records:
            arm_id = record["arm_id"]
            source = result_root / arm_id
            target = archive_root / arm_id
            if source.is_symlink() or not source.is_dir():
                raise ValueError(f"arm artifact root missing or unsafe: {arm_id}")
            target.mkdir(mode=0o700)
            for path in source.rglob("*"):
                relative = path.relative_to(source)
                if path.is_symlink():
                    raise ValueError(f"symlink found in arm artifacts: {arm_id}/{relative}")
                if not path.is_file():
                    continue
                if any(part == ".git" or part.lower().startswith((".env", "secret", "credential"))
                       for part in relative.parts):
                    raise ValueError(f"sensitive artifact path refused: {arm_id}/{relative}")
                content = path.read_bytes()
                if secret_pattern.search(content):
                    raise ValueError(f"credential-like content refused from archive: {arm_id}/{relative}")
                output = target / relative
                output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with output.open("xb") as stream:
                    stream.write(content)
                os.chmod(output, 0o600)
        _atomic_json(archive_root / "experiment-manifest.json", manifest)
        summary = {
            "status": "ARCHIVED_24_ARMS",
            "arm_count": len(run_records),
            "task_count": EXPECTED_TASK_COUNT,
            "results": sorted(run_records, key=lambda item: item["arm_id"]),
            "model_turns_observed_total": sum(
                int(item["result"].get("model_turns_observed", 0) or 0)
                for item in run_records
            ),
            "ai_judge_calls": 0,
        }
        if usage_summary is not None:
            summary["usage"] = usage_summary
        _atomic_json(archive_root / "summary.json", summary)
        files = sorted(path for path in archive_root.rglob("*") if path.is_file())
        index = {
            "schema": "bananloop-autonomous-v01-archive-index-v1",
            "manifest_sha256": digest,
            "files": [{"path": path.relative_to(archive_root).as_posix(),
                       "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                       "size_bytes": path.stat().st_size}
                      for path in files],
        }
        _atomic_json(archive_root / "SHA256SUMS.json", index)
        return index
    except Exception:
        shutil.rmtree(archive_root, ignore_errors=True)
        raise


def parse_codex_jsonl_usage(path: Path) -> dict[str, Any]:
    """Summarize observed Codex JSONL turn and token events; malformed tail is unknown."""
    turns = 0
    started_turns = 0
    input_tokens = output_tokens = 0
    unknown = False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            unknown = True
            continue
        if not isinstance(event, dict):
            unknown = True
            continue
        event_type = event.get("type")
        if event_type == "turn.started":
            started_turns += 1
        elif event_type == "turn.failed":
            # A failed/incomplete provider turn may have incurred usage even
            # when Codex emitted no terminal token-usage receipt.
            unknown = True
        elif event_type == "error":
            # Codex can emit transport reconnect notices while streaming a
            # turn that later completes with a usage receipt. An unmatched
            # turn.started below catches an actually incomplete turn; a
            # generic error before any turn remains conservatively unknown.
            if started_turns == 0:
                unknown = True
        elif event_type == "turn.completed":
            turns += 1
            usage = event.get("usage") or event.get("token_usage")
            if isinstance(usage, dict):
                for key, target in (("input_tokens", "input"), ("output_tokens", "output")):
                    value = usage.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        if target == "input":
                            input_tokens += value
                        else:
                            output_tokens += value
                    else:
                        unknown = True
            else:
                unknown = True
    if started_turns > turns:
        unknown = True
    return {"model_turns_observed": turns, "usage": None if unknown else {
        "input_tokens": input_tokens, "output_tokens": output_tokens},
        "usage_unknown": unknown}


class CodexDirectBackend:
    """Persistent iterative Codex subscription run with a wall-clock stop."""

    def __init__(self, *, codex_binary: str, model: str, reasoning: str,
                 task_instruction: Path, dev_command: list[str],
                 initial_repo: Path, base_sha: str,
                 runtime_root: Path | None = None,
                 host_evaluator_scorer: Callable[[bytes, int], Mapping[str, Any]] | None = None,
                 host_evaluator_binding: Mapping[str, str] | None = None,
                 workspace_root: Path | None = None, final_as_is: bool = False):
        self.final_as_is = final_as_is
        self.codex_binary = codex_binary
        self.model = model
        self.reasoning = reasoning
        self.task_instruction = task_instruction
        self.dev_command = dev_command
        self.initial_repo = initial_repo
        self.base_sha = base_sha
        self.runtime_root = runtime_root.expanduser().resolve(strict=True) if runtime_root else None
        self.host_evaluator_scorer = host_evaluator_scorer
        self.host_evaluator_binding = dict(host_evaluator_binding or {})
        self.workspace_root = Path(workspace_root) if workspace_root is not None else None

    def run(self, arm_id: str, task: dict[str, Any], arm_root: Path,
            deadline_epoch: float, usage: UsageLedger) -> dict[str, Any]:
        inherited = inherited_arm_deadline(deadline_epoch)
        deadline_monotonic = (inherited.monotonic if inherited is not None else
                              time.monotonic() + max(0.0, deadline_epoch - time.time()))
        remaining = lambda: deadline_monotonic - time.monotonic()
        # Keep mutable worktrees beside, not inside, the immutable result root:
        # archive_series_results intentionally refuses .git metadata. Only the
        # final task artifacts and logs belong in the arm archive.
        workspace_root = self.workspace_root or arm_root.parent / ".workspaces"
        repo = workspace_root / arm_id

        def terminal(status: str, *, model_turns_observed: int = 0,
                     **extra: Any) -> dict[str, Any]:
            # Every terminal path, including failures before Codex starts, must
            # archive the as-is deliverable state so the series has no silent gaps.
            artifact = self.snapshot_final_artifacts(task=task, repo=repo, arm_root=arm_root)
            return {"status": status, "model_turns_observed": model_turns_observed,
                    "final_artifact": artifact, **extra}

        carps_requires_proxy = task.get("task_id") == CARPS_TASK_ID
        if carps_requires_proxy and (
                self.runtime_root is None
                or not _carps_uses_required_host_proxy(self.dev_command)):
            return terminal("FAILED_REQUIRED_HOST_EVALUATOR_PROXY_COMMAND")

        if workspace_root.is_symlink():
            return terminal("FAILED_UNSAFE_WORKSPACE_ROOT")
        workspace_root.mkdir(mode=0o700, exist_ok=True)
        if repo.exists() or repo.is_symlink():
            return terminal("FAILED_WORKSPACE_ALREADY_EXISTS")

        if remaining() <= 0:
            return terminal("TIMED_OUT_BEFORE_CLONE")
        try:
            clone = subprocess.run(["git", "clone", "--no-hardlinks", "--quiet",
                                    str(self.initial_repo), str(repo)],
                                   capture_output=True, timeout=min(90, remaining()))
        except subprocess.TimeoutExpired:
            return terminal("TIMED_OUT_DURING_CLONE")
        if clone.returncode != 0:
            return terminal("FAILED_TO_CLONE_INITIAL_REPOSITORY")
        if remaining() <= 0:
            return terminal("TIMED_OUT_BEFORE_CHECKOUT")
        try:
            checkout = subprocess.run(["git", "-C", str(repo), "checkout", "--detach", self.base_sha],
                                      capture_output=True, timeout=min(30, remaining()))
        except subprocess.TimeoutExpired:
            return terminal("TIMED_OUT_DURING_CHECKOUT")
        if checkout.returncode != 0:
            return terminal("FAILED_TO_PIN_INITIAL_REVISION")
        instruction_path = self.task_instruction
        dev_command = self.dev_command
        if self.runtime_root is not None:
            descriptor_path = self.runtime_root / f"{task['task_id']}.json"
            if descriptor_path.is_symlink() or not descriptor_path.is_file():
                return terminal("FAILED_TASK_RUNTIME_DESCRIPTOR")
            try:
                descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
                source_root = Path(descriptor["source_task_root"]).expanduser()
                instruction_path = source_root / "instruction.md"
                pinned = (descriptor.get("schema") == "bananloop-autonomous-v01-task-runtime-v1"
                          and descriptor.get("task_id") == task["task_id"]
                          and descriptor.get("task_sha256") == task.get("task_sha256")
                          and descriptor.get("instruction_sha256") == task.get("instruction_sha256"))
                if not pinned:
                    return terminal("FAILED_TASK_RUNTIME_PIN")
                configured_dev = descriptor.get("dev_command")
                if configured_dev is not None:
                    if (not isinstance(configured_dev, list) or not configured_dev
                            or any(not isinstance(item, str) or not item for item in configured_dev)):
                        return terminal("FAILED_DEV_COMMAND_PIN")
                    dev_command = configured_dev
                if carps_requires_proxy and not _carps_uses_required_host_proxy(dev_command):
                    return terminal("FAILED_REQUIRED_HOST_EVALUATOR_PROXY_COMMAND")
            except (OSError, ValueError, KeyError, TypeError):
                return terminal("FAILED_TASK_RUNTIME_DESCRIPTOR")
        try:
            if (instruction_path.is_symlink() or not instruction_path.is_file()
                    or (task.get("instruction_sha256") and hashlib.sha256(
                        instruction_path.read_bytes()).hexdigest() != task["instruction_sha256"])):
                return terminal("FAILED_TASK_INSTRUCTION_PIN")
            instruction = instruction_path.read_text(encoding="utf-8")
        except OSError:
            return terminal("FAILED_TASK_INSTRUCTION_PIN")
        (repo / "TASK-INSTRUCTION.md").write_text(instruction, encoding="utf-8")
        task_advisory = ""
        if task.get("task_id") == "carps-star-discrepancy-subset-select":
            task_advisory = (
                "\n\nHard runtime requirement for this task: select(points, k, seed, "
                "time_budget_s) receives time_budget_s=10.0 and must return a valid "
                "k-index subset within that budget on every cloud. Check the deadline "
                "before and during iterative work; use bounded loops and keep the best "
                "valid subset so you can stop optimization and return before expiry. "
                "The process is killed at time_budget_s + 5 seconds from process start, "
                "including interpreter startup and imports; do not rely on that kill "
                "allowance as extra optimization time.\n"
            )
        adapter = task.get("adapter", {})
        candidate = adapter.get("candidate_path") if isinstance(adapter, dict) else None
        output_mapping = ""
        if candidate:
            public_path = adapter.get("public_output_path", "/app/output")
            output_mapping = (
                f"\n\nWorkspace output mapping: {public_path} is the evaluator-side path. "
                f"In this repository edit `{candidate}` and keep any required helper files beside it. "
                "Do not create or write /app/output on this host. The harness captures the "
                "repository candidate directory. Run the pinned DEV command on your implementation "
                "before finishing, even if the evaluator-side directory is absent.\n"
            )
        prompt = (
            "You are the Codex Direct arm in a preregistered AutoResearchExam study. "
            "Work only in this repository. Iteratively inspect the task, implement and improve "
            "the required candidate, run the pinned public DEV evaluator, read its numeric feedback, "
            "Create a valid simple candidate and request its first DEV evaluation immediately, "
            "before extended investigation or optimization. The eight-cloud evaluator can need "
            "275 seconds and cannot start when less time remains. Preserve time for that first "
            "evaluation within the arm deadline, then improve the graded candidate if time permits. "
            "and continue improving while useful until the absolute task deadline. "
            "Never access private grader or hidden data, and do not "
            "use arbitrary external services. Use required Orca ChatGPT consultation only as "
            "permitted by project instructions, without private or hidden benchmark material. Use "
            "only the pinned public DEV command through the host evaluator proxy for scoring; do "
            "run the command exactly as printed. Do not replace its `python` executable with an "
            "absolute interpreter path or invoke public_dev_cli through another executable: PATH "
            "routes the printed command through the trusted proxy, while alternate invocations "
            "run outside it and cannot produce evaluator receipts. "
            "Do not compare against another arm. If project instructions require an Orca ChatGPT consultation but its "
            "browser is unavailable, report the exact error and continue the benchmark work when "
            "the task and pinned DEV command remain available; consultation failure alone does not "
            "block this arm. Never send hidden benchmark material to chat. Do not claim a DEV score "
            "unless the host evaluator produced a feedback receipt. If the evaluator reports "
            "BUDGET_EXHAUSTED, stop editing and make no further evaluation requests; finish the "
            "arm normally so the harness can retain the last graded candidate. Task:\n\n"
            + instruction + output_mapping + "\n\nPinned DEV command: "
            + shlex.join(dev_command) + task_advisory
            + f"\nReasoning setting: {self.reasoning}."
        )
        if self.final_as_is:
            prompt = prompt.replace("so the harness can retain the last graded candidate",
                                    "and leave the final file as-is for separate final scoring", 1)
            if task["task_id"] != CARPS_TASK_ID:
                prompt = prompt.replace("The eight-cloud evaluator can need 275 seconds and cannot "
                                        "start when less time remains. ", "", 1)
            prompt += f'\nPublic dev_score objective: {adapter["direction"]} {adapter["metric_field"]}.'
        log = arm_root / "codex-events.jsonl"
        stderr = arm_root / "codex-stderr.log"
        env = {k: v for k, v in os.environ.items() if k not in {"OPENAI_API_KEY", "AZURE_OPENAI_API_KEY"}}
        host_evaluator = None
        proxy_command = _carps_uses_required_host_proxy(dev_command)
        if carps_requires_proxy and (self.runtime_root is None or not proxy_command):
            return terminal("FAILED_REQUIRED_HOST_EVALUATOR_PROXY_COMMAND")
        if self.runtime_root is not None and proxy_command:
            try:
                from .host_evaluator_proxy import HostEvaluatorProxy

                host_evaluator = HostEvaluatorProxy(
                    task=task, repo=repo, arm_root=arm_root, runtime=descriptor,
                    deadline=ArmDeadline(deadline_epoch, deadline_monotonic),
                    arm_id=arm_id,
                    score_callback=self.host_evaluator_scorer,
                    binding=self.host_evaluator_binding,
                )
                wrapper_dir = host_evaluator.start()
                env["PATH"] = str(wrapper_dir) + os.pathsep + env.get("PATH", "")
                # The evaluator is a trusted host process. Do not let model
                # tools select a different Docker endpoint through inherited
                # environment variables or bypass the pinned local daemon.
                for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"):
                    env.pop(key, None)
            except BaseException:
                if host_evaluator is not None:
                    host_evaluator.close()
                return terminal("FAILED_TO_START_HOST_EVALUATOR_PROXY")
        if remaining() <= 0:
            if host_evaluator is not None:
                host_evaluator.close()
            return terminal("TIMED_OUT_BEFORE_START")
        # Current Codex CLI makes --approve-for-me select its workspace-write
        # sandbox and rejects an explicit --sandbox when both are supplied.
        command = [self.codex_binary, "exec", "--json", "--approve-for-me",
                   "--model", self.model, "-c", f"model_reasoning_effort={self.reasoning}",
                   "-C", str(repo), "--output-last-message",
                   str(arm_root / "codex-last-message.txt"), "-"]
        if host_evaluator is not None:
            # The model may create requests but cannot forge host responses.
            command[-1:-1] = ["--add-dir", str(host_evaluator.requests)]
        output_limited = threading.Event()
        log_limits = {
            "stdout_limit_bytes": CODEX_STDOUT_LOG_MAX_BYTES,
            "stderr_limit_bytes": CODEX_STDERR_LOG_MAX_BYTES,
            "stdout_truncated": False,
            "stderr_truncated": False,
            "stdout_bytes_written": 0,
            "stderr_bytes_written": 0,
        }
        try:
            process = subprocess.Popen(
                command, cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=env,
                start_new_session=(os.name != "nt" and inherited is None),
            )
        except OSError:
            proxy_summary = host_evaluator.close() if host_evaluator is not None else None
            return terminal("FAILED_TO_START", host_evaluator=proxy_summary)
        assert process.stdout is not None and process.stderr is not None and process.stdin is not None
        stdout_thread = threading.Thread(
            target=_drain_capped_process_stream,
            args=(process.stdout, log, CODEX_STDOUT_LOG_MAX_BYTES, output_limited,
                  log_limits, "stdout"),
            daemon=True,
        )
        stderr_result: dict[str, Any] = {}
        stderr_thread = threading.Thread(
            target=_drain_capped_process_stream,
            args=(process.stderr, stderr, CODEX_STDERR_LOG_MAX_BYTES, output_limited,
                  stderr_result, "stderr"),
            daemon=True,
        )

        def send_prompt() -> None:
            try:
                process.stdin.write(prompt.encode("utf-8"))
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        stdout_thread.start()
        stderr_thread.start()
        input_thread = threading.Thread(target=send_prompt, daemon=True)
        input_thread.start()
        status: str | None = None
        stop_proven = True
        output_limit_stop_checked = False
        while process.poll() is None:
            if output_limited.is_set():
                output_limit_stop_checked = True
                if os.name == "nt" or inherited is not None:
                    stop_proven = False
                else:
                    stop_proven = _terminate_arm_process(
                        process, own_group=True, graceful=False,
                    )
                status = "FAILED_OUTPUT_LIMIT" if stop_proven else "INTERRUPTED_UNKNOWN"
                break
            available = remaining()
            if available <= 0:
                stop_proven = _terminate_arm_process(
                    process, own_group=inherited is None,
                )
                status = "TIMED_OUT" if stop_proven else "INTERRUPTED_UNKNOWN"
                break
            time.sleep(min(0.02, available))
        if process.poll() is None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                stop_proven = _terminate_arm_process(
                    process, own_group=(os.name != "nt" and inherited is None), graceful=False,
                ) and stop_proven
        input_thread.join(timeout=1)
        stdout_thread.join(timeout=1)
        stderr_thread.join(timeout=1)
        if stdout_thread.is_alive() or stderr_thread.is_alive():
            # A descendant retaining either pipe is still active; try to reap
            # the isolated group and refuse a terminal result if quiescence is
            # not proved (or if Windows/inherited supervision cannot prove it).
            if os.name == "nt" or inherited is not None:
                stop_proven = False
            else:
                stop_proven = _terminate_arm_process(
                    process, own_group=True, graceful=False,
                ) and stop_proven
            stdout_thread.join(timeout=1)
            stderr_thread.join(timeout=1)
            if stdout_thread.is_alive() or stderr_thread.is_alive():
                stop_proven = False
        log_limits["stderr_bytes_written"] = stderr_result.get("stderr_bytes_written", 0)
        log_limits["stderr_truncated"] = bool(stderr_result.get("stderr_truncated", False))
        log_limits["output_truncated"] = output_limited.is_set()
        if output_limited.is_set() and not output_limit_stop_checked:
            if os.name == "nt" or inherited is not None:
                stop_proven = False
            else:
                stop_proven = _terminate_arm_process(
                    process, own_group=True, graceful=False,
                ) and stop_proven
        if status is None:
            status = "COMPLETED" if process.returncode == 0 else "FAILED"
        if log_limits["output_truncated"]:
            observed = parse_codex_jsonl_usage(log)
            observed["usage"] = None
            observed["usage_unknown"] = True
            if not stop_proven:
                status = "INTERRUPTED_UNKNOWN"
            elif status not in {"TIMED_OUT", "INTERRUPTED_UNKNOWN"}:
                status = "FAILED_OUTPUT_LIMIT"
        else:
            observed = parse_codex_jsonl_usage(log)
        usage.record(arm_id, "codex_direct", observed)
        host_evaluator_summary = host_evaluator.close() if host_evaluator is not None else None
        if (host_evaluator_summary is not None
                and host_evaluator_summary.get("status") == "UNKNOWN"):
            status = "INTERRUPTED_UNKNOWN"
        elif (host_evaluator_summary is not None
              and host_evaluator_summary.get("status") == "FAILED"
              and host_evaluator_summary.get("failure_code") == "PUBLIC_DEV_CANDIDATE_TIMEOUT"):
            status = "FAILED_PUBLIC_DEV_CANDIDATE_TIMEOUT"
        if host_evaluator_summary is None:
            public_dev_evaluation_status = "NOT_CONFIGURED"
        elif host_evaluator_summary.get("status") != "CLEAN":
            public_dev_evaluation_status = (
                "FAILED" if (host_evaluator_summary.get("status") == "FAILED"
                             and host_evaluator_summary.get("failure_code")
                             == "PUBLIC_DEV_CANDIDATE_TIMEOUT") else "UNKNOWN"
            )
        elif host_evaluator_summary.get("evaluation_count") == 0:
            public_dev_evaluation_status = "NOT_EVALUATED"
        else:
            public_dev_evaluation_status = "EVALUATED"
        if (not self.final_as_is and host_evaluator_summary is not None
                and host_evaluator_summary.get("status") == "CLEAN"
                and host_evaluator_summary.get("budget_exhausted") is True
                and isinstance(host_evaluator_summary.get("last_graded_candidate_path"), str)
                and isinstance(host_evaluator_summary.get("last_graded_candidate_sha256"), str)):
            try:
                graded_path = Path(host_evaluator_summary["last_graded_candidate_path"])
                graded_bytes = graded_path.read_bytes()
                expected_sha = host_evaluator_summary["last_graded_candidate_sha256"]
                candidate_path = repo / str(task["adapter"]["candidate_path"])
                if (graded_path.is_symlink() or hashlib.sha256(graded_bytes).hexdigest() != expected_sha
                        or candidate_path.is_symlink() or not candidate_path.is_file()):
                    raise OSError("last graded candidate binding is invalid")
                temporary = candidate_path.with_name(candidate_path.name + ".graded-restore")
                if temporary.exists() or temporary.is_symlink():
                    raise OSError("graded candidate restore path already exists")
                fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(graded_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, candidate_path)
            except (OSError, KeyError, TypeError):
                status = "INTERRUPTED_UNKNOWN"
                public_dev_evaluation_status = "UNKNOWN"
        final_artifact = self.snapshot_final_artifacts(task=task, repo=repo, arm_root=arm_root)
        return {"status":status, "returncode":process.returncode,
                "model_turns_observed":observed["model_turns_observed"],
                "usage":observed["usage"],
                "usage_unknown":observed["usage_unknown"],
                # Process completion and artifact capture are not evidence of
                # public DEV scoring; expose evaluator state explicitly.
                "public_dev_evaluation_status": public_dev_evaluation_status,
                "repo":str(repo), "codex_events":str(log), "codex_stderr":str(stderr),
                **({"host_evaluator": host_evaluator_summary}
                   if host_evaluator_summary is not None else {}),
                "codex_log_limits": log_limits,
                "final_artifact":final_artifact}

    @staticmethod
    def snapshot_final_artifacts(*, task: dict[str, Any], repo: Path,
                                 arm_root: Path) -> dict[str, Any]:
        """Copy the task output directory as-is, preserving missing/invalid status."""
        adapter = task.get("adapter", {})
        relative_entry = adapter.get("candidate_path") if isinstance(adapter, dict) else None
        if not isinstance(relative_entry, str) or not relative_entry or "\\" in relative_entry:
            return {"status": "INVALID_TASK_OUTPUT_PATH", "files": []}
        entry = Path(relative_entry)
        if entry.is_absolute() or any(part in {"", ".", ".."} for part in entry.parts):
            return {"status": "INVALID_TASK_OUTPUT_PATH", "files": []}
        repo_real = repo.resolve()
        output_dir = repo.joinpath(*entry.parts[:-1])
        if output_dir.is_symlink() or not output_dir.resolve(strict=False).is_relative_to(repo_real):
            return {"status": "INVALID_TASK_OUTPUT_PATH", "files": []}
        target = arm_root / "final-artifacts"
        if target.exists() or target.is_symlink():
            return {"status": "ARTIFACT_SNAPSHOT_ALREADY_EXISTS", "files": []}
        target.mkdir(mode=0o700)
        entry_exists = False
        files: list[dict[str, Any]] = []
        source_files, violations = inventory_output_files(output_dir)
        total_bytes = 0
        for path, relative_path in source_files:
            rel = Path(relative_path)
            try:
                metadata = path.stat(follow_symlinks=False)
            except OSError:
                violations.append(f"unreadable:{rel.as_posix()}")
                continue
            if not _is_regular_single_link_file(metadata):
                violations.append(f"nonregular_or_hardlinked:{rel.as_posix()}")
                continue
            if metadata.st_size > 64_000_000 or total_bytes + metadata.st_size > 128_000_000:
                violations.append(f"oversized:{rel.as_posix()}")
                continue
            try:
                content = path.read_bytes()
            except OSError:
                violations.append(f"unreadable:{rel.as_posix()}")
                continue
            out = target / rel
            out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with out.open("xb") as stream:
                stream.write(content)
            os.chmod(out, 0o400)
            files.append({"path": rel.as_posix(), "sha256": hashlib.sha256(content).hexdigest(),
                          "size_bytes": len(content)})
            total_bytes += len(content)
            if rel.as_posix() == entry.name:
                entry_exists = True
        status = "CAPTURED" if entry_exists and not violations else (
            "PARTIAL_INVALID" if files or violations else "MISSING_OUTPUT"
        )
        return {"status": status, "entrypoint": relative_entry,
                "entrypoint_sha256": next((item["sha256"] for item in files
                                           if item["path"] == entry.name), None),
                "files": files, "violations": violations, "total_bytes": total_bytes}


def _verified_champion_from_state(child_root: Path, child_id: str,
                                  *, diagnostics: dict[str, Any] | None = None) -> str | None:
    """Compatibility wrapper for the read-only external recovery contract."""
    from .champion_recovery import ChampionRecoveryError, resolve_champion

    try:
        snapshot, _outcome = resolve_champion(child_root, child_id, diagnostics=diagnostics)
        return snapshot
    except ChampionRecoveryError as exc:
        if diagnostics is not None:
            diagnostics.setdefault("lookup", "RECOVERY_FAILED")
            diagnostics["error"] = str(exc)
        return None


def _copy_arm_scoped_harbor_task(overlay: Path, arm_root: Path, arm_id: str,
                                 expected_task_sha256: str, *,
                                 allowed_symlink_root: Path) -> Path:
    """Copy Harbor input under an arm-scoped name without retaining symlinks.

    Reviewed overlays may link public README/hint material from the pinned task
    source. Materialize only links whose fully resolved target stays below that
    source root; never follow a link into an arbitrary host path. The result tree
    then remains safely archivable without changing the files Harbor reads.
    """
    from benchmarks.autonomous_v01.harbor_cleanup import arm_project_prefix

    if overlay.is_symlink() or not overlay.is_dir():
        raise ValueError("Harbor task overlay must be a real directory")
    if allowed_symlink_root.is_symlink() or not allowed_symlink_root.is_dir():
        raise ValueError("Harbor symlink allowlist root must be a real directory")
    allowed_root = allowed_symlink_root.resolve(strict=True)
    source_task = overlay / "task.toml"
    if (source_task.is_symlink() or not source_task.is_file()
            or hashlib.sha256(source_task.read_bytes()).hexdigest() != expected_task_sha256):
        raise ValueError("Harbor task overlay does not match its frozen digest")
    destination = arm_root / "harbor-task" / arm_project_prefix(arm_id)
    if destination.exists() or destination.is_symlink():
        raise ValueError("arm-scoped Harbor task directory already exists")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent))

    def copy_entry(source: Path, target: Path, ancestors: frozenset[Path] = frozenset()) -> None:
        if source.is_symlink():
            try:
                resolved = source.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ValueError("Harbor overlay contains a broken or cyclic symlink") from exc
            if not resolved.is_relative_to(allowed_root) or resolved == allowed_root:
                raise ValueError("Harbor overlay symlink escapes its pinned source root")
            source = resolved
        try:
            metadata = source.lstat()
        except OSError as exc:
            raise ValueError("Harbor overlay entry is missing or unreadable") from exc
        if stat.S_ISDIR(metadata.st_mode):
            resolved_dir = source.resolve(strict=True)
            if resolved_dir in ancestors:
                raise ValueError("Harbor overlay contains a directory symlink cycle")
            target.mkdir(mode=0o700, parents=False, exist_ok=False)
            next_ancestors = ancestors | {resolved_dir}
            for child in sorted(source.iterdir()):
                if child.name in {".", ".."}:
                    raise ValueError("Harbor overlay contains an unsafe path component")
                copy_entry(child, target / child.name, next_ancestors)
        elif stat.S_ISREG(metadata.st_mode):
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)
        else:
            raise ValueError("Harbor overlay contains a non-file entry")

    try:
        for child in sorted(overlay.iterdir()):
            copy_entry(child, stage / child.name, frozenset())
        copied_task = stage / "task.toml"
        if (copied_task.is_symlink() or not copied_task.is_file()
                or hashlib.sha256(copied_task.read_bytes()).hexdigest() != expected_task_sha256):
            raise ValueError("arm-scoped Harbor task copy failed integrity verification")
        if any(path.is_symlink() for path in stage.rglob("*")):
            raise ValueError("arm-scoped Harbor task copy retained a symlink")
        stage.rename(destination)
    except BaseException:
        if stage.is_symlink():
            stage.unlink(missing_ok=True)
        elif stage.exists():
            shutil.rmtree(stage)
        raise
    copied_task = destination / "task.toml"
    if (destination.is_symlink() or not destination.is_dir()
            or copied_task.is_symlink() or not copied_task.is_file()
            or hashlib.sha256(copied_task.read_bytes()).hexdigest() != expected_task_sha256):
        raise ValueError("arm-scoped Harbor task copy failed integrity verification")
    return destination


def _read_pinned_tracked_instruction(repo: Path, base_sha: str,
                                     relative_path: str, expected_sha256: str,
                                     *, timeout_seconds: float) -> bytes:
    """Verify the worker-visible instruction against a tracked Git blob."""
    rel = Path(relative_path)
    if (not isinstance(relative_path, str) or not relative_path or rel.is_absolute()
            or any(part in {"", ".", ".."} for part in rel.parts)):
        raise ValueError("approved instruction path is not a safe relative path")
    repo = Path(repo)
    if repo.is_symlink() or not repo.is_dir():
        raise ValueError("approved instruction repository is unsafe")
    path = repo / rel
    intermediate = [repo.joinpath(*rel.parts[:index]) for index in range(1, len(rel.parts))]
    if any(item.is_symlink() for item in intermediate) or path.is_symlink() or not path.is_file():
        raise ValueError("approved instruction path is missing or unsafe")
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", relative_path],
        check=True, capture_output=True, text=True, timeout=timeout_seconds,
    ).stdout.strip()
    blob = subprocess.check_output(
        ["git", "-C", str(repo), "cat-file", "blob", f"{base_sha}:{relative_path}"],
        stderr=subprocess.PIPE, timeout=timeout_seconds,
    )
    working = path.read_bytes()
    if (tracked != relative_path or working != blob
            or hashlib.sha256(blob).hexdigest() != expected_sha256):
        raise ValueError("approved instruction bytes do not match the pinned Git blob")
    return blob


class BananLoopFullBackend:
    """Run the native v2 Exploration -> auto-pivot -> Harbor Optimization path.

    A task runtime descriptor is required for each task. It pins the public
    source task, fixture, safe Harbor overlay, and configuration builder; the
    parent campaign is created by the existing v2 CLI only after this arm
    starts. No model/evaluator dependency is injected into this class.
    """

    def __init__(self, *, initial_repo: Path, base_sha: str, runtime_root: Path,
                 state_root: Path, jobs_root: Path, manifest_sha256: str,
                 model: str = "gpt-6-luna", harbor_binary: Path = HARBOR_BINARY,
                 python_binary: str = sys.executable, docker_binary: str = "docker",
                 approve_up_to_calls: int = 0,
                 t2_transport_interruption: bool = False,
                 series_protocol_requirement: dict[str, Any] | None = None,
                 series_protocol_continuation: dict[str, Any] | None = None,
                 continuation_instruction_mode: str | None = None,
                 single_full_claim: dict[str, str] | None = None):
        self.initial_repo = initial_repo.expanduser().resolve(strict=True)
        self.base_sha = base_sha
        self.runtime_root = runtime_root.expanduser().resolve(strict=True)
        self.state_root = state_root.expanduser().absolute()
        self.jobs_root = jobs_root.expanduser().absolute()
        self.manifest_sha256 = manifest_sha256
        self.model = model
        self.harbor_binary = harbor_binary
        self.python_binary = python_binary
        self.docker_binary = docker_binary
        if (isinstance(approve_up_to_calls, bool) or not isinstance(approve_up_to_calls, int)
                or not 0 <= approve_up_to_calls <= 100):
            raise ValueError("approve_up_to_calls must be an integer from 0 to 100")
        self.approve_up_to_calls = approve_up_to_calls
        if not isinstance(t2_transport_interruption, bool):
            raise ValueError("t2_transport_interruption must be a boolean")
        if t2_transport_interruption and (
                os.environ.get("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT")
                != "I_APPROVE_ONE_REAL_REQUEST" or os.environ.get("OPENAI_API_KEY")):
            raise ValueError("T2 mode requires the explicit public subscription opt-in")
        self.t2_transport_interruption = t2_transport_interruption
        self.series_protocol_requirement = dict(series_protocol_requirement or {})
        self.series_protocol_continuation = dict(series_protocol_continuation or {})
        if continuation_instruction_mode not in {None, "TRACKED_COMMIT"}:
            raise ValueError("unsupported approved continuation instruction mode")
        self.continuation_instruction_mode = continuation_instruction_mode
        self.single_full_claim = dict(single_full_claim or {})
        if self.single_full_claim and (
                not isinstance(self.single_full_claim.get("path"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", str(self.single_full_claim.get("token", "")))):
            raise ValueError("single Full consumption claim is malformed")
        if self.series_protocol_requirement and (
                self.series_protocol_requirement.get("authority") != "DURABLE_VERIFIER_APPROVAL"
                or not re.fullmatch(r"[0-9a-f]{64}", str(
                    self.series_protocol_requirement.get("protocol_digest", "")))
                or self.series_protocol_requirement.get("source_snapshot_id") != base_sha):
            raise ValueError("Full series protocol requirement is not bound to this source")
        if not re.fullmatch(r"[0-9a-f]{64}", manifest_sha256):
            raise ValueError("BananLoop Full backend requires the frozen series manifest SHA")
        if self.series_protocol_continuation:
            continuation = self.series_protocol_continuation
            if (continuation.get("continuation_sha256") != canonical_sha(
                    {k: v for k, v in continuation.items() if k != "continuation_sha256"})
                    or continuation.get("repo_path") != str(self.initial_repo)
                    or continuation.get("state_root") != str(self.state_root)
                    or continuation.get("approval_digest") != self.series_protocol_requirement.get("approval_digest")
                    or not continuation.get("child_campaign_id")):
                raise ValueError("Full approved-child continuation differs from its immutable handoff")
            from .series_protocol_admission import validate_approved_child_continuation
            try:
                validate_approved_child_continuation(
                    continuation,
                    approval_digest=self.series_protocol_requirement.get("approval_digest"),
                    child_campaign_id=continuation.get("child_campaign_id"),
                    child_spec_hash=continuation.get("child_spec_hash"),
                    source_sha=self.base_sha, manifest_sha256=self.manifest_sha256,
                )
            except ValueError:
                # Admission can succeed in the parent and the bounded pivot grant
                # expire before this isolated worker is constructed. Defer only
                # that already-terminal condition to run(), where the worker can
                # persist a PROTOCOL_REJECTED receipt for the launcher. Every
                # other stale or malformed continuation still fails construction.
                grant_deadline = continuation.get("original_deadline_epoch")
                if (isinstance(grant_deadline, bool)
                        or not isinstance(grant_deadline, (int, float))
                        or not math.isfinite(grant_deadline)
                        or grant_deadline > time.time()):
                    raise

    _kill_process = staticmethod(_terminate_arm_process)

    def _run_until_deadline(self, command: list[str], *, cwd: Path,
                            deadline_epoch: float, stdout_path: Path,
                            stderr_path: Path,
                            deadline_monotonic: float | None = None) -> tuple[str, int | None]:
        # Convert the externally serialized epoch deadline once.  Polling a
        # wall clock here could extend or shorten the arm if the clock moves.
        inherited = inherited_arm_deadline(deadline_epoch)
        if deadline_monotonic is None:
            deadline_monotonic = (inherited.monotonic if inherited is not None else
                                  time.monotonic() + max(0.0, deadline_epoch - time.time()))
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0:
            return "TIMED_OUT_BEFORE_START", None
        env = os.environ.copy()
        # Harbor's CLI runs custom agents with its own interpreter.  The
        # ``benchmarks`` namespace lives at the repository root, while the
        # application package uses a src layout.  Both roots must be visible
        # in that subprocess or harbor_agent imports successfully and then
        # fails on its ``bananloop`` dependency.
        package_roots = (str(ROOT), str(ROOT / "src"))
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = os.pathsep.join(package_roots + (
            (existing_pythonpath,) if existing_pythonpath else ()
        ))
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            try:
                process = subprocess.Popen(command, cwd=cwd, stdout=stdout, stderr=stderr,
                                           env=env,
                                           start_new_session=(os.name != "nt" and inherited is None))
            except OSError:
                return "FAILED_TO_START", None
            while process.poll() is None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.1, remaining))
            if time.monotonic() >= deadline_monotonic:
                if inherited is None:
                    self._kill_process(process)
                else:
                    _terminate_arm_process(process, own_group=False)
                return "TIMED_OUT", process.returncode
            return ("COMPLETED" if process.returncode == 0 else "FAILED", process.returncode)

    def _runtime(self, task_id: str) -> dict[str, Any]:
        path = self.runtime_root / f"{task_id}.json"
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"no frozen Full runtime descriptor for {task_id}")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("task_id") != task_id:
            raise ValueError(f"Full runtime descriptor task identity differs for {task_id}")
        return value

    def _exploration_approval_args(self) -> list[str]:
        """Preserve the campaign's explicit initial Explorer call approval."""
        return ["--approve-up-to-calls", str(self.approve_up_to_calls)]

    @staticmethod
    def _fill(value: Any, replacements: dict[str, str]) -> Any:
        if isinstance(value, str):
            for key, replacement in replacements.items():
                value = value.replace("{" + key + "}", replacement)
            return value
        if isinstance(value, list):
            return [BananLoopFullBackend._fill(item, replacements) for item in value]
        if isinstance(value, dict):
            return {key: BananLoopFullBackend._fill(item, replacements)
                    for key, item in value.items()}
        return value

    @staticmethod
    def _read_json_object_from_output(path: Path) -> dict[str, Any]:
        """Parse the CLI's normal pretty JSON or its last complete JSONL record."""
        content = path.read_text(encoding="utf-8", errors="replace")
        try:
            value = json.loads(content)
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
        lines = content.splitlines()
        for start in range(len(lines) - 1, -1, -1):
            try:
                value = json.loads("\n".join(lines[start:]))
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
        raise ValueError("BananLoop Exploration output contains no complete JSON object")

    def run(self, arm_id: str, task: dict[str, Any], arm_root: Path,
            deadline_epoch: float, usage: UsageLedger) -> dict[str, Any]:
        # The epoch remains in receipts and child CLI contracts, while this
        # single monotonic deadline governs all local stages and subprocesses.
        inherited = inherited_arm_deadline(deadline_epoch)
        deadline_monotonic = (inherited.monotonic if inherited is not None else
                              time.monotonic() + max(0.0, deadline_epoch - time.time()))
        def remaining_time() -> float:
            return deadline_monotonic - time.monotonic()

        def stage_timeout(maximum: float) -> float:
            remaining = remaining_time()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("BananLoop Full setup", maximum)
            return min(maximum, remaining)

        task_id = task.get("task_id")
        runtime = self._runtime(task_id)
        adapter = task.get("adapter", {})
        candidate_path = adapter.get("candidate_path") if isinstance(adapter, dict) else None
        if (runtime.get("schema") != "bananloop-autonomous-v01-task-runtime-v1"
                or runtime.get("adapter_id") != adapter.get("adapter_id")
                or not isinstance(candidate_path, str) or not candidate_path
                or runtime.get("candidate_path") != candidate_path
                or runtime.get("task_sha256") != task.get("task_sha256")
                or runtime.get("instruction_sha256") != task.get("instruction_sha256")
                or runtime.get("public_dev_image_id") != task.get("public_dev_image_id")):
            raise ValueError("Full runtime candidate or source pins differ from the frozen catalogue")
        continuation = self.series_protocol_continuation or None
        if continuation:
            repo = Path(continuation["repo_path"]).resolve(strict=True)
            if repo != self.initial_repo or repo.is_symlink():
                raise ValueError("Full continuation repository changed after handoff verification")
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
                                  check=True, capture_output=True, text=True).stdout.strip()
            dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain",
                                    "--untracked-files=all"], check=True, capture_output=True,
                                   text=True).stdout.strip()
            if head != self.base_sha or dirty:
                raise ValueError("Full continuation repository is not clean at the manifest source")
        else:
            workspace_root = arm_root.parent / ".workspaces"
            if workspace_root.is_symlink():
                raise ValueError("Full backend workspace root is a symlink")
            workspace_root.mkdir(mode=0o700, exist_ok=True)
            repo = workspace_root / arm_id
            if repo.exists() or repo.is_symlink():
                raise ValueError("Full backend workspace already exists")
        if self.state_root.is_symlink():
            raise ValueError("Full backend campaign state root is a symlink")
        self.state_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        child_deadline_failure: str | None = None
        if continuation:
            state_dir = self.state_root
            child_database = state_dir / "campaigns" / continuation["child_campaign_id"] / "campaign.sqlite3"
            if child_database.is_symlink() or not child_database.is_file():
                raise ValueError("Full approved Optimization child is missing at dispatch")
            try:
                child_deadline_epoch = approved_child_deadline(
                    arm_deadline_epoch=deadline_epoch,
                    original_grant_deadline_epoch=continuation["original_deadline_epoch"],
                )
            except (KeyError, ValueError):
                child_deadline_failure = "approved Optimization child deadline is expired"
                child_deadline_epoch = deadline_epoch
        else:
            state_dir = self.state_root / arm_id
            state_dir.mkdir(mode=0o700, exist_ok=False)
            child_deadline_epoch = deadline_epoch

        observed_calls = 0
        optimization_calls = 0
        usage_unknown = False
        source_overlay: dict[str, Any] | None = None
        evaluator_scope: dict[str, Any] | None = None
        def terminal(status: str, **extra: Any) -> dict[str, Any]:
            artifact = CodexDirectBackend.snapshot_final_artifacts(
                task=task, repo=repo, arm_root=arm_root,
            )
            return {"status": status, "final_artifact": artifact,
                    "model_turns_observed": observed_calls + optimization_calls,
                    "usage_unknown": usage_unknown,
                    "deadline_epoch": deadline_epoch,
                    **({"source_overlay": source_overlay} if source_overlay else {}),
                    **({"evaluator_scope": evaluator_scope} if evaluator_scope else {}), **extra}

        if child_deadline_failure is not None:
            return terminal("PROTOCOL_REJECTED", failure_reason=child_deadline_failure)

        if not continuation:
            remaining = remaining_time()
            if remaining <= 0:
                return terminal("TIMED_OUT_BEFORE_CLONE")
            try:
                clone = subprocess.run(["git", "clone", "--no-hardlinks", "--quiet",
                                        str(self.initial_repo), str(repo)],
                                       capture_output=True, timeout=min(60, remaining))
            except subprocess.TimeoutExpired:
                return terminal("TIMED_OUT_DURING_CLONE")
            if clone.returncode != 0:
                return terminal("FAILED_TO_CLONE_INITIAL_REPOSITORY")
            remaining = remaining_time()
            if remaining <= 0:
                return terminal("TIMED_OUT_BEFORE_CHECKOUT")
            try:
                checkout = subprocess.run(["git", "-C", str(repo), "checkout", "--detach", self.base_sha],
                                          capture_output=True, timeout=min(30, remaining))
            except subprocess.TimeoutExpired:
                return terminal("TIMED_OUT_DURING_CHECKOUT")
            if checkout.returncode != 0:
                return terminal("FAILED_TO_PIN_INITIAL_REVISION")

        source_task_in = Path(runtime["source_task_root"]).expanduser()
        fixture_path_in = Path(runtime["fixture_path"]).expanduser()
        overlay_path_in = Path(runtime["overlay_path"]).expanduser()
        if any(path.is_symlink() for path in (source_task_in, fixture_path_in, overlay_path_in)):
            return terminal("UNSAFE_RUNTIME_SYMLINK")
        source_task = source_task_in.resolve(strict=True)
        fixture_path = fixture_path_in.resolve(strict=True)
        overlay_path = overlay_path_in.resolve(strict=True)
        from bananloop.evaluator_fixture import EvaluatorFixtureV1

        instruction_path = source_task / "instruction.md"
        task_toml = source_task / "task.toml"
        if instruction_path.is_symlink() or not instruction_path.is_file():
            return terminal("FAILED_TASK_SOURCE_PIN")
        try:
            instruction_bytes = instruction_path.read_bytes()
        except OSError:
            return terminal("FAILED_TASK_SOURCE_PIN")
        if (hashlib.sha256(instruction_bytes).hexdigest() != task["instruction_sha256"]
                or task_toml.is_symlink() or not task_toml.is_file()
                or hashlib.sha256(task_toml.read_bytes()).hexdigest() != task["task_sha256"]):
            return terminal("FAILED_TASK_SOURCE_PIN")
        fixture_digest = hashlib.sha256(fixture_path.read_bytes()).hexdigest()
        if runtime.get("fixture_sha256") != fixture_digest:
            return terminal("FAILED_EVALUATOR_FIXTURE_PIN")
        if (overlay_path.is_symlink() or not overlay_path.is_dir()
                or (overlay_path / "task.toml").is_symlink()
                or not (overlay_path / "task.toml").is_file()
                or runtime.get("overlay_task_sha256") != hashlib.sha256(
                    (overlay_path / "task.toml").read_bytes()).hexdigest()):
            return terminal("FAILED_SAFE_OVERLAY_PIN")
        # Harbor's DockerEnvironment names Compose projects from the task
        # directory. Give each arm a distinct task basename so Compose applies
        # an arm-scoped project label at resource creation (including when
        # Harbor is killed before it writes a trial config or final report).
        try:
            scoped_overlay = _copy_arm_scoped_harbor_task(
                overlay_path, arm_root, arm_id, runtime["overlay_task_sha256"],
                allowed_symlink_root=source_task,
            )
        except (OSError, ValueError, shutil.Error):
            return terminal("FAILED_SAFE_OVERLAY_PIN")
        overlay_path = scoped_overlay
        local_instruction = ".benchmark-task-instruction.md"
        local_attestation = ".benchmark-protocol-review-attestation.json"
        local_content_review = ".benchmark-local-content-review-evidence.json"
        overlay_files = [local_instruction]
        try:
            attestation = _read_protocol_review_attestation(runtime)
        except (OSError, KeyError, TypeError, ValueError):
            return terminal("FAILED_PROTOCOL_REVIEW_ATTESTATION_PIN")
        try:
            local_review = _read_local_content_review_evidence(runtime)
        except (OSError, KeyError, TypeError, ValueError):
            return terminal("FAILED_LOCAL_CONTENT_REVIEW_EVIDENCE_PIN")
        if attestation is not None:
            overlay_files.append(local_attestation)
        if local_review is not None:
            overlay_files.append(local_content_review)
        if continuation:
            approved_binding = continuation.get("benchmark_binding")
            approved_instruction = (approved_binding.get("instruction_path")
                                    if isinstance(approved_binding, dict) else None)
            if (not isinstance(approved_instruction, str) or not approved_instruction
                    or Path(approved_instruction).is_absolute()
                    or ".." in Path(approved_instruction).parts):
                return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
            local_instruction = approved_instruction
            instruction_in_repo = repo / local_instruction
            tracked_instruction = self.continuation_instruction_mode == "TRACKED_COMMIT"
            if tracked_instruction:
                if local_instruction == ".benchmark-task-instruction.md":
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
                try:
                    committed_bytes = _read_pinned_tracked_instruction(
                        repo, self.base_sha, local_instruction, task["instruction_sha256"],
                        timeout_seconds=stage_timeout(10),
                    )
                except (OSError, ValueError, subprocess.SubprocessError):
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
                if committed_bytes != instruction_bytes:
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
                overlay_files = [name for name in overlay_files if name != ".benchmark-task-instruction.md"]
            else:
                if local_instruction != ".benchmark-task-instruction.md":
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
                if (instruction_in_repo.is_symlink() or not instruction_in_repo.is_file()
                        or instruction_in_repo.read_bytes() != instruction_bytes):
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
            for name in overlay_files:
                expected = (instruction_bytes if name == local_instruction else
                            attestation if name == local_attestation else local_review)
                if expected is None:
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
                path = repo / name
                if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
                    return terminal("FAILED_CONTINUATION_INSTRUCTION_PIN")
        elif any((repo / name).exists() or (repo / name).is_symlink() for name in overlay_files):
            return terminal("FAILED_INSTRUCTION_PATH_COLLISION")
        candidate_file = repo / candidate_path
        if candidate_file.is_symlink() or not candidate_file.is_file():
            return terminal("FAILED_INITIAL_CANDIDATE_MISSING", candidate_path=candidate_path)
        candidate_before_overlay = hashlib.sha256(candidate_file.read_bytes()).hexdigest()
        if continuation:
            source_overlay = {
                "base_commit": self.base_sha,
                "overlay_commit": None if tracked_instruction else self.base_sha,
                "instruction_path": local_instruction,
                "instruction_sha256": hashlib.sha256(instruction_bytes).hexdigest(),
                "instruction_materialization": (
                    "TRACKED_IN_PINNED_BASE_COMMIT" if tracked_instruction
                    else "APPROVED_TASK_OVERLAY"
                ),
                "instruction_materialization": (
                    "TRACKED_IN_PINNED_BASE_COMMIT" if tracked_instruction
                    else "APPROVED_TASK_OVERLAY"
                ),
                "candidate_path": candidate_path,
                "candidate_sha256": hashlib.sha256(candidate_file.read_bytes()).hexdigest(),
            }
            if attestation is not None:
                source_overlay["protocol_review_attestation_sha256"] = hashlib.sha256(attestation).hexdigest()
            if local_review is not None:
                source_overlay["local_content_review_evidence_sha256"] = hashlib.sha256(local_review).hexdigest()
            (arm_root / "source-overlay.json").write_text(
                json.dumps(source_overlay, sort_keys=True, indent=2) + "\n", encoding="utf-8",
            )
        else:
            shutil.copyfile(instruction_path, repo / local_instruction)
            (repo / local_instruction).chmod(0o444)
            if attestation is not None:
                (repo / local_attestation).write_bytes(attestation)
                (repo / local_attestation).chmod(0o444)
            if local_review is not None:
                (repo / local_content_review).write_bytes(local_review)
                (repo / local_content_review).chmod(0o444)
            try:
                subprocess.run(["git", "-C", str(repo), "add", "--", *overlay_files],
                               check=True, capture_output=True, timeout=stage_timeout(15))
                subprocess.run([
                    "git", "-C", str(repo), "-c", "user.name=BananLoop Benchmark",
                    "-c", "user.email=benchmark@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--no-verify", "--only", "-m", "Freeze public task instruction",
                    "--", *overlay_files,
                ], check=True, capture_output=True, timeout=stage_timeout(30))
                overlay_commit = subprocess.check_output(
                    ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
                    stderr=subprocess.PIPE, text=True, timeout=stage_timeout(15),
                ).strip().lower()
                if not re.fullmatch(r"[0-9a-f]{40}", overlay_commit):
                    raise ValueError("Git returned an invalid instruction-overlay commit")
                source_overlay = {
                    "base_commit": self.base_sha,
                    "overlay_commit": overlay_commit,
                    "instruction_path": local_instruction,
                    "instruction_sha256": hashlib.sha256(instruction_path.read_bytes()).hexdigest(),
                    "candidate_path": candidate_path,
                    "candidate_sha256": hashlib.sha256((repo / candidate_path).read_bytes()).hexdigest(),
                }
                if attestation is not None:
                    source_overlay["protocol_review_attestation_sha256"] = hashlib.sha256(attestation).hexdigest()
                if local_review is not None:
                    source_overlay["local_content_review_evidence_sha256"] = hashlib.sha256(local_review).hexdigest()
                if source_overlay["candidate_sha256"] != candidate_before_overlay:
                    return terminal("FAILED_CANDIDATE_CHANGED_BY_INSTRUCTION_OVERLAY")
                (arm_root / "source-overlay.json").write_text(
                    json.dumps(source_overlay, sort_keys=True, indent=2) + "\n", encoding="utf-8",
                )
            except subprocess.TimeoutExpired:
                if remaining_time() <= 0:
                    return terminal("TIMED_OUT_DURING_INSTRUCTION_OVERLAY")
                return terminal("FAILED_TO_FREEZE_TASK_INSTRUCTION_OVERLAY")
            except (OSError, ValueError, subprocess.SubprocessError):
                return terminal("FAILED_TO_FREEZE_TASK_INSTRUCTION_OVERLAY")

        source_fixture = EvaluatorFixtureV1.load(fixture_path)
        source_fixture_digest = source_fixture.content_digest()
        dev_tier = next((tier for tier in source_fixture.tiers if tier.tier == "dev"), None)
        if dev_tier is None:
            return terminal("FAILED_PUBLIC_DEV_TIER_MISSING")
        fixture = source_fixture.model_copy(update={"tiers": (dev_tier,)})
        if (self.series_protocol_requirement
                and fixture.content_digest() != self.series_protocol_requirement.get("evaluator_fixture_sha256")):
            return terminal("PROTOCOL_REJECTED", failure_reason="Full DEV fixture differs from per-arm protocol authority")
        effective_fixture_path = arm_root / "benchmark-public-dev-fixture.json"
        effective_fixture_path.write_bytes(fixture.canonical_bytes())
        effective_fixture_path.chmod(0o400)
        fixture_path = effective_fixture_path
        evaluator_scope = {
            "policy": "PUBLIC_DEV_ONLY_DURING_ARM",
            "source_fixture_sha256": source_fixture_digest,
            "effective_fixture_sha256": fixture.content_digest(),
            "included_tiers": ["dev"],
            "excluded_tiers": [tier.tier for tier in source_fixture.tiers if tier.tier != "dev"],
        }
        (arm_root / "evaluator-scope.json").write_text(
            json.dumps(evaluator_scope, sort_keys=True, indent=2) + "\n", encoding="utf-8",
        )
        bundle = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
        bundle_sha = hashlib.sha256(bundle).hexdigest()
        if (self.series_protocol_requirement
                and bundle_sha != self.series_protocol_requirement.get("evaluator_bundle_sha256")):
            return terminal("PROTOCOL_REJECTED", failure_reason="Full evaluator bundle differs from per-arm protocol authority")
        binding = {
            "schema": "bananloop-autonomous-v01-pivot-binding-v1",
            "manifest_sha256": self.manifest_sha256,
            "task_id": task_id, "task_sha256": task["task_sha256"],
            "instruction_sha256": task["instruction_sha256"],
            "adapter_id": adapter["adapter_id"],
            "execution_backend_id": fixture.execution_backend_id,
            "evaluator_fixture_sha256": fixture.content_digest(),
            "evaluator_bundle_sha256": bundle_sha,
            "candidate_path": candidate_path, "instruction_path": local_instruction,
            "public_output_path": adapter["public_output_path"],
            "public_dev_image_id": task["public_dev_image_id"],
            "metric_field": adapter["metric_field"],
            "metric_direction": adapter["direction"], "model": self.model,
            "permissions": {"read": sorted([candidate_path, local_instruction]),
                            "write": [candidate_path], "network_access": False},
            "deadline_seconds": (
                continuation["benchmark_binding"]["deadline_seconds"] if continuation
                else max(1, min(3600, int(remaining_time())))
            ),
        }
        if continuation:
            try:
                binding = _bind_continuation_image_review(binding, continuation.get("benchmark_binding"))
            except ValueError:
                return terminal("BENCHMARK_PIVOT_SCOPE_MISMATCH")
        goal = ("BANANLOOP_BENCHMARK_BINDING_V1:" + json.dumps(
            binding, sort_keys=True, separators=(",", ":"),
        ) + "\nSolve the frozen AutoResearchExam task. Read the public instruction file "
            + local_instruction + "; improve only the declared candidate and use the approved public evaluator."
            + f" The frozen DEV metric is {adapter['metric_id']} (field {adapter['metric_field']}, "
            + f"{adapter['direction']}, {adapter['aggregation']}).")
        repeatability = adapter.get("repeatability_runs") or {
            "cpudecoder-public-v1": 1, "cpu-llm-public-v1": 1, "sopcc-public-v1": 4,
        }.get(adapter["adapter_id"])
        if repeatability is not None:
            goal += f" The pinned public protocol requires repeatability_runs={repeatability}."
        goal += (" This protocol defines a single-system public DEV measurement for this arm; "
                 "it does not report a comparative outcome. Before any Champion promotion, "
                 "Core measures the frozen source and each candidate with the same approved "
                 "DEV evaluator and requires matching digest-bound DEV receipts and metric "
                 "evidence from Integration Verifier. Any paired Codex comparison is a "
                 "separate owner-side evaluation. "
                 "No archived Codex candidate, comparative equivalence, or blind score "
                 "is established by this protocol.")
        if adapter["adapter_id"] == "carps-public-v1":
            goal += carps_timeout_guidance()
        if adapter["adapter_id"] == "shortest-ci-public-v1":
            goal += shortest_ci_timeout_guidance()
        if adapter["adapter_id"] == "sketched-newton-public-v1":
            goal += sketched_newton_timeout_guidance()
        if adapter["adapter_id"] == "cpu-llm-public-v1":
            goal += (" Set timeout_seconds=1800 for CPU LLM DEV. One evaluator run includes "
                     "both pinned timing draws, their median speedup and the 99% token-agreement "
                     "check on each draw. Outer repeats compare result digests exactly, so "
                     "the protocol must keep repeatability_runs=1 for this timing aggregate.")
        if adapter["adapter_id"] == "imputation-public-v2":
            goal += (" Use timeout_seconds=1500 as the protocol's per-evaluation ceiling "
                     "and repeatability_runs=1 for the 42-cell public imputation aggregate. "
                     "The absolute arm deadline is unchanged and the actual Docker DEV "
                     "runner is bounded by the remaining campaign time. The ceiling is "
                     "not an expected duration or a grant of additional time. "
                     "Assess local image identity and public file evidence from pinned review "
                     "material, not from claims in this goal.")
        if adapter["adapter_id"] == "sopcc-public-v1":
            goal += " The pinned SOPCC protocol requires timeout_seconds=3600."
        if adapter.get("adapter_id") == "sketched-newton-public-v1":
            goal += (" Its score is task_score, MAXIMIZE, MEAN. "
                     "The bundle includes the Codex Direct public_dev_cli.py and Full backend "
                     "source, so the reviewer can inspect their shared DEV scoring path. "
                     "This is a public DEV diagnostic and does not claim independent holdout.")
            goal += sketched_newton_hypothesis_guidance()
        remaining_seconds = max(1, min(3600, int(remaining_time())))
        explore_command = [
            self.python_binary, "-m", "bananloop.cli", "v2", "explore",
            "--repo", str(repo), "--state-dir", str(state_dir), "--goal", goal,
            "--read-path", candidate_path, "--read-path", local_instruction,
            "--optimization-write-path", candidate_path,
            "--benchmark-auto-pivot", "--benchmark-time-only",
            "--approve-time-only-unlimited-calls",
            "--evaluator-fixture", str(fixture_path), "--model", self.model,
            "--deadline-seconds", str(remaining_seconds),
            "--task-deadline-epoch", str(deadline_epoch),
            "--timeout-seconds", "3600",
            *self._exploration_approval_args(),
        ]
        if attestation is not None:
            explore_command.extend(["--protocol-review-attestation", local_attestation])
        if local_review is not None:
            explore_command.extend(["--local-content-review-evidence", local_content_review])
        if continuation:
            pivot = {
                "status": "BENCHMARK_AUTO_CHILD_CREATED",
                "benchmark_binding": continuation["benchmark_binding"],
                "benchmark_binding_sha256": continuation["benchmark_binding_sha256"],
                "inherited_deadline_epoch": deadline_epoch,
                "child_candidate_iteration_cap": continuation["child_candidate_iteration_cap"],
                "child_agent_call_ceiling": continuation["child_agent_call_ceiling"],
                "child_evaluator_call_ceiling": continuation["child_evaluator_call_ceiling"],
                "changed_paths": continuation["changed_paths"],
                "child_campaign_id": continuation["child_campaign_id"],
                "child_spec_hash": continuation["child_spec_hash"],
                "proposal_id": continuation["proposal_id"],
                "proposal_digest": continuation["proposal_digest"],
                "protocol_approval_digest": continuation["approval_digest"],
                "pivot_authorization": "FROZEN_BENCHMARK_FULL_AUTO_SCOPE",
                "role_registry_path": continuation["role_registry_path"],
            }
            explore_status, explore_return = "COMPLETED", 0
            explore_report = {"status": "APPROVED_CHILD_CONTINUATION",
                              "state_dir": str(state_dir), "request_history": [],
                              "usage": {"input_tokens": 0, "output_tokens": 0},
                              "live_model_called": False,
                              "optimization_pivot": [pivot]}
            (arm_root / "bananloop-exploration.jsonl").write_text(
                json.dumps(explore_report, sort_keys=True) + "\n", encoding="utf-8",
            )
        else:
            explore_status, explore_return = self._run_until_deadline(
                explore_command, cwd=self.initial_repo, deadline_epoch=deadline_epoch,
                deadline_monotonic=deadline_monotonic,
                stdout_path=arm_root / "bananloop-exploration.jsonl",
                stderr_path=arm_root / "bananloop-exploration.stderr",
            )
            try:
                explore_report = self._read_json_object_from_output(
                    arm_root / "bananloop-exploration.jsonl",
                )
            except (OSError, ValueError, IndexError):
                usage_unknown = True
                usage.record(arm_id, "bananloop_full_exploration", {
                    "model_turns_observed": 0, "usage": None, "usage_unknown": True,
                })
                return terminal("EXPLORATION_REPORT_INVALID")
        request_history = explore_report.get("request_history", [])
        observed_calls = (sum(bool(item.get("dispatched")) for item in request_history
                              if isinstance(item, dict))
                          if isinstance(request_history, list) else 0)
        observed_usage, usage_unknown = _exploration_usage_observation(explore_report, observed_calls)
        usage.record(arm_id, "bananloop_full_exploration", {
            "model_turns_observed": observed_calls,
            "usage": observed_usage,
            "usage_unknown": usage_unknown,
        })
        if self.series_protocol_requirement:
            created = [item for item in explore_report.get("optimization_pivot", [])
                       if isinstance(item, dict)
                       and item.get("status") == "BENCHMARK_AUTO_CHILD_CREATED"]
            approval_digests = [item.get("protocol_approval_digest") for item in created]
            if len(approval_digests) != 1 or not isinstance(approval_digests[0], str):
                return terminal("PROTOCOL_REJECTED", failure_reason="approved protocol pivot is absent or ambiguous")
            campaign_dir = (state_dir / "campaigns" / pivot["child_campaign_id"]
                            if continuation else Path(str(explore_report.get("state_dir", ""))))
            arm_state_root = state_dir.resolve(strict=True)
            if (not campaign_dir.is_absolute() or campaign_dir.is_symlink()
                    or not campaign_dir.resolve(strict=True).is_relative_to(arm_state_root)):
                return terminal("PROTOCOL_REJECTED", failure_reason="Full campaign state directory is not bound to this arm")
            database = campaign_dir / "campaign.sqlite3"
            try:
                from bananloop.evaluator_verification import EvaluatorProtocolAuthority
                uri = database.resolve(strict=True).as_uri() + "?mode=ro"
                with sqlite3.connect(uri, uri=True, timeout=5) as connection:
                    authority = object.__new__(EvaluatorProtocolAuthority)
                    authority.conn = connection
                    matched = _series_protocol_approval_matches(
                        authority, approval_digests[0], self.series_protocol_requirement,
                    )
            except Exception:
                matched = False
            if not matched:
                return terminal("PROTOCOL_REJECTED", failure_reason="Full proposal approval differs from per-arm handoff")
        if explore_status != "COMPLETED":
            return terminal(
                "TIMED_OUT_DURING_EXPLORATION" if explore_status.startswith("TIMED_OUT")
                else "EXPLORATION_FAILED", exploration_returncode=explore_return,
                failure_type=explore_report.get("failure_type"),
                failure_diagnostics=explore_report.get("failure_diagnostics", []),
            )
        pivots = [item for item in explore_report.get("optimization_pivot", [])
                  if isinstance(item, dict) and item.get("status") == "BENCHMARK_AUTO_CHILD_CREATED"]
        if len(pivots) != 1:
            return terminal(explore_report.get("status", "NO_OPTIMIZATION_CHILD"),
                            exploration_status=explore_report.get("status"))
        pivot = pivots[0]
        remaining = remaining_time()
        if remaining <= 0:
            return terminal("TIMED_OUT_DURING_PIVOT")
        if not authorize_benchmark_pivot(
                binding=binding, pivot=pivot, arm_deadline_epoch=deadline_epoch,
                now_epoch=deadline_epoch - remaining):
            return terminal("BENCHMARK_PIVOT_SCOPE_MISMATCH")

        prepared_dir = arm_root / "harbor-prepared"
        jobs_dir = arm_root / "harbor-jobs"
        try:
            if adapter["adapter_id"] in {
                "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
            }:
                prepare_command = [
                    self.python_binary, "-m", "benchmarks.autoresearchexam.prepare_public_task_job",
                    "--repo", str(repo), "--state-dir", str(state_dir),
                    "--campaign-id", pivot["child_campaign_id"],
                    "--role-registry", pivot["role_registry_path"],
                    "--source-task", str(source_task), "--fixture", str(fixture_path),
                    "--overlay", str(overlay_path), "--jobs-dir", str(jobs_dir),
                    "--output-dir", str(prepared_dir), "--adapter-id", adapter["adapter_id"],
                    "--deadline-epoch", str(child_deadline_epoch),
                ]
            else:
                template = runtime.get("config_builder_command")
                if (not isinstance(template, list) or not template
                        or any(not isinstance(item, str) for item in template)):
                    raise ValueError("task runtime has no frozen child configuration builder")
                if not any("{overlay}" in item for item in template):
                    return terminal("CHILD_CONFIGURATION_FAILED",
                                    error_type="ArmScopedHarborOverlayUnavailable")
                replacements = {
                    "python": self.python_binary, "repo": str(repo),
                    "state_dir": str(state_dir), "campaign_id": pivot["child_campaign_id"],
                    "role_registry": pivot["role_registry_path"],
                    "source_task": str(source_task), "fixture": str(fixture_path),
                    "mcp_contract_path": runtime["mcp_contract_path"],
                    "overlay": str(overlay_path), "jobs_dir": str(jobs_dir),
                    "output_dir": str(prepared_dir), "adapter_id": adapter["adapter_id"],
                    "arm_id": arm_id, "task_id": task_id,
                    "candidate_path": candidate_path,
                    "public_output_path": adapter["public_output_path"],
                    "public_dev_image_id": task["public_dev_image_id"],
                    "deadline_epoch": str(child_deadline_epoch),
                }
                prepare_command = self._fill(template, replacements)
            prepare_stdout = arm_root / "harbor-preparation.stdout"
            prepare_status, prepare_return = self._run_until_deadline(
                prepare_command, cwd=self.initial_repo,
                deadline_epoch=deadline_epoch, deadline_monotonic=deadline_monotonic,
                stdout_path=prepare_stdout, stderr_path=arm_root / "harbor-preparation.stderr",
            )
            if prepare_status.startswith("TIMED_OUT"):
                return terminal("TIMED_OUT_DURING_HARBOR_PREPARATION",
                                preparation_returncode=prepare_return)
            if prepare_status != "COMPLETED":
                raise ValueError("frozen child configuration builder failed")
            prepared = read_json(prepare_stdout)
            remaining = remaining_time()
            if remaining <= 0:
                return terminal("TIMED_OUT_DURING_HARBOR_PREPARATION")
            bl_config_path = Path(prepared["bananloop_config"])
            harbor_config_path = Path(prepared["harbor_config"])
            if (prepared_dir.is_symlink() or bl_config_path == harbor_config_path
                    or any(path.parent.resolve() != prepared_dir.resolve()
                           for path in (bl_config_path, harbor_config_path))):
                raise ValueError("child configuration escaped the preparation directory")
            bl_config = read_json(bl_config_path)
            harbor_config = read_json(harbor_config_path)
            harbor_tasks = harbor_config.get("tasks")
            if (not isinstance(harbor_tasks, list)
                    or not any(isinstance(item, dict) and item.get("path") == str(overlay_path)
                               for item in harbor_tasks)):
                raise ValueError("Harbor job does not consume the arm-scoped task overlay")
            bl_config["deadline_epoch"] = deadline_epoch
            if bl_config.get("benchmark_time_only") is True:
                bl_config["deadline_cleanup_handoff"] = True
            if self.t2_transport_interruption:
                if bl_config.get("benchmark_time_only") is not True:
                    raise ValueError("T2 requires the normal public DEV Time Only child")
                bl_config["test_only_t2_promotion_handoff"] = True
            bl_config["time_limit_seconds"] = max(1, min(3600, int(remaining)))
            bl_config["repo"] = str(repo)
            bl_config["state_dir"] = str(state_dir)
            if self.single_full_claim:
                bl_config["single_full_claim_path"] = self.single_full_claim["path"]
                bl_config["single_full_claim_token"] = self.single_full_claim["token"]
            child_remaining = child_deadline_epoch - time.time()
            if child_remaining <= 0:
                return terminal("PROTOCOL_REJECTED", failure_reason="approved Optimization child grant expired during preparation")
            bl_config["deadline_epoch"] = child_deadline_epoch
            bl_config["time_limit_seconds"] = max(1, min(3600, int(child_remaining)))
            harbor_config["agents"][0]["override_timeout_sec"] = max(1, min(int(remaining), int(child_remaining)))
            if bl_config.get("benchmark_time_only") is True:
                from benchmarks.autoresearchexam.prepare_autonomous_task_job import (
                    JSON_PUBLIC_DEV_ADAPTERS,
                    validate_optimizer_visible_config,
                )
                validate_optimizer_visible_config(
                    repo=repo, task_id=task_id,
                    instruction_sha256=task["instruction_sha256"],
                    benchmark_time_only=True,
                    single_full_claim_path=bl_config.get("single_full_claim_path"),
                    single_full_claim_token=bl_config.get("single_full_claim_token"),
                    instruction_required=not (
                        bl_config.get("local_public_dev_only") is True
                        and bl_config.get("adapter_id") in JSON_PUBLIC_DEV_ADAPTERS
                    ),
                    visible_path=bl_config.get("visible_path"),
                    write_path=bl_config.get("write_path"),
                    candidate_path=candidate_path,
                )
            _atomic_json(bl_config_path, bl_config)
            _atomic_json(harbor_config_path, harbor_config)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            return terminal("CHILD_CONFIGURATION_FAILED", error_type=type(exc).__name__)
        harbor_status, harbor_return = self._run_until_deadline(
            [str(self.harbor_binary), "run", "--config", str(harbor_config_path), "--disable-verification"],
            cwd=self.initial_repo, deadline_epoch=deadline_epoch,
            deadline_monotonic=deadline_monotonic,
            stdout_path=arm_root / "bananloop-optimization.stdout",
            stderr_path=arm_root / "bananloop-optimization.stderr",
        )
        status = "TIMED_OUT" if harbor_status.startswith("TIMED_OUT") else (
            "COMPLETED" if harbor_status == "COMPLETED" else "FAILED")
        bridge_receipt = None
        if harbor_status == "COMPLETED":
            from benchmarks.autoresearchexam.series_runner import inspect_harbor_result
            try:
                bridge_receipt = inspect_harbor_result(
                    Path(harbor_config["jobs_dir"]) / harbor_config["job_name"],
                    task_id=task_id, overlay_path=str(overlay_path), record_failed_run=True,
                )
            except (OSError, ValueError, json.JSONDecodeError):
                status = "HARBOR_RECEIPT_INVALID"
                usage_unknown = True
                usage.record(arm_id, "bananloop_full_optimization", {
                    "model_turns_observed": 0, "usage": None, "usage_unknown": True,
                })
            else:
                raw_calls = bridge_receipt.get("model_calls")
                optimization_calls = raw_calls if isinstance(raw_calls, int) and not isinstance(raw_calls, bool) else 0
                raw_usage = bridge_receipt.get("token_usage")
                optimization_usage_unknown = (
                    raw_calls == "UNKNOWN" or not isinstance(raw_usage, dict)
                    or any(type(raw_usage.get(key)) is not int
                           for key in ("input_tokens", "output_tokens"))
                )
                usage_summary = bridge_receipt.get("usage_summary")
                if isinstance(usage_summary, dict):
                    known = usage_summary.get("known_usage")
                    if isinstance(known, dict):
                        raw_usage = known
                    optimization_usage_unknown = (
                        optimization_usage_unknown or usage_summary.get("complete") is not True
                    )
                usage.record(arm_id, "bananloop_full_optimization", {
                    "model_turns_observed": optimization_calls,
                    "usage": raw_usage if isinstance(raw_usage, dict) else None,
                    "usage_unknown": optimization_usage_unknown,
                    **({"provider_usage_summary": usage_summary}
                       if isinstance(usage_summary, dict) else {}),
                })
                usage_unknown = usage_unknown or optimization_usage_unknown
                if bridge_receipt.get("bananloop_status") == "DEADLINE_EXCEEDED":
                    status = "TIMED_OUT"
                elif (isinstance(bridge_receipt.get("bananloop_status"), str)
                      and bridge_receipt["bananloop_status"].startswith("T2_")):
                    status = bridge_receipt["bananloop_status"]
                elif bridge_receipt.get("model_calls") == 1000 or bridge_receipt.get("bananloop_status") in {
                    "LIMIT_EXHAUSTED", "STEP_LIMIT", "ITERATION_LIMIT",
                }:
                    status = "LIMIT_EXHAUSTED"
                elif bridge_receipt.get("public_submission_unknown"):
                    status = "INTERRUPTED_UNKNOWN"
                elif bridge_receipt.get("bananloop_status") == "DEADLINE_DRAINING":
                    return {
                        "status": "DEADLINE_DRAINING", "deadline_epoch": deadline_epoch,
                        "exploration_status": explore_report.get("status"),
                        "child_campaign_id": pivot["child_campaign_id"],
                        "harbor_bridge_receipt": bridge_receipt,
                        "model_turns_observed": observed_calls + optimization_calls,
                        "usage_unknown": usage_unknown,
                    }
                elif bridge_receipt.get("bananloop_status") in {"DEADLINE_FINALIZED", "DEADLINE_NO_VERIFIED_CHAMPION"}:
                    status = bridge_receipt["bananloop_status"]
                elif bridge_receipt.get("bananloop_status") == "RUN_FAILED":
                    status = "OPTIMIZATION_FAILED"
        else:
            usage_unknown = True
            usage.record(arm_id, "bananloop_full_optimization", {
                "model_turns_observed": 0, "usage": None, "usage_unknown": True,
            })
        artifact_repo = repo
        child_id = pivot["child_campaign_id"]
        child_root = state_dir / "campaigns" / child_id
        completed_child = bool(bridge_receipt and bridge_receipt.get("bananloop_status") == "ALL_NODES_COMPLETE")
        champion = None
        recovery_outcome = None
        champion_diagnostics: dict[str, Any] = {}
        if completed_child:
            from bananloop.v2_optimization_cli import _saved_completed_run_report

            report = _saved_completed_run_report(child_root, child_id)
            if report is None:
                return terminal("VERIFIED_CANDIDATE_REPORT_MISSING", harbor_bridge_receipt=bridge_receipt)
            champion = (report.get("champion") or {}).get("snapshot_id")
            if (not isinstance(champion, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", champion)
                    or report["baseline_candidate_delta"]["candidate_snapshot_id"] != champion):
                return terminal("VERIFIED_CANDIDATE_ID_INVALID", harbor_bridge_receipt=bridge_receipt)
        elif status != "COMPLETED":
            from .champion_recovery import ChampionRecoveryError, resolve_champion

            try:
                champion, recovery_outcome = resolve_champion(
                    child_root, child_id, diagnostics=champion_diagnostics,
                )
            except ChampionRecoveryError as exc:
                champion_diagnostics.update(lookup="RECOVERY_FAILED", error=str(exc))
                return terminal("CHAMPION_RECOVERY_FAILED", harbor_bridge_receipt=bridge_receipt,
                                champion_recovery=champion_diagnostics)
        if isinstance(champion, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", champion):
            key = hashlib.sha256(champion.encode("ascii")).hexdigest()[:16]
            snapshot = child_root / "s" / child_id / key
            champion_diagnostics.update(snapshot_id=champion, snapshot_path=str(snapshot))
            try:
                if recovery_outcome:
                    from .champion_recovery import materialize_snapshot

                    recovered = materialize_snapshot(
                        child_root, child_id, champion, arm_root / "recovered-project",
                    )
                    final_artifact = CodexDirectBackend.snapshot_final_artifacts(
                        task=task, repo=recovered, arm_root=arm_root,
                    )
                    artifact_repo = recovered
                    champion_diagnostics.update(export=final_artifact.get("status", "UNKNOWN"),
                                                materialized_path=str(recovered))
                else:
                    if (snapshot.is_symlink() or not snapshot.is_dir()
                            or child_root.is_symlink()
                            or snapshot.resolve() != child_root.resolve() / "s" / child_id / key):
                        raise ValueError("verified snapshot directory is missing or unsafe")
                    revision = subprocess.check_output(
                        ["git", "-C", str(snapshot), "rev-parse", "--verify", "HEAD^{commit}"],
                        stderr=subprocess.PIPE, text=True, timeout=15,
                    ).strip()
                    if revision != champion:
                        raise ValueError("verified snapshot HEAD differs from the recorded champion")
                    if subprocess.check_output(
                        ["git", "-C", str(snapshot), "status", "--porcelain", "--untracked-files=no"],
                        stderr=subprocess.PIPE, timeout=15,
                    ).strip():
                        raise ValueError("verified snapshot has uncommitted tracked changes")
                    untracked = bool(subprocess.check_output(
                        ["git", "-C", str(snapshot), "status", "--porcelain", "--untracked-files=all"],
                        stderr=subprocess.PIPE, timeout=15,
                    ).strip())
                    champion_diagnostics["untracked_files_present"] = untracked
                    if untracked:
                        # Evaluator-generated files must not contaminate the export.
                        # Materialize only the exact, verified committed tree.
                        with tempfile.TemporaryDirectory(prefix="verified-export-", dir=arm_root) as tmp:
                            export = Path(tmp) / "snapshot"
                            subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout",
                                            "--quiet", str(snapshot), str(export)], check=True,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                            subprocess.run(["git", "-C", str(export), "checkout", "--detach",
                                            "--quiet", champion], check=True,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
                            exported = subprocess.check_output(
                                ["git", "-C", str(export), "rev-parse", "--verify", "HEAD^{commit}"],
                                stderr=subprocess.PIPE, text=True, timeout=15).strip()
                            if exported != champion:
                                raise ValueError("export HEAD differs from verified champion")
                            final_artifact = CodexDirectBackend.snapshot_final_artifacts(
                                task=task, repo=export, arm_root=arm_root,
                            )
                    else:
                        final_artifact = CodexDirectBackend.snapshot_final_artifacts(
                            task=task, repo=snapshot, arm_root=arm_root,
                        )
                    artifact_repo = snapshot
                champion_diagnostics["export"] = final_artifact.get("status", "UNKNOWN")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                champion_diagnostics.update(export="FAILED", error_type=type(exc).__name__,
                                            error_detail=str(exc) if type(exc) is ValueError else None)
                if recovery_outcome:
                    return terminal("CHAMPION_RECOVERY_FAILED", harbor_bridge_receipt=bridge_receipt,
                                    champion_recovery=champion_diagnostics)
                if completed_child or status == "DEADLINE_FINALIZED":
                    return terminal("VERIFIED_CANDIDATE_SNAPSHOT_INVALID",
                                    harbor_bridge_receipt=bridge_receipt,
                                    champion_recovery=champion_diagnostics)
                final_artifact = {"status": "UNKNOWN", "files": []}
        else:
            final_artifact = CodexDirectBackend.snapshot_final_artifacts(
                task=task, repo=artifact_repo, arm_root=arm_root,
            )
        if status in {"COMPLETED", "DEADLINE_FINALIZED"} and final_artifact["status"] != "CAPTURED":
            status = "FAILED"
        return {"status": status, "exploration_status": explore_report.get("status"),
                "termination_reason": (
                    bridge_receipt.get("termination_reason")
                    if isinstance(bridge_receipt, dict) else None
                ),
                "evaluator_stop": (
                    bridge_receipt.get("evaluator_stop")
                    if isinstance(bridge_receipt, dict) else None
                ),
                "deadline_reached": status in {
                    "DEADLINE_FINALIZED", "DEADLINE_NO_VERIFIED_CHAMPION", "TIMED_OUT",
                },
                "model_turns_observed": observed_calls + optimization_calls,
                "usage_unknown": usage_unknown,
                "optimization_returncode": harbor_return, "deadline_epoch": deadline_epoch,
                "source_overlay": source_overlay,
                "evaluator_scope": evaluator_scope,
                "pivot_binding_sha256": canonical_sha(binding),
                "child_campaign_id": pivot["child_campaign_id"],
                "prepared_config_sha256": {
                    "bananloop": hashlib.sha256(bl_config_path.read_bytes()).hexdigest(),
                    "harbor": hashlib.sha256(harbor_config_path.read_bytes()).hexdigest(),
                }, "final_artifact": final_artifact,
                "final_artifact_source": (
                    "VERIFIED_CHAMPION" if artifact_repo != repo and final_artifact.get("status") == "CAPTURED"
                    else "UNKNOWN" if champion is not None else "BASELINE"
                ),
                "result_status": recovery_outcome or ("VERIFIED_CHAMPION" if champion else "UNRECOVERED"),
                "champion_recovery": champion_diagnostics,
                "harbor_bridge_receipt": bridge_receipt}


def _prepare_series_manifest(*, catalogue: dict[str, Any], seed: int, model: str,
                             reasoning: str, codex_version: str,
                             candidate_source_sha: str | None,
                             execution_profile_id: str = LEGACY_SERIES_PROFILE_ID) -> dict[str, Any]:
    """Freeze the proposed arms without running or authorizing any backend."""
    from bananloop.contracts import FeatureFlagsV2

    if candidate_source_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", candidate_source_sha):
        raise ValueError("candidate source SHA must be a full lowercase Git SHA-1")
    manifest = build_manifest(
        catalogue=catalogue, seed=seed, model=model, reasoning=reasoning,
        codex_version=codex_version, full_feature_flags=FeatureFlagsV2().model_dump(mode="json"),
        execution_profile_id=execution_profile_id,
    )
    manifest.pop("manifest_sha256")
    manifest.update(
        kind="ARE_PREPARATION_ONLY", launch_authorized=False,
        candidate_source_sha=candidate_source_sha,
        launch_requirements={
            "candidate_source_sha": "VERIFIED",
            "preflight_status": "READY_NON_RPDI_DIAGNOSTIC",
            "owner_approval": "REQUIRED",
        },
    )
    manifest["manifest_sha256"] = canonical_sha(manifest)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "dry-run", "prepare", "execute",
                                             "resume-scoring",
                                             "create-protocol-handoff"))
    parser.add_argument("--catalogue", type=Path, default=CATALOGUE)
    parser.add_argument("--codex-auth-status")
    parser.add_argument("--codex-version")
    parser.add_argument("--docker-binary", default="docker")
    parser.add_argument("--harbor-binary", type=Path, default=HARBOR_BINARY)
    parser.add_argument("--runtime-root", type=Path, default=Path(os.environ.get(
        "BANANLOOP_AUTONOMOUS_V01_RUNTIME_ROOT",
        "/home/sonik/bananloop-benchmark-env/autonomous-v01-task-runtime-v1",
    )))
    parser.add_argument("--out", "--manifest", dest="out", type=Path)
    parser.add_argument("--resume", action="store_true", help="continue an unarchived dry run")
    parser.add_argument("--seed", type=int, help="freeze the paired arm order for prepare")
    parser.add_argument("--model", help="model pin for prepare")
    parser.add_argument("--reasoning", help="reasoning pin for prepare")
    parser.add_argument("--candidate-source-sha", help="proposed exact candidate checkout for prepare")
    parser.add_argument("--execution-profile", choices=tuple(SERIES_PROFILE_SECONDS),
                        default=LEGACY_SERIES_PROFILE_ID,
                        help="immutable series duration profile; default preserves legacy 3600s")
    parser.add_argument("--candidate-checkout", type=Path)
    parser.add_argument("--trusted-runner-checkout", type=Path,
                        help="separate checkout containing the trusted series runner")
    parser.add_argument("--trusted-runner-sha",
                        help="full Git SHA pinned for the trusted runner checkout")
    parser.add_argument("--trusted-runner-tree-sha256",
                        help="content digest pinned for all tracked trusted-runner files")
    parser.add_argument("--preflight", type=Path)
    parser.add_argument("--series-manifest", type=Path,
                        help="frozen series manifest used when creating a protocol handoff")
    parser.add_argument("--protocol-handoff", type=Path,
                        help="exact per-arm protocol authority handoff required for batch execution")
    parser.add_argument("--arm-bindings", type=Path,
                        help="JSON list of exact per-arm evaluator authority proofs")
    parser.add_argument("--expires-at", help="UTC expiry for a one-batch protocol handoff")
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--authorization-mode", choices=("signed-ed25519", "local-interactive", "chat-audit"),
                        default="signed-ed25519",
                        help="approval mode; chat-audit uses a bounded prior user-chat grant")
    parser.add_argument("--chat-authorization", type=Path,
                        help="bounded user-chat grant file for batches 1..3 or exact batch 4")
    parser.add_argument("--batch-index", type=int,
                        help="dispatch exactly one of the manifest's eight ordered 3-arm batches")
    parser.add_argument("--pre-dispatch-check", action="store_true",
                        help="verify trusted runner and one-use admission inputs without starting providers")
    parser.add_argument("--trust-policy", type=Path)
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--result-root", type=Path)
    parser.add_argument("--archive-root", type=Path)
    parser.add_argument("--codex-binary", default="codex")
    parser.add_argument("--python-binary", default=sys.executable)
    args = parser.parse_args()
    if args.pre_dispatch_check and args.command != "execute":
        parser.error("--pre-dispatch-check is only valid with execute")
    if args.command == "create-protocol-handoff":
        required = (args.series_manifest, args.out, args.preflight, args.runtime_root, args.batch_index,
                    args.arm_bindings, args.expires_at)
        if any(value is None for value in required):
            parser.error("create-protocol-handoff requires --out, --preflight, --runtime-root, "
                         "--batch-index, --arm-bindings, and --expires-at")
        try:
            bindings = json.loads(args.arm_bindings.read_text(encoding="utf-8"))
            if not isinstance(bindings, list):
                raise ValueError("arm bindings must be a JSON list")
            from .series_protocol_admission import create_series_protocol_handoff
            report = create_series_protocol_handoff(
                manifest_path=args.series_manifest,
                preflight_path=args.preflight, runtime_root=args.runtime_root,
                batch_index=args.batch_index, arm_bindings=bindings,
                output_path=args.out, expires_at=args.expires_at,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    if args.command == "resume-scoring":
        required = (args.out, args.result_root, args.archive_root,
                    args.trusted_runner_checkout, args.trusted_runner_sha,
                    args.trusted_runner_tree_sha256)
        if any(value is None for value in required):
            parser.error("resume-scoring requires --manifest, --result-root, --archive-root, "
                         "and all --trusted-runner-* bindings")
        try:
            from .production_series import public_dev_scorer, resume_short_profile_scoring
            from .series_authorization import validate_trusted_runner_context
            validate_trusted_runner_context(
                checkout=args.trusted_runner_checkout, source_sha=args.trusted_runner_sha,
                tree_sha256=args.trusted_runner_tree_sha256,
            )
            manifest = read_json(args.out)
            report = resume_short_profile_scoring(
                manifest_path=args.out, result_root=args.result_root,
                archive_root=args.archive_root,
                scorer=public_dev_scorer(manifest=manifest, runtime_root=args.runtime_root),
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report.get("status") in {
            "ARCHIVED_AND_SCORED", "ARCHIVED_WITH_SCORING_UNKNOWN", "SCORING_PAUSED_BUDGET",
            "SCORING_UNKNOWN",
        } else 2
    if args.command == "execute":
        required = (args.out, args.candidate_checkout, args.trusted_runner_checkout,
                    args.trusted_runner_sha, args.trusted_runner_tree_sha256,
                    args.preflight, args.protocol_handoff, args.authorization,
                    args.state_root, args.result_root, args.archive_root)
        if any(value is None for value in required):
            parser.error("execute requires --manifest, --candidate-checkout, --trusted-runner-checkout, "
                         "--trusted-runner-sha, --trusted-runner-tree-sha256, --preflight, "
                         "--protocol-handoff, --authorization, --state-root, --result-root, "
                         "and --archive-root")
        if args.resume or args.seed is not None:
            parser.error("--resume and --seed are not supported by execute")
        from .production_series import execute_production_cli
        try:
            report = execute_production_cli(
                manifest_path=args.out, preflight_path=args.preflight,
                candidate_checkout=args.candidate_checkout,
                runtime_root=args.runtime_root, authorization_path=args.authorization,
                trust_policy_path=args.trust_policy, codex_binary=args.codex_binary,
                harbor_binary=args.harbor_binary, python_binary=args.python_binary,
                state_root=args.state_root, result_root=args.result_root,
                archive_root=args.archive_root, authorization_mode=args.authorization_mode,
                batch_index=args.batch_index, chat_authorization_path=args.chat_authorization,
                trusted_runner_checkout=args.trusted_runner_checkout,
                trusted_runner_sha=args.trusted_runner_sha,
                trusted_runner_tree_sha256=args.trusted_runner_tree_sha256,
                pre_dispatch_only=args.pre_dispatch_check,
                protocol_handoff_path=args.protocol_handoff,
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report.get("status") in {
            "ARCHIVED_AND_SCORED", "BATCH_COMPLETE_PENDING_SERIES",
            "PREDISPATCH_READY_NO_DISPATCH", "SCORING_PAUSED_BUDGET",
            "SCORING_UNKNOWN", "ARCHIVED_WITH_SCORING_UNKNOWN",
        } else 2
    if args.command == "prepare":
        if args.resume:
            parser.error("--resume is only supported by dry-run")
        if (args.out is None or args.seed is None
                or not all(value and value.strip() for value in (args.model, args.reasoning, args.codex_version))):
            parser.error("prepare requires --out, --seed, --model, --reasoning, and --codex-version")
        try:
            manifest = _prepare_series_manifest(
                catalogue=read_json(args.catalogue), seed=args.seed, model=args.model,
                reasoning=args.reasoning, codex_version=args.codex_version,
                candidate_source_sha=args.candidate_source_sha,
                execution_profile_id=args.execution_profile,
            )
            _atomic_json(args.out, manifest, replace=False)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(manifest, indent=2, sort_keys=True))
        return 0
    if args.command == "dry-run":
        if args.out is None:
            parser.error("dry-run requires --out with a new series directory")
        try:
            catalogue = read_json(args.catalogue)
            validate_catalogue(catalogue)
            report = run_fake_series(
                catalogue["tasks"], args.out, catalogue_sha256=catalogue["catalogue_sha256"],
                resume=args.resume,
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    if args.resume:
        parser.error("--resume is only supported by dry-run")
    auth_status = args.codex_auth_status
    if auth_status is None:
        try:
            auth = subprocess.run(["codex", "login", "status"], capture_output=True,
                                  text=True, timeout=10, check=False)
            lines = [line.strip() for line in (auth.stdout or auth.stderr).splitlines()]
            messages = [line for line in lines if line and not line.startswith("WARNING:")]
            if auth.returncode == 0 and messages == ["Logged in using ChatGPT"]:
                auth_status = messages[0]
        except (OSError, subprocess.TimeoutExpired):
            auth_status = None
    codex_version = args.codex_version
    if codex_version is None:
        try:
            version = subprocess.run(["codex", "--version"], capture_output=True,
                                     text=True, timeout=10, check=False)
            codex_version = version.stdout.strip() if version.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            codex_version = None
    harbor_version = inspect_harbor(args.harbor_binary)
    report = offline_preflight(catalogue_path=args.catalogue,
                               codex_auth_status=auth_status,
                               codex_version=codex_version,
                               harbor_version=harbor_version,
                               image_inspector=lambda image: inspect_docker_image(image, args.docker_binary),
                               runtime_root=args.runtime_root,
                               execution_profile_id=args.execution_profile)
    encoded = json.dumps(report, sort_keys=True, indent=2) + "\n"
    if args.out:
        if args.out.is_symlink() or (args.out.exists() and not args.out.is_file()):
            parser.error("--out must be a regular nonsymlink file path")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{args.out.name}.", suffix=".tmp", dir=args.out.parent,
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, args.out)
        finally:
            temporary.unlink(missing_ok=True)
    print(encoded, end="")
    return 0 if report["status"] == "READY_NON_RPDI_DIAGNOSTIC" else 2


if __name__ == "__main__":
    raise SystemExit(main())
