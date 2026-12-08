"""Fail-closed, manifest-bound authorization for a future ARE production series.

This module verifies an owner-issued Ed25519 receipt against the protected
public trust policy used by the repository's signed-evidence framework. It
does not create keys, authorize itself, or launch any model/evaluator work.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from benchmarks.autonomous_v01.runner import ARM_SECONDS, EXPECTED_TASK_COUNT, TASK_IDS, canonical_sha
from benchmarks.v02_full.evidence import (
    EvidenceError, SignedEvidence, canonical_bytes, load_trust_policy,
)

AUTHORIZATION_SCHEMA = "bananloop-autonomous-v01-series-authorization-request-v1"
AUTHORIZER_ROLE = "ARE_AUTONOMOUS_V01_AUTHORIZER"
SERIES_SCOPE = "ARE_AUTONOMOUS_V01_NON_RPDI14_DIAGNOSTIC"
MAX_PREFLIGHT_AGE_SECONDS = 3600


class SeriesAdmissionError(ValueError):
    """The frozen inputs or owner receipt do not admit production dispatch."""


def sha256_file(path: Path) -> str:
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise SeriesAdmissionError(f"required regular file missing or unsafe: {target}")
    return hashlib.sha256(target.read_bytes()).hexdigest()


def sha256_tree(path: Path) -> str:
    """Digest every regular runtime input and reject symlinks/unsafe entries."""
    root = Path(path)
    if root.is_symlink() or not root.is_dir():
        raise SeriesAdmissionError("runtime root must be a regular directory")
    rows = []
    for item in sorted(root.rglob("*"), key=lambda value: value.relative_to(root).as_posix()):
        if item.is_symlink():
            raise SeriesAdmissionError(f"runtime tree contains symlink: {item.relative_to(root)}")
        if item.is_dir():
            continue
        if not item.is_file():
            raise SeriesAdmissionError(f"runtime tree contains a non-file entry: {item.relative_to(root)}")
        raw = item.read_bytes()
        rows.append({"path": item.relative_to(root).as_posix(),
                     "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)})
    return canonical_sha(rows)


def build_launch_configuration(*, manifest_path: Path, preflight_path: Path,
                               candidate_checkout: Path, runtime_root: Path,
                               codex_binary: str, harbor_binary: Path,
                               python_binary: str, trust_policy_path: Path,
                               state_root: Path, result_root: Path,
                               archive_root: Path) -> dict[str, Any]:
    """Return the non-secret, exact launch inputs to be approved and hashed."""
    raw_paths = (Path(manifest_path), Path(preflight_path), Path(candidate_checkout),
                 Path(runtime_root), Path(harbor_binary), Path(trust_policy_path),
                 Path(state_root), Path(result_root), Path(archive_root))
    if any(path.is_symlink() for path in raw_paths):
        raise SeriesAdmissionError("launch inputs must not be symlinks")
    (manifest_path, preflight_path, candidate_checkout, runtime_root,
     harbor_binary) = (path.resolve(strict=True) for path in raw_paths[:5])
    trust_policy_path = raw_paths[5].resolve(strict=False)
    state_root, result_root, archive_root = (path.resolve(strict=False) for path in raw_paths[6:])
    manifest = _read_object(manifest_path, "manifest")
    return {
        "schema": "bananloop-autonomous-v01-production-launch-v1",
        "command": [python_binary, "-m", "benchmarks.autonomous_v01.runner", "execute",
                    "--manifest", str(manifest_path), "--preflight", str(preflight_path),
                    "--candidate-checkout", str(candidate_checkout),
                    "--runtime-root", str(runtime_root), "--authorization", "owner-receipt.json",
                    "--trust-policy", str(trust_policy_path), "--state-root", str(state_root),
                    "--result-root", str(result_root), "--archive-root", str(archive_root),
                    "--codex-binary", codex_binary, "--harbor-binary", str(harbor_binary)],
        "manifest_sha256": manifest.get("manifest_sha256"),
        "preflight_file_sha256": sha256_file(preflight_path),
        "candidate_source_sha": manifest.get("candidate_source_sha"),
        "runtime_root": str(runtime_root),
        "runtime_tree_sha256": sha256_tree(runtime_root),
        "trust_policy_path": str(trust_policy_path),
        "series_state_root": str(state_root),
        "series_result_root": str(result_root),
        "series_archive_root": str(archive_root),
        "codex_binary": codex_binary,
        "harbor_binary": str(harbor_binary),
        "python_binary": python_binary,
        "model": manifest.get("model"),
        "reasoning": manifest.get("reasoning"),
        "arm_count": EXPECTED_TASK_COUNT * 2,
        "task_ids": sorted(TASK_IDS),
        "seconds_per_arm": ARM_SECONDS,
        "usage_policy": "OBSERVE_ONLY",
        "paid_api": False,
        "provider_fallback": False,
        "judge_policy": "after_all_24_arms_terminal_and_frozen",
        "scope": SERIES_SCOPE,
    }


def build_authorization_request(*, manifest_path: Path, preflight_path: Path,
                               candidate_checkout: Path, runtime_root: Path,
                               codex_binary: str, harbor_binary: Path,
                               python_binary: str, launch_id: str,
                               state_root: Path, result_root: Path, archive_root: Path,
                               trust_policy_path: Path | None,
                               expires_at: str) -> dict[str, Any]:
    """Create the exact approval request; it is not an authorization receipt."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}", launch_id):
        raise SeriesAdmissionError("launch_id must be a unique 8-128 character identifier")
    expiry = _timestamp(expires_at, "expires_at")
    configuration = build_launch_configuration(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, trust_policy_path=trust_policy_path,
        state_root=state_root, result_root=result_root, archive_root=archive_root,
    )
    if Path(result_root).exists() or Path(archive_root).exists():
        raise SeriesAdmissionError("approved result/archive roots must be new")
    manifest = _read_object(Path(manifest_path), "manifest")
    preflight = _read_object(Path(preflight_path), "preflight")
    _validate_manifest(manifest)
    preflight_bound = (preflight.get("schema") == "bananloop-autonomous-v01-preflight-v1"
                       and preflight.get("manifest_sha256") == manifest["manifest_sha256"]
                       and preflight.get("candidate_source_sha") == manifest.get("candidate_source_sha"))
    preflight_ready = preflight_bound and _valid_ready_preflight(
        preflight, manifest_sha=manifest["manifest_sha256"],
        source_sha=manifest["candidate_source_sha"], now=datetime.now(timezone.utc),
    )
    if expiry <= datetime.now(timezone.utc):
        raise SeriesAdmissionError("authorization request expiry must be in the future")
    trust_policy_sha = None
    authorizer_key_id = None
    if trust_policy_path is not None:
        try:
            policy, trust_policy_sha = load_trust_policy(trust_policy_path)
            eligible = [signer.key_id for signer in policy.signers.values()
                        if not signer.revoked
                        and signer.permitted_roles == frozenset({AUTHORIZER_ROLE})]
            if len(eligible) == 1:
                authorizer_key_id = eligible[0]
        except (OSError, EvidenceError, ValueError):
            trust_policy_sha = None
    ready = bool(preflight_ready and trust_policy_sha and authorizer_key_id)
    request = {
        "schema": AUTHORIZATION_SCHEMA,
        "status": ("READY_FOR_OWNER_REVIEW" if ready else
                   "REVIEW_ONLY_BLOCKED_PREFLIGHT" if not preflight_ready else
                   "REVIEW_ONLY_TRUST_ANCHOR_UNAVAILABLE"),
        "ready_to_authorize": ready,
        "preflight_status": preflight.get("status"),
        "preflight_blockers": preflight.get("blockers", []),
        "preflight_binding_valid": bool(preflight_bound),
        "trust_policy_sha256": trust_policy_sha,
        "authorizer_key_id": authorizer_key_id,
        "scope": SERIES_SCOPE,
        "launch_id": launch_id,
        "manifest_sha256": manifest["manifest_sha256"],
        "preflight_sha256": sha256_file(Path(preflight_path)),
        "source_commit": manifest["candidate_source_sha"],
        "launch_configuration": configuration,
        "launch_configuration_sha256": canonical_sha(configuration),
        "execution_policy": {
            "arm_count": EXPECTED_TASK_COUNT * 2,
            "seconds_per_arm": ARM_SECONDS,
            "usage_policy": "OBSERVE_ONLY",
            "paid_api": False,
            "provider_fallback": False,
            "hard_call_or_iteration_cap": False,
            "scoring": "after_all_24_arms_terminal_and_frozen",
            "rpdi14_authorization": "NOT_GRANTED_OR_IMPLIED",
        },
        "expires_at": expiry.isoformat().replace("+00:00", "Z"),
        "notice": "Approval is valid only for this exact manifest, preflight, source, command and policy.",
    }
    if ready:
        payload = authorization_signing_payload(request)
        request["receipt_payload"] = payload
        request["receipt_subject_sha256"] = canonical_sha(payload)
    return request


