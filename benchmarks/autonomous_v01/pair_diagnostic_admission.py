"""One-use admission for a separately approved CARPS public DEV diagnostic pair.

This module only validates and consumes an authorization; it does not launch a
provider, evaluator, or modify any campaign. Chat authorization is audit evidence,
not a cryptographic identity assertion. The caller must independently obtain the
new approval and pin its exact bytes and dispatch identity.
"""
from __future__ import annotations

import hashlib
import json
import base64
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .runner import canonical_sha

TASK_ID = "carps-star-discrepancy-subset-select"
ARM_IDS = [f"{TASK_ID}--codex_direct", f"{TASK_ID}--bananloop_full"]
SOURCE_SHA = "5d1f6f829b213644a5cf66902d8cfb32f6d7c172"
TASK_SHA256 = "e149dd3b1c959c445e2d06f25ad2753124837bae6011e540ec9e516fdf5c1482"
IMAGE = "bananloop-are-carps-public-dev:1.1.0"
IMAGE_ID = "sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2"
GRANT_SCHEMA = "bananloop-autonomous-v01-carps-pair-authorization-v1"
FRESH_GRANT_SCHEMA = "bananloop-autonomous-v01-carps-pair-authorization-v2"
PREFLIGHT_SCHEMA = "bananloop-autonomous-v01-carps-pair-preflight-v1"
MANIFEST_SCHEMA = "bananloop-autonomous-v01-carps-pair-manifest-v1"
# Each frozen artifact is scored in its own subprocess after both arms finish.
SCORER_WALL_SECONDS = 360
SCORING_RESERVE_SECONDS = 2 * SCORER_WALL_SECONDS
PAIR_RESERVE_SECONDS = 2 * 600 + 60 + SCORING_RESERVE_SECONDS
PROFILE_600 = "BL-043-12x2-600s-v1"
PROFILE_3600 = "BL-043-12x2-3600s-v1"
PROFILE_SECONDS = {PROFILE_600: 600, PROFILE_3600: 3600}
# One fixed location and key, independent of all caller-selected paths and grants.
GLOBAL_LEDGER = Path.home() / ".local/state/bananloop/carps-pair-diagnostic-ledger"
OLD_TASKS = {"task_bfa5dc0d75a8"}
OLD_DISPATCHES = {"ctx_4804adba327a"}


def _exploration_python_preflight_matches(preflight: dict[str, Any],
                                          candidate_checkout: Path) -> bool:
    """Require a no-dispatch Full interpreter proof bound to this checkout."""
    evidence = preflight.get("exploration_python_preflight")
    checkout = Path(candidate_checkout).resolve(strict=False)
    if not isinstance(evidence, dict) or evidence.get("status") != "READY_NO_DISPATCH":
        return False
    python_binary = evidence.get("python_binary")
    if not isinstance(python_binary, str) or not Path(python_binary).is_absolute():
        return False
    try:
        binary_path = Path(python_binary)
        binary_path.relative_to(checkout)
    except ValueError:
        return False
    return (evidence.get("python_prefix") == str((checkout / ".venv").resolve(strict=False))
            and evidence.get("pinned_cli_path") == str(
                (checkout / "src/bananloop/cli.py").resolve(strict=False))
            and isinstance(evidence.get("pydantic_version"), str)
            and bool(evidence["pydantic_version"]))


