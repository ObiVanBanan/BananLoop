"""Fail-closed planning for a separate, review-only supplemental arm.

This module deliberately has no provider, Harbor, Docker, reservation, or scoring
entry point.  It records an isolated one-arm proposal for independent review;
it is not an executable authorization and cannot repair a frozen-series batch.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from .runner import canonical_sha


ARM_ID = "label-efficient-risk-estimator--bananloop_full"
TASK_ID = "label-efficient-risk-estimator"
MANIFEST_SHA256 = "082da38fd191dc6524b72483388289c917f682f47fafb6ada966b6b716c3b5c0"
CANDIDATE_SOURCE_SHA = "543cb3db4151b793487e230006427ce7e1a08378"
TASK_SHA256 = "7fe491cec532818d52e699a6db6d87325bf421f280aa94a10f497a4afb06e12c"
IMAGE = "bananloop-are-labelrisk-public-dev:1.1.0"
IMAGE_ID = "sha256:14d2cd7c8f7b36314841805af2784620b406757f92ddc7603b8fcef2057c19e1"
RESOURCES = {"cpus": 8, "memory_mb": 14336, "gpus": 0, "storage_mb": 153600}
PRIOR_AUTH_SHA256 = "97b6f353046a9ed4c26a5c5c4b00a0391eaa78964053ad45073c694a97474b09"
PRIOR_AUTH_TASK = "task_bfa5dc0d75a8"
PRIOR_AUTH_DISPATCH = "ctx_4804adba327a"
OLD_RUNNER_SHA = "542b8279dd12eef7e4a2a80f95f7ba45b55b827f"
CURRENT_RUNNER_SHA = "58ae4fe67d96fe445930a63bf03dfadf07704b50"
EVALUATOR_FILE_SHA256 = {
    "public_dev_cli.py": "069f2eff330220c653e52217e007f7ba66f800b7c231e142c9705f4993bed69e",
    "public_labelrisk_dev.py": "bb5bc45f214a43e56a91e0c8501f5d786a1f6a2e79fc2750d2be78c3187933e4",
    "host_evaluator_proxy.py": "c08a7eaeb3a16990765ed3e659d12462bc9f83b4ea318c9db1af8c5417ec72ca",
    "host_evaluator_worker.py": "ae1fefaefe4f6168b90cedc4d25e0b28434e1a968e200a5053d23b9dd26b4fa6",
}
NESTED_EVALUATOR_SANDBOX = {
    "cpus": 1, "memory_mb": 2048, "network_mode": "none",
    "root_read_only": True, "tmpfs_mb": 512,
}


class SupplementalAdmissionError(ValueError):
    """A supplemental review plan failed one or more immutable bindings."""


def sha256_file(path: Path) -> str:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise SupplementalAdmissionError("pinned input must be a regular nonsymlink file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_source_text(path: Path) -> str:
    """Hash UTF-8 source with canonical LF newlines, independent of checkout EOL."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise SupplementalAdmissionError("pinned source must be a regular nonsymlink file")
    with path.open("r", encoding="utf-8", newline=None) as stream:
        canonical = stream.read().replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_separate_namespace(namespace: Path, original_roots: list[Path]) -> Path:
    raw = Path(namespace)
    if raw.is_symlink():
        raise SupplementalAdmissionError("supplemental namespace cannot be a symlink")
    target = raw.resolve(strict=False)
    if not target.is_absolute():
        raise SupplementalAdmissionError("supplemental namespace must be absolute")
    for root in original_roots:
        root_path = Path(root)
        if root_path.is_symlink():
            raise SupplementalAdmissionError("original series roots cannot be symlinks")
        resolved = root_path.resolve(strict=False)
        if target == resolved or target in resolved.parents or resolved in target.parents:
            raise SupplementalAdmissionError("supplemental namespace overlaps original series")
    return target


