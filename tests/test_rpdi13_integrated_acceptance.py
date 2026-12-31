"""Cross-layer RPDI-13 acceptance slice with real local authorities.

This test composes real Exploration/ResearchLedger persistence with the
verified protocol handoff into a separate Optimization child, executes its
frozen evaluator and integration verifier, and checks the result through API
and CLI read models.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import shutil
import subprocess
import threading
import urllib.request
import zipfile
from urllib.error import HTTPError

import pytest

from bananloop.api import create_server
from bananloop.budget_ledger import BudgetLedger
from bananloop.chatgpt_responses import (
    INTEGRATION_VERIFIER_INSTRUCTIONS, OPTIMIZER_INSTRUCTIONS,
    PROTOCOL_VERIFIER_INSTRUCTIONS,
)
from bananloop.contracts import (
    AutonomyScopeV2, CapabilityPolicyV2, ExplorationCampaignSpecV2,
)
from bananloop.evaluator_verification import (
    EvaluatorProtocolAuthority, EvaluatorProtocolDraftV1, EvaluatorProtocolIntentV1,
    EvaluatorVerificationAdapter,
    IntegrationVerifierOutputV1,
    ProtocolVerifierOutputV1,
)
from bananloop.evaluator_fixture import EvaluatorFixtureV1
from bananloop.graph_store import GraphRepository
from bananloop.registry import CampaignRegistry
from bananloop.research_ledger import ResearchLedger
from bananloop.cli import cmd_v2_explore, parser
from bananloop.roles import (
    PinnedRoleExecutorV1, RoleDefinitionV1, RoleRegistryV1, TeamManifestAuthority,
)
from bananloop.trusted_evaluator import (
    TrustedEvaluatorAdapter, TrustedEvaluatorRunner,
)

from test_exploration_adapter import _role_registry, _source_repo


TOKEN = "rpdi13-integrated-test-token"
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_PROTOCOL_CHECKS = {
    "protocol_identity", "evaluator_bundle_review", "metric_contract", "tier_manifests",
    "frozen_case_scope", "no_hidden_data_dependency", "fair_comparison", "error_semantics",
}
_SAFE_PHASES = {"EXPLORATION", "METRIC_DISCOVERY", "OPTIMIZATION", "VERIFICATION", "CONSOLIDATION"}
_REJECTION_REASON_TERMS = {
    "protocol_identity": ("protocol", "identity", "source snapshot"),
    "evaluator_bundle_review": ("bundle", "entrypoint", "executable", "evaluator source"),
    "metric_contract": ("metric", "aggregate", "direction", "score"),
    "tier_manifests": ("tier", "manifest", "digest"),
    "frozen_case_scope": ("frozen", "case scope", "input scope"),
    "no_hidden_data_dependency": ("hidden", "grader", "private data", "leakage"),
    "fair_comparison": ("fair", "comparison", "baseline"),
    "error_semantics": ("error semantics", "failure semantics", "exception"),
}


def _rejection_reason_categories(review: dict) -> list[str]:
    """Reduce model-authored review text to a fixed public category vocabulary."""
    text = " ".join((str(review.get("rationale", "")), *(
        str(item) for item in review.get("public_diagnostics", ())
    ))).lower()[:8000]
    categories = [
        category for category, terms in _REJECTION_REASON_TERMS.items()
        if any(term in text for term in terms)
    ]
    return categories or ["unspecified"]


def _protocol_rejection_diagnostic(*, exploration: dict, graph, source_sha: str) -> dict:
    """Build a small assertion payload without retaining raw provider-authored text."""
    reviews = exploration.get("protocol_reviews", ())
    rejected = next((item for item in reviews if item.get("decision") == "REJECT"), {})
    proposal_digest = rejected.get("proposal_digest")
    receipt = None
    if isinstance(proposal_digest, str) and _DIGEST_RE.fullmatch(proposal_digest):
        receipt = graph.conn.execute(
            "SELECT receipt_digest, receipt_json, decision "
            "FROM evaluator_verifier_receipts WHERE proposal_digest=?",
            (proposal_digest,),
        ).fetchone()
    check_names = sorted(set(rejected.get("checks", ())) & _PROTOCOL_CHECKS)
    call_history = [item for item in exploration.get("request_history", ())
                    if isinstance(item, dict) and item.get("dispatched")]
    calls_by_role = {
        role: sum(item.get("role_id") == role for item in call_history)
        for role in ("researcher", "independent_verifier")
    }
    caps = {
        key: exploration.get(key) for key in (
            "model_token_usage_known", "model_tokens_observed",
            "per_call_model_token_limit", "campaign_model_token_limit",
            "per_call_model_token_limit_breached", "campaign_model_token_limit_breached",
            "budget_breached",
        )
    }
    result = {
        "stage": "EXPLORATION_PROTOCOL_REVIEW",
        "status": exploration.get("status"),
        "decision": "REJECT",
        "source_sha": source_sha,
        "proposal_digest": proposal_digest if isinstance(proposal_digest, str)
        and _DIGEST_RE.fullmatch(proposal_digest) else None,
        "verifier_digests": {},
        "receipt_digest": None,
        "checks_reported": check_names,
        "reason_categories": _rejection_reason_categories(rejected),
        "cap_accounting": {
            "provider_calls_dispatched": len(call_history),
            "calls_by_role": calls_by_role,
            **caps,
        },
    }
    if receipt is not None:
        fields = dict(receipt)
        if fields.get("decision") == "REJECT":
            result["receipt_digest"] = fields["receipt_digest"]
            try:
                receipt_payload = json.loads(fields["receipt_json"])
            except (TypeError, json.JSONDecodeError):
                receipt_payload = {}
            result["verifier_digests"] = {
                name: receipt_payload.get(name) for name in (
                    "verifier_binding_digest", "verifier_request_hash",
                    "verifier_output_digest", "review_material_digest",
                ) if isinstance(receipt_payload.get(name), str)
                and _DIGEST_RE.fullmatch(receipt_payload[name])
            }
            stored_checks = receipt_payload.get("checks", ())
            result["checks_reported"] = sorted(set(stored_checks) & _PROTOCOL_CHECKS)
    return result


def _export_live_evidence(*, path: str, source_sha: str, parent: dict, child: dict) -> None:
    """Write allowlisted live milestones to an explicitly requested private file."""
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", source_sha):
        raise ValueError("live evidence export requires a full source SHA")
    milestones = []
    receipt_digests = []
    for campaign in (parent, child):
        lifecycle = campaign.get("lifecycle", {})
        for kind, field, decision in (
            ("independent_verifier", "verifier_receipts", "APPROVE"),
            ("evaluator", "integration_receipts", "PASS"),
        ):
            for receipt in lifecycle.get(field, ()):
                digest = receipt.get("receipt_digest")
                if receipt.get("decision") == decision and isinstance(digest, str) and _DIGEST_RE.fullmatch(digest):
                    receipt_digests.append({"kind": kind, "decision": decision,
                                            "receipt_sha256": digest})
        for node in campaign.get("graph", {}).get("nodes", ()):
            if node.get("status") == "COMPLETED":
                refs = sorted(ref for ref in node.get("completion_evidence_refs", ())
                              if isinstance(ref, str) and re.fullmatch(r"evidence:sha256:[0-9a-f]{64}", ref))
                phase = node.get("phase")
                if phase not in _SAFE_PHASES:
                    continue
                milestones.append({"phase": phase, "status": "COMPLETED",
                                   "evidence_refs": refs})
    receipt_digests.sort(key=lambda item: (item["kind"], item["receipt_sha256"]))
    if not milestones or not any(item["kind"] == "independent_verifier" for item in receipt_digests) \
            or not any(item["kind"] == "evaluator" for item in receipt_digests):
        raise ValueError("PASS export requires completed milestones and verified approval/pass receipts")
    milestones.sort(key=lambda item: (item["phase"] or "", item["evidence_refs"]))
    milestone_digest = hashlib.sha256(json.dumps(
        milestones, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    payload = {
        "schema_version": 1,
        "source_sha": source_sha,
        "siwc_path": "ChatGPTPlanAuth -> SIWC Responses API (test harness)",
        "result": "PASS",
        "milestones": milestones,
        "milestones_sha256": milestone_digest,
        "receipt_digests": receipt_digests,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)


def test_live_evidence_export_is_allowlisted_and_bound_to_source_sha(tmp_path):
    target = tmp_path / "private" / "evidence.json"
    parent = {"graph": {"nodes": [{
        "phase": "EXPLORATION", "status": "COMPLETED",
        "completion_evidence_refs": ["evidence:sha256:" + "b" * 64, "private://secret"],
    }]}, "lifecycle": {"verifier_receipts": [{"decision": "APPROVE", "receipt_digest": "c" * 64}]}}
    child = {"graph": {"nodes": [{"phase": "CONSOLIDATION", "status": "COMPLETED",
                                  "completion_evidence_refs": ["evidence:sha256:" + "d" * 64]}]},
             "lifecycle": {"integration_receipts": [{"decision": "PASS", "receipt_digest": "e" * 64}]}}
    _export_live_evidence(
        path=str(target), source_sha="a" * 40, parent=parent, child=child,
    )
    exported = json.loads(target.read_text(encoding="utf-8"))
    assert exported["source_sha"] == "a" * 40
    assert [item["evidence_refs"] for item in exported["milestones"]] == [
        ["evidence:sha256:" + "d" * 64], ["evidence:sha256:" + "b" * 64],
    ]
    assert {item["kind"] for item in exported["receipt_digests"]} == {"independent_verifier", "evaluator"}
    assert "private://secret" not in target.read_text(encoding="utf-8")
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        _export_live_evidence(path=str(target), source_sha="a" * 40, parent=parent, child=child)


def test_live_evidence_export_rejects_empty_or_unverified_pass(tmp_path):
    with pytest.raises(ValueError, match="requires completed milestones"):
        _export_live_evidence(path=str(tmp_path / "empty.json"), source_sha="a" * 40,
                              parent={"graph": {"nodes": []}}, child={"graph": {"nodes": []}})


def _api_json(url: str, *, method="GET", payload=None, key=None):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    if key:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.loads(response.read())
    except HTTPError as exc:
        raise AssertionError(f"API {method} {url} returned {exc.code}: {exc.read().decode()}") from exc


def _nested_bwrap_available(binary: str) -> bool:
    """The real-bwrap fixture launches a candidate sandbox inside evaluator bwrap."""
    if not binary:
        return False
    outer = [binary, "--die-with-parent", "--new-session", "--unshare-user",
             "--unshare-pid", "--unshare-net", "--clearenv"]
    for system in ("/usr", "/bin", "/lib", "/lib64"):
        if os.path.exists(system):
            outer.extend(["--ro-bind", system, system])
    outer.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                  "--chdir", "/tmp", binary, "--die-with-parent", "--new-session",
                  "--unshare-user", "--unshare-pid", "--unshare-net", "--clearenv"])
    for system in ("/usr", "/bin", "/lib", "/lib64"):
        if os.path.exists(system):
            outer.extend(["--ro-bind", system, system])
    outer.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                  "/usr/bin/true"])
    try:
        result = subprocess.run(
            outer, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "HOME": "/tmp"},
            timeout=10, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.parametrize(
    ("real_isolation", "force_protocol_reject", "protocol_fault", "partial_usage_breach"),
    [
        pytest.param(False, False, None, False, id="test-runner"),
        pytest.param(True, False, None, False, id="real-bwrap",
                     marks=pytest.mark.skipif(os.name == "nt",
                                              reason="bubblewrap process isolation is Linux-only")),
        pytest.param(False, True, None, False, id="test-runner-protocol-reject"),
        pytest.param(False, False, "missing-intent", False, id="test-runner-missing-intent"),
        pytest.param(False, False, "mismatched-binding", False, id="test-runner-mismatched-binding"),
        pytest.param(False, False, None, True, id="test-runner-partial-usage-overrun"),
    ],
)
def test_exploration_research_handoff_child_agrees_through_api_and_cli(
    tmp_path, capsys, monkeypatch, real_isolation, force_protocol_reject, protocol_fault,
    partial_usage_breach,
    offline_lease_supervision,
):
    from pathlib import Path
    live_child_models = os.environ.get("BANANLOOP_LIVE_INTEGRATED_OPTIMIZATION") == "1"
    if live_child_models and (not real_isolation or force_protocol_reject):
        pytest.skip("live integrated mode uses the production bubblewrap evaluator")
    live_auth = None
    if live_child_models:
        # Capture the owner's existing SIWC vault before isolating campaign
        # paths under pytest's temporary HOME below.
        from bananloop.chatgpt_plan import ChatGPTPlanAuth
        live_auth = ChatGPTPlanAuth()
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    repo = tmp_path / "source"
    _source_repo(repo)
    (repo / "src" / "optimizer" / "model").mkdir(parents=True)
    ranker = repo / "src" / "optimizer" / "model" / "ranker.py"
    ranker.write_text(
        "THRESHOLD = 2\n\n"
        "def ranker(case):\n"
        "    return int(case['value'] >= THRESHOLD)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "src/optimizer/model/ranker.py"], check=True)
    subprocess.run([
        "git", "-C", str(repo), "-c", "user.name=RPDI-13 test",
        "-c", "user.email=rpdi13@example.invalid", "commit", "-qm", "baseline optimizer",
    ], check=True)
    base_commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    researcher_roles = _role_registry(calls_per_instance=3)
    researcher_role = researcher_roles.roles[0].model_copy(update={
        "min_instances": 0,
        "capability_policy": researcher_roles.roles[0].capability_policy.model_copy(
            update={"read_paths": ("README.md", "src/optimizer/model/ranker.py")},
        ),
    })
    integration_role = RoleDefinitionV1(
        role_id="integration_verifier", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="siwc-responses-v1",
        prompt_digest=hashlib.sha256(INTEGRATION_VERIFIER_INSTRUCTIONS.encode()).hexdigest(),
        capability_policy=CapabilityPolicyV2(
            tools=(), read_paths=(), write_paths=(), backend="ISOLATED",
            network_access=False,
        ),
        context_fields=("campaign_goal", "public_task"), priority=1,
        min_instances=0, max_instances=1, calls_per_instance=3,
        tokens_per_instance=6000,
    )
    protocol_verifier_role = RoleDefinitionV1(
        role_id="independent_verifier", adapter="codex", provider="openai",
        model="gpt-6-luna",
        model_version=("siwc-responses-v1" if live_child_models else "rpdi13-test-pin"),
        prompt_digest=(hashlib.sha256(PROTOCOL_VERIFIER_INSTRUCTIONS.encode()).hexdigest()
                       if live_child_models else "c" * 64),
        capability_policy=CapabilityPolicyV2(
            tools=(), read_paths=(), write_paths=(), backend="ISOLATED",
            network_access=False,
        ),
        context_fields=("campaign_goal", "public_task"), priority=2,
        min_instances=0, max_instances=1,
        calls_per_instance=1 if live_child_models else 3,
        tokens_per_instance=2048 if live_child_models else 100,
    )
    optimizer_role = RoleDefinitionV1(
        role_id="optimizer", adapter="codex", provider="openai",
        model="gpt-6-luna", model_version="siwc-responses-v1",
        prompt_digest=hashlib.sha256(OPTIMIZER_INSTRUCTIONS.encode()).hexdigest(),
        capability_policy=CapabilityPolicyV2(
            tools=("read_file", "write_file", "commit_candidate"),
            read_paths=("src/**",), write_paths=("src/**",), backend="LOCAL",
            network_access=False,
        ),
        context_fields=("campaign_goal", "node_id", "node_phase", "public_task",
                        "constraints", "evidence_refs", "dev_summary"),
        priority=1, min_instances=0, max_instances=1,
        calls_per_instance=3, tokens_per_instance=6000,
    )
    roles = RoleRegistryV1(
        registry_id="rpdi13-integrated-roles", version=1,
        roles=(researcher_role, integration_role, protocol_verifier_role, optimizer_role),
    )
    policy = CapabilityPolicyV2(
        tools=("read_file", "list_files", "write_artifact", "commit_candidate"),
        read_paths=("README.md", "src/optimizer/model/ranker.py"),
        write_paths=("**",), backend="LOCAL",
    )
    scope = AutonomyScopeV2(
        version=1, allowed_paths=("src/optimizer",),
        max_child_depth=2, max_child_campaigns=1,
    )
    tier_inputs = {
        "dev": (
            ("dev-boundary", b'{"value":1,"target":1,"tier":"dev"}'),
            ("dev-positive", b'{"value":3,"target":1,"tier":"dev"}'),
        ),
        "validation": (
            ("validation-boundary", b'{"value":1,"target":1,"tier":"validation"}'),
            ("validation-positive", b'{"value":3,"target":1,"tier":"validation"}'),
        ),
        "holdout": (
            ("holdout-boundary", b'{"value":1,"target":1,"tier":"holdout"}'),
            ("holdout-positive", b'{"value":3,"target":1,"tier":"holdout"}'),
        ),
    }
    all_input_digests = {
        hashlib.sha256(data).hexdigest()
        for cases in tier_inputs.values() for _, data in cases
    }
    bundle_buffer = io.BytesIO()
    evaluator = b'''import json, os, subprocess
from pathlib import Path
tier = Path(os.environ["BANANLOOP_TIER"])
manifest = json.loads((tier / "manifest.json").read_text())
cases = json.loads((tier / "input-map.json").read_text())
# Core invokes this whole evaluator twice for repeatability. Within each
# invocation this script scores every frozen case exactly once.
worker_command = ["bwrap", "--die-with-parent", "--new-session", "--unshare-user",
                  "--unshare-pid", "--unshare-net", "--clearenv"]
for system in ("/usr", "/bin", "/lib", "/lib64"):
    if Path(system).exists():
        worker_command.extend(["--ro-bind", system, system])
worker_command.extend([
    "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
    "--ro-bind", "/workspace/candidate", "/workspace/candidate",
    "--ro-bind", "/workspace/evaluator", "/workspace/evaluator",
    "--chdir", "/workspace/candidate", "--setenv", "PATH", "/usr/bin:/bin",
    "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8",
    "--setenv", "LC_ALL", "C.UTF-8", "--setenv", "PYTHONPATH", "/workspace/evaluator",
    "python3", "/workspace/evaluator/candidate_worker.py",
])
# Each candidate process has a 30-second ceiling. With two cases per tier,
# the protocol's 120-second evaluator timeout also bounds aggregate startup.
correct = 0
for case in cases:
    item = json.loads((tier / case["path"]).read_text())
    target = item.get("target")
    if type(target) is not int or target not in (0, 1):
        raise SystemExit("case target must be an integer label 0 or 1")
    features = {"value": item.get("value")}
    if type(features["value"]) is not int:
        raise SystemExit("case value must be an integer feature")
    try:
        completed = subprocess.run(
            worker_command, input=json.dumps(features).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8",
                 "LC_ALL": "C.UTF-8"},
        )
    except Exception as exc:
        raise SystemExit("isolated candidate ranker execution failed") from exc
    if completed.returncode != 0:
        raise SystemExit("isolated candidate ranker returned a nonzero exit status")
    try:
        prediction_result = json.loads(completed.stdout)
        prediction = prediction_result["prediction"]
    except Exception as exc:
        raise SystemExit("isolated candidate ranker returned invalid JSON") from exc
    if type(prediction) is not int or prediction not in (0, 1):
        raise SystemExit("candidate ranker must return integer label 0 or 1")
    correct += int(prediction == target)
quality = correct / len(cases)
print(json.dumps({
    "status": "ok", "metrics": {"quality": quality},
    "protocol_sha256": manifest["protocol_sha256"],
    "cases": [{
        "case_id": item["case_id"], "repetition": item["repetition"],
        "input_sha256": item["input_sha256"], "metrics": {},
    } for item in cases],
}))
'''
    candidate_worker = b'''import contextlib, importlib.util, json, sys
from pathlib import Path
ranker_path = Path("/workspace/candidate/src/optimizer/model/ranker.py")
if not ranker_path.is_file():
    raise SystemExit("candidate ranker file is missing")
spec = importlib.util.spec_from_file_location("candidate_ranker", ranker_path)
if spec is None or spec.loader is None:
    raise SystemExit("candidate ranker module cannot be loaded")
module = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(module)
except Exception as exc:
    raise SystemExit("candidate ranker module failed to load") from exc
predict = getattr(module, "ranker", None)
if not callable(predict):
    raise SystemExit("candidate ranker must expose callable ranker(case)")
features = json.loads(sys.stdin.buffer.read())
try:
    with contextlib.redirect_stdout(sys.stderr):
        prediction = predict(features)
except Exception as exc:
    raise SystemExit("candidate ranker failed on a case") from exc
if type(prediction) is not int or prediction not in (0, 1):
    raise SystemExit("candidate ranker must return integer label 0 or 1")
sys.stdout.write(json.dumps({"prediction": prediction}, separators=(",", ":")))
'''
    with zipfile.ZipFile(bundle_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evaluate.py", evaluator)
        archive.writestr("candidate_worker.py", candidate_worker)
    bundle_bytes = bundle_buffer.getvalue()
    fixture = EvaluatorFixtureV1.model_validate({
        "schema_version": 1,
        "evaluator_bundle_base64": base64.b64encode(bundle_bytes).decode("ascii"),
        "entrypoint": ["python3", "{evaluator}/evaluate.py"],
        "tiers": [{
            "tier": tier,
            "cases": [{
                "case_id": case_id,
                "input_base64": base64.b64encode(case_bytes).decode("ascii"),
            } for case_id, case_bytes in tier_inputs[tier]],
        } for tier in ("dev", "holdout", "validation")],
    })
    protocol_intent = EvaluatorProtocolIntentV1(
        protocol_id="integrated-quality", version=1,
        metric_id="quality", metric_field="quality", direction="MAXIMIZE",
        aggregation="MEAN", repeatability_runs=2, timeout_seconds=120,
    )
    protocol_draft, fixture_artifacts = fixture.bind(
        protocol_intent, source_snapshot_id=base_commit,
    )
    protocol = protocol_draft.protocol
    manifest_bytes = fixture_artifacts["core-assets/manifests/tier-0.json"]
    holdout_manifest_digest = next(
        item.manifest_sha256 for item in protocol.tiers if item.tier == "holdout"
    )
    intent_digest = hashlib.sha256(json.dumps(
        protocol_intent.model_dump(mode="json"), sort_keys=True,
        separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    fixture_path = tmp_path / "synthetic-evaluator-fixture.json"
    fixture_path.write_bytes(fixture.canonical_bytes())
    fixture_path.chmod(0o600)

    spec = ExplorationCampaignSpecV2.model_validate({
        "schema_version": 2,
        "mode": "EXPLORATION",
        "goal": "Collect a bounded observation, then hand off frozen optimization.",
        "source_repo": str(repo),
        "base_commit": base_commit,
        "autonomy": {
            "mode": "SUPERVISED", "scope_digest": scope.content_digest(),
            "scope_version": scope.version, "scope": scope.model_dump(mode="json"),
            "capability_policy": policy.model_dump(mode="json"),
        },
        "budget": {"max_agent_calls": 20, "max_evaluator_calls": 30,
                   "max_experiments": 8, "max_attempts": 8},
        "role_registry_digest": roles.digest(),
        "max_candidate_iterations": 3,
        "evaluation": None,
        "evaluator_fixture_digest": fixture.content_digest(),
    })

    monkeypatch.setattr(
        "bananloop.v2_campaign_cli._build_spec",
        lambda *args, **kwargs: (spec, roles, policy),
    )
    registry = CampaignRegistry(repo)
    explore_command = [
        "v2", "explore", "--repo", str(repo), "--request-id", "rpdi13-integrated",
        "--goal", spec.goal, "--read-path", "README.md",
        "--read-path", "src/optimizer/model/ranker.py",
        "--optimization-write-path", "src/optimizer/model/ranker.py",
        "--evaluator-fixture", str(fixture_path),
        "--max-agent-calls", "20", "--max-model-tokens",
        "2048" if live_child_models or partial_usage_breach else "128",
        "--max-iterations", "3", "--timeout-seconds", "60",
        "--max-candidate-iterations", "3",
    ]
    preflight_args = parser().parse_args([*explore_command, "--approve-up-to-calls", "0"])
    assert preflight_args.func is not None and preflight_args.func(preflight_args) == 0
    preflight = json.loads(capsys.readouterr().out)
    assert preflight["status"] == "READY_FOR_OWNER_APPROVAL"
    assert preflight["live_model_called"] is False
    entry, state_root, created = registry.reserve(spec.goal, "rpdi13-integrated")
    assert not created and entry.campaign_id == preflight["campaign_id"]
    database = state_root / "campaign.sqlite3"
    queue = registry.worker_queue()
    graph = GraphRepository.open(str(database), campaign_id=entry.campaign_id)
    server = create_server(str(repo), port=0, token=TOKEN, poll_seconds=0.05)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root_url = f"http://127.0.0.1:{server.server_port}/v1/campaigns"

    try:
        observed_turns = []

        def mock_researcher(public_input, **_pinned):
            observed_turns.append(public_input)
            turn = len(observed_turns)
            content = f"controlled observation {turn}\n"
            artifact_digest = hashlib.sha256(content.encode()).hexdigest()
            finding_key = "ranker:threshold"
            if turn == 1:
                response = {
                    "hypotheses": [
                        {
                            "id": "matched-control", "hypothesis": "The effect survives a matched control.",
                            "rationale": "A controlled comparison can expose the mechanism.",
                            "next_experiment": "run a matched control observation",
                            "falsification_condition": "The control has the same baseline response.",
                            "expected_evidence": "A controlled observation under matched conditions.",
                        },
                        {
                            "id": "unrelated-check", "hypothesis": "An unrelated condition explains the outcome.",
                            "rationale": "A separate condition can check an alternative explanation.",
                            "next_experiment": "test an unrelated condition",
                            "falsification_condition": "The unrelated condition does not change the outcome.",
                            "expected_evidence": "A public outcome for the unrelated condition.",
                        },
                        {
                            "id": "improve-ranker",
                            "hypothesis": "Lower THRESHOLD to 1 so ranker(case) classifies value=1 as positive.",
                            "rationale": "The synthetic boundary observation supports testing the lower threshold.",
                            "next_experiment": "test ranker threshold 1 on the public boundary case",
                            "falsification_condition": "The boundary case remains negative at threshold 1.",
                            "expected_evidence": "A bounded boundary-case prediction at the lower threshold.",
                        },
                    ],
                    "selected_hypothesis_id": "improve-ranker",
                    "artifact_text": {"observation.txt": content},
                    "limitations": ["one deterministic public observation"],
                    "research_findings": [{
                        "claim_key": finding_key,
                        "statement": "A lower threshold may improve the public boundary prediction.",
                        "stance": "SUPPORTS", "kind": "CAUSAL_INFERENCE", "confidence": 0.4,
                        "intervention_type": "threshold",
                        "algorithmic_layer": "inference",
                        "affected_paths": ["src/optimizer/ranker.py"],
                        "evidence_refs": [f"artifact://sha256/{artifact_digest}"],
                    }],
                }
                if protocol_fault != "missing-intent":
                    response["protocol_intent"] = protocol_intent.model_dump(mode="json")
                return response
            evidence_id = public_input["role_context"]["evidence_refs"][0]
            response = {
                "hypotheses": [
                    {
                        "id": "alternative-threshold",
                        "hypothesis": "Raise the ranker threshold to 3.",
                        "rationale": "A higher threshold is a competing explanation to test.",
                        "next_experiment": "test a higher ranker threshold",
                        "falsification_condition": "The higher threshold does not change the boundary prediction.",
                        "expected_evidence": "A bounded boundary-case prediction.",
                    },
                    {
                        "id": "improve-ranker",
                        "hypothesis": "Lower THRESHOLD to 1 so ranker(case) classifies value=1 as positive.",
                        "rationale": "The durable boundary-case refutation supports testing the lower threshold.",
                        "next_experiment": "test ranker threshold 1 on the public boundary case",
                        "falsification_condition": "The boundary case remains negative at threshold 1.",
                        "expected_evidence": "A bounded boundary-case prediction at the lower threshold.",
                        "evidence_refs": [evidence_id],
                        "target_claim_key": finding_key,
                    },
                ],
                "selected_hypothesis_id": "alternative-threshold",
                "artifact_text": {"observation.txt": content},
                "limitations": ["one deterministic public replication"],
            }
            if len(observed_turns) == 2:
                response["research_findings"] = [{
                    "claim_key": finding_key,
                    "statement": "A second public boundary check supports lowering the threshold.",
                    "stance": "REFUTES", "kind": "CAUSAL_INFERENCE", "confidence": 0.5,
                    "intervention_type": "threshold",
                    "algorithmic_layer": "inference",
                    "affected_paths": ["src/optimizer/ranker.py"],
                    "evidence_refs": [f"artifact://sha256/{artifact_digest}"],
                }]
            else:
                response.update({
                    "research_findings": [{
                        "claim_key": finding_key,
                        "statement": "The public boundary evidence supports the lower-threshold hypothesis.",
                        "stance": "SUPPORTS", "kind": "CAUSAL_INFERENCE", "confidence": 0.5,
                        "intervention_type": "threshold",
                        "algorithmic_layer": "inference",
                        "affected_paths": ["src/optimizer/ranker.py"],
                        "evidence_refs": [f"artifact://sha256/{artifact_digest}"],
                    }],
                })
            return response

        class OfflineAuth:
            def status(self):
                return {"connected": True}

        class OfflineSIWCResearcher:
            last_usage = "UNKNOWN"
            last_request_id = "offline-integrated-researcher"

            def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer=None,
                         input_fields=None):
                assert approved_model == "gpt-6-luna" and timeout_seconds == 60
                self.call_observer = call_observer
                self.request_history = []

            def check_model(self):
                return None

            def __call__(self, public_input, **_pinned):
                receipt = {"request_id": self.last_request_id, "status": "COMPLETED",
                           "dispatched": True, "usage": "UNKNOWN"}
                self.request_history.append(receipt)
                if self.call_observer:
                    self.call_observer(receipt)
                return mock_researcher(public_input)

        protocol_checks = (
            "protocol_identity", "evaluator_bundle_review", "metric_contract",
            "tier_manifests", "frozen_case_scope", "no_hidden_data_dependency",
            "fair_comparison", "error_semantics",
        )

        class OfflineSIWCProtocolVerifier:
            def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer=None):
                assert approved_model == "gpt-6-luna" and timeout_seconds == 60
                self.call_observer = call_observer
                self.request_history = []

            def executor(self, manifest, instance_id):
                def dispatch(request, gateway, **_pinned):
                    assert gateway is None
                    public_review = json.dumps(request["role_context"].get("public_task", ""))
                    review_material = json.loads(
                        request["role_context"]["public_task"],
                    )
                    assert review_material["researcher_protocol_intent"] == (
                        protocol_intent.model_dump(mode="json")
                    )
                    assert hashlib.sha256(json.dumps(
                        review_material["researcher_protocol_intent"],
                        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    ).encode("utf-8")).hexdigest() == intent_digest
                    assert review_material["protocol_binding"][
                        "researcher_intent_bound_by_core"
                    ] is True
                    assert review_material["protocol"]["direction"] == "MAXIMIZE"
                    assert all(case_id not in public_review
                               for cases in tier_inputs.values() for case_id, _ in cases)
                    assert all(data.decode() not in public_review
                               for cases in tier_inputs.values() for _, data in cases)
                    assert all(digest not in public_review for digest in all_input_digests)
                    output = ProtocolVerifierOutputV1(
                        proposal_digest=request["proposal_digest"],
                        decision="REJECT" if force_protocol_reject else "APPROVE",
                        checks=protocol_checks,
                        rationale=(
                            "The metric contract needs clarification. "
                            "RAW_PROVIDER_SENTINEL_DO_NOT_RETAIN"
                            if force_protocol_reject else
                            "Independent pinned review of the public protocol bundle."
                        ),
                        public_diagnostics=(
                            ("METRIC_CONTRACT_REVIEW", "RAW_DIAGNOSTIC_SENTINEL_DO_NOT_RETAIN")
                            if force_protocol_reject else ()
                        ),
                    ).model_dump(mode="json")
                    receipt = {"request_id": "offline-verifier", "status": "COMPLETED",
                               "dispatched": True, "usage": (
                                   {"input_tokens": 3673, "output_tokens": 904,
                                    "total_tokens": 4577} if partial_usage_breach else "UNKNOWN"
                               )}
                    self.request_history.append(receipt)
                    if self.call_observer:
                        self.call_observer(receipt)
                    return output

                return PinnedRoleExecutorV1.from_manifest(manifest, instance_id, dispatch)

        if live_child_models:
            monkeypatch.setattr(
                "bananloop.v2_campaign_cli.ChatGPTPlanAuth", lambda: live_auth,
            )
        else:
            monkeypatch.setattr("bananloop.v2_campaign_cli.ChatGPTPlanAuth", OfflineAuth)
        if not live_child_models:
            monkeypatch.setattr(
                "bananloop.v2_campaign_cli.ChatGPTPlanProtocolVerifier",
                OfflineSIWCProtocolVerifier,
            )
        if protocol_fault == "mismatched-binding":
            original_bind = EvaluatorFixtureV1.bind

            def mismatched_bind(self, intent, *, source_snapshot_id):
                draft, artifacts = original_bind(
                    self, intent, source_snapshot_id=source_snapshot_id,
                )
                changed_protocol = draft.protocol.model_copy(update={
                    "direction": "MINIMIZE",
                })
                return EvaluatorProtocolDraftV1(
                    protocol=changed_protocol, evidence_refs=draft.evidence_refs,
                ), artifacts

            monkeypatch.setattr(EvaluatorFixtureV1, "bind", mismatched_bind)
        monkeypatch.setattr(
            "bananloop.v2_campaign_cli.ChatGPTPlanResearcher", OfflineSIWCResearcher,
        )
        explore_args = parser().parse_args([*explore_command, "--approve-up-to-calls", "8"])
        assert explore_args.func is cmd_v2_explore
        command_status = explore_args.func(explore_args)
        exploration = json.loads(capsys.readouterr().out)
        if partial_usage_breach:
            assert command_status == 0
            assert exploration["status"] == "BUDGET_BREACHED"
            assert exploration["per_call_model_token_limit"] == 2048
            assert exploration["per_call_model_token_limit_breached"] is True
            assert exploration["budget_breached"] is True
            assert exploration["automatic_replay"] is False
            verifier_receipts = [
                item for item in exploration["request_history"]
                if item.get("role_id") == "independent_verifier"
            ]
            assert len(verifier_receipts) == 1
            assert verifier_receipts[0]["usage"] == {
                "input_tokens": 3673, "output_tokens": 904, "total_tokens": 4577,
            }
            assert graph.conn.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE event_type='V2_MODEL_TOKEN_BUDGET_BREACHED'",
            ).fetchone()[0] == 1
            assert any(item.get("decision") == "APPROVE"
                       for item in exploration["protocol_reviews"])
            saved_report = json.loads(
                Path(exploration["report_path"]).read_text(encoding="utf-8"),
            )
            assert saved_report["status"] == "BUDGET_BREACHED"
            assert saved_report["automatic_replay"] is False
            assert exploration["optimization_pivot"] == []
            assert _api_json(root_url + f"/{entry.campaign_id}/lifecycle")["children"] == []
            pivot_table = graph.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_pivot_proposals'",
            ).fetchone()
            assert pivot_table is None or graph.conn.execute(
                "SELECT COUNT(*) FROM v2_pivot_proposals",
            ).fetchone()[0] == 0

            # Simulate the legacy 3d284df state: durable call receipts exist,
            # but no typed breach latch was written at receipt time.
            graph.conn.execute(
                "DELETE FROM events WHERE event_type='V2_MODEL_TOKEN_BUDGET_BREACHED'",
            )
            second_args = parser().parse_args([*explore_command, "--approve-up-to-calls", "4"])
            assert second_args.func is cmd_v2_explore
            second_status = second_args.func(second_args)
            second_report = json.loads(capsys.readouterr().out)
            assert second_status == 0
            assert second_report["status"] == "BUDGET_BREACHED"
            assert second_report["per_call_model_token_limit_breached"] is True
            assert second_report["model_token_usage_known"] is False
            assert second_report["model_tokens_observed"] is None
            assert second_report["usage"] == "UNKNOWN"
            assert second_report["request_history"] == []
            assert second_report["live_model_called"] is False
            assert second_report["automatic_replay"] is False
            assert second_report["optimization_pivot"] == []
            second_saved = json.loads(
                Path(second_report["report_path"]).read_text(encoding="utf-8"),
            )
            assert second_saved["status"] == "BUDGET_BREACHED"
            assert second_saved["automatic_replay"] is False
            assert _api_json(root_url + f"/{entry.campaign_id}/lifecycle")["children"] == []
            assert graph.conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='V2_PROVIDER_CALL'",
            ).fetchone()[0] == 2
            assert graph.conn.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE event_type='V2_MODEL_TOKEN_BUDGET_BREACHED'",
            ).fetchone()[0] == 1
            assert graph.conn.execute(
                "SELECT COUNT(*) FROM evaluator_verifier_receipts "
                "WHERE campaign_id=? AND decision='APPROVE'",
                (entry.campaign_id,),
            ).fetchone()[0] == 1
            pivot_table = graph.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_pivot_proposals'",
            ).fetchone()
            assert pivot_table is None or graph.conn.execute(
                "SELECT COUNT(*) FROM v2_pivot_proposals",
            ).fetchone()[0] == 0

            changed_cap_command = list(explore_command)
            cap_index = changed_cap_command.index("--max-model-tokens") + 1
            changed_cap_command[cap_index] = "6000"
            third_args = parser().parse_args([*changed_cap_command, "--approve-up-to-calls", "4"])
            assert third_args.func is cmd_v2_explore
            third_status = third_args.func(third_args)
            third_report = json.loads(capsys.readouterr().out)
            assert third_status == 0
            assert third_report["status"] == "BUDGET_BREACHED"
            assert third_report["per_call_model_token_limit"] == 2048
            assert third_report["per_call_model_token_limit_breached"] is True
            assert third_report["request_history"] == []
            assert third_report["automatic_replay"] is False
            assert graph.conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='V2_PROVIDER_CALL'",
            ).fetchone()[0] == 2
            return
        if protocol_fault is not None:
            expected_failure = {
                "missing-intent": "V2RuntimeError",
                "mismatched-binding": "EvaluatorVerificationError",
            }[protocol_fault]
            assert command_status == 2
            assert exploration["status"] == "RUN_FAILED"
            assert exploration["failure_type"] == expected_failure
            assert exploration["automatic_replay"] is False
            assert exploration.get("optimization_pivot", []) == []
            assert exploration.get("pending_protocol_proposals", []) == []
            assert not any(
                item.get("role_id") == "independent_verifier"
                for item in exploration.get("request_history", ())
            )
            assert _api_json(root_url + f"/{entry.campaign_id}/lifecycle")["children"] == []
            pivot_table = graph.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_pivot_proposals'",
            ).fetchone()
            assert pivot_table is None or graph.conn.execute(
                "SELECT COUNT(*) FROM v2_pivot_proposals",
            ).fetchone()[0] == 0
            return
        assert command_status == 0, json.dumps(exploration, indent=2)
        if exploration.get("status") == "PROTOCOL_REJECTED":
            source_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=Path(__file__).resolve().parents[1], text=True,
            ).strip()
            diagnostic = _protocol_rejection_diagnostic(
                exploration=exploration, graph=graph, source_sha=source_sha,
            )
            diagnostic_json = json.dumps(diagnostic, sort_keys=True)
            assert "RAW_PROVIDER_SENTINEL_DO_NOT_RETAIN" not in diagnostic_json
            assert "RAW_DIAGNOSTIC_SENTINEL_DO_NOT_RETAIN" not in diagnostic_json
            assert TOKEN not in diagnostic_json
            if live_child_models:
                pytest.fail("BL046_PROTOCOL_REVIEW_DIAGNOSTIC " + diagnostic_json)
            assert force_protocol_reject, diagnostic_json
            assert diagnostic["stage"] == "EXPLORATION_PROTOCOL_REVIEW"
            assert diagnostic["source_sha"] == source_sha
            assert diagnostic["decision"] == "REJECT"
            assert diagnostic["proposal_digest"] and diagnostic["receipt_digest"]
            assert diagnostic["verifier_digests"]
            assert "metric_contract" in diagnostic["reason_categories"]
            assert diagnostic["checks_reported"] == sorted(protocol_checks)
            assert diagnostic["cap_accounting"]["provider_calls_dispatched"] == 2
            assert diagnostic["cap_accounting"]["calls_by_role"] == {
                "researcher": 1, "independent_verifier": 1,
            }
            assert exploration["optimization_pivot"] == []
            assert exploration["pending_protocol_proposals"] == []
            assert _api_json(root_url + f"/{entry.campaign_id}/lifecycle")["children"] == []
            return
        assert not force_protocol_reject, exploration.get("status")
        assert exploration["iterations_this_call"] == 1
        assert len(observed_turns) == 1
        portfolio_files = (state_root / "rpdi05" / "artifacts").rglob("*")
        portfolios = [
            json.loads(path.read_text(encoding="utf-8")) for path in portfolio_files
            if path.is_file() and b'"core_selection"' in path.read_bytes()
        ]
        assert any(item["selected_hypothesis_id"] == "improve-ranker"
                   for item in portfolios)
        job_id = exploration["completed"][-1]["job_id"]
        job = queue.get_job(job_id)
        artifact_digest = hashlib.sha256(b"controlled observation 1\n").hexdigest()
        ledger = ResearchLedger(graph.conn)
        role_binding = job["request"]["role_binding"]
        protocol_digest = ledger.protocol_digest_for_binding(role_binding)
        evidence_ids = exploration["completed"][-1]["research_evidence_ids"]
        assert len(evidence_ids) == 1

        scope_index = _api_json(root_url + f"/{entry.campaign_id}/research?limit=50")
        assert scope_index["source"] == "PERSISTED"
        assert len(scope_index["scopes"]) >= 1
        public_knowledge = _api_json(
            root_url + f"/{entry.campaign_id}/research?source_snapshot_id={base_commit}"
            f"&protocol_digest={protocol_digest}"
        )
        current_evidence = next(
            item for item in public_knowledge["evidence"]
            if item["evidence_id"] in evidence_ids
        )
        assert current_evidence["stance"] == "SUPPORTS"
        assert current_evidence["verification_status"] == "UNVERIFIED_ROLE_FINDING"
        assert current_evidence["causal_status"] == "UNVERIFIED_INFERENCE"

        protocol_authority = EvaluatorProtocolAuthority(graph.conn)
        protocol_proposal = protocol_authority.record_completed_proposal(
            graph, queue, job_id,
        )
        assert protocol_proposal.protocol == protocol
        assert protocol_proposal.researcher_intent == protocol_intent
        assert protocol_proposal.proposer_role_instance_id == job["request"]["role_binding"][
            "role_instance_id"
        ]
        parent_published = state_root / "rpdi05" / "published"
        verification = EvaluatorVerificationAdapter(
            graph=graph, queue=queue, campaign_id=entry.campaign_id,
            published_artifact_root=parent_published,
        )
        verifier_job = verification.enqueue_verifier(protocol_proposal.proposal_digest)
        public_review = verifier_job["request"]["role_context"]["public_task"]
        projected_review = json.loads(public_review)
        assert projected_review["researcher_protocol_intent"] == (
            protocol_intent.model_dump(mode="json")
        )
        assert projected_review["protocol_binding"]["researcher_intent_bound_by_core"] is True
        assert hashlib.sha256(json.dumps(
            projected_review["researcher_protocol_intent"], sort_keys=True,
            separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest() == intent_digest
        assert all(case_id not in public_review
                   for cases in tier_inputs.values() for case_id, _ in cases)
        assert all(data.decode() not in public_review
                   for cases in tier_inputs.values() for _, data in cases)
        assert all(digest not in public_review for digest in all_input_digests)
        manifest_authority = TeamManifestAuthority(queue.path)
        try:
            pinned_team = manifest_authority.load(
                entry.campaign_id, spec_hash=spec.approved_hash(),
                registry_digest=roles.digest(),
            )
        finally:
            manifest_authority.close()
        verifier_instance = verifier_job["request"]["role_binding"]["role_instance_id"]
        verifier_member = pinned_team.member(verifier_instance)
        assert verifier_member.role.role_id == "independent_verifier"
        from bananloop.v2_campaign_cli import _complete_pending_protocol_reviews
        review_result = _complete_pending_protocol_reviews(
            graph=graph, queue=queue, campaign_id=entry.campaign_id,
            published_root=parent_published, auth=object(), model="gpt-6-luna",
            timeout_seconds=60, remaining_calls=1, call_observer=None,
        )
        assert review_result["calls_used"] == 0  # the parsed CLI already dispatched this pinned verifier
        assert review_result["pending_proposal_digests"] == []
        assert any(item["role_id"] == "independent_verifier"
                   for item in exploration["request_history"])
        receipt = verification.authority.record_completed_verifier_job(
            queue, verifier_job["job_id"],
        )
        assert receipt.decision == "APPROVE"
        assert receipt.verifier_role_instance_id == verifier_instance
        assert receipt.verifier_role_instance_id != protocol_proposal.proposer_role_instance_id

        from bananloop.contracts import PivotProposal
        pivot_ready = exploration["optimization_pivot"][0]
        assert pivot_ready["status"] == "PENDING_OWNER_PIVOT_DECISION"
        assert Path(pivot_ready["role_registry_path"]).is_file()
        proposal_row = sqlite3.connect(database).execute(
            "SELECT proposal_json FROM v2_pivot_proposals WHERE proposal_id=?",
            (pivot_ready["proposal_id"],),
        ).fetchone()
        proposal = PivotProposal.model_validate_json(proposal_row[0])
        proposal_receipt = _api_json(
            root_url + f"/{entry.campaign_id}/v2/pivot-proposals", method="POST",
            payload=proposal.model_dump(mode="json"), key=proposal.proposal_id,
        )
        assert proposal_receipt["status"] == "PENDING"
        decision = {
            "campaign_id": entry.campaign_id,
            "request_id": "approve-frozen-optimization-child",
            "proposal_id": proposal.proposal_id, "digest": proposal.digest,
            "decision": "approve",
        }
        _api_json(
            root_url + f"/{entry.campaign_id}/v2/pivot-decisions", method="POST",
            payload=decision, key=decision["request_id"],
        )
        child = _api_json(
            root_url + f"/{entry.campaign_id}/v2/pivot-executions", method="POST",
            payload={"proposal_id": proposal.proposal_id, "digest": proposal.digest},
            key="activate-frozen-optimization-child",
        )
        child_id = child["child_campaign_id"]
        assert child["state"] == "ACTIVE"

        child_state, _ = registry.resolve(child_id, activate=False)
        child_db = child_state / "campaign.sqlite3"
        child_graph = GraphRepository.open(str(child_db), campaign_id=child_id)
        child_queue = registry.worker_queue()
        try:
            real_runner = TrustedEvaluatorRunner() if real_isolation else None
            if real_runner is not None and not real_runner._sandbox_available():
                pytest.skip("host does not permit production bubblewrap namespaces")
            if (real_runner is not None
                    and not _nested_bwrap_available(real_runner.bwrap_binary)):
                pytest.skip("host does not permit the nested bubblewrap namespace used by this fixture")
            if real_runner is None:
                class DeterministicRunner(TrustedEvaluatorRunner):
                    def __init__(self):
                        super().__init__(bwrap_binary="not-used-in-test")
                        self.protocol_hash = json.loads(manifest_bytes)["protocol_sha256"]

                    def _sandbox_available(self):
                        return True

                    def _execute_isolated(
                        self, argv, *, readonly, output, candidate_snapshot_id,
                        tier, timeout,
                    ):
                        private_map = json.loads(
                            (readonly / "tier" / "input-map.json").read_text(encoding="utf-8")
                        )
                        measured_cases = [{
                            "case_id": item["case_id"], "repetition": item["repetition"],
                            "input_sha256": item["input_sha256"], "metrics": {},
                        } for item in private_map]
                        if candidate_snapshot_id == base_commit:
                            score = 0.6
                        else:
                            snapshot_key = hashlib.sha256(candidate_snapshot_id.encode("ascii")).hexdigest()[:16]
                            candidate_file = (
                                child_state / "s" / child_id / snapshot_key / "src"
                                / "optimizer" / "model" / "ranker.py"
                            )
                            content = candidate_file.read_text()
                            score = (
                                0.5 if "THRESHOLD = 2" in content
                                else 1.0 if "THRESHOLD = 1" in content
                                else 0.0
                            )
                        return json.dumps({
                            "status": "ok", "metrics": {"quality": score},
                            "protocol_sha256": self.protocol_hash, "cases": measured_cases,
                            "diagnostics": {},
                        })

                evaluator_runner = DeterministicRunner()
            else:
                evaluator_runner = real_runner
            monkeypatch.setattr(
                "bananloop.v2_optimization_cli.TrustedEvaluatorAdapter",
                lambda **kwargs: TrustedEvaluatorAdapter(**kwargs, runner=evaluator_runner),
            )
            if live_child_models:
                monkeypatch.setattr(
                    "bananloop.v2_optimization_cli.ChatGPTPlanAuth",
                    lambda: live_auth,
                )
            else:
                monkeypatch.setattr(
                    "bananloop.v2_optimization_cli.ChatGPTPlanAuth",
                    lambda: type("MockAuth", (), {
                        "status": lambda self: {"connected": True},
                    })(),
                )

            optimizer_epochs = []

            class MockOptimizer:
                def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer,
                             dispatch_observer=None, dispatch_guard=None,
                             http_invocation_observer=None):
                    assert approved_model == "gpt-6-luna" and timeout_seconds == 60
                    self.call_observer = call_observer
                    self.request_history = []

                def check_model(self):
                    return None

                def __call__(self, public_input, **_pin):
                    epoch = len(optimizer_epochs) + 1
                    assert epoch <= 3
                    assert set(public_input) == {
                        "protocol", "role_context", "selected_hypothesis_id", "visible_documents",
                        "writable_paths", "instruction",
                    }
                    assert public_input["selected_hypothesis_id"] == "improve-ranker"
                    assert public_input["visible_documents"]["src/optimizer/model/ranker.py"] == (
                        "THRESHOLD = 2\n\n"
                        "def ranker(case):\n"
                        "    return int(case['value'] >= THRESHOLD)\n"
                    )
                    rendered_input = json.dumps(public_input).lower()
                    assert all(data.decode() not in rendered_input
                               for cases in tier_inputs.values() for _, data in cases)
                    receipt = {
                        "request_id": f"resp_integrated_optimizer_{epoch}", "status": "COMPLETED",
                        "dispatched": True, "usage": {"total_tokens": 31},
                    }
                    self.last_usage = receipt["usage"]
                    self.request_history.append(receipt)
                    self.call_observer(receipt)
                    optimizer_epochs.append(epoch)
                    threshold = (98 if epoch == 1 else 99 if epoch == 2 else 1)
                    return {
                        "hypothesis_id": "improve-ranker",
                        "rationale": f"Deterministic epoch {epoch} candidate.",
                        "changes": {"src/optimizer/model/ranker.py": (
                            f"THRESHOLD = {threshold}\n\n"
                            "def ranker(case):\n"
                            "    return int(case['value'] >= THRESHOLD)\n"
                        )},
                    }

            integration_epochs = []

            class MockVerifier:
                def __init__(self, _auth, *, approved_model, timeout_seconds, call_observer,
                             dispatch_observer=None, dispatch_guard=None,
                             http_invocation_observer=None):
                    assert approved_model == "gpt-6-luna" and timeout_seconds == 60
                    self.call_observer = call_observer
                    self.request_history = []

                def check_model(self):
                    return None

                def _dispatch_verifier(self, request, gateway, **_pin):
                    assert gateway is None
                    assert request["role_binding"]["role_id"] == "integration_verifier"
                    public_evidence = json.loads(request["role_context"]["public_task"])
                    rendered_evidence = json.dumps(public_evidence).lower()
                    assert all(data.decode() not in rendered_evidence
                               for cases in tier_inputs.values() for _, data in cases)
                    output = IntegrationVerifierOutputV1(
                        candidate_snapshot_id=request["candidate_snapshot_id"],
                        protocol_digest=request["protocol_digest"],
                        decision=public_evidence["decision"],
                        checks=(
                            "candidate_identity", "protocol_identity", "evaluation_receipt",
                            "budget_receipt", "artifact_integrity", "regression_policy",
                        ),
                    ).model_dump(mode="json")
                    receipt = {
                        "request_id": f"resp_integrated_verifier_{len(integration_epochs) + 1}",
                        "status": "COMPLETED",
                        "dispatched": True, "usage": {"total_tokens": 19},
                    }
                    self.last_usage = receipt["usage"]
                    self.request_history.append(receipt)
                    self.call_observer(receipt)
                    integration_epochs.append(public_evidence["decision"])
                    return output

            if not live_child_models:
                monkeypatch.setattr("bananloop.v2_optimization_cli.ChatGPTPlanOptimizer", MockOptimizer)
                monkeypatch.setattr(
                    "bananloop.v2_optimization_cli.ChatGPTPlanIntegrationVerifier", MockVerifier,
                )
            child_spec = child_graph.campaign_spec()
            task = child_spec.optimization_task
            assert task is not None
            assert task.hypothesis_id == "improve-ranker"
            assert "Lower THRESHOLD to 1" in task.hypothesis
            assert task.source_campaign_id == entry.campaign_id
            assert task.source_job_id == job_id
            assert task.source_snapshot_id == base_commit
            assert task.source_artifact_sha256 in {
                artifact["sha256"] for artifact in queue.get_result(job_id)["result"]["artifacts"]
            }
            # Several iterations can select the same hypothesis ID while
            # carrying different evidence. Bind this assertion to the exact
            # durable Researcher job that produced the approved protocol.
            source_job = queue.get_job(task.source_job_id)
            source_result = queue.get_result(task.source_job_id)["result"]
            portfolio_artifact = next(
                item for item in source_result["artifacts"]
                if item["sha256"] == task.source_artifact_sha256
            )
            selected_portfolio_path = (
                state_root / "rpdi05" / "artifacts"
                / f"{task.source_job_id}-f{source_job['fence']}"
                / portfolio_artifact["path"]
            )
            selected_portfolio = json.loads(selected_portfolio_path.read_text(encoding="utf-8"))
            expected_task_evidence = {
                f"artifact://sha256/{task.source_artifact_sha256}"
            }
            for cited_evidence_id in next(
                item for item in selected_portfolio["candidates"]
                if item["id"] == task.hypothesis_id
            )["evidence_refs"]:
                evidence_row = graph.conn.execute(
                    "SELECT evidence_refs_json FROM research_evidence WHERE evidence_id=?",
                    (cited_evidence_id,),
                ).fetchone()
                assert evidence_row is not None
                expected_task_evidence.update(json.loads(evidence_row[0]))
            assert set(task.evidence_refs) == expected_task_evidence


            def run_optimization(*, max_steps, approved_calls, resume=False):
                optimize_args = parser().parse_args([
                    "v2", "optimize", "--repo", str(repo), "--campaign-id", child_id,
                    "--role-registry", pivot_ready["role_registry_path"],
                    "--visible-path", "src/optimizer/model/ranker.py",
                    "--write-path", "src/optimizer/model/ranker.py",
                    "--max-steps", str(max_steps), "--approve-up-to-calls", str(approved_calls),
                    "--timeout-seconds", "60",
                    *(["--resume"] if resume else []),
                ])
                assert optimize_args.func(optimize_args) == 0
                return json.loads(capsys.readouterr().out)

            # Exercise the durable operator resume path through a fresh CLI call.
            assert child_queue.set_campaign_control(
                child_id, "PAUSED", reason="acceptance resume gate",
            )["state"] == "PAUSED"
            optimized = run_optimization(max_steps=20, approved_calls=6, resume=True)

            assert optimized["status"] == "ALL_NODES_COMPLETE"
            assert optimized["campaign_terminal_status"] == "GOAL_MET"
            assert optimized["child_allocation_closed"] is True
            assert optimized["live_model_called"] is True
            assert optimized["provider"] == "chatgpt_plan"
            assert optimized["provider_call_attempts"] == 6
            assert [step["status"] for step in optimized["steps"]] == [
                "CANDIDATE_CREATED", "DEV_EVALUATED", "INDEPENDENT_VERIFICATION_FAIL",
                "CANDIDATE_CREATED", "DEV_EVALUATED", "INDEPENDENT_VERIFICATION_FAIL",
                "CANDIDATE_CREATED", "DEV_EVALUATED", "INDEPENDENT_VERIFICATION_PASS",
            ]
            candidates = [step for step in optimized["steps"] if step["status"] == "CANDIDATE_CREATED"]
            assert len({step["candidate_snapshot_id"] for step in candidates}) == 3
            candidate = candidates[-1]
            assert optimizer_epochs == [1, 2, 3]
            assert integration_epochs == ["FAIL", "FAIL", "PASS"]
            assert optimized["steps"][-1]["champion"]["snapshot_id"] == candidate[
                "candidate_snapshot_id"
            ]
            assert optimized["holdout"]["tier"] == "holdout"
            assert optimized["holdout"]["candidate_snapshot_id"] == candidate["candidate_snapshot_id"]
            assert optimized["holdout"]["status"] == "VERIFIED"
            holdout_metric = optimized["holdout"]["metric"]
            assert holdout_metric["metric_id"] == "quality"
            assert holdout_metric["metric_field"] == "quality"
            assert holdout_metric["direction"] == "MAXIMIZE"
            assert holdout_metric["value"] == 1.0
            assert holdout_metric["unit"] is None
            assert holdout_metric["n"] is None
            final_report = json.loads(Path(optimized["final_report_path"]).read_text())
            final_markdown = Path(optimized["final_report_markdown_path"]).read_text()
            assert final_report["campaign_id"] == entry.campaign_id
            assert final_report["optimization_campaign_id"] == child_id
            assert final_report["exploration_report"]["campaign_id"] == entry.campaign_id
            assert final_report["exploration_report"]["status"] == "PROTOCOL_APPROVED"
            assert final_report["exploration_report"]["status_at_exploration_stop"] == "PROTOCOL_REVIEW_PENDING"
            assert final_report["exploration_report"]["protocol_review"]["status"] == "APPROVED"
            assert len(final_report["exploration_report"]["completed_experiments"]) == 1
            assert final_report["optimization_report"]["champion"]["snapshot_id"] == candidate[
                "candidate_snapshot_id"
            ]
            assert final_report["optimization_report"]["integration_evidence"][-1]["decision"] == "PASS"
            trace = final_report["optimization_report"]["decision_trace"]
            from bananloop.v2_optimization_runtime import (
                V2OptimizationError, _validate_decision_trace_coverage,
                _validate_decision_trace_references,
            )

            durable_candidates = {node["node_id"] for node in child_graph.scheduling_snapshot()["nodes"]
                                  if node["payload"].get("candidate_snapshot_id") is not None}
            assert {item["node_id"] for item in trace} == durable_candidates
            # The integration gate rejects two candidates before accepting the
            # third, and the durable report keeps the decision trace for all
            # three attempts.
            assert len(trace) == len(durable_candidates) == 3
            accepted_trace = trace[-1]
            _validate_decision_trace_coverage(final_report["optimization_report"]["nodes"], trace)
            with pytest.raises(V2OptimizationError, match="does not cover every durable candidate"):
                _validate_decision_trace_coverage(final_report["optimization_report"]["nodes"], trace[:-1])
            _validate_decision_trace_references(
                trace, campaign_id=child_id, conn=child_graph.conn,
            )
            # Each available trace row resolves artifact references against its
            # own frozen research decision, even when sibling candidates came
            # from different portfolio artifacts.
            distinct_source = json.loads(json.dumps(accepted_trace))
            second_portfolio = "f" * 64
            distinct_source["research_decision"]["portfolio_sha256"] = second_portfolio
            distinct_source["evidence_refs"] = [
                "artifact://sha256/" + second_portfolio
                if ref.startswith("artifact://sha256/") else ref
                for ref in distinct_source["evidence_refs"]
            ]
            _validate_decision_trace_references(
                [accepted_trace, distinct_source], campaign_id=child_id,
                conn=child_graph.conn,
            )
            broken = json.loads(json.dumps(trace))
            broken[0]["evidence_refs"][0] = "evaluator://receipt/" + "0" * 64
            with pytest.raises(V2OptimizationError, match="unresolved evidence reference"):
                _validate_decision_trace_references(
                    broken, campaign_id=child_id, conn=child_graph.conn,
                )
            missing_link = json.loads(json.dumps(trace))
            removed_ref = next(
                ref for ref in missing_link[-1]["evidence_refs"]
                if ref.startswith("artifact://sha256/")
            )
            missing_link[-1]["evidence_refs"].remove(removed_ref)
            with pytest.raises(V2OptimizationError, match="missing a required evidence reference"):
                _validate_decision_trace_references(
                    missing_link, campaign_id=child_id, conn=child_graph.conn,
                )
            foreign_integration = child_graph.conn.execute(
                "SELECT receipt_digest FROM evaluator_integration_receipts "
                "WHERE campaign_id=? AND candidate_snapshot_id<>? LIMIT 1",
                (child_id, accepted_trace["candidate_snapshot_id"]),
            ).fetchone()
            assert foreign_integration is not None
            wrong_candidate = json.loads(json.dumps(accepted_trace))
            wrong_candidate["evidence_refs"].append(
                "integration://receipt/" + foreign_integration["receipt_digest"]
            )
            with pytest.raises(V2OptimizationError, match="unresolved evidence reference"):
                _validate_decision_trace_references(
                    [wrong_candidate], campaign_id=child_id, conn=child_graph.conn,
                )
            assert [item["decision"] for item in trace] == ["REJECTED", "REJECTED", "ACCEPTED"]
            assert accepted_trace["trace_status"] == "AVAILABLE"
            original_decision = accepted_trace["research_decision"]
            assert original_decision["status"] == "AVAILABLE"
            assert original_decision["portfolio_sha256"] == task.source_artifact_sha256
            assert original_decision["selected_hypothesis_id"] == task.hypothesis_id
            assert {item["id"] for item in original_decision["alternatives"]} == {
                item["id"] for item in selected_portfolio["candidates"]}
            assert original_decision["selection_reason"] == selected_portfolio["core_selection"]["reason"]
            assert accepted_trace["evaluation_receipts"] and accepted_trace["integration_evidence"]
            assert any(row["metric"] is not None and row["budget_proofs"]
                       for row in accepted_trace["evaluation_receipts"] if row["tier"] == "dev")

            from bananloop.research_tree import ResearchTree, ResearchTreeError

            receipt_row = child_graph.conn.execute(
                "SELECT receipt_digest FROM evaluator_integration_receipts WHERE campaign_id=? AND decision='PASS'",
                (child_id,),
            ).fetchone()
            tree = ResearchTree(graph=graph, queue=queue, campaign_id=entry.campaign_id,
                                state_root=state_root)
            record_args = parser().parse_args([
                "graph", "record-evaluation", "--repo", str(repo), "--campaign-id", entry.campaign_id,
                "--research-node-id", task.source_node_id, "--child-campaign-id", child_id,
                "--receipt-digest", receipt_row[0],
            ])
            assert record_args.func(record_args) == 0
            cli_record = json.loads(capsys.readouterr().out)
            verified = tree.record_evaluation(task.source_node_id, child_id, receipt_row[0])
            assert cli_record == verified
            assert verified["classification"] == "SEALED_VALIDATION"
            assert verified["decision"] == "PASS"
            assert verified["research_job_id"] == task.source_job_id
            assert tree.record_evaluation(task.source_node_id, child_id, receipt_row[0]) == verified

            from bananloop.v2_research_runtime import (
                V2ResearchRuntime, V2RuntimeError, _parent_campaign_decision_trace,
            )

            parent_runtime = V2ResearchRuntime(
                graph=graph, queue=queue, campaign_id=entry.campaign_id,
                state_root=state_root, role_registry=roles,
            )
            parent_result = parent_runtime._finish_campaign_run("ITERATION_LIMIT", [])
            parent_report = json.loads(Path(parent_result["report_path"]).read_text())
            parent_trace = parent_report["parent_decision_trace"]
            parent_records = parent_trace["records"]

            def records_of_type(kind):
                return [item for item in parent_records if item["record_type"] == kind]
            assert len(records_of_type("EXPLORATION_COMPLETION")) == 1
            assert len(records_of_type("PIVOT_REVIEW_REQUEST")) == 1
            assert len(records_of_type("PIVOT_CHILD_HANDOFF_EVIDENCE")) == 6
            assert len(records_of_type("PROTOCOL_PROPOSAL")) == 1
            assert [item["decision_status"] for item in records_of_type("PROTOCOL_VERIFICATION")] == [
                "APPROVE",
            ]
            assert [item["decision_status"] for item in records_of_type("PIVOT_PROPOSAL")] == [
                "PROPOSED",
            ]
            assert [item["proposal_status"] for item in records_of_type("PIVOT_PROPOSAL")] == [
                "APPROVED",
            ]
            assert [item["decision"] for item in records_of_type("OWNER_PIVOT_DECISION")] == [
                "approve",
            ]
            assert sorted(item["decision_status"] for item in records_of_type("VERIFIED_EVALUATION")) == [
                "FAIL", "FAIL", "PASS",
            ]
            assert parent_trace["coverage"]["verified_evaluation"]["record_count"] == 3

            # The report builder fails closed when the durable event points at
            # a different proposal digest than the parent proposal table.
            tampered_db = tmp_path / "parent-tampered.sqlite3"
            shutil.copy2(database, tampered_db)
            with sqlite3.connect(tampered_db) as conn:
                event_row = conn.execute(
                    "SELECT seq,payload_json FROM events "
                    "WHERE event_type='V2_PIVOT_DECISION_RECORDED' LIMIT 1",
                ).fetchone()
                event_payload = json.loads(event_row[1])
                event_payload["digest"] = "0" * 64
                conn.execute(
                    "UPDATE events SET payload_json=? WHERE seq=?",
                    (json.dumps(event_payload, sort_keys=True, separators=(",", ":")), event_row[0]),
                )
            tampered_graph = GraphRepository.open(str(tampered_db), campaign_id=entry.campaign_id)
            try:
                with pytest.raises(V2RuntimeError, match="owner pivot decision reference is missing or mismatched"):
                    _parent_campaign_decision_trace(
                        conn=tampered_graph.conn, campaign_id=entry.campaign_id,
                        source_repo=str(repo), queue=queue,
                    )
            finally:
                tampered_graph.close()

            with pytest.raises(ResearchTreeError):
                tree.record_evaluation(task.source_node_id, child_id, "0" * 64)
            with pytest.raises(ResearchTreeError):
                tree.record_evaluation("missing-node", child_id, receipt_row[0])
            reopened = GraphRepository.open(str(database), campaign_id=entry.campaign_id)
            try:
                restored = ResearchTree(graph=reopened, queue=queue, campaign_id=entry.campaign_id,
                                        state_root=state_root)
                assert restored.record_evaluation(task.source_node_id, child_id, receipt_row[0]) == verified
                assert reopened.conn.execute(
                    "SELECT COUNT(*) FROM research_verified_evaluations"
                ).fetchone()[0] == 3
            finally:
                reopened.close()
            comparison = final_report["optimization_report"]["baseline_candidate_delta"]
            assert comparison["status"] == "VERIFIED"
            assert comparison["tier"] == "validation"
            assert comparison["baseline_snapshot_id"] == base_commit
            assert comparison["candidate_snapshot_id"] == candidate["candidate_snapshot_id"]
            assert comparison["baseline_metric"]["value"] < comparison["candidate_metric"]["value"]
            assert comparison["delta"]["absolute"] == pytest.approx(
                comparison["candidate_metric"]["value"] - comparison["baseline_metric"]["value"]
            )
            assert comparison["delta"]["directional_improvement"] > 0
            assert comparison["comparison_table"] == [{
                "tier": "VALIDATION",
                "metric_id": "quality",
                "metric_field": "quality",
                "unit": None,
                "direction": "MAXIMIZE",
                "baseline": comparison["baseline_metric"]["value"],
                "candidate": comparison["candidate_metric"]["value"],
                "delta": comparison["delta"]["absolute"],
                "directional_improvement": comparison["delta"]["directional_improvement"],
            }]
            assert "## Validation baseline / candidate / delta" in final_markdown
            assert "| Tier | Metric | Baseline | Candidate | Delta | Directional improvement |" in final_markdown
            assert f"| VALIDATION | quality | {comparison['baseline_metric']['value']} | " in final_markdown
            assert f"{comparison['candidate_metric']['value']} | " in final_markdown
            assert f"{comparison['delta']['absolute']:+}" in final_markdown
            assert {item["tier"] for item in final_report["optimization_report"]["evaluation_receipts"]} == {
                "dev", "validation",
            }
            assert final_report["optimization_report"]["holdout"]["tier_manifest_sha256"] == holdout_manifest_digest
            child_spec = child_graph.campaign_spec()
            assert child_spec.parent is not None
            assert child_graph.conn.execute(
                "SELECT status FROM campaigns WHERE id=1",
            ).fetchone()[0] == "GOAL_MET"
            ledger = BudgetLedger(registry.path)
            try:
                assert ledger.conn.execute(
                    "SELECT state FROM child_allocations WHERE allocation_id=?",
                    (child_spec.parent.allocation_id,),
                ).fetchone()[0] == "CLOSED"
            finally:
                ledger.close()
        finally:
            child_queue.close()
            child_graph.close()

        parent_lifecycle = _api_json(root_url + f"/{entry.campaign_id}/lifecycle")
        child_lifecycle = _api_json(root_url + f"/{child_id}/lifecycle")
        assert any(item["child_id"] == child_id for item in parent_lifecycle["children"])
        assert child_lifecycle["available"] is True
        assert len(child_lifecycle["protocol_handoffs"]) == 1
        child_api_graph = _api_json(root_url + f"/{child_id}/graph")
        child_node = next(item for item in child_api_graph["nodes"]
                          if item["node_id"] == candidate["candidate_node_id"])
        assert (child_node["phase"], child_node["status"]) == ("CONSOLIDATION", "COMPLETED")
        assert child_node["completion_evidence_refs"]
        child_cli_args = parser().parse_args([
            "campaigns", "inspect", "--repo", str(repo),
            "--campaign-id", child_id, "--json",
        ])
        assert child_cli_args.func(child_cli_args) == 0
        child_cli = json.loads(capsys.readouterr().out)
        assert child_cli["campaign_id"] == child_id
        assert child_cli["graph"]["graph_revision"] == child_api_graph["graph_revision"]
        child_cli_node = next(item for item in child_cli["graph"]["nodes"]
                              if item["node_id"] == candidate["candidate_node_id"])
        assert child_cli_node == child_node
        if os.environ.get("BANANLOOP_BROWSER_LIVE_E2E") == "1":
            browser_probe = Path(__file__).parent / "browser" / "live_dashboard_probe.js"
            browser_result = subprocess.run(
                ["node", str(browser_probe),
                 root_url.rsplit("/v1/campaigns", 1)[0], child_id],
                env={**os.environ, "BANANLOOP_TEST_TOKEN": TOKEN},
                capture_output=True, text=True, timeout=90,
            )
            assert browser_result.returncode == 0, browser_result.stdout + browser_result.stderr
        api_snapshot = _api_json(root_url + f"/{entry.campaign_id}/snapshot")
        api_graph = _api_json(root_url + f"/{entry.campaign_id}/graph")
        api_observability = _api_json(root_url + f"/{entry.campaign_id}/observability")
        api_index = _api_json(root_url + "?limit=50")
        api_campaign = next(item for item in api_index["campaigns"]
                            if item["campaign_id"] == entry.campaign_id)

        cli_args = parser().parse_args([
            "campaigns", "inspect", "--repo", str(repo),
            "--campaign-id", entry.campaign_id, "--json",
        ])
        assert cli_args.func(cli_args) == 0
        cli = json.loads(capsys.readouterr().out)
        assert cli["campaign_id"] == entry.campaign_id == api_snapshot["campaign_id"]
        assert cli["campaign"] == api_campaign
        assert cli["campaign"]["profile"] == "FULL"
        assert cli["snapshot"]["graph_revision"] == api_snapshot["graph_revision"]
        assert cli["graph"]["graph_revision"] == api_graph["graph_revision"]
        assert cli["research_scopes"]["scopes"] == scope_index["scopes"]
        assert cli["observability"]["scheduler"]["reason"] == api_observability["scheduler"]["reason"]
        assert cli["observability"]["scheduler"]["event_cursor"] == api_observability["scheduler"]["event_cursor"]
        assert cli["observability"]["scheduler"]["worker_event_cursor"] == api_observability["scheduler"]["worker_event_cursor"]
        assert cli["lifecycle"]["children"] == parent_lifecycle["children"]
        assert cli["lifecycle"]["protocol_handoffs"] == parent_lifecycle["protocol_handoffs"]
        # Exercise the exporter against the actual API/CLI projection shape on
        # the offline happy path, including persisted verifier and evaluator receipts.
        offline_export = tmp_path / "offline-evidence.json"
        _export_live_evidence(
            path=str(offline_export), source_sha="a" * 40, parent=cli, child=child_cli,
        )
        offline_payload = json.loads(offline_export.read_text(encoding="utf-8"))
        assert {item["kind"] for item in offline_payload["receipt_digests"]} == {
            "independent_verifier", "evaluator",
        }
        export_path = os.environ.get("BANANLOOP_RPDI13_EVIDENCE_EXPORT")
        if live_child_models and export_path:
            source_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=Path(__file__).resolve().parents[1], text=True,
            ).strip()
            _export_live_evidence(
                path=export_path, source_sha=source_sha, parent=cli, child=child_cli,
            )
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
        graph.close()
        queue.close()


def test_dev_child_autonomy_fixture_uses_exact_capability_subsets():
    """The Full Auto parent must contain literal child paths and tools."""
    from bananloop.contracts import AutonomySpecV2

    ranker = "src/optimizer/model/ranker.py"
    parent_scope = AutonomyScopeV2(version=1, allowed_paths=("src/optimizer",),
                                   max_child_depth=2, max_child_campaigns=1)
    child_scope = AutonomyScopeV2(version=1, allowed_paths=(ranker,),
                                  max_child_depth=0, max_child_campaigns=0)
    parent_policy = CapabilityPolicyV2(
        tools=("read_file", "list_files", "write_artifact", "write_file", "commit_candidate"),
        read_paths=("README.md", ranker), write_paths=("**", ranker), backend="LOCAL",
    )
    child_policy = CapabilityPolicyV2(
        tools=("read_file", "write_file", "commit_candidate"),
        read_paths=("README.md", ranker), write_paths=(ranker,), backend="LOCAL",
    )
    def autonomy(scope, policy):
        return AutonomySpecV2(mode="FULL_AUTO", scope_digest=scope.content_digest(),
                              scope_version=scope.version, scope=scope, capability_policy=policy)
    parent, child = autonomy(parent_scope, parent_policy), autonomy(child_scope, child_policy)
    assert child.is_narrower_child_of(parent)
    original_policy = parent_policy.model_copy(update={
        "tools": tuple(tool for tool in parent_policy.tools if tool != "write_file"),
        "write_paths": ("**",),
    })
    assert not child.is_narrower_child_of(autonomy(parent_scope, original_policy))