def admit_fresh_pair(*, grant_path: Path, expected_grant_sha256: str,
                     authorization_task_id: str, dispatch_id: str,
                     manifest_path: Path, preflight_path: Path,
                     runtime_descriptor_path: Path, evaluator_descriptor_path: Path,
                     parent_state_path: Path, parent_root: Path,
                     old_supplemental_roots: list[Path],
                     state_root: Path, output_root: Path, work_root: Path, archive_root: Path,
                     candidate_checkout: Path, now: datetime | None = None,
                     resume_unstarted: bool = False,
                     preparation_seconds: int = 1,
                     daily_limit_seconds: int = 5400) -> dict[str, Any]:
    """Consume a new independent pair authorization without touching legacy claims.

    The authorization must bind this exact task/dispatch, manifest, preflight,
    evaluator pins, protected prior UNKNOWN, and fresh execution roots. The
    per-dispatch ledger keeps this new campaign separate from the retired
    recovery-only global pair claim.
    """
    grant, grant_sha = _read(grant_path)
    from .daily_budget import DAILY_LIMIT_SECONDS, OVERRIDE_LIMIT_SECONDS, EVENING_LIMIT_SECONDS, EXTENDED_LIMIT_SECONDS
    if daily_limit_seconds not in {DAILY_LIMIT_SECONDS, OVERRIDE_LIMIT_SECONDS, EVENING_LIMIT_SECONDS, EXTENDED_LIMIT_SECONDS}:
        raise PairAdmissionError("daily budget limit is not an allowed short-profile value")
    if grant.get("daily_budget_limit_seconds", DAILY_LIMIT_SECONDS) != daily_limit_seconds:
        raise PairAdmissionError("daily limit override is not bound by the exact fresh grant")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        grant_created, grant_expires = _stamp(grant.get("created_at")), _stamp(grant.get("expires_at"))
    except PairAdmissionError:
        raise PairAdmissionError("fresh pair grant has no valid bounded expiry") from None
    if (grant.get("schema") != FRESH_GRANT_SCHEMA or grant.get("approved") is not True
            or grant.get("scope") != "CARPS_ONE_DIAGNOSTIC_PAIR"
            or grant.get("max_pairs") != 1 or grant.get("max_arms") != 2
            or grant.get("parent_mutation") != "PROHIBITED"
            or not isinstance(authorization_task_id, str) or not re.fullmatch(r"task_[a-z0-9]{12,32}", authorization_task_id)
            or not isinstance(dispatch_id, str) or not re.fullmatch(r"ctx_[a-z0-9]{12,32}", dispatch_id)
            or authorization_task_id in OLD_TASKS or dispatch_id in OLD_DISPATCHES
            or grant.get("authorization_task_id") != authorization_task_id
            or grant.get("dispatch_id") != dispatch_id
            or grant.get("authorization_basis") != "explicit-user-task"
            or not _digest(expected_grant_sha256) or expected_grant_sha256 != grant_sha
            or grant_created > current or current - grant_created > timedelta(hours=1)
            or grant_expires <= current or grant_expires <= grant_created
            or grant_expires - grant_created > timedelta(hours=1)):
        raise PairAdmissionError("fresh task/dispatch authorization or grant bytes invalid")

    manifest, manifest_sha = _read(manifest_path)
    preflight, preflight_sha = _read(preflight_path)
    runtime, runtime_sha = _read(runtime_descriptor_path)
    evaluator, evaluator_sha = _read(evaluator_descriptor_path)
    parent, parent_sha = _read(parent_state_path)
    bindings = {"manifest_sha256": manifest_sha, "preflight_sha256": preflight_sha,
                "runtime_descriptor_sha256": runtime_sha,
                "evaluator_descriptor_sha256": evaluator_sha,
                "parent_state_sha256": parent_sha}
    if any(grant.get(key) != value for key, value in bindings.items()):
        raise PairAdmissionError("fresh grant evidence bytes differ from approved bindings")
    profile_id = manifest.get("profile_id")
    expected_pair_id = f"{authorization_task_id}:{dispatch_id}:{manifest_sha}"
    if (profile_id != PROFILE_600 or grant.get("profile_id") != profile_id
            or grant.get("pair_id") != expected_pair_id):
        raise PairAdmissionError("fresh grant and manifest must bind the same 600-second profile and stable pair ID")
    if (manifest.get("schema") != MANIFEST_SCHEMA or manifest.get("task_id") != TASK_ID
            or not re.fullmatch(r"[0-9a-f]{40}", str(manifest.get("candidate_source_sha", "")))
            or manifest.get("model") != "gpt-6-luna" or manifest.get("reasoning") != "medium"
            or manifest.get("seconds_per_arm") != PROFILE_SECONDS[profile_id] or manifest.get("capacity") != 1
            or manifest.get("stop_on_unknown") is not True
            or manifest.get("arms") != [{"arm_id": ARM_IDS[0], "system": "codex_direct"},
                                         {"arm_id": ARM_IDS[1], "system": "bananloop_full"}]
            or manifest.get("task_sha256") != TASK_SHA256 or manifest.get("image") != IMAGE
            or manifest.get("image_id") != IMAGE_ID
            or manifest.get("manifest_sha256") != canonical_sha({
                key: value for key, value in manifest.items() if key != "manifest_sha256"
            })):
        raise PairAdmissionError("fresh manifest is not the exact two-arm CARPS pair")
    if (runtime.get("task_id") != TASK_ID or runtime.get("task_sha256") != TASK_SHA256
            or runtime.get("public_dev_image_id") != IMAGE_ID
            or runtime.get("fixture_sha256") != manifest.get("fixture_sha256")
            or evaluator.get("task_id") != TASK_ID or evaluator.get("tier") != "DEV"
            or evaluator.get("fixture_sha256") != manifest.get("fixture_sha256")
            or not _digest(evaluator.get("evaluator_sha256"))):
        raise PairAdmissionError("fresh task/image/evaluator pins differ")
    fixture_path = _path(Path(str(runtime.get("fixture_path", ""))))
    try:
        from bananloop.evaluator_fixture import EvaluatorFixtureV1
        fixture = EvaluatorFixtureV1.load(fixture_path)
        bundle = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
    except Exception as exc:
        raise PairAdmissionError("fresh public evaluator fixture is invalid") from exc
    if (fixture.content_digest() != manifest.get("fixture_sha256")
            or hashlib.sha256(bundle).hexdigest() != evaluator.get("evaluator_sha256")
            or not any(tier.tier == "dev" for tier in fixture.tiers)
            or any(tier.tier not in {"dev", "validation"} for tier in fixture.tiers)):
        raise PairAdmissionError("fresh evaluator bytes or tiers differ from the manifest")
    if (preflight.get("schema") != PREFLIGHT_SCHEMA or preflight.get("status") != "READY"
            or preflight.get("blockers") != [] or preflight.get("arm_ids") != ARM_IDS
            or preflight.get("profile_id") != profile_id
            or preflight.get("seconds_per_arm") != PROFILE_SECONDS[profile_id]
            or preflight.get("manifest_sha256") != manifest_sha
            or preflight.get("candidate_source_sha") != manifest.get("candidate_source_sha")
            or preflight.get("runtime_descriptor_sha256") != runtime_sha
            or preflight.get("evaluator_descriptor_sha256") != evaluator_sha
            or not _exploration_python_preflight_matches(preflight, candidate_checkout)
            or preflight.get("live_models_started") is not False
            or preflight.get("evaluator_started") is not False):
        raise PairAdmissionError("fresh pair preflight is blocked or mismatched")
    age = current - _stamp(preflight.get("generated_at"))
    if age < timedelta(0) or age > timedelta(hours=1):
        raise PairAdmissionError("fresh pair preflight is stale or in the future")
    from .daily_budget import DailyBudgetError, DailyBudgetLedger, resolve_daily_ledger_path
    daily_path = resolve_daily_ledger_path()
    daily_preflight = preflight.get("daily_budget_preflight")
    if (not isinstance(daily_preflight, dict)
            or daily_preflight.get("ledger_path") != str(daily_path)
            or daily_preflight.get("pair_reservation_seconds") != PAIR_RESERVE_SECONDS
            or daily_preflight.get("limit_seconds", DAILY_LIMIT_SECONDS) != daily_limit_seconds
            or daily_preflight.get("scoring_reserve_seconds") != SCORING_RESERVE_SECONDS
            or daily_preflight.get("cleanup_reserve_seconds") != 60
            or type(daily_preflight.get("preparation_seconds")) is not int
            or daily_preflight["preparation_seconds"] <= 0):
        raise PairAdmissionError("fresh preflight does not bind the 600-second profile to the shared daily ledger")
    daily = DailyBudgetLedger(daily_path, clock=lambda: current.timestamp(), limit_seconds=daily_limit_seconds)
    try:
        daily.verify_charge(f"preflight:{manifest_sha}", daily_preflight["preparation_seconds"],
                            category="preparation")
    except DailyBudgetError as exc:
        raise PairAdmissionError(f"fresh preflight daily preparation charge is missing: {exc}") from exc
    finally:
        daily.close()
    if parent.get("status") != "STOPPED_UNKNOWN":
        raise PairAdmissionError("protected parent must remain STOPPED_UNKNOWN")

    roots = [_path(Path(p)) for p in (state_root, output_root, work_root, archive_root)]
    protected = [_path(Path(parent_root)), *[_path(Path(p)) for p in old_supplemental_roots], _path(GLOBAL_LEDGER)]
    if not old_supplemental_roots or not _path(Path(parent_state_path)).is_relative_to(protected[0]):
        raise PairAdmissionError("protected parent and supplemental roots are required")
    # The candidate checkout may be mutated by an approved Full continuation.
    # Keep it outside every protected historical tree, including a STOPPED_UNKNOWN
    # parent; otherwise ignored runtime files can change the parent's evidence tree.
    checkout = _path(Path(candidate_checkout))
    _separate(roots + protected + [checkout])
    if any(path.exists() or path.is_symlink() for path in roots):
        raise PairAdmissionError("fresh pair roots must be new and unused")
    approved_roots = {"state": str(roots[0]), "output": str(roots[1]), "work": str(roots[2]),
                      "archive": str(roots[3]), "parent": str(protected[0]),
                      "old_supplemental": [str(path) for path in protected[1:-1]]}
    if grant.get("roots") != approved_roots:
        raise PairAdmissionError("fresh approved root bindings differ")
    _source_exact(Path(candidate_checkout), manifest["candidate_source_sha"])
    from . import no_dispatch_reconciliation as active_check
    if active_check._active_processes() or active_check._active_containers():
        raise PairAdmissionError("active benchmark work blocks fresh pair admission")
    if type(preparation_seconds) is not int or preparation_seconds <= 0:
        raise PairAdmissionError("fresh pair preparation time must be a positive whole number of seconds")
    if any(daily_path.is_relative_to(path) or path.is_relative_to(daily_path)
           for path in roots + protected + [checkout]):
        raise PairAdmissionError("daily budget ledger must be outside pair roots and protected trees")
    daily = DailyBudgetLedger(daily_path, clock=lambda: current.timestamp(), limit_seconds=daily_limit_seconds)
    try:
        pair_id = expected_pair_id
        reservation = daily.reserve_pair(pair_id, profile_id=profile_id,
                                         cleanup_reserve_seconds=60,
                                         scoring_reserve_seconds=SCORING_RESERVE_SECONDS,
                                         now_epoch=current.timestamp())
        if reservation.get("created") is not True:
            raise PairAdmissionError("daily pair reservation already exists; a repeated reservation cannot launch")
        preparation_charge = daily.charge(f"{pair_id}:preparation", preparation_seconds,
                                          category="preparation")
    except DailyBudgetError as exc:
        raise PairAdmissionError(f"short-profile daily budget blocked admission: {exc}") from exc
    finally:
        daily.close()
    daily_evidence = {"profile_id": profile_id, "pair_id": pair_id,
                      "limit_seconds": daily_limit_seconds,
                      "ledger_path": str(daily_path), "reservation": reservation,
                      "preparation_seconds": preparation_seconds,
                      "preparation_charge": preparation_charge}
    for path, digest in ((grant_path, grant_sha), (manifest_path, manifest_sha),
                         (preflight_path, preflight_sha), (runtime_descriptor_path, runtime_sha),
                         (evaluator_descriptor_path, evaluator_sha), (parent_state_path, parent_sha)):
        if hashlib.sha256(_bytes(path)).hexdigest() != digest:
            raise PairAdmissionError("fresh evidence changed before claim")

    ledger_root = _path(GLOBAL_LEDGER) / "campaigns"
    ledger_path = ledger_root / f"{authorization_task_id}-{dispatch_id}"
    if any(path.is_symlink() for path in (ledger_root, ledger_path)):
        raise PairAdmissionError("fresh campaign ledger path is unsafe")
    ledger_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    claim_path = ledger_path / "pair-claim.json"
    claim = {"schema": "bananloop-autonomous-v01-carps-pair-claim-v2",
             "authorization_task_id": authorization_task_id, "dispatch_id": dispatch_id,
             "grant_sha256": grant_sha, **bindings, "roots": approved_roots,
             "profile_id": profile_id, "daily_budget": daily_evidence,
             "created_at": current.isoformat().replace("+00:00", "Z")}
    execution_claim = ledger_path / "carps-pair-execution.json"
    if resume_unstarted:
        if not claim_path.is_file() or claim_path.is_symlink():
            raise PairAdmissionError("no existing fresh pair claim is available to resume")
        existing, _existing_sha = _read(claim_path)
        comparable = {key: value for key, value in claim.items() if key != "created_at"}
        if (any(existing.get(key) != value for key, value in comparable.items())
                or not isinstance(existing.get("created_at"), str)
                or execution_claim.exists() or execution_claim.is_symlink()):
            raise PairAdmissionError("fresh pair claim is not safely resumable before execution")
        return {"schema": claim["schema"], "status": "PAIR_ADMITTED_ONCE",
                "resumed_unstarted_claim": True,
                "authorization_task_id": authorization_task_id, "dispatch_id": dispatch_id,
                "grant_path": str(_path(grant_path)), "grant_sha256": grant_sha,
                "claim_path": str(claim_path), "ledger_path": str(ledger_path),
                "roots": approved_roots, "profile_id": profile_id,
                "daily_budget": daily_evidence, **bindings}
    if claim_path.exists() or claim_path.is_symlink():
        raise PairAdmissionError("fresh campaign one-use admission already consumed")
    try:
        fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o400)
    except FileExistsError as exc:
        raise PairAdmissionError("fresh campaign one-use admission already consumed") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(claim, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(ledger_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return {"schema": claim["schema"], "status": "PAIR_ADMITTED_ONCE",
            "authorization_task_id": authorization_task_id, "dispatch_id": dispatch_id,
            "grant_path": str(_path(grant_path)), "grant_sha256": grant_sha,
            "claim_path": str(claim_path), "ledger_path": str(ledger_path),
            "roots": approved_roots, "profile_id": profile_id,
            "daily_budget": daily_evidence, **bindings}


class PairAdmissionError(ValueError):
    """The new pair is not admitted."""


def _path(path: Path) -> Path:
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts or any(x.is_symlink() for x in (p, *p.parents)):
        raise PairAdmissionError("path must be absolute and contain no symlinks or traversal")
    return p


def _bytes(path: Path) -> bytes:
    p = _path(path)
    try:
        if not p.is_file():
            raise PairAdmissionError("pinned file is missing or unsafe")
        return p.read_bytes()
    except OSError as exc:
        raise PairAdmissionError("pinned file is unreadable") from exc


def _read(path: Path) -> tuple[dict[str, Any], str]:
    raw = _bytes(path)
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise PairAdmissionError("invalid JSON evidence") from exc
    if not isinstance(value, dict):
        raise PairAdmissionError("evidence must be a JSON object")
    return value, hashlib.sha256(raw).hexdigest()


def _digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _stamp(value: Any) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError) as exc:
        raise PairAdmissionError("invalid preflight timestamp") from exc


def _source(checkout: Path) -> None:
    checkout = _path(checkout)
    if not checkout.is_dir():
        raise PairAdmissionError("candidate checkout is unavailable")
    try:
        head = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                              check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
                               check=True, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise PairAdmissionError("candidate checkout cannot be verified") from exc
    if head != SOURCE_SHA or dirty:
        raise PairAdmissionError("candidate checkout differs from exact clean source pin")


def _source_exact(checkout: Path, expected_sha: str) -> None:
    """Verify a fresh v2 pair's candidate against its manifest-bound source pin."""
    checkout = _path(checkout)
    if not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
        raise PairAdmissionError("candidate source pin is malformed")
    if not checkout.is_dir():
        raise PairAdmissionError("candidate checkout is unavailable")
    try:
        head = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                              check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
                               check=True, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise PairAdmissionError("candidate checkout cannot be verified") from exc
    if head != expected_sha or dirty:
        raise PairAdmissionError("candidate checkout differs from the exact clean manifest source pin")


def _separate(paths: list[Path]) -> None:
    for i, p in enumerate(paths):
        for q in paths[i + 1:]:
            if p == q or p in q.parents or q in p.parents:
                raise PairAdmissionError("pair roots overlap protected or other pair roots")


def admit_pair(*, grant_path: Path, expected_grant_sha256: str,
               authorization_task_id: str, dispatch_id: str, manifest_path: Path,
               preflight_path: Path, runtime_descriptor_path: Path,
               evaluator_descriptor_path: Path, reconciliation_path: Path,
               recovery_claim_path: Path, parent_state_path: Path,
               parent_root: Path, old_supplemental_roots: list[Path],
               state_root: Path, output_root: Path, work_root: Path, archive_root: Path,
               candidate_checkout: Path, now: datetime | None = None) -> dict[str, Any]:
    """Validate exact approved bytes and atomically consume the single global claim.

    All arguments including grant hash and dispatch identity must be supplied from
    the new user approval, not derived from untrusted grant content. Paths must be
    stable against concurrent substitution by the local caller. A consumed claim is
    never removed, even after an error or crash.
    """
    grant, grant_sha = _read(grant_path)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        grant_created, grant_expires = _stamp(grant.get("created_at")), _stamp(grant.get("expires_at"))
    except PairAdmissionError:
        raise PairAdmissionError("one-use pair grant has no valid bounded expiry") from None
    if (not _digest(expected_grant_sha256) or grant_sha != expected_grant_sha256
            or not isinstance(authorization_task_id, str) or not authorization_task_id.startswith("task_")
            or not isinstance(dispatch_id, str) or not dispatch_id.startswith("ctx_")
            or authorization_task_id in OLD_TASKS or dispatch_id in OLD_DISPATCHES
            or grant.get("schema") != GRANT_SCHEMA or grant.get("approved") is not True
            or grant.get("scope") != "CARPS_ONE_DIAGNOSTIC_PAIR"
            or grant.get("max_pairs") != 1 or grant.get("max_arms") != 2
            or grant_created > current or current - grant_created > timedelta(hours=1)
            or grant_expires <= current or grant_expires <= grant_created
            or grant_expires - grant_created > timedelta(hours=1)
            or grant.get("authorization_task_id") != authorization_task_id
            or grant.get("dispatch_id") != dispatch_id):
        raise PairAdmissionError("new task/dispatch authorization or grant bytes invalid")
    manifest, manifest_sha = _read(manifest_path)
    preflight, preflight_sha = _read(preflight_path)
    runtime, runtime_sha = _read(runtime_descriptor_path)
    evaluator, evaluator_sha = _read(evaluator_descriptor_path)
    reconciliation, reconciliation_sha = _read(reconciliation_path)
    recovery_claim, recovery_claim_sha = _read(recovery_claim_path)
    parent, parent_sha = _read(parent_state_path)
    bindings = {"manifest_sha256": manifest_sha, "preflight_sha256": preflight_sha,
                "runtime_descriptor_sha256": runtime_sha, "evaluator_descriptor_sha256": evaluator_sha,
                "parent_state_sha256": parent_sha, "reconciliation_sha256": reconciliation_sha}
    if any(grant.get(k) != v for k, v in bindings.items()):
        raise PairAdmissionError("grant evidence bytes differ from approved bindings")
    from . import no_dispatch_reconciliation as reconciliation_contract
    if (reconciliation.get("schema") != reconciliation_contract.RECONCILIATION_SCHEMA
            or reconciliation.get("status") != "NO_EXTERNAL_DISPATCH_PROVEN"
            or reconciliation.get("parent_outcome_sha256") != reconciliation_contract.PAIR_OUTCOME_SHA256
            or reconciliation.get("original_claim_sha256") != reconciliation_contract.CLAIM_SHA256
            or reconciliation.get("original_unknown_report_sha256") != reconciliation_contract.UNKNOWN_REPORT_SHA256
            or reconciliation.get("historical_unknown_mutated") is not False
            or recovery_claim.get("schema") != reconciliation_contract.RECOVERY_CLAIM_SCHEMA
            or recovery_claim.get("state") != "ONE_USE_RECOVERY_AVAILABLE"
            or recovery_claim.get("reconciliation_sha256") != reconciliation_sha
            or recovery_claim.get("authorization_task_id") != authorization_task_id
            or recovery_claim.get("dispatch_id") != dispatch_id
            or recovery_claim.get("allowed_exploration_attempts") != 1):
        raise PairAdmissionError("no-dispatch reconciliation or one-use recovery claim is invalid")
    if (manifest.get("schema") != MANIFEST_SCHEMA or manifest.get("task_id") != TASK_ID
            or manifest.get("candidate_source_sha") != SOURCE_SHA
            or manifest.get("model") != "gpt-6-luna" or manifest.get("reasoning") != "medium"
            or manifest.get("seconds_per_arm") != 3600 or manifest.get("capacity") != 1
            or manifest.get("stop_on_unknown") is not True
            or manifest.get("arms") != [{"arm_id": ARM_IDS[0], "system": "codex_direct"},
                                         {"arm_id": ARM_IDS[1], "system": "bananloop_full"}]
            or manifest.get("task_sha256") != TASK_SHA256 or manifest.get("image") != IMAGE
            or manifest.get("image_id") != IMAGE_ID
            or reconciliation.get("manifest_sha256") != manifest.get("manifest_sha256")
            or reconciliation.get("preflight_file_sha256") != preflight_sha):
        raise PairAdmissionError("manifest is not the exact two-arm CARPS pair")
    if (runtime.get("task_id") != TASK_ID or runtime.get("task_sha256") != TASK_SHA256
            or runtime.get("public_dev_image_id") != IMAGE_ID
            or runtime.get("fixture_sha256") != manifest.get("fixture_sha256")
            or evaluator.get("task_id") != TASK_ID or evaluator.get("tier") != "DEV"
            or evaluator.get("fixture_sha256") != manifest.get("fixture_sha256")
            or not _digest(evaluator.get("evaluator_sha256"))):
        raise PairAdmissionError("task, runtime, image or evaluator descriptor pin mismatch")
    fixture_path = _path(Path(str(runtime.get("fixture_path", ""))))
    try:
        from bananloop.evaluator_fixture import EvaluatorFixtureV1
        fixture = EvaluatorFixtureV1.load(fixture_path)
        evaluator_bundle = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
    except Exception as exc:
        raise PairAdmissionError("pinned public evaluator fixture is invalid or unreadable") from exc
    fixture_digest = fixture.content_digest()
    bundle_digest = hashlib.sha256(evaluator_bundle).hexdigest()
    if (fixture_digest != manifest.get("fixture_sha256")
            or any(tier.tier not in {"dev", "validation"} for tier in fixture.tiers)
            or not any(tier.tier == "dev" for tier in fixture.tiers)
            or evaluator.get("evaluator_sha256") != bundle_digest):
        raise PairAdmissionError("evaluator bytes/tier differ from the frozen public DEV fixture")
    if (preflight.get("schema") != PREFLIGHT_SCHEMA or preflight.get("status") != "READY"
            or preflight.get("blockers") != [] or preflight.get("arm_ids") != ARM_IDS
            or preflight.get("manifest_sha256") != manifest_sha
            or preflight.get("candidate_source_sha") != SOURCE_SHA
            or preflight.get("runtime_descriptor_sha256") != runtime_sha
            or preflight.get("evaluator_descriptor_sha256") != evaluator_sha
            or preflight.get("live_models_started") is not False
            or preflight.get("evaluator_started") is not False):
        raise PairAdmissionError("preflight is not ready or bound to the exact pair")
    age = current - _stamp(preflight.get("generated_at"))
    if age < timedelta(0) or age > timedelta(hours=1):
        raise PairAdmissionError("preflight is stale or in the future")
    if parent.get("status") != "STOPPED_UNKNOWN" or grant.get("parent_mutation") != "PROHIBITED":
        raise PairAdmissionError("parent UNKNOWN state must be preserved")
    roots = [_path(Path(p)) for p in (state_root, output_root, work_root, archive_root)]
    protected = [_path(Path(parent_root)), *[_path(Path(p)) for p in old_supplemental_roots], _path(GLOBAL_LEDGER)]
    if not old_supplemental_roots or not _path(Path(parent_state_path)).is_relative_to(protected[0]):
        raise PairAdmissionError("parent state or supplemental roots missing")
    _separate(roots + protected)
    if any(p.exists() for p in roots):
        raise PairAdmissionError("pair roots must be fresh and unused")
    approved_roots = {"state": str(roots[0]), "output": str(roots[1]), "work": str(roots[2]),
                      "archive": str(roots[3]), "parent": str(protected[0]),
                      "old_supplemental": [str(p) for p in protected[1:-1]]}
    if grant.get("roots") != approved_roots:
        raise PairAdmissionError("approved root binding differs")
    expected_recovery_claim = _path(GLOBAL_LEDGER) / "carps-reconciled-pair-claim.json"
    if _path(Path(recovery_claim_path)) != expected_recovery_claim:
        raise PairAdmissionError("recovery claim is not in the fixed global one-use ledger")
    recovery_consumed = expected_recovery_claim.with_name("carps-reconciled-pair-claim-consumed.json")
    if recovery_consumed.exists() or recovery_consumed.is_symlink():
        raise PairAdmissionError("the reconciled one-use recovery claim was already consumed")
    _source(candidate_checkout)
    # Recheck immutable inputs immediately before claim creation.
    for path, digest in ((grant_path, grant_sha), (manifest_path, manifest_sha),
                         (preflight_path, preflight_sha), (runtime_descriptor_path, runtime_sha),
                         (evaluator_descriptor_path, evaluator_sha), (parent_state_path, parent_sha),
                         (reconciliation_path, reconciliation_sha), (recovery_claim_path, recovery_claim_sha)):
        if hashlib.sha256(_bytes(path)).hexdigest() != digest:
            raise PairAdmissionError("evidence changed before claim")
    if reconciliation_contract._active_processes() or reconciliation_contract._active_containers():
        raise PairAdmissionError("active benchmark work blocks the pair admission")
    ledger = _path(GLOBAL_LEDGER)
    try:
        ledger.mkdir(parents=True, exist_ok=True, mode=0o700)
        _path(ledger)
        claim = ledger / "single-carps-pair.json"
        fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError as exc:
        raise PairAdmissionError("pair authorization already consumed; replay forbidden") from exc
    except OSError as exc:
        raise PairAdmissionError("global admission ledger unavailable") from exc
    receipt = {"schema": "bananloop-autonomous-v01-carps-pair-claim-v1", "grant_sha256": grant_sha,
               "authorization_task_id": authorization_task_id, "dispatch_id": dispatch_id,
               "roots": approved_roots, **bindings}
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(receipt, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(ledger, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    consumed = recovery_consumed
    try:
        fd = os.open(consumed, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError as exc:
        raise PairAdmissionError("the reconciled one-use recovery claim was already consumed") from exc
    consumed_receipt = {"schema": "bananloop-autonomous-v01-carps-reconciled-pair-claim-consumption-v1",
                       "claim_sha256": recovery_claim_sha, "reconciliation_sha256": reconciliation_sha,
                       "pair_claim_sha256": hashlib.sha256(_bytes(claim)).hexdigest(),
                       "state": "CONSUMED_NO_REPLAY"}
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(consumed_receipt, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(ledger, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return {"status": "PAIR_ADMITTED_ONCE", "claim_path": str(claim), **receipt}


def load_unstarted_consumed_pair(*, grant_path: Path, expected_grant_sha256: str,
                                 authorization_task_id: str, dispatch_id: str,
                                 manifest_path: Path, preflight_path: Path,
                                 runtime_descriptor_path: Path, evaluator_descriptor_path: Path,
                                 reconciliation_path: Path, recovery_claim_path: Path,
                                 parent_state_path: Path, parent_root: Path,
                                 old_supplemental_roots: list[Path], state_root: Path,
                                 output_root: Path, work_root: Path, archive_root: Path,
                                 candidate_checkout: Path,
                                 now: datetime | None = None) -> dict[str, Any]:
    """Resume the same admission only if no pair execution claim ever started.

    This is not a new admission, claim, or UNKNOWN replay. It recovers a
    process that failed in the local launcher preconditions after the original
    admission consumed its one-use grant but before the pair execution fence
    or any model/evaluator dispatch. Every already-consumed byte binding is
    rechecked and the continuation is refused if the execution claim or any
    work/output root exists.
    """
    grant, grant_sha = _read(grant_path)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        expiry = _stamp(grant.get("expires_at"))
    except PairAdmissionError:
        raise PairAdmissionError("consumed grant has no valid expiry") from None
    bindings = {
        "manifest_sha256": hashlib.sha256(_bytes(Path(manifest_path))).hexdigest(),
        "preflight_sha256": hashlib.sha256(_bytes(Path(preflight_path))).hexdigest(),
        "runtime_descriptor_sha256": hashlib.sha256(_bytes(Path(runtime_descriptor_path))).hexdigest(),
        "evaluator_descriptor_sha256": hashlib.sha256(_bytes(Path(evaluator_descriptor_path))).hexdigest(),
        "parent_state_sha256": hashlib.sha256(_bytes(Path(parent_state_path))).hexdigest(),
        "reconciliation_sha256": hashlib.sha256(_bytes(Path(reconciliation_path))).hexdigest(),
    }
    ledger = _path(GLOBAL_LEDGER)
    claim_path = ledger / "single-carps-pair.json"
    claim, claim_sha = _read(claim_path)
    consumed_path = ledger / "carps-reconciled-pair-claim-consumed.json"
    consumed, _ = _read(consumed_path)
    recovery_path = _path(Path(recovery_claim_path))
    recovery, recovery_sha = _read(recovery_path)
    execution_path = ledger / "carps-pair-execution.json"
    if (grant_sha != expected_grant_sha256
            or grant.get("schema") != GRANT_SCHEMA or grant.get("approved") is not True
            or grant.get("scope") != "CARPS_ONE_DIAGNOSTIC_PAIR"
            or grant.get("max_pairs") != 1 or grant.get("max_arms") != 2
            or grant.get("authorization_task_id") != authorization_task_id
            or grant.get("dispatch_id") != dispatch_id or expiry <= current
            or claim.get("schema") != "bananloop-autonomous-v01-carps-pair-claim-v1"
            or claim.get("grant_sha256") != grant_sha
            or claim.get("authorization_task_id") != authorization_task_id
            or claim.get("dispatch_id") != dispatch_id
            or claim.get("roots") != grant.get("roots")
            or any(claim.get(key) != value for key, value in bindings.items())
            or any(grant.get(key) != value for key, value in bindings.items())
            or consumed.get("state") != "CONSUMED_NO_REPLAY"
            or consumed.get("pair_claim_sha256") != claim_sha
            or consumed.get("claim_sha256") != recovery_sha
            or consumed.get("reconciliation_sha256") != bindings["reconciliation_sha256"]
            or recovery.get("schema") != "bananloop-autonomous-v01-carps-reconciled-pair-claim-v1"
            or recovery.get("state") != "ONE_USE_RECOVERY_AVAILABLE"
            or recovery.get("authorization_task_id") != authorization_task_id
            or recovery.get("dispatch_id") != dispatch_id
            or recovery.get("allowed_exploration_attempts") != 1
            or recovery.get("reconciliation_sha256") != bindings["reconciliation_sha256"]
            or recovery_path != _path(GLOBAL_LEDGER) / "carps-reconciled-pair-claim.json"
            or execution_path.exists() or execution_path.is_symlink()):
        raise PairAdmissionError("consumed pair cannot resume: pins differ or execution has started")
    roots = {"state": Path(state_root), "output": Path(output_root),
             "work": Path(work_root), "archive": Path(archive_root)}
    approved_roots = {key: str(value) for key, value in roots.items()}
    approved_roots.update({"parent": str(_path(Path(parent_root))),
                           "old_supplemental": [str(_path(Path(item)))
                                                for item in old_supplemental_roots]})
    if (claim.get("roots") != approved_roots
            or not Path(parent_state_path).is_relative_to(Path(parent_root))
            or not old_supplemental_roots):
        raise PairAdmissionError("consumed pair recovery root bindings differ")
    protected = [Path(parent_root), *old_supplemental_roots, ledger]
    _separate(list(roots.values()) + protected)
    if any(path.exists() or path.is_symlink() for path in roots.values()):
        raise PairAdmissionError("consumed pair cannot resume because an execution root exists")
    preflight, _ = _read(Path(preflight_path))
    if (preflight.get("schema") != PREFLIGHT_SCHEMA or preflight.get("status") != "READY"
            or preflight.get("blockers") != [] or preflight.get("manifest_sha256") != bindings["manifest_sha256"]
            or preflight.get("arm_ids") != ARM_IDS
            or preflight.get("candidate_source_sha") != SOURCE_SHA
            or preflight.get("runtime_descriptor_sha256") != bindings["runtime_descriptor_sha256"]
            or preflight.get("evaluator_descriptor_sha256") != bindings["evaluator_descriptor_sha256"]
            or preflight.get("live_models_started") is not False
            or preflight.get("evaluator_started") is not False
            or (current - _stamp(preflight.get("generated_at"))).total_seconds() > 3600):
        raise PairAdmissionError("consumed pair recovery preflight is stale or mismatched")
    parent, _ = _read(Path(parent_state_path))
    if parent.get("status") != "STOPPED_UNKNOWN" or grant.get("parent_mutation") != "PROHIBITED":
        raise PairAdmissionError("consumed pair recovery would alter the prior UNKNOWN")
    _source(Path(candidate_checkout))
    from . import no_dispatch_reconciliation as reconciliation_contract
    if reconciliation_contract._active_processes() or reconciliation_contract._active_containers():
        raise PairAdmissionError("active benchmark work blocks consumed pair recovery")
    return {"status": "PAIR_ADMITTED_ONCE", "claim_path": str(claim_path), **claim}