def _runtime_material_pins(descriptor: dict[str, Any]) -> dict[str, dict[str, str]]:
    declared = [
        ("public_fixture", descriptor.get("fixture_path"), descriptor.get("fixture_sha256")),
        ("runtime_contract", descriptor.get("mcp_contract_path"),
         descriptor.get("mcp_contract_file_sha256")),
        ("source_contract", descriptor.get("source_mcp_contract_path"),
         descriptor.get("source_mcp_contract_file_sha256")),
        ("source_task", str(Path(str(descriptor.get("source_task_root", ""))) / "task.toml"),
         descriptor.get("task_sha256")),
        ("safe_overlay_task", str(Path(str(descriptor.get("overlay_path", ""))) / "task.toml"),
         descriptor.get("overlay_task_sha256")),
    ]
    result: dict[str, dict[str, str]] = {}
    for label, raw_path, expected in declared:
        if not isinstance(raw_path, str) or not raw_path or not isinstance(expected, str):
            raise SupplementalAdmissionError(f"{label} path/hash pin is missing")
        path = Path(raw_path)
        observed = sha256_file(path)
        if observed != expected:
            raise SupplementalAdmissionError(f"{label} bytes differ from runtime descriptor pin")
        result[label] = {"path": str(path), "sha256": observed}
    return result


def assess_pair_comparability(
    *, original_arm_statuses: dict[str, str], batch_status: str,
    batch_frozen: bool, global_frozen: bool,
    original_runner_sha: str, supplemental_runner_sha: str,
    scorer_sha256: str, supplemental_scorer_sha256: str,
    image_id: str, supplemental_image_id: str,
    resources: dict[str, int], supplemental_resources: dict[str, int],
) -> dict[str, Any]:
    """Report comparability blockers; this function never emits a score or PASS."""
    reasons: list[str] = []
    if any(status.endswith("UNKNOWN") for status in original_arm_statuses.values()):
        reasons.append("an original paired arm is UNKNOWN")
    if batch_status != "TERMINAL" or not batch_frozen:
        reasons.append("original batch is not terminal and frozen")
    if not global_frozen:
        reasons.append("global series freeze is absent")
    if original_runner_sha != supplemental_runner_sha:
        reasons.append("trusted runner versions differ")
    if scorer_sha256 != supplemental_scorer_sha256:
        reasons.append("public scorer bytes differ")
    if image_id != supplemental_image_id:
        reasons.append("evaluator image IDs differ")
    if resources != supplemental_resources:
        reasons.append("frozen task resource envelopes differ")
    return {
        "schema": "bananloop-autonomous-v01-pair-comparability-v1",
        "status": "NOT_ESTABLISHED" if reasons else "ELIGIBLE_FOR_INDEPENDENT_REVIEW",
        "reasons": reasons,
        "scoring_performed": False,
        "result_claim": "NONE",
        "independent_review_required": True,
    }


