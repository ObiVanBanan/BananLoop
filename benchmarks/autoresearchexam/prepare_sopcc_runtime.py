"""Produce a fresh SOPCC descriptor and exact offline preflight receipt.

This is deliberately scoped to the pinned public SOPCC image/runtime.  It
never starts Harbor or a model; Docker is queried only for local image identity.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from benchmarks.autonomous_v01.runner import validate_task_runtime_descriptors
from benchmarks.autoresearchexam.build_sopcc_fixture import build_fixture
from benchmarks.autoresearchexam.prepare_safe_harbor_task import (
    prepare_overlay, validate_local_public_dev_overlay,
)
from benchmarks.autoresearchexam.public_mcp_contract import validate_public_mcp_contract


TASK_ID = "sopcc-online-chance-constrained-policy"
IMAGE_TAG = "bananloop-are-sopcc-public-dev:2026-12-05-retry"
IMAGE_ID = "sha256:05b5860b99eb49e4d40b3d9053e0a5179793d79e9184bfcddf006f9b247f3f4b"
IMAGE_CONFIG = "sha256:982e54b58632efd2d910b2b20a9fa108b8204eb89f75a60b1d47e5758f055978"
IMAGE_MANIFEST = "sha256:bfc289513b7b4da0586a6e2acea4f334e30178c3cf7b186a642fc6b3b2fecb3f"
PUBLIC_SOURCE_REVISION = "23c0d92e11af1dea821f972b5f0a739060958002"
PINNED_RUNTIME_BASE = "f9d182d02907da13305212a9288ed18df6d3efec"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_regular(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"required input is missing or symlinked: {path}")
    return path.read_bytes()


def _catalogue(repo: Path) -> tuple[dict[str, Any], str, str, dict[str, Any]]:
    raw = _read_regular(repo / "benchmarks/autonomous_v01/task-catalogue.json")
    value = json.loads(raw)
    stored = value.pop("catalogue_sha256", None)
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False).encode()
    calculated = sha(canonical)
    if stored != calculated:
        raise ValueError("frozen task catalogue digest is invalid")
    matches = [t for t in value["tasks"] if t.get("task_id") == TASK_ID]
    if len(matches) != 1:
        raise ValueError("SOPCC task is not uniquely pinned in the frozen catalogue")
    return value, sha(raw), calculated, matches[0]


def _image_check(tag: str, expected_id: str) -> None:
    if tag != IMAGE_TAG or expected_id != IMAGE_ID:
        raise ValueError("SOPCC image tag/ID differs from the verified patched image")
    run = subprocess.run(["docker", "image", "inspect", tag, "--format", "{{.Id}}"],
                         check=True, capture_output=True, text=True)
    if run.stdout.strip() != expected_id:
        raise ValueError("local patched SOPCC image ID does not match the frozen pin")


def _exact_checkout(repo: Path, expected_source_sha: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", expected_source_sha) is None:
        raise ValueError("expected source SHA must be a full lowercase Git SHA")
    if repo != Path(__file__).resolve().parents[2]:
        raise ValueError("run the producer from the checkout being verified")
    git = ["git", "-C", str(repo)]
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()
    if head != expected_source_sha:
        raise ValueError("repository HEAD differs from the expected source SHA")
    if subprocess.run([*git, "status", "--porcelain", "--untracked-files=all"],
                      check=True, capture_output=True, text=True).stdout.strip():
        raise ValueError("repository checkout must be clean")
    if subprocess.run([*git, "merge-base", "--is-ancestor", PINNED_RUNTIME_BASE, head],
                      check=False, capture_output=True).returncode:
        raise ValueError("repository must descend from the pinned BL-044 runtime base")
    return head


def produce(*, repo: Path, source_task: Path, contract_path: Path,
            verified_runtime_root: Path, output_root: Path, expected_source_sha: str,
            image_tag: str = IMAGE_TAG,
            image_id: str = IMAGE_ID) -> dict[str, Any]:
    repo = repo.expanduser()
    if repo.is_symlink():
        raise ValueError("repository input must not be a symlink")
    repo = repo.resolve(strict=True)
    source_task = source_task.expanduser().absolute()
    contract_path = contract_path.expanduser().absolute()
    verified_runtime_root = verified_runtime_root.expanduser().absolute()
    output_root = output_root.expanduser().absolute()
    if any(p.is_symlink() for p in (source_task, contract_path, verified_runtime_root, output_root)):
        raise ValueError("SOPCC descriptor roots and inputs must not be symlinks")
    if output_root.exists():
        raise ValueError("runtime output must be new; refusing overwrite")
    head = _exact_checkout(repo, expected_source_sha)
    revision = subprocess.run(["git", "-C", str(source_task), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
    if revision != PUBLIC_SOURCE_REVISION:
        raise ValueError("public task source is not at its pinned revision")
    catalogue, catalogue_file_sha, catalogue_sha, task = _catalogue(repo)
    if task.get("public_dev_image") != image_tag or task.get("public_dev_image_id") != image_id:
        raise ValueError("catalogue image pin differs from requested SOPCC image")
    _image_check(image_tag, image_id)

    other_tasks = [t for t in catalogue["tasks"] if t["task_id"] != TASK_ID]
    blockers = validate_task_runtime_descriptors(verified_runtime_root, other_tasks)
    if blockers:
        raise ValueError("stock runtime descriptors failed validation: " + "; ".join(blockers))
    input_hashes = {}
    for task_item in other_tasks:
        name = f"{task_item['task_id']}.json"
        raw = _read_regular(verified_runtime_root / name)
        input_hashes[name] = sha(raw)

    contract_raw = _read_regular(contract_path)
    contract = validate_public_mcp_contract(
        json.loads(contract_raw), task_id=TASK_ID, task_version=task["version"],
        task_sha256=task["task_sha256"], task_instruction_sha256=task["instruction_sha256"],
    )
    attestation_path = repo / "benchmarks/autoresearchexam/public-evaluator-attestations/sopcc-online-chance-constrained-policy.json"
    attestation_raw = _read_regular(attestation_path)
    provenance_path = repo / "docs/reviews/evidence/bl044-sopcc-public-build-20261205/patched-build-provenance.json"
    provenance_raw = _read_regular(provenance_path)
    provenance = json.loads(provenance_raw)
    prov_image = provenance["artifacts"]
    attested = json.loads(attestation_raw)["local_runtime_image_provenance"]
    comparison_path = provenance_path.parent / prov_image["comparison_path"]
    comparison_raw = _read_regular(comparison_path)
    comparison = json.loads(comparison_raw)
    build_comparison = comparison["comparison"]
    input_manifest_path = provenance_path.parent / provenance["inputs"]["manifest_path"]
    input_manifest_raw = _read_regular(input_manifest_path)
    build_configs = {item.get("config_sha256") for item in comparison["builds"]}
    build_manifests = {item.get("oci_manifest_sha256") for item in comparison["builds"]}
    if (prov_image.get("local_docker_image_id") != image_id
            or prov_image.get("image_config_sha256") != IMAGE_CONFIG
            or prov_image.get("oci_manifest_sha256") != IMAGE_MANIFEST
            or not prov_image.get("two_build_match")
            or sha(comparison_raw) != prov_image.get("comparison_sha256")
            or sha(input_manifest_raw) != provenance["inputs"].get("manifest_sha256")
            or attested.get("canonical_public_context_manifest_sha256") != sha(input_manifest_raw)
            or comparison.get("source_commit") != PUBLIC_SOURCE_REVISION
            or build_comparison.get("independent_no_cache_builds") != 2
            or not build_comparison.get("image_config_match")
            or not build_comparison.get("oci_manifest_match")
            or not build_comparison.get("rootfs_layers_match")
            or build_configs != {IMAGE_CONFIG}
            or build_manifests != {IMAGE_MANIFEST}
            or build_comparison.get("docker_import_image_id") != image_id
            or attested.get("image_id") != image_id
            or f"sha256:{attested.get('oci_manifest_sha256')}" != IMAGE_MANIFEST
            or attested.get("evidence_sha256") != sha(provenance_raw)):
        raise ValueError("patched image provenance/attestation does not verify")

    output_root.mkdir(mode=0o700, parents=True)
    (output_root / "fixtures").mkdir(mode=0o700)
    (output_root / "overlays").mkdir(mode=0o700)
    fixture_path = output_root / "fixtures/sopcc-evaluator.fixture.json"
    fixture_info = build_fixture(repo=repo, source_task=source_task,
                                 mcp_contract=contract_path, out=fixture_path)
    overlay_path = output_root / "overlays" / TASK_ID
    overlay_info = prepare_overlay(source_task.parent, TASK_ID, overlay_path,
                                   local_public_dev_only=True)
    validate_local_public_dev_overlay(source_task, overlay_path, task_id=TASK_ID,
                                      public_output_path=task["adapter"]["public_output_path"])

    descriptor = {
        "schema": "bananloop-autonomous-v01-task-runtime-v1", "task_id": TASK_ID,
        "adapter_id": task["adapter"]["adapter_id"],
        "candidate_path": task["adapter"]["candidate_path"],
        "task_sha256": task["task_sha256"], "instruction_sha256": task["instruction_sha256"],
        "source_task_root": str(source_task), "fixture_path": str(fixture_path),
        "fixture_sha256": fixture_info["fixture_sha256"],
        "overlay_path": str(overlay_path),
        "overlay_task_sha256": overlay_info["overlay_task_sha256"],
        "public_dev_image": image_tag, "public_dev_image_id": image_id,
        "dev_command": ["python", "-m", "benchmarks.autoresearchexam.public_dev_cli",
                        "score", "--task-id", TASK_ID, "--candidate", task["adapter"]["candidate_path"],
                        "--source-task", str(source_task), "--image", image_tag,
                        "--image-id", image_id, "--timeout-seconds", "3600"],
        "mcp_contract_path": str(contract_path), "mcp_contract_file_sha256": sha(contract_raw),
        "mcp_contract_sha256": contract["contract_sha256"],
        "source_mcp_contract_path": str(contract_path),
        "source_mcp_contract_file_sha256": sha(contract_raw),
        "config_builder_command": ["{python}", "-m", "benchmarks.autoresearchexam.prepare_autonomous_task_job",
            "--repo", "{repo}", "--state-dir", "{state_dir}", "--campaign-id", "{campaign_id}",
            "--role-registry", "{role_registry}", "--source-task", "{source_task}",
            "--fixture-path", "{fixture}", "--overlay", "{overlay}", "--mcp-contract-path", "{mcp_contract_path}",
            "--jobs-dir", "{jobs_dir}", "--output-dir", "{output_dir}", "--task-id", TASK_ID,
            "--deadline-epoch", "{deadline_epoch}"],
        "protocol_review_attestation_path": str(attestation_path),
        "protocol_review_attestation_sha256": sha(attestation_raw),
    }
    desc_path = output_root / f"{TASK_ID}.json"
    desc_path.write_text(json.dumps(descriptor, sort_keys=True, indent=2) + "\n")
    blockers = validate_task_runtime_descriptors(output_root, [task])
    if blockers:
        raise ValueError("generated SOPCC descriptor failed validation: " + "; ".join(blockers))
    for task_item in other_tasks:
        name = f"{task_item['task_id']}.json"
        shutil.copyfile(verified_runtime_root / name, output_root / name)
    blockers = validate_task_runtime_descriptors(output_root, catalogue["tasks"])
    if blockers:
        raise ValueError("12-task runtime failed validation: " + "; ".join(blockers))
    result = {
        "schema": "bl044-sopcc-runtime-production-v1", "source_commit": head,
        "public_task_revision": revision, "catalogue_file_sha256": catalogue_file_sha,
        "catalogue_sha256": catalogue_sha, "public_contract_file_sha256": sha(contract_raw),
        "public_contract_sha256": contract["contract_sha256"],
        "fixture_sha256": fixture_info["fixture_sha256"],
        "fixture_bundle_sha256": fixture_info["evaluator_bundle_sha256"],
        "sopcc_descriptor_sha256": sha(desc_path.read_bytes()),
        "attestation_sha256": sha(attestation_raw), "image_tag": image_tag,
        "image_id": image_id, "image_config_sha256": IMAGE_CONFIG,
        "image_manifest_sha256": IMAGE_MANIFEST,
        "build_comparison_sha256": sha(comparison_raw),
        "public_input_manifest_sha256": sha(input_manifest_raw),
        "runtime_root": str(output_root),
        "descriptor_inputs": {**input_hashes, desc_path.name: sha(desc_path.read_bytes())},
        "other_descriptor_inputs": input_hashes,
        "other_descriptors_are_committed": False,
        "ordinary_overlay_task_sha256": overlay_info["overlay_task_sha256"],
        "validated_task_count": 12, "blockers": [], "provider_calls": 0,
        "private_grader_calls": 0, "harbor_started": False, "live_models_started": False,
        "ai_judge_started": False,
        "source_exposure_disclosure": "internal non-RPDI diagnostic only; no independent/holdout acceptance claim",
    }
    (output_root / "runtime-production-receipt.json").write_text(
        json.dumps(result, sort_keys=True, indent=2) + "\n")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--expected-source-sha", required=True)
    parser.add_argument("--source-task", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--verified-runtime-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = produce(repo=args.repo, source_task=args.source_task,
                         contract_path=args.contract,
                         verified_runtime_root=args.verified_runtime_root,
                         output_root=args.output_root,
                         expected_source_sha=args.expected_source_sha)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError,
            subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
