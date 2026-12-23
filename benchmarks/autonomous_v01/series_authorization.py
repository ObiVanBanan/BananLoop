"""Fail-closed, manifest-bound owner approval for a future ARE production series.

Supports separately selected Ed25519 authorization, explicitly local
interactive audit confirmation, and bounded user-chat authorization. Local
audit receipts are not identity proof. Neither approval record creator launches
model/evaluator work from this module.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from benchmarks.autonomous_v01.runner import (
    ARM_SECONDS, BL043_SHORT_PROFILE_ID, EXPECTED_TASK_COUNT, TASK_IDS,
    canonical_sha, manifest_profile,
)
from benchmarks.v02_full.evidence import (
    EvidenceError, SignedEvidence, canonical_bytes, load_trust_policy,
)

AUTHORIZATION_SCHEMA = "bananloop-autonomous-v01-series-authorization-request-v1"
AUTHORIZER_ROLE = "ARE_AUTONOMOUS_V01_AUTHORIZER"
SERIES_SCOPE = "ARE_AUTONOMOUS_V01_NON_RPDI14_DIAGNOSTIC"
MAX_PREFLIGHT_AGE_SECONDS = 3600
LOCAL_CONFIRMATION_SCHEMA = "bananloop-autonomous-v01-local-owner-confirmation-v1"
CHAT_AUTHORIZATION_SCHEMA = "bananloop-autonomous-v01-chat-authorization-v1"
CHAT_AUTHORIZATION_PROVENANCE = "user authorization via chat, executed by agent"
CHAT_RECEIPT_ASSURANCE = "CHAT_PROVENANCE_AUDIT_ONLY_NOT_CRYPTOGRAPHIC_IDENTITY"
TRUSTED_RUNNER_ROOT = Path(__file__).resolve().parents[2]


def trusted_runner_binding() -> dict[str, str]:
    """Bind the trusted orchestration checkout separately from the candidate pin.

    The candidate checkout is intentionally immutable and may predate current
    admission code.  The runner is imported from its own checkout, whose
    commit and tracked file contents are included in the reviewed launch.
    """
    root = TRUSTED_RUNNER_ROOT.resolve(strict=True)
    if root.is_symlink() or not root.is_dir():
        raise SeriesAdmissionError("trusted runner checkout is missing or unsafe")
    try:
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        status = subprocess.run(["git", "-C", str(root), "status", "--porcelain",
                                 "--untracked-files=all"], check=True, capture_output=True,
                                text=True).stdout
        files = subprocess.run(["git", "-C", str(root), "ls-files", "-z"],
                               check=True, capture_output=True).stdout.split(b"\0")
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SeriesAdmissionError("trusted runner checkout cannot be verified") from exc
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise SeriesAdmissionError("trusted runner checkout has no full Git commit SHA")
    if any(line.startswith("??") for line in status.splitlines()):
        raise SeriesAdmissionError("trusted runner checkout contains untracked files")
    rows = []
    for raw_path in files:
        if not raw_path:
            continue
        relative = Path(os.fsdecode(raw_path))
        target = root / relative
        if target.is_symlink() or not target.is_file():
            raise SeriesAdmissionError("trusted runner tree contains a symlink or missing tracked file")
        content = target.read_bytes()
        rows.append({"path": relative.as_posix(),
                     "sha256": hashlib.sha256(content).hexdigest(),
                     "size_bytes": len(content)})
    return {"checkout": str(root), "source_sha": head, "tree_sha256": canonical_sha(rows)}


def validate_trusted_runner_context(*, checkout: Path, source_sha: str,
                                    tree_sha256: str) -> dict[str, str]:
    """Fail before admission if Python imported a different runner checkout."""
    binding = trusted_runner_binding()
    if (Path(checkout).resolve(strict=True) != Path(binding["checkout"])
            or Path.cwd().resolve() != Path(binding["checkout"])
            or source_sha != binding["source_sha"]
            or tree_sha256 != binding["tree_sha256"]):
        raise SeriesAdmissionError(
            "trusted runner checkout, SHA, tree, or working directory differs from launch binding"
        )
    return binding


def _require_local_confirmation_platform() -> None:
    """Fail closed when owner UID and private mode-bit checks are unavailable."""
    if os.name == "nt" or not hasattr(os, "geteuid"):
        raise SeriesAdmissionError(
            "local interactive confirmation requires POSIX owner and permission semantics; "
            "use signed-ed25519 authorization on this platform"
        )


def _check_local_confirmation_directory(parent: Path) -> None:
    """Require a private same-user directory for local audit evidence."""
    if any(path.is_symlink() for path in (parent, *parent.parents)):
        raise SeriesAdmissionError("local confirmation directory is unsafe")
    try:
        directory = parent.stat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
                or stat.S_IMODE(directory.st_mode) & 0o077):
            raise SeriesAdmissionError("local confirmation directory must be owner-owned and mode 0700")
    except OSError as exc:
        raise SeriesAdmissionError("local confirmation directory is unavailable") from exc


def _check_local_confirmation_files(receipt_path: Path, request_path: Path) -> None:
    """Require private same-user files beneath a private same-user directory."""
    parent = Path(receipt_path).parent
    if parent.is_symlink() or request_path.parent != parent:
        raise SeriesAdmissionError("local confirmation directory is unsafe")
    _check_local_confirmation_directory(parent)
    try:
        for path in (Path(receipt_path), Path(request_path)):
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise SeriesAdmissionError("local confirmation files must be owner-owned mode 0600 single-link regular files")
    except OSError as exc:
        raise SeriesAdmissionError("local confirmation files or private directory are unavailable") from exc


def _check_chat_authorization_file(path: Path) -> None:
    """Require the agent-created grant evidence to remain a private regular file."""
    _check_local_confirmation_directory(Path(path).parent)
    try:
        info = Path(path).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise SeriesAdmissionError("chat authorization file must be owner-owned mode 0600 single-link regular file")
    except OSError as exc:
        raise SeriesAdmissionError("chat authorization file is unavailable") from exc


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
                               python_binary: str, trust_policy_path: Path | None,
                               state_root: Path, result_root: Path,
                               archive_root: Path,
                               authorization_path: Path | None = None,
                               batch_index: int | None = None,
                               authorization_mode: str | None = None,
                               chat_authorization_path: Path | None = None,
                               series_protocol_handoff_path: Path | None = None) -> dict[str, Any]:
    """Return the non-secret, exact launch inputs to be approved and hashed."""
    raw_paths = (Path(manifest_path), Path(preflight_path), Path(candidate_checkout),
                 Path(runtime_root), Path(harbor_binary),
                 Path(trust_policy_path) if trust_policy_path is not None else None,
                 Path(state_root), Path(result_root), Path(archive_root),
                 Path(chat_authorization_path) if chat_authorization_path is not None else None,
                 Path(series_protocol_handoff_path) if series_protocol_handoff_path is not None else None)
    if any(path is not None and path.is_symlink() for path in raw_paths):
        raise SeriesAdmissionError("launch inputs must not be symlinks")
    (manifest_path, preflight_path, candidate_checkout, runtime_root,
     harbor_binary) = (path.resolve(strict=True) for path in raw_paths[:5])
    trust_policy_path = raw_paths[5].resolve(strict=False) if raw_paths[5] is not None else None
    state_root, result_root, archive_root = (path.resolve(strict=False) for path in raw_paths[6:9])
    chat_authorization_path = (raw_paths[9].resolve(strict=True)
                               if raw_paths[9] is not None else None)
    series_protocol_handoff_path = (raw_paths[10].resolve(strict=True)
                                    if raw_paths[10] is not None else None)
    manifest = _read_object(manifest_path, "manifest")
    trusted_runner = trusted_runner_binding()
    if authorization_mode is None:
        authorization_mode = "signed-ed25519" if trust_policy_path else "local-interactive"
    if authorization_mode not in {"signed-ed25519", "local-interactive", "chat-audit"}:
        raise SeriesAdmissionError("unsupported launch authorization mode")
    if authorization_mode == "chat-audit" and (
            trust_policy_path is not None or batch_index is None or chat_authorization_path is None):
        raise SeriesAdmissionError("chat audit authorization requires one batch and a chat grant file")
    if authorization_mode != "chat-audit" and chat_authorization_path is not None:
        raise SeriesAdmissionError("chat authorization file is only valid in chat-audit mode")
    authorization_path = (Path(authorization_path).resolve(strict=False)
                          if authorization_path is not None else Path("owner-receipt.json"))
    command = [python_binary, "-m", "benchmarks.autonomous_v01.runner", "execute",
               "--authorization-mode", authorization_mode,
               "--trusted-runner-checkout", trusted_runner["checkout"],
               "--trusted-runner-sha", trusted_runner["source_sha"],
               "--trusted-runner-tree-sha256", trusted_runner["tree_sha256"],
               "--manifest", str(manifest_path), "--preflight", str(preflight_path),
               "--candidate-checkout", str(candidate_checkout),
               "--runtime-root", str(runtime_root), "--authorization", str(authorization_path),
               "--state-root", str(state_root), "--result-root", str(result_root),
               "--archive-root", str(archive_root), "--codex-binary", codex_binary,
               "--harbor-binary", str(harbor_binary)]
    if series_protocol_handoff_path is not None:
        command.extend(("--protocol-handoff", str(series_protocol_handoff_path)))
    if chat_authorization_path is not None:
        command.extend(("--chat-authorization", str(chat_authorization_path)))
    if batch_index is not None:
        command.extend(("--batch-index", str(batch_index)))
    if trust_policy_path is not None:
        command.extend(["--trust-policy", str(trust_policy_path)])
    result = {
        "schema": "bananloop-autonomous-v01-production-launch-v1",
        "command": command,
        "working_directory": trusted_runner["checkout"],
        "trusted_runner_checkout": trusted_runner["checkout"],
        "trusted_runner_sha": trusted_runner["source_sha"],
        "trusted_runner_tree_sha256": trusted_runner["tree_sha256"],
        "candidate_checkout": str(candidate_checkout),
        "authorization_mode": {"signed-ed25519": "SIGNED_ED25519",
                                "local-interactive": "LOCAL_INTERACTIVE_AUDIT_ONLY",
                                "chat-audit": "CHAT_USER_AUTHORIZATION_AUDIT_ONLY"}[authorization_mode],
        "manifest_sha256": manifest.get("manifest_sha256"),
        "preflight_file_sha256": sha256_file(preflight_path),
        "candidate_source_sha": manifest.get("candidate_source_sha"),
        "runtime_root": str(runtime_root),
        "runtime_tree_sha256": sha256_tree(runtime_root),
        "trust_policy_path": str(trust_policy_path) if trust_policy_path else None,
        "series_state_root": str(state_root),
        "series_result_root": str(result_root),
        "series_archive_root": str(archive_root),
        "codex_binary": codex_binary,
        "harbor_binary": str(harbor_binary),
        "python_binary": python_binary,
        "chat_authorization_path": str(chat_authorization_path) if chat_authorization_path else None,
        "chat_authorization_sha256": (sha256_file(chat_authorization_path)
                                       if chat_authorization_path else None),
        "series_protocol_handoff_path": (str(series_protocol_handoff_path)
                                          if series_protocol_handoff_path else None),
        "series_protocol_handoff_sha256": (sha256_file(series_protocol_handoff_path)
                                            if series_protocol_handoff_path else None),
        "model": manifest.get("model"),
        "reasoning": manifest.get("reasoning"),
        "arm_count": EXPECTED_TASK_COUNT * 2,
        "task_ids": sorted(TASK_IDS),
        "seconds_per_arm": manifest_profile(manifest)[1],
        "usage_policy": "OBSERVE_ONLY",
        "paid_api": False,
        "estimated_spend": "UNKNOWN",
        "provider_enforced_spend_cap": "NONE_CONFIRMED",
        "provider_fallback": False,
        "judge_policy": "after_all_24_arms_terminal_and_frozen",
        "scope": SERIES_SCOPE,
    }
    if manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID:
        result["execution_profile_id"] = BL043_SHORT_PROFILE_ID
    return result


def build_authorization_request(*, manifest_path: Path, preflight_path: Path,
                               candidate_checkout: Path, runtime_root: Path,
                               codex_binary: str, harbor_binary: Path,
                               python_binary: str, launch_id: str,
                               state_root: Path, result_root: Path, archive_root: Path,
                               trust_policy_path: Path | None,
                               expires_at: str,
                               series_protocol_handoff_path: Path | None = None) -> dict[str, Any]:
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
        series_protocol_handoff_path=series_protocol_handoff_path,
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
        execution_profile_id=manifest_profile(manifest)[0],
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
            "seconds_per_arm": manifest_profile(manifest)[1],
            "usage_policy": "OBSERVE_ONLY",
            "paid_api": False,
            "estimated_spend": "UNKNOWN",
            "provider_enforced_spend_cap": "NONE_CONFIRMED",
            "provider_fallback": False,
            "hard_call_or_iteration_cap": False,
            "scoring": "after_all_24_arms_terminal_and_frozen",
            "rpdi14_authorization": "NOT_GRANTED_OR_IMPLIED",
        },
        "expires_at": expiry.isoformat().replace("+00:00", "Z"),
        "notice": "Approval is valid only for this exact manifest, preflight, source, command and policy.",
    }
    if manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID:
        request["execution_policy"] = batch_execution_policy(manifest, batch_index)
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


def create_local_owner_confirmation(*, manifest_path: Path, preflight_path: Path,
                                    candidate_checkout: Path, runtime_root: Path,
                                    codex_binary: str, harbor_binary: Path,
                                    python_binary: str, launch_id: str,
                                    state_root: Path, result_root: Path, archive_root: Path,
                                    receipt_path: Path, expires_at: str,
                                    confirmation: str,
                                    reviewed_subject_sha256: str,
                                    now: datetime | None = None,
                                    batch_index: int | None = None,
                                    series_protocol_handoff_path: Path | None = None) -> dict[str, Any]:
    """Record an explicit local interactive approval; this is not an identity signature."""
    _require_local_confirmation_platform()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}", launch_id):
        raise SeriesAdmissionError("launch_id must be a unique 8-128 character identifier")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expiry = _timestamp(expires_at, "expires_at")
    if expiry <= current:
        raise SeriesAdmissionError("authorization expiry must be in the future")
    manifest = _read_object(Path(manifest_path), "manifest")
    preflight = _read_object(Path(preflight_path), "preflight")
    _validate_manifest(manifest)
    if not _valid_ready_preflight(preflight, manifest_sha=manifest["manifest_sha256"],
                                  source_sha=manifest["candidate_source_sha"], now=current,
                                  execution_profile_id=manifest_profile(manifest)[0]):
        raise SeriesAdmissionError("preflight is not READY, fresh, and bound to manifest/source")
    head = subprocess.run(["git", "-C", str(candidate_checkout), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(candidate_checkout), "status", "--porcelain",
                            "--untracked-files=all"], check=True, capture_output=True,
                           text=True).stdout.strip()
    if head != manifest["candidate_source_sha"] or dirty:
        raise SeriesAdmissionError("candidate source differs from manifest or checkout is dirty")
    if batch_index is None:
        if Path(result_root).exists() or Path(archive_root).exists():
            raise SeriesAdmissionError("approved result/archive roots must be new")
    else:
        _validate_batch_resume_roots(manifest=manifest, batch_index=batch_index,
                                     result_root=Path(result_root), archive_root=Path(archive_root))
    target = Path(receipt_path)
    request_path = target.with_name("authorization-request.json")
    if (target.is_symlink() or target.exists() or request_path.is_symlink()
            or request_path.exists()):
        raise SeriesAdmissionError("local confirmation receipt/request paths must be new and not symlinks")
    # Check every existing path component before mkdir: pathlib's
    # ``exist_ok=True`` follows an existing directory symlink and can raise
    # FileExistsError on a dangling one before the normal policy check runs.
    if any(path.is_symlink() for path in (target.parent, *target.parent.parents)):
        raise SeriesAdmissionError("local confirmation directory is unsafe")
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise SeriesAdmissionError("local confirmation directory is unavailable") from exc
    _check_local_confirmation_directory(target.parent)
    configuration = build_launch_configuration(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, trust_policy_path=None,
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        series_protocol_handoff_path=series_protocol_handoff_path,
        authorization_path=receipt_path,
        batch_index=batch_index,
    )
    execution_policy = batch_execution_policy(manifest, batch_index)
    subject = {
        "manifest_sha256": manifest["manifest_sha256"],
        "preflight_sha256": sha256_file(Path(preflight_path)),
        "source_commit": manifest["candidate_source_sha"],
        "launch_configuration_sha256": canonical_sha(configuration),
        "launch_id": launch_id,
        "execution_policy_sha256": canonical_sha(execution_policy),
        "expires_at": expiry.isoformat().replace("+00:00", "Z"),
    }
    subject_sha = canonical_sha(subject)
    if reviewed_subject_sha256 != subject_sha:
        raise SeriesAdmissionError("reviewed manifest/configuration changed before confirmation")
    if confirmation not in {"OK", "YES"}:
        raise SeriesAdmissionError("interactive owner did not confirm with OK or YES")
    receipt = {
        "schema": LOCAL_CONFIRMATION_SCHEMA,
        "authorization_mode": "LOCAL_INTERACTIVE_AUDIT_ONLY",
        "status": "LOCAL_OWNER_CONFIRMED",
        "assurance": "LOCAL_INTERACTIVE_AUDIT_ONLY_NOT_CRYPTOGRAPHIC_IDENTITY",
        "confirmed_at": current.isoformat().replace("+00:00", "Z"),
        "confirmation": confirmation,
        "reviewed_subject_sha256": reviewed_subject_sha256,
        "subject": subject,
        "launch_configuration": configuration,
        "execution_policy": execution_policy,
        "notice": "This local receipt records an interactive confirmation on this machine; it does not prove who confirmed it or resist a local administrator/code modification.",
    }
    try:
        request = {"schema": AUTHORIZATION_SCHEMA,
                   "authorization_mode": "LOCAL_INTERACTIVE_AUDIT_ONLY",
                   "status": "LOCAL_OWNER_CONFIRMATION_RECORDED",
                   "assurance": receipt["assurance"], "subject": subject,
                   "launch_configuration": configuration, "execution_policy": execution_policy,
                   "reviewed_subject_sha256": reviewed_subject_sha256,
                   "notice": receipt["notice"]}
        request_fd = os.open(request_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(request_fd, "wb") as stream:
            stream.write(json.dumps(request, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(receipt, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise SeriesAdmissionError("local confirmation receipt path already exists") from exc
    _check_local_confirmation_files(target, request_path)
    return receipt


def validate_chat_authorization_record(record: dict[str, Any], *, manifest: dict[str, Any],
                                       batch_index: int | None = None) -> dict[str, Any]:
    """Validate the exact bounded chat grant conveyed by the user to this run."""
    if (record.get("schema") != CHAT_AUTHORIZATION_SCHEMA
            or record.get("authorization_provenance") != CHAT_AUTHORIZATION_PROVENANCE
            or not isinstance(record.get("authorization_task_id"), str)
            or not record["authorization_task_id"].strip()
            or not isinstance(record.get("dispatch_id"), str)
            or not record["dispatch_id"].strip()
            or record.get("manifest_sha256") != manifest.get("manifest_sha256")
            or record.get("candidate_source_sha") != manifest.get("candidate_source_sha")
            or record.get("model") != "gpt-6-luna"
            or record.get("model") != manifest.get("model")
            or record.get("seconds_per_arm") != manifest_profile(manifest)[1]
            or record.get("execution_profile_id", manifest_profile(manifest)[0]) != manifest_profile(manifest)[0]
            or record.get("usage_policy") != "OBSERVE_ONLY"
            or record.get("estimated_spend") != "UNKNOWN"
            or record.get("provider_enforced_spend_cap") != "NONE_CONFIRMED"
            or record.get("stop_on_unknown") is not True
            or record.get("sequential_only") is not True
            or record.get("scoring_barrier") != "all_24_terminal_and_globally_frozen"):
        raise SeriesAdmissionError("chat grant is malformed or exceeds its recorded scope")
    plan = manifest.get("dispatch_plan")
    batch_count = manifest.get("dispatch_plan", {}).get("batch_count")
    if not isinstance(plan, dict) or not isinstance(plan.get("batches"), list) or len(plan["batches"]) != batch_count:
        raise SeriesAdmissionError("chat grant requires the frozen batch manifest")
    approved_indices = record.get("approved_batch_indices")
    only_authorized_indices = record.get("only_authorized_batch_indices")
    short_profile = manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID
    valid_approval = (isinstance(approved_indices, list)
                      and (approved_indices in [[index] for index in range(1, batch_count + 1)]
                           if short_profile else approved_indices in ([1], [1, 2, 3], [4])))
    if (not valid_approval
            or any(type(index) is not int for index in approved_indices)
            or not isinstance(only_authorized_indices, list)
            or any(type(index) is not int for index in only_authorized_indices)
            or only_authorized_indices != approved_indices):
        raise SeriesAdmissionError(
            "chat grant is limited to exact batch 1, batches 1-3, or exact batch 4"
        )
    approved = [arm for index in approved_indices
                for arm in plan["batches"][index - 1].get("arm_ids", [])]
    already_authorized_indices = (list(range(1, max(approved_indices))) if short_profile else
                                  [] if approved_indices in ([1], [1, 2, 3]) else [1, 2, 3])
    already_authorized_arms = [arm for index in already_authorized_indices
                               for arm in plan["batches"][index - 1].get("arm_ids", [])]
    authorized_end = (max(approved_indices) * plan["batch_size"] if short_profile
                      else (max(approved_indices) * 3 if approved_indices in ([1], [1, 2, 3])
                            else 12))
    remaining = list(plan["ordered_arm_ids"][authorized_end:])
    expected_arm_count = (plan["batch_size"] if short_profile else
                          (9 if approved_indices == [1, 2, 3] else 3))
    if (len(approved) != expected_arm_count or record.get("approved_arm_ids") != approved
            or record.get("remaining_not_authorized_arm_ids") != remaining
            or record.get("previously_authorized_batch_indices", []) != already_authorized_indices
            or record.get("previously_authorized_arm_ids", []) != already_authorized_arms):
        raise SeriesAdmissionError("chat grant arm list differs from its exact frozen batch window")
    if batch_index is not None and batch_index not in record["approved_batch_indices"]:
        raise SeriesAdmissionError("chat grant does not authorize this batch")
    scope = {"manifest_sha256": manifest["manifest_sha256"],
             "approved_batch_indices": approved_indices, "approved_arm_ids": approved,
             "remaining_not_authorized_arm_ids": remaining,
             "sequential_only": True, "stop_on_unknown": True,
             "scoring_barrier": "all_24_terminal_and_globally_frozen"}
    if approved_indices == [4] or (short_profile and already_authorized_indices):
        scope["previously_authorized_batch_indices"] = already_authorized_indices
        scope["previously_authorized_arm_ids"] = already_authorized_arms
    if record.get("scope_sha256") != canonical_sha(scope):
        raise SeriesAdmissionError("chat grant scope digest does not match its bounded authorization")
    statement = record.get("authorization_statement")
    if not isinstance(statement, str) or not statement.strip():
        raise SeriesAdmissionError("chat grant has no recorded authorization statement")
    return scope


def create_chat_owner_confirmation(*, manifest_path: Path, preflight_path: Path,
                                   candidate_checkout: Path, runtime_root: Path,
                                   codex_binary: str, harbor_binary: Path,
                                   python_binary: str, state_root: Path,
                                   result_root: Path, archive_root: Path,
                                   receipt_path: Path, chat_authorization_path: Path,
                                   batch_index: int,
                                   now: datetime | None = None,
                                   series_protocol_handoff_path: Path | None = None) -> dict[str, Any]:
    """Record a bounded grant already given in chat; no physical input is simulated."""
    _require_local_confirmation_platform()
    if type(batch_index) is not int:
        raise SeriesAdmissionError("chat authorization requires an integer batch index")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_at = current.replace(microsecond=0) + timedelta(hours=36)
    manifest_path, preflight_path = Path(manifest_path), Path(preflight_path)
    manifest = _read_object(manifest_path, "manifest")
    max_batch = (manifest.get("dispatch_plan", {}).get("batch_count", 0)
                 if manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID else 4)
    if not 1 <= batch_index <= max_batch:
        raise SeriesAdmissionError("chat authorization batch index exceeds the pinned manifest scope")
    preflight = _read_object(preflight_path, "preflight")
    chat_path = Path(chat_authorization_path)
    chat_authorization = _read_object(chat_path, "chat authorization")
    _check_chat_authorization_file(chat_path)
    scope = validate_chat_authorization_record(chat_authorization, manifest=manifest,
                                               batch_index=batch_index)
    _validate_manifest(manifest)
    if not _valid_ready_preflight(preflight, manifest_sha=manifest["manifest_sha256"],
                                  source_sha=manifest["candidate_source_sha"], now=current,
                                  execution_profile_id=manifest_profile(manifest)[0]):
        raise SeriesAdmissionError("preflight is not READY, fresh, and bound to manifest/source")
    head = subprocess.run(["git", "-C", str(candidate_checkout), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(candidate_checkout), "status", "--porcelain",
                            "--untracked-files=all"], check=True, capture_output=True,
                           text=True).stdout.strip()
    if head != manifest["candidate_source_sha"] or dirty:
        raise SeriesAdmissionError("candidate source differs from manifest or checkout is dirty")
    _validate_batch_resume_roots(manifest=manifest, batch_index=batch_index,
                                 result_root=Path(result_root), archive_root=Path(archive_root))
    target = Path(receipt_path)
    request_path = target.with_name("authorization-request.json")
    if (target.is_symlink() or target.exists() or request_path.is_symlink()
            or request_path.exists() or chat_path.is_symlink()):
        raise SeriesAdmissionError("chat grant, receipt, and request paths must be new regular files")
    if any(path.is_symlink() for path in (target.parent, *target.parent.parents)):
        raise SeriesAdmissionError("chat authorization directory is unsafe")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_local_confirmation_directory(target.parent)
    launch_id = f"are-{uuid.uuid4()}"
    configuration = build_launch_configuration(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, trust_policy_path=None,
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        authorization_path=target, batch_index=batch_index,
        authorization_mode="chat-audit", chat_authorization_path=chat_path,
        series_protocol_handoff_path=series_protocol_handoff_path)
    policy = batch_execution_policy(manifest, batch_index)
    chat_digest = sha256_file(chat_path)
    subject = {"manifest_sha256": manifest["manifest_sha256"],
               "preflight_sha256": sha256_file(preflight_path),
               "source_commit": manifest["candidate_source_sha"],
               "launch_configuration_sha256": canonical_sha(configuration),
               "launch_id": launch_id,
               "execution_policy_sha256": canonical_sha(policy),
               "chat_authorization_sha256": chat_digest,
               "chat_scope_sha256": canonical_sha(scope),
               "expires_at": expires_at.isoformat().replace("+00:00", "Z")}
    reviewed_subject_sha256 = canonical_sha(subject)
    assurance = CHAT_RECEIPT_ASSURANCE
    notice = ("This receipt records an agent-executed authorization conveyed in chat; "
              "it preserves the stated provenance but is not a cryptographic identity signature.")
    source = {"provenance": CHAT_AUTHORIZATION_PROVENANCE,
              "authorization_task_id": chat_authorization["authorization_task_id"],
              "dispatch_id": chat_authorization["dispatch_id"],
              "authorization_file_sha256": chat_digest}
    receipt = {"schema": LOCAL_CONFIRMATION_SCHEMA,
               "authorization_mode": "CHAT_USER_AUTHORIZATION_AUDIT_ONLY",
               "status": "CHAT_AUTHORIZATION_RECORDED", "assurance": assurance,
               "recorded_at": current.isoformat().replace("+00:00", "Z"),
               "authorization_provenance": CHAT_AUTHORIZATION_PROVENANCE,
               "authorization_source": source,
               "authorization_statement": chat_authorization["authorization_statement"],
               "reviewed_subject_sha256": reviewed_subject_sha256,
               "subject": subject, "launch_configuration": configuration,
               "execution_policy": policy, "notice": notice}
    request = {"schema": AUTHORIZATION_SCHEMA,
               "authorization_mode": "CHAT_USER_AUTHORIZATION_AUDIT_ONLY",
               "status": "CHAT_AUTHORIZATION_RECORDED", "assurance": assurance,
               "authorization_provenance": CHAT_AUTHORIZATION_PROVENANCE,
               "authorization_source": source,
               "authorization_statement": chat_authorization["authorization_statement"],
               "subject": subject, "launch_configuration": configuration,
               "execution_policy": policy,
               "reviewed_subject_sha256": reviewed_subject_sha256, "notice": notice}
    try:
        request_fd = os.open(request_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(request_fd, "wb") as stream:
            stream.write(json.dumps(request, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode() + b"\n")
            stream.flush(); os.fsync(stream.fileno())
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(receipt, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode() + b"\n")
            stream.flush(); os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise SeriesAdmissionError("chat authorization receipt path already exists") from exc
    _check_local_confirmation_files(target, request_path)
    return receipt


def verify_local_owner_confirmation(*, receipt: dict[str, Any], manifest_path: Path,
                                    preflight_path: Path, candidate_checkout: Path,
                                    runtime_root: Path, codex_binary: str,
                                    harbor_binary: Path, python_binary: str,
                                    state_root: Path, result_root: Path, archive_root: Path,
                                    request_path: Path,
                                    authorization_path: Path,
                                    now: datetime | None = None,
                                    after_admission: bool = False,
                                    batch_index: int | None = None,
                                    series_protocol_handoff_path: Path | None = None) -> dict[str, Any]:
    """Verify exact local approval bindings; the local audit is forgeable by local code/users."""
    _require_local_confirmation_platform()
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    manifest = _read_object(Path(manifest_path), "manifest")
    preflight = _read_object(Path(preflight_path), "preflight")
    _validate_manifest(manifest)
    if not _valid_ready_preflight(preflight, manifest_sha=manifest["manifest_sha256"],
                                  source_sha=manifest["candidate_source_sha"], now=current,
                                  execution_profile_id=manifest_profile(manifest)[0],
                                  require_fresh=not after_admission):
        raise SeriesAdmissionError("preflight is not READY, fresh, and bound to manifest/source")
    head = subprocess.run(["git", "-C", str(candidate_checkout), "rev-parse", "--verify", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(candidate_checkout), "status", "--porcelain",
                            "--untracked-files=all"], check=True, capture_output=True,
                           text=True).stdout.strip()
    if head != manifest["candidate_source_sha"] or dirty:
        raise SeriesAdmissionError("candidate source differs from manifest or checkout is dirty")
    if receipt.get("authorization_mode") == "CHAT_USER_AUTHORIZATION_AUDIT_ONLY":
        config = receipt.get("launch_configuration")
        raw_chat_path = config.get("chat_authorization_path") if isinstance(config, dict) else None
        if not isinstance(raw_chat_path, str):
            raise SeriesAdmissionError("chat receipt has no authorization source path")
        early_chat_path = Path(raw_chat_path)
        _check_chat_authorization_file(early_chat_path)
        early_chat = _read_object(early_chat_path, "chat authorization")
        validate_chat_authorization_record(early_chat, manifest=manifest, batch_index=batch_index)
    if batch_index is None:
        if not after_admission and (Path(result_root).exists() or Path(archive_root).exists()):
            raise SeriesAdmissionError("approved result/archive roots must be new")
    else:
        _validate_batch_resume_roots(manifest=manifest, batch_index=batch_index,
                                     result_root=Path(result_root), archive_root=Path(archive_root),
                                     after_admission=after_admission)
    receipt_mode = receipt.get("authorization_mode")
    chat_authorization_path: Path | None = None
    chat_authorization: dict[str, Any] | None = None
    chat_scope: dict[str, Any] | None = None
    if receipt_mode == "CHAT_USER_AUTHORIZATION_AUDIT_ONLY":
        configuration_record = receipt.get("launch_configuration")
        if not isinstance(configuration_record, dict):
            raise SeriesAdmissionError("chat receipt has no launch configuration")
        raw_chat_path = configuration_record.get("chat_authorization_path")
        if not isinstance(raw_chat_path, str):
            raise SeriesAdmissionError("chat receipt has no authorization source path")
        chat_authorization_path = Path(raw_chat_path)
        _check_chat_authorization_file(chat_authorization_path)
        chat_authorization = _read_object(chat_authorization_path, "chat authorization")
        chat_scope = validate_chat_authorization_record(
            chat_authorization, manifest=manifest, batch_index=batch_index)
    configuration = build_launch_configuration(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, trust_policy_path=None,
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        authorization_path=authorization_path,
        batch_index=batch_index,
        authorization_mode=("chat-audit" if chat_authorization_path else "local-interactive"),
        chat_authorization_path=chat_authorization_path,
        series_protocol_handoff_path=series_protocol_handoff_path,
    )
    policy = batch_execution_policy(manifest, batch_index)
    subject = receipt.get("subject")
    if not isinstance(subject, dict):
        raise SeriesAdmissionError("local owner confirmation has no subject")
    expected = {
        "manifest_sha256": manifest["manifest_sha256"],
        "preflight_sha256": sha256_file(Path(preflight_path)),
        "source_commit": manifest["candidate_source_sha"],
        "launch_configuration_sha256": canonical_sha(configuration),
        "launch_id": subject.get("launch_id"),
        "execution_policy_sha256": canonical_sha(policy),
        "expires_at": subject.get("expires_at"),
    }
    chat_source: dict[str, Any] | None = None
    if chat_authorization is not None and chat_scope is not None and chat_authorization_path is not None:
        chat_digest = sha256_file(chat_authorization_path)
        expected["chat_authorization_sha256"] = chat_digest
        expected["chat_scope_sha256"] = canonical_sha(chat_scope)
        chat_source = {"provenance": CHAT_AUTHORIZATION_PROVENANCE,
                       "authorization_task_id": chat_authorization["authorization_task_id"],
                       "dispatch_id": chat_authorization["dispatch_id"],
                       "authorization_file_sha256": chat_digest}
        if (receipt.get("status") != "CHAT_AUTHORIZATION_RECORDED"
                or receipt.get("assurance") != CHAT_RECEIPT_ASSURANCE
                or receipt.get("authorization_provenance") != CHAT_AUTHORIZATION_PROVENANCE
                or receipt.get("authorization_source") != chat_source
                or receipt.get("authorization_statement") != chat_authorization["authorization_statement"]
                or "confirmation" in receipt or "confirmed_at" in receipt):
            raise SeriesAdmissionError("chat provenance does not match the exact bounded authorization")
        request_mode = "CHAT_USER_AUTHORIZATION_AUDIT_ONLY"
        request_status = "CHAT_AUTHORIZATION_RECORDED"
        receipt_time_name = "recorded_at"
    else:
        if (receipt_mode != "LOCAL_INTERACTIVE_AUDIT_ONLY"
                or receipt.get("status") != "LOCAL_OWNER_CONFIRMED"
                or receipt.get("assurance") != "LOCAL_INTERACTIVE_AUDIT_ONLY_NOT_CRYPTOGRAPHIC_IDENTITY"):
            raise SeriesAdmissionError("local confirmation receipt has an unsupported authorization mode")
        if (receipt.get("confirmation") not in {"OK", "YES"}
                or "authorization_provenance" in receipt):
            raise SeriesAdmissionError("local confirmation does not match the reviewed manifest/configuration")
        request_mode = "LOCAL_INTERACTIVE_AUDIT_ONLY"
        request_status = "LOCAL_OWNER_CONFIRMATION_RECORDED"
        receipt_time_name = "confirmed_at"
    if (receipt.get("schema") != LOCAL_CONFIRMATION_SCHEMA
            or receipt.get("launch_configuration") != configuration
            or receipt.get("execution_policy") != policy or subject != expected):
        raise SeriesAdmissionError("local confirmation does not match exact launch inputs")
    expires = _timestamp(subject["expires_at"], "confirmation expires_at")
    if expires <= current:
        raise SeriesAdmissionError("local owner confirmation has expired")
    confirmed_at = _timestamp(receipt.get(receipt_time_name), receipt_time_name)
    if confirmed_at > current or confirmed_at > expires:
        raise SeriesAdmissionError("local confirmation timestamp is invalid")
    subject_sha = canonical_sha(subject)
    if receipt.get("reviewed_subject_sha256") != subject_sha:
        raise SeriesAdmissionError("local confirmation does not match the reviewed manifest/configuration")
    expected_request = {"schema": AUTHORIZATION_SCHEMA,
                        "authorization_mode": request_mode,
                        "status": request_status,
                        "assurance": receipt["assurance"], "subject": subject,
                        "launch_configuration": configuration,
                        "execution_policy": policy,
                        "reviewed_subject_sha256": subject_sha, "notice": receipt.get("notice")}
    if chat_source is not None:
        expected_request.update({"authorization_provenance": CHAT_AUTHORIZATION_PROVENANCE,
                                 "authorization_source": chat_source,
                                 "authorization_statement": chat_authorization["authorization_statement"]})
    try:
        actual_request = _read_object(Path(request_path), "authorization request")
    except SeriesAdmissionError as exc:
        raise SeriesAdmissionError("local confirmation review request is missing or unsafe") from exc
    if actual_request != expected_request:
        raise SeriesAdmissionError("local confirmation review request was changed")
    _check_local_confirmation_files(Path(authorization_path), Path(request_path))
    admitted = {"status": ("ADMITTED_CHAT_AUTHORIZATION_AUDIT_ONLY" if chat_source
                            else "ADMITTED_LOCAL_AUDIT_ONLY"), "scope": SERIES_SCOPE,
                "authorization_mode": ("CHAT_USER_AUTHORIZATION_AUDIT_ONLY" if chat_source
                                       else "LOCAL_INTERACTIVE_AUDIT_ONLY"),
                "launch_id": subject["launch_id"], "manifest_sha256": subject["manifest_sha256"],
                "source_commit": subject["source_commit"],
                "preflight_sha256": subject["preflight_sha256"],
                "authorization_sha256": canonical_sha(receipt),
                "expires_at": subject["expires_at"],
                "assurance": receipt["assurance"]}
    if chat_source is not None:
        admitted.update({"authorization_provenance": CHAT_AUTHORIZATION_PROVENANCE,
                         "authorization_source": chat_source,
                         "chat_authorization_sha256": subject["chat_authorization_sha256"],
                         "authorized_batch_indices": chat_authorization["approved_batch_indices"]})
    if after_admission:
        consumed_path = Path(state_root) / f"{admitted['launch_id']}.json"
        if consumed_path.is_symlink() or not consumed_path.is_file():
            raise SeriesAdmissionError("post-admission revalidation requires consumed launch receipt")
        if _read_object(consumed_path, "consumed admission") != admitted:
            raise SeriesAdmissionError("consumed admission receipt differs from local confirmation")
    return admitted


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
                           execution_profile_id: str = "ARE-12x2-3600s-v1",
                           require_fresh: bool = True) -> bool:
    profile_id = preflight.get("execution_profile_id", "ARE-12x2-3600s-v1")
    seconds = {"ARE-12x2-3600s-v1": ARM_SECONDS,
               BL043_SHORT_PROFILE_ID: 600}.get(profile_id)
    if (preflight.get("schema") != "bananloop-autonomous-v01-preflight-v1"
            or preflight.get("status") != "READY_NON_RPDI_DIAGNOSTIC"
            or preflight.get("blockers") != []
            or preflight.get("manifest_sha256") != manifest_sha
            or preflight.get("candidate_source_sha") != source_sha
            or preflight.get("eligible_task_ids") != sorted(TASK_IDS)
            or preflight.get("planned_distinct_tasks") != EXPECTED_TASK_COUNT
            or preflight.get("arms") != EXPECTED_TASK_COUNT * 2
            or profile_id != execution_profile_id
            or preflight.get("arm_deadline_seconds") != seconds
            or seconds is None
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
    try:
        profile_id, seconds = manifest_profile(manifest)
    except ValueError as exc:
        raise SeriesAdmissionError(str(exc)) from exc
    if (manifest.get("schema") != "bananloop-autonomous-v01-experiment-manifest-v1"
            or manifest.get("kind") != "ARE_PREPARATION_ONLY"
            or manifest.get("launch_authorized") is not False
            or manifest.get("manifest_sha256") != digest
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
                or any(item.get("deadline_seconds") != seconds
                       or item.get("usage_policy") != "OBSERVE_ONLY"
                       for item in pair_arms if isinstance(item, dict))):
            raise SeriesAdmissionError(f"{task_id}: pair deadlines differ from the pinned {profile_id} profile")
        arms.extend(f"{task_id}--{item['system']}" for item in pair_arms)
    if set(ids) != set(TASK_IDS) or len(set(ids)) != EXPECTED_TASK_COUNT or len(arms) != 24:
        raise SeriesAdmissionError("manifest task set or arm count differs from the curated 12x2 protocol")
    plan = manifest.get("dispatch_plan")
    if profile_id == BL043_SHORT_PROFILE_ID and plan is None:
        raise SeriesAdmissionError("BL-043 short profile requires a pair-aligned dispatch plan")
    if plan is not None:
        ordered = [f"{pair['task']['task_id']}--{arm['system']}"
                   for pair in entries for arm in pair["arms"]]
        batches = [item.get("arm_ids") for item in plan.get("batches", [])
                   if isinstance(item, dict)] if isinstance(plan, dict) else []
        batch_size = 2 if profile_id == BL043_SHORT_PROFILE_ID else 3
        expected_batches = [ordered[index:index + batch_size] for index in range(0, 24, batch_size)]
        if (not isinstance(plan, dict)
                or plan.get("schema") != "bananloop-autonomous-v01-24-arm-batch-plan-v1"
                or plan.get("batch_size") != batch_size or plan.get("batch_count") != len(expected_batches)
                or plan.get("ordered_arm_ids") != ordered or batches != expected_batches
                or plan.get("unlaunched_status") != "NOT_LAUNCHED"
                or plan.get("scoring_barrier") != "after_all_24_terminal_results_and_global_freeze"):
            raise SeriesAdmissionError("manifest dispatch plan is not a fixed ordered 8x3 partition")


def batch_execution_policy(manifest: dict[str, Any], batch_index: int | None) -> dict[str, Any]:
    """Return the immutable authorization scope for the whole run or one 3-arm batch."""
    profile_id, seconds = manifest_profile(manifest)
    base = {"seconds_per_arm": seconds, "usage_policy": "OBSERVE_ONLY",
            "paid_api": False, "estimated_spend": "UNKNOWN",
            "provider_enforced_spend_cap": "NONE_CONFIRMED", "provider_fallback": False,
            "hard_call_or_iteration_cap": False,
            "scoring": "after_all_24_arms_terminal_and_frozen",
            "rpdi14_authorization": "NOT_GRANTED_OR_IMPLIED"}
    if profile_id == BL043_SHORT_PROFILE_ID:
        base["execution_profile_id"] = profile_id
    if batch_index is None:
        return {**base, "arm_count": 24}
    plan = manifest.get("dispatch_plan")
    if (isinstance(batch_index, bool) or not isinstance(batch_index, int)
            or not isinstance(plan, dict) or not 1 <= batch_index <= plan.get("batch_count", 0)):
        raise SeriesAdmissionError("batch authorization requires a valid manifest batch index")
    _validate_manifest(manifest)
    return {**base, "arm_count": len(plan["batches"][batch_index - 1]["arm_ids"]),
            "scope": "SERIES_BATCH",
            "batch_index": batch_index, "batch_count": plan["batch_count"],
            "arm_ids": plan["batches"][batch_index - 1]["arm_ids"]}


def _validate_batch_resume_roots(*, manifest: dict[str, Any], batch_index: int,
                                 result_root: Path, archive_root: Path,
                                 after_admission: bool = False) -> None:
    """Allow continuation only from a prior batch with byte-verified terminal receipts."""
    if batch_index == 1:
        if not after_admission and any(path.exists() or path.is_symlink()
                                       for path in (result_root, archive_root)):
            raise SeriesAdmissionError("first batch output roots must be new")
        return
    if (result_root.is_symlink() or not result_root.is_dir()
            or archive_root.is_symlink() or not archive_root.is_dir()):
        raise SeriesAdmissionError("later batches require the existing frozen series roots")
    state_path = result_root / "series-state.json"
    saved_manifest = result_root / "experiment-manifest.json"
    if (state_path.is_symlink() or saved_manifest.is_symlink()
            or not state_path.is_file() or not saved_manifest.is_file()):
        raise SeriesAdmissionError("later batch requires durable series state and manifest")
    # Compare parsed content as well as the embedded digest validated above.
    if json.loads(saved_manifest.read_text(encoding="utf-8")) != manifest:
        raise SeriesAdmissionError("saved series manifest differs from the newly approved manifest")
    state = _read_object(state_path, "series state")
    plan_details = manifest["dispatch_plan"]
    if (state.get("schema") != "bananloop-autonomous-v01-batched-series-state-v1"
            or state.get("manifest_sha256") != manifest["manifest_sha256"]
            or state.get("batch_size") != plan_details["batch_size"]
            or state.get("batch_count") != plan_details["batch_count"]
            or not isinstance(state.get("arms"), dict)):
        raise SeriesAdmissionError("later batch series state does not match the manifest")
    plan = manifest["dispatch_plan"]["ordered_arm_ids"]
    selected = set(manifest["dispatch_plan"]["batches"][batch_index - 1]["arm_ids"])
    batch_size = manifest["dispatch_plan"]["batch_size"]
    short_profile = manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID
    prior = set(plan[:(batch_index - 1) * batch_size])
    for arm_id in plan:
        entry = state["arms"].get(arm_id)
        if not isinstance(entry, dict):
            raise SeriesAdmissionError(f"series state lacks arm receipt state: {arm_id}")
        status = entry.get("status")
        if arm_id in prior:
            receipt = result_root / arm_id / "result.json"
            unfinished = {"NOT_LAUNCHED", "STARTED"}
            if not short_profile:
                unfinished |= {"UNKNOWN", "INTERRUPTED_UNKNOWN", "DISPATCH_UNKNOWN",
                               "STOPPED_UNKNOWN", "INDETERMINATE"}
            if (not isinstance(status, str) or status in unfinished
                    or receipt.is_symlink() or not receipt.is_file()
                    or sha256_file(receipt) != entry.get("result_sha256")):
                raise SeriesAdmissionError("previous batch is incomplete, unknown, or its receipt changed")
        elif arm_id in selected and not after_admission:
            if status != "NOT_LAUNCHED" or (result_root / arm_id).exists():
                raise SeriesAdmissionError("selected batch arm was already launched; replay is forbidden")
        elif arm_id not in selected and not after_admission:
            if status != "NOT_LAUNCHED":
                raise SeriesAdmissionError("unapproved future batch contains a launched arm")


def verify_owner_authorization(*, manifest_path: Path, preflight_path: Path,
                               candidate_checkout: Path, runtime_root: Path,
                               codex_binary: str, harbor_binary: Path,
                               python_binary: str, authorization_path: Path,
                               trust_policy_path: Path | None, state_root: Path,
                               result_root: Path, archive_root: Path,
                               now: datetime | None = None,
                               batch_index: int | None = None,
                               series_protocol_handoff_path: Path | None = None,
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
        untrusted_receipt = json.loads(receipt_raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        untrusted_receipt = None
    if isinstance(untrusted_receipt, dict) and untrusted_receipt.get("schema") == LOCAL_CONFIRMATION_SCHEMA:
        launch_configuration = untrusted_receipt.get("launch_configuration")
        recorded_handoff = (launch_configuration.get("series_protocol_handoff_path")
                            if isinstance(launch_configuration, dict) else None)
        if trust_policy_path is not None:
            raise SeriesAdmissionError("local confirmation cannot satisfy signed authorization mode")
        canonical_local = (json.dumps(untrusted_receipt, sort_keys=True, separators=(",", ":"),
                                      allow_nan=False).encode() + b"\n")
        if canonical_local != receipt_raw:
            raise SeriesAdmissionError("local confirmation receipt is not canonical JSON")
        return verify_local_owner_confirmation(
            receipt=untrusted_receipt, manifest_path=manifest_path, preflight_path=preflight_path,
            candidate_checkout=candidate_checkout, runtime_root=runtime_root,
            codex_binary=codex_binary, harbor_binary=harbor_binary, python_binary=python_binary,
            state_root=state_root, result_root=result_root, archive_root=archive_root,
            request_path=Path(authorization_path).with_name("authorization-request.json"),
            authorization_path=Path(authorization_path),
            now=now, after_admission=_after_admission, batch_index=batch_index,
            series_protocol_handoff_path=(series_protocol_handoff_path or
                                          (Path(recorded_handoff) if recorded_handoff else None)),
        )
    if batch_index is not None:
        raise SeriesAdmissionError("batch-specific production currently requires its own local interactive receipt")
    if trust_policy_path is None:
        raise SeriesAdmissionError("signed owner receipt requires a protected trust policy")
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
                                  execution_profile_id=manifest_profile(manifest)[0],
                                  require_fresh=not _after_admission):
        raise SeriesAdmissionError("preflight is not READY or is not bound to this manifest/source")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    configuration = build_launch_configuration(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, trust_policy_path=trust_policy_path,
        state_root=state_root, result_root=result_root, archive_root=archive_root,
        series_protocol_handoff_path=series_protocol_handoff_path,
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
    expected_policy = (batch_execution_policy(manifest, batch_index)
                       if manifest_profile(manifest)[0] == BL043_SHORT_PROFILE_ID else {
        "arm_count": 24, "seconds_per_arm": ARM_SECONDS, "usage_policy": "OBSERVE_ONLY",
        "paid_api": False, "estimated_spend": "UNKNOWN",
        "provider_enforced_spend_cap": "NONE_CONFIRMED", "provider_fallback": False,
        "hard_call_or_iteration_cap": False,
        "scoring": "after_all_24_arms_terminal_and_frozen",
        "rpdi14_authorization": "NOT_GRANTED_OR_IMPLIED",
    })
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
                                            trust_policy_path: Path | None, state_root: Path,
                                            result_root: Path, archive_root: Path,
                                            now: datetime | None = None,
                                            batch_index: int | None = None,
                                            series_protocol_handoff_path: Path | None = None) -> dict[str, Any]:
    """Recheck a consumed launch without restarting the preflight freshness window."""
    return verify_owner_authorization(
        manifest_path=manifest_path, preflight_path=preflight_path,
        candidate_checkout=candidate_checkout, runtime_root=runtime_root,
        codex_binary=codex_binary, harbor_binary=harbor_binary,
        python_binary=python_binary, authorization_path=authorization_path,
        trust_policy_path=trust_policy_path, state_root=state_root,
        result_root=result_root, archive_root=archive_root, now=now,
        batch_index=batch_index, series_protocol_handoff_path=series_protocol_handoff_path,
        _after_admission=True,
    )


def consume_launch_id(*, admitted: dict[str, Any], state_root: Path) -> Path:
    """Durably reserve a verified launch ID; repeated dispatch is prohibited."""
    if admitted.get("status") not in {"ADMITTED", "ADMITTED_LOCAL_AUDIT_ONLY",
                                       "ADMITTED_CHAT_AUTHORIZATION_AUDIT_ONLY"} or not re.fullmatch(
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