def create_review_plan(
    *, manifest: dict[str, Any], namespace: Path, original_roots: list[Path],
    prior_authorization_path: Path, prior_authorization_request_path: Path,
    runtime_descriptor_path: Path, task_catalogue_path: Path,
    fresh_preflight_path: Path, trusted_runner_sha: str,
    evaluator_pins: dict[str, str], runtime_tree_sha256: str,
    created_at_utc: str,
) -> dict[str, Any]:
    """Validate fixed pins and create a non-executable supplemental review record."""
    if manifest.get("manifest_sha256") != MANIFEST_SHA256:
        raise SupplementalAdmissionError("frozen manifest SHA differs from approved source")
    digest = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    if digest != MANIFEST_SHA256 or manifest.get("candidate_source_sha") != CANDIDATE_SOURCE_SHA:
        raise SupplementalAdmissionError("frozen manifest digest or candidate source SHA mismatch")
    if manifest.get("model") != "gpt-6-luna" or manifest.get("reasoning") != "medium":
        raise SupplementalAdmissionError("model pin differs from existing authorization")
    if manifest.get("seconds_per_arm") != 3600 or manifest.get("call_limit_policy") != "OBSERVE_ONLY":
        raise SupplementalAdmissionError("deadline or usage policy differs from existing authorization")

    batch4 = next((b for b in manifest.get("dispatch_plan", {}).get("batches", [])
                   if b.get("batch_index") == 4), None)
    if not batch4 or ARM_ID not in batch4.get("arm_ids", []):
        raise SupplementalAdmissionError("approved arm is absent from frozen batch 4")
    entries = [x for x in manifest.get("tasks", [])
               if x.get("task", {}).get("task_id") == TASK_ID]
    if len(entries) != 1:
        raise SupplementalAdmissionError("frozen manifest must have exactly one pinned task entry")
    entry = entries[0]
    task = entry["task"]
    arms = [a for a in entry.get("arms", []) if a.get("system") == "bananloop_full"]
    if (len(arms) != 1 or arms[0].get("deadline_seconds") != 3600
            or arms[0].get("usage_policy") != "OBSERVE_ONLY"):
        raise SupplementalAdmissionError("single arm deadline/usage policy is not exact")
    if (task.get("task_sha256") != TASK_SHA256 or task.get("public_dev_image") != IMAGE
            or task.get("public_dev_image_id") != IMAGE_ID or task.get("resources") != RESOURCES):
        raise SupplementalAdmissionError("task image, task SHA, or resource fidelity mismatch")

    auth_path = Path(prior_authorization_path)
    auth = json.loads(auth_path.read_text(encoding="utf-8"))
    if sha256_file(auth_path) != PRIOR_AUTH_SHA256:
        raise SupplementalAdmissionError("prior user authorization bytes differ from approved record")
    # The immutable consumed grant uses the flat chat-authorization-v1 schema.
    # A derived audit grant has a nested scope; accept either representation while
    # retaining the SHA pin above and never treating either record as executable.
    auth_scope = auth.get("scope", {})
    provenance = auth.get("provenance", {})
    grant_task = provenance.get("original_authorization_task_id", auth.get("authorization_task_id"))
    grant_dispatch = provenance.get("original_dispatch_id", auth.get("dispatch_id"))
    grant_manifest = auth_scope.get("manifest_sha256", auth.get("manifest_sha256"))
    grant_source = auth_scope.get("candidate_source_sha", auth.get("candidate_source_sha"))
    grant_model = auth_scope.get("model", auth.get("model"))
    grant_reasoning = auth_scope.get("reasoning", auth.get("reasoning"))
    grant_deadline = auth_scope.get("seconds_per_arm", auth.get("seconds_per_arm"))
    grant_capacity = auth_scope.get("capacity", 1 if auth.get("sequential_only") is True else None)
    grant_stop_unknown = auth_scope.get("stop_on_unknown", auth.get("stop_on_unknown"))
    grant_usage = auth_scope.get("usage_policy", auth.get("usage_policy"))
    approved = auth_scope.get("approved_arm_ids", auth.get("approved_arm_ids", []))
    if (grant_task != PRIOR_AUTH_TASK or grant_dispatch != PRIOR_AUTH_DISPATCH
            or grant_manifest != MANIFEST_SHA256 or grant_source != CANDIDATE_SOURCE_SHA
            or grant_model != "gpt-6-luna" or grant_reasoning != "medium"
            or grant_deadline != 3600 or grant_capacity != 1 or grant_stop_unknown is not True
            or grant_usage != "OBSERVE_ONLY" or ARM_ID not in approved):
        raise SupplementalAdmissionError("existing chat authorization does not bind this exact arm/scope")
    request_path = Path(prior_authorization_request_path)
    if request_path.is_symlink() or not request_path.is_file():
        raise SupplementalAdmissionError("authorization request evidence is unavailable")

    catalogue = json.loads(Path(task_catalogue_path).read_text(encoding="utf-8"))
    cat_tasks = [x for x in catalogue.get("tasks", []) if x.get("task_id") == TASK_ID]
    if len(cat_tasks) != 1 or cat_tasks[0].get("resources") != RESOURCES:
        raise SupplementalAdmissionError("current catalogue resource contract differs")
    descriptor = json.loads(Path(runtime_descriptor_path).read_text(encoding="utf-8"))
    if (descriptor.get("task_id") != TASK_ID or descriptor.get("task_sha256") != TASK_SHA256
            or descriptor.get("public_dev_image_id") != IMAGE_ID):
        raise SupplementalAdmissionError("runtime descriptor task/image pins differ")
    runtime_materials = _runtime_material_pins(descriptor)
    descriptor_hash = sha256_file(Path(runtime_descriptor_path))
    preflight = json.loads(Path(fresh_preflight_path).read_text(encoding="utf-8"))
    if (preflight.get("manifest_sha256") != MANIFEST_SHA256
            or preflight.get("candidate_source_sha") != CANDIDATE_SOURCE_SHA
            or preflight.get("status") != "READY_FOR_INDEPENDENT_REVIEW"
            or preflight.get("blockers") != []
            or preflight.get("live_models_started") is not False
            or preflight.get("harbor_started") is not False):
        raise SupplementalAdmissionError("fresh manifest-bound offline preflight is not ready")
    if trusted_runner_sha != CURRENT_RUNNER_SHA:
        raise SupplementalAdmissionError("trusted runner SHA is not the reviewed current runtime pin")
    if len(runtime_tree_sha256) != 64 or any(c not in "0123456789abcdef" for c in runtime_tree_sha256):
        raise SupplementalAdmissionError("runtime tree SHA-256 is malformed")
    required_evaluator_files = {
        "public_dev_cli.py", "public_labelrisk_dev.py",
        "host_evaluator_proxy.py", "host_evaluator_worker.py",
    }
    if set(evaluator_pins) != required_evaluator_files or evaluator_pins != EVALUATOR_FILE_SHA256:
        raise SupplementalAdmissionError("evaluator file hashes differ from reviewed exact pins")
    evaluator_paths = {
        "public_dev_cli.py": Path(__file__).resolve().parents[1] / "autoresearchexam/public_dev_cli.py",
        "public_labelrisk_dev.py": Path(__file__).resolve().parents[1] / "autoresearchexam/public_labelrisk_dev.py",
        "host_evaluator_proxy.py": Path(__file__).with_name("host_evaluator_proxy.py"),
        "host_evaluator_worker.py": Path(__file__).with_name("host_evaluator_worker.py"),
    }
    if {name: sha256_source_text(path) for name, path in evaluator_paths.items()} != EVALUATOR_FILE_SHA256:
        raise SupplementalAdmissionError("checked out evaluator files differ from reviewed exact pins")

    target = _safe_separate_namespace(namespace, original_roots)
    if target.exists():
        raise SupplementalAdmissionError("supplemental namespace must be fresh and unused")
    return {
        "schema": "bananloop-autonomous-v01-supplemental-single-arm-review-v1",
        "status": "PREPARED_FOR_INDEPENDENT_REVIEW_NOT_EXECUTABLE",
        "created_at_utc": created_at_utc,
        "namespace": str(target),
        "scope": {
            "arm_ids": [ARM_ID], "arm_count": 1, "task_id": TASK_ID,
            "manifest_sha256": MANIFEST_SHA256, "candidate_source_sha": CANDIDATE_SOURCE_SHA,
            "original_batch_index_reference_only": 4, "supplemental_only": True,
            "model": "gpt-6-luna", "reasoning": "medium", "seconds_per_arm": 3600,
            "capacity": 1, "usage_policy": "OBSERVE_ONLY", "stop_on_unknown": True,
            "scoring": "PROHIBITED", "pair_comparability": "NOT_ESTABLISHED",
            "batches_5_to_8": "NOT_AUTHORIZED",
        },
        "comparability_evidence": assess_pair_comparability(
            original_arm_statuses={
                "label-efficient-risk-estimator--codex_direct": "INTERRUPTED_UNKNOWN",
                "label-efficient-risk-estimator--bananloop_full": "NOT_LAUNCHED",
            },
            batch_status="STOPPED_UNKNOWN", batch_frozen=False, global_frozen=False,
            original_runner_sha=OLD_RUNNER_SHA, supplemental_runner_sha=trusted_runner_sha,
            scorer_sha256=EVALUATOR_FILE_SHA256["public_labelrisk_dev.py"],
            supplemental_scorer_sha256=evaluator_pins["public_labelrisk_dev.py"],
            image_id=IMAGE_ID, supplemental_image_id=preflight["observed_image_id"],
            resources=RESOURCES, supplemental_resources=preflight["resources"],
        ),
        "bindings": {
            "prior_user_authorization": {"sha256": PRIOR_AUTH_SHA256,
                "task_id": PRIOR_AUTH_TASK, "dispatch_id": PRIOR_AUTH_DISPATCH,
                "authorization_provenance": "user authorization via chat, executed by agent",
                "grant_is_consumed": True, "grant_reuse": "PROHIBITED"},
            "frozen_manifest_sha256": MANIFEST_SHA256,
            "candidate_source_sha": CANDIDATE_SOURCE_SHA,
            "trusted_runner_sha": trusted_runner_sha,
            "previous_runner_sha": OLD_RUNNER_SHA,
            "runtime_tree_sha256": runtime_tree_sha256,
            "runtime_descriptor_sha256": descriptor_hash,
            "runtime_materials": runtime_materials,
            "task_sha256": TASK_SHA256, "image": IMAGE, "image_id": IMAGE_ID,
            "resources": RESOURCES, "evaluator_file_sha256": dict(sorted(evaluator_pins.items())),
            "nested_evaluator_sandbox": dict(NESTED_EVALUATOR_SANDBOX),
            "fresh_preflight_sha256": sha256_file(Path(fresh_preflight_path)),
        },
        "guardrails": {
            "creates_no_original_reservation": True, "writes_no_original_receipts": True,
            "launch_enabled": False, "scoring_enabled": False,
            "requires_independent_reviewer_approval": True,
            "requires_new_unused_supplemental_one_time_admission": True,
            "candidate_has_docker_socket": False,
            "resource_contract": {"cpus": 8, "memory_mb": 14336, "gpus": 0,
                                  "storage_mb": 153600},
            "history_unknowns_preserved": True,
        },
    }