def authorization_signing_payload(request: dict[str, Any]) -> dict[str, str]:
    """Return the exact string payload the trusted owner must sign."""
    if request.get("ready_to_authorize") is not True:
        raise SeriesAdmissionError("blocked preflight request is review-only and cannot be signed")
    policy = request.get("execution_policy")
    if not isinstance(policy, dict):
        raise SeriesAdmissionError("authorization request has no execution policy")
    return {
        "manifest_sha256": str(request.get("manifest_sha256")),
        "preflight_sha256": str(request.get("preflight_sha256")),
        "source_commit": str(request.get("source_commit")),
        "launch_configuration_sha256": str(request.get("launch_configuration_sha256")),
        "launch_id": str(request.get("launch_id")),
        "expires_at": str(request.get("expires_at")),
        "trust_policy_sha256": str(request.get("trust_policy_sha256")),
        "authorizer_key_id": str(request.get("authorizer_key_id")),
        "execution_policy_sha256": canonical_sha(policy),
    }


def _read_object(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise SeriesAdmissionError(f"{label} is missing or unsafe")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SeriesAdmissionError(f"{label} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise SeriesAdmissionError(f"{label} must be a JSON object")
    return value


def _timestamp(value: str, label: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise SeriesAdmissionError(f"{label} must be an ISO timestamp with timezone") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise SeriesAdmissionError(f"{label} must include a timezone")
    return result.astimezone(timezone.utc)


def _valid_ready_preflight(preflight: dict[str, Any], *, manifest_sha: str,
                           source_sha: str, now: datetime,
                           require_fresh: bool = True) -> bool:
    if (preflight.get("schema") != "bananloop-autonomous-v01-preflight-v1"
            or preflight.get("status") != "READY_NON_RPDI_DIAGNOSTIC"
            or preflight.get("blockers") != []
            or preflight.get("manifest_sha256") != manifest_sha
            or preflight.get("candidate_source_sha") != source_sha
            or preflight.get("eligible_task_ids") != sorted(TASK_IDS)
            or preflight.get("planned_distinct_tasks") != EXPECTED_TASK_COUNT
            or preflight.get("arms") != EXPECTED_TASK_COUNT * 2
            or preflight.get("arm_deadline_seconds") != ARM_SECONDS
            or preflight.get("call_limit_policy") != "OBSERVE_ONLY"):
        return False
    if not require_fresh:
        return True
    try:
        stamp = _timestamp(preflight.get("generated_at"), "preflight generated_at")
    except SeriesAdmissionError:
        return False
    age = (now.astimezone(timezone.utc) - stamp).total_seconds()
    return 0 <= age <= MAX_PREFLIGHT_AGE_SECONDS


def _validate_manifest(manifest: dict[str, Any]) -> None:
    digest = canonical_sha({k: v for k, v in manifest.items() if k != "manifest_sha256"})
    if (manifest.get("schema") != "bananloop-autonomous-v01-experiment-manifest-v1"
            or manifest.get("kind") != "ARE_PREPARATION_ONLY"
            or manifest.get("launch_authorized") is not False
            or manifest.get("manifest_sha256") != digest
            or manifest.get("seconds_per_arm") != ARM_SECONDS
            or manifest.get("call_limit_policy") != "OBSERVE_ONLY"
            or manifest.get("judge_policy") != "after_all_24_arms_terminal_and_frozen"):
        raise SeriesAdmissionError("manifest is not a valid frozen ARE preparation manifest")
    entries = manifest.get("tasks")
    if not isinstance(entries, list) or len(entries) != EXPECTED_TASK_COUNT:
        raise SeriesAdmissionError("manifest must contain exactly 12 task pairs")
    ids, arms = [], []
    for pair in entries:
        if not isinstance(pair, dict) or not isinstance(pair.get("task"), dict):
            raise SeriesAdmissionError("malformed manifest pair")
        task_id = pair["task"].get("task_id")
        if not isinstance(task_id, str):
            raise SeriesAdmissionError("manifest task ID missing")
        ids.append(task_id)
        pair_arms = pair.get("arms")
        if (not isinstance(pair_arms, list) or len(pair_arms) != 2
                or {item.get("system") for item in pair_arms if isinstance(item, dict)}
                != {"codex_direct", "bananloop_full"}
                or any(item.get("deadline_seconds") != ARM_SECONDS
                       or item.get("usage_policy") != "OBSERVE_ONLY"
                       for item in pair_arms if isinstance(item, dict))):
            raise SeriesAdmissionError(f"{task_id}: pair must contain both fixed 3600-second arms")
        arms.extend(f"{task_id}--{item['system']}" for item in pair_arms)
    if set(ids) != set(TASK_IDS) or len(set(ids)) != EXPECTED_TASK_COUNT or len(arms) != 24:
        raise SeriesAdmissionError("manifest task set or arm count differs from the curated 12x2 protocol")


def verify_owner_authorization(*, manifest_path: Path, preflight_path: Path,
                               candidate_checkout: Path, runtime_root: Path,
                               codex_binary: str, harbor_binary: Path,
                               python_binary: str, authorization_path: Path,
                               trust_policy_path: Path, state_root: Path,
                               result_root: Path, archive_root: Path,
                               now: datetime | None = None,
                               _after_admission: bool = False) -> dict[str, Any]:
    """Verify signature and bindings; only initial admission needs fresh preflight.

    The non-fresh path is reserved for revalidation after the exact admission
    has been durably consumed; all byte, pin, infrastructure, signature and
    expiry checks still run on every launcher boundary.
    """
    manifest = _read_object(Path(manifest_path), "manifest")
    preflight = _read_object(Path(preflight_path), "preflight")
    if Path(authorization_path).is_symlink() or not Path(authorization_path).is_file():
        raise SeriesAdmissionError("owner receipt is missing or unsafe")
    receipt_raw = Path(authorization_path).read_bytes()
    try:
        receipt = SignedEvidence.model_validate_json(receipt_raw, strict=True)
        policy, trust_sha = load_trust_policy(trust_policy_path)
    except (OSError, EvidenceError, ValueError) as exc:
        raise SeriesAdmissionError(f"owner receipt or protected trust policy unavailable: {exc}") from exc
    _validate_manifest(manifest)
    head = subprocess.run(["git", "-C", str(candidate_checkout), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(candidate_checkout), "status", "--porcelain",
                            "--untracked-files=all"], check=True, capture_output=True,
                           text=True).stdout.strip()
    source_sha = manifest.get("candidate_source_sha")
    if not re.fullmatch(r"[0-9a-f]{40}", str(source_sha)) or head != source_sha or dirty:
        raise SeriesAdmissionError("candidate source is absent, differs from manifest, or checkout is dirty")
    if not _valid_ready_preflight(preflight, manifest_sha=manifest["manifest_sha256"],
                                  source_sha=source_sha, now=now or datetime.now(timezone.utc),
                                  require_fresh=not _after_admission):
        raise SeriesAdmissionError("preflight is not READY or is not bound to this manifest/source")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    configuration = build_launch_configuration(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, trust_policy_path=trust_policy_path,
        state_root=state_root, result_root=result_root, archive_root=archive_root,
    )
    request = _read_object(Path(authorization_path).with_name("authorization-request.json"),
                           "authorization request")
    if (request.get("schema") != AUTHORIZATION_SCHEMA
            or request.get("ready_to_authorize") is not True
            or request.get("status") != "READY_FOR_OWNER_REVIEW"
            or request.get("manifest_sha256") != manifest["manifest_sha256"]
            or request.get("preflight_sha256") != sha256_file(Path(preflight_path))
            or request.get("source_commit") != source_sha
            or request.get("launch_configuration") != configuration
            or request.get("launch_configuration_sha256") != canonical_sha(configuration)
            or request.get("trust_policy_sha256") != trust_sha):
        raise SeriesAdmissionError("authorization request does not match the exact launch inputs")
    expiry = _timestamp(request.get("expires_at"), "request expires_at")
    if expiry <= current:
        raise SeriesAdmissionError("owner authorization request has expired")
    expected_policy = {
        "arm_count": 24, "seconds_per_arm": ARM_SECONDS, "usage_policy": "OBSERVE_ONLY",
        "paid_api": False, "provider_fallback": False, "hard_call_or_iteration_cap": False,
        "scoring": "after_all_24_arms_terminal_and_frozen",
        "rpdi14_authorization": "NOT_GRANTED_OR_IMPLIED",
    }
    if request.get("execution_policy") != expected_policy:
        raise SeriesAdmissionError("authorization request execution policy differs from protocol")
    request_binding = authorization_signing_payload(request)
    subject = canonical_sha(request_binding)
    signer = policy.signers.get(receipt.issuer_key_id)
    if (receipt.evidence_type != "SPEND_AUTHORIZATION" or receipt.conclusion != "ACCEPTED"
            or receipt.issuer_role != AUTHORIZER_ROLE or receipt.subject_sha != subject
            or receipt.payload != request_binding or signer is None or signer.revoked
            or receipt.issuer_key_id != request.get("authorizer_key_id")
            or request.get("receipt_payload") != request_binding
            or request.get("receipt_subject_sha256") != subject
            or receipt.issuer_principal_id != signer.principal_id
            or signer.permitted_roles != frozenset({AUTHORIZER_ROLE})
            or canonical_bytes(receipt) != receipt_raw):
        raise SeriesAdmissionError("authorization signer, identity, scope, or receipt bytes are invalid")
    try:
        Ed25519PublicKey.from_public_bytes(signer.public_key).verify(
            bytes.fromhex(receipt.signature_ed25519), canonical_bytes(receipt.unsigned_payload()),
        )
    except (InvalidSignature, ValueError) as exc:
        raise SeriesAdmissionError("owner authorization signature verification failed") from exc
    admitted = {"status": "ADMITTED", "scope": SERIES_SCOPE,
                "launch_id": request["launch_id"], "manifest_sha256": manifest["manifest_sha256"],
                "source_commit": source_sha,
                "preflight_sha256": request_binding["preflight_sha256"],
                "trust_policy_sha256": trust_sha,
                "authorization_sha256": hashlib.sha256(receipt_raw).hexdigest(),
                "issuer_key_id": receipt.issuer_key_id,
                "expires_at": request_binding["expires_at"]}
    if _after_admission:
        consumed_path = Path(state_root) / f"{admitted['launch_id']}.json"
        if consumed_path.is_symlink() or not consumed_path.is_file():
            raise SeriesAdmissionError("post-admission revalidation requires the consumed launch receipt")
        if _read_object(consumed_path, "consumed admission") != admitted:
            raise SeriesAdmissionError("consumed admission receipt differs from current authorization")
    return admitted


def revalidate_consumed_owner_authorization(*, manifest_path: Path, preflight_path: Path,
                                            candidate_checkout: Path, runtime_root: Path,
                                            codex_binary: str, harbor_binary: Path,
                                            python_binary: str, authorization_path: Path,
                                            trust_policy_path: Path, state_root: Path,
                                            result_root: Path, archive_root: Path,
                                            now: datetime | None = None) -> dict[str, Any]:
    """Recheck a consumed launch without restarting the preflight freshness window."""
    return verify_owner_authorization(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, authorization_path=authorization_path,
        trust_policy_path=trust_policy_path, state_root=state_root,
        result_root=result_root, archive_root=archive_root, now=now,
        _after_admission=True,
    )


def consume_launch_id(*, admitted: dict[str, Any], state_root: Path) -> Path:
    """Durably reserve a verified launch ID; repeated dispatch is prohibited."""
    if admitted.get("status") != "ADMITTED" or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}", str(admitted.get("launch_id"))):
        raise SeriesAdmissionError("cannot consume an unverified launch authorization")
    root = Path(state_root)
    if root.is_symlink():
        raise SeriesAdmissionError("launch state root is unsafe")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    used = root / f"{admitted['launch_id']}.json"
    data = json.dumps(admitted, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    try:
        fd = os.open(used, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise SeriesAdmissionError("launch authorization has already been consumed") from exc
    return used