def create_single_arm_preflight(
    *, manifest_path: Path, candidate_checkout: Path, runtime_descriptor_path: Path,
    task_catalogue_path: Path, docker_binary: str, harbor_binary: Path,
    codex_auth_status: str | None, codex_version: str | None,
    generated_at_utc: str,
) -> dict[str, Any]:
    """Capture fresh single-task host readiness without invoking a model/evaluator."""
    from . import runner

    manifest_file = Path(manifest_path)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    digest = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    if (manifest.get("manifest_sha256") != MANIFEST_SHA256 or digest != MANIFEST_SHA256
            or manifest.get("candidate_source_sha") != CANDIDATE_SOURCE_SHA):
        raise SupplementalAdmissionError("preflight manifest/source pin mismatch")
    checkout = Path(candidate_checkout)
    if checkout.is_symlink() or not checkout.is_dir():
        raise SupplementalAdmissionError("candidate checkout is missing or unsafe")
    try:
        source_sha = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                                    check=True, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(checkout), "status", "--porcelain",
                                "--untracked-files=all"], check=True, capture_output=True,
                               text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SupplementalAdmissionError("candidate source checkout could not be verified") from exc
    if source_sha != CANDIDATE_SOURCE_SHA or dirty:
        raise SupplementalAdmissionError("candidate source checkout differs from frozen source pin")
    task = next((x for x in json.loads(Path(task_catalogue_path).read_text(encoding="utf-8"))
                 .get("tasks", []) if x.get("task_id") == TASK_ID), None)
    descriptor = json.loads(Path(runtime_descriptor_path).read_text(encoding="utf-8"))
    if (task is None or task.get("resources") != RESOURCES or task.get("task_sha256") != TASK_SHA256
            or task.get("public_dev_image_id") != IMAGE_ID):
        raise SupplementalAdmissionError("catalogue does not satisfy the pinned task/resource contract")
    if (descriptor.get("task_id") != TASK_ID or descriptor.get("task_sha256") != TASK_SHA256
            or descriptor.get("public_dev_image_id") != IMAGE_ID):
        raise SupplementalAdmissionError("runtime descriptor differs from task/image pins")
    runtime_materials = _runtime_material_pins(descriptor)
    observed_image = runner.inspect_docker_image(IMAGE, docker_binary=docker_binary)
    blockers: list[str] = []
    if observed_image != IMAGE_ID:
        blockers.append("pinned LabelRisk image ID could not be verified on this Docker daemon")
    try:
        docker_info = subprocess.run([docker_binary, "info", "--format",
                                      "{{.ServerVersion}}|{{.DockerRootDir}}"],
                                     check=True, capture_output=True, text=True, timeout=15)
        daemon_version, daemon_root = docker_info.stdout.strip().split("|", 1)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        daemon_version, daemon_root = None, None
        blockers.append("Docker daemon identity query failed")
    capacity = runner.host_capacity_report()
    if capacity.get("conservative_arm_slots", 0) < 1:
        blockers.append("host resource envelope cannot admit one pinned arm")
    if codex_auth_status != "Logged in using ChatGPT":
        blockers.append("Codex subscription authentication is not verified")
    if codex_version is None:
        blockers.append("Codex CLI version is not frozen")
    harbor_version = runner.inspect_harbor(Path(harbor_binary))
    if harbor_version is None:
        blockers.append("pinned Harbor executable/version is unavailable")
    repo_root = Path(__file__).resolve().parents[2]
    evaluator_paths = {
        "public_dev_cli.py": repo_root / "benchmarks/autoresearchexam/public_dev_cli.py",
        "public_labelrisk_dev.py": repo_root / "benchmarks/autoresearchexam/public_labelrisk_dev.py",
        "host_evaluator_proxy.py": repo_root / "benchmarks/autonomous_v01/host_evaluator_proxy.py",
        "host_evaluator_worker.py": repo_root / "benchmarks/autonomous_v01/host_evaluator_worker.py",
    }
    observed_evaluator_pins = {name: sha256_source_text(path) for name, path in evaluator_paths.items()}
    if observed_evaluator_pins != EVALUATOR_FILE_SHA256:
        blockers.append("evaluator source files differ from exact reviewed pins")
    labelrisk_source = evaluator_paths["public_labelrisk_dev.py"].read_text(encoding="utf-8")
    no_socket = "docker.sock" not in labelrisk_source and "/var/run/docker.sock" not in labelrisk_source
    isolated = ('"--network", "none"' in labelrisk_source
                and '"--read-only"' in labelrisk_source
                and '"--memory", "2g", "--cpus", "1"' in labelrisk_source
                and "--privileged" not in labelrisk_source)
    if not no_socket or not isolated:
        blockers.append("candidate evaluator sandbox socket/network/resource isolation is not verified")
    return {
        "schema": "bananloop-autonomous-v01-supplemental-host-preflight-v1",
        "status": "PREP_BLOCKED" if blockers else "READY_FOR_INDEPENDENT_REVIEW",
        "generated_at_utc": generated_at_utc,
        "manifest_sha256": MANIFEST_SHA256,
        "candidate_source_sha": CANDIDATE_SOURCE_SHA,
        "arm_ids": [ARM_ID], "capacity": 1, "seconds_per_arm": 3600,
        "task_sha256": TASK_SHA256, "runtime_descriptor_sha256": sha256_file(Path(runtime_descriptor_path)),
        "runtime_materials": runtime_materials,
        "task_catalogue_file_sha256": sha256_file(Path(task_catalogue_path)),
        "image": IMAGE, "expected_image_id": IMAGE_ID, "observed_image_id": observed_image,
        "resources": dict(RESOURCES),
        "nested_evaluator_sandbox": dict(NESTED_EVALUATOR_SANDBOX),
        "evaluator_file_sha256": dict(sorted(observed_evaluator_pins.items())),
        "docker_daemon": {"server_version": daemon_version, "root": daemon_root},
        "host_capacity": capacity,
        "codex_auth_status": codex_auth_status, "codex_version": codex_version,
        "harbor_version": harbor_version,
        "candidate_has_docker_socket": not no_socket,
        "live_models_started": False, "harbor_started": False, "ai_judge_started": False,
        "blockers": blockers,
    }
