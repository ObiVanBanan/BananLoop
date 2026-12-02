from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from benchmarks.autonomous_v01.champion_recovery import (
    ChampionRecoveryError,
    materialize_snapshot,
    resolve_champion,
)


CAMPAIGN = "campaign-recovery-test"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _commit(repo: Path, name: str, body: str) -> str:
    (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", name)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=test@example.com",
                    "-c", "user.name=Test", "commit", "-m", name], check=True,
                   capture_output=True)
    return _git(repo, "rev-parse", "HEAD")


def _snapshot(child_root: Path, sha: str, source: Path, campaign_id: str = CAMPAIGN) -> Path:
    key = hashlib.sha256(sha.encode("ascii")).hexdigest()[:16]
    destination = child_root / "s" / campaign_id / key
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "--quiet", str(source), str(destination)], check=True,
                   capture_output=True)
    _git(destination, "checkout", "--detach", sha)
    return destination


def _database(child_root: Path, baseline: str, champion: str | None = None,
              *, revision: int = 0, receipt_decision: str = "PASS",
              campaign_id: str = CAMPAIGN) -> Path:
    from bananloop.evaluator_verification import _INTEGRATION_CHECK_NAMES, _digest

    path = child_root / "campaign.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=5")
        conn.executescript("""
            CREATE TABLE graph_campaign_identity(id INTEGER PRIMARY KEY, campaign_id TEXT);
            CREATE TABLE champion_state(id INTEGER PRIMARY KEY, campaign_id TEXT,
                                        snapshot_id TEXT, revision INTEGER);
            CREATE TABLE champion_promotion_history(revision INTEGER, campaign_id TEXT,
                promoted_snapshot_id TEXT, integration_receipt_digest TEXT);
            CREATE TABLE evaluator_protocol_proposals(proposal_digest TEXT, campaign_id TEXT,
                spec_hash TEXT, source_snapshot_id TEXT, protocol_id TEXT, protocol_version INTEGER,
                protocol_digest TEXT, proposal_json TEXT);
            CREATE TABLE evaluator_verifier_receipts(receipt_digest TEXT, proposal_digest TEXT,
                campaign_id TEXT, spec_hash TEXT, source_snapshot_id TEXT, protocol_digest TEXT,
                decision TEXT, approval_digest TEXT, receipt_json TEXT);
            CREATE TABLE evaluator_integration_receipts(receipt_digest TEXT, campaign_id TEXT,
                candidate_snapshot_id TEXT, decision TEXT, receipt_json TEXT,
                core_evidence_digest TEXT);
            CREATE TABLE evaluator_integration_evidence(evidence_digest TEXT, evidence_json TEXT);
        """)
        conn.execute("INSERT INTO graph_campaign_identity VALUES(1,?)", (campaign_id,))
        conn.execute(
            "INSERT INTO evaluator_protocol_proposals VALUES(?,?,?,?,?,?,?,?)",
            ("proposal", campaign_id, "a" * 64, baseline, "test-protocol", 1,
             "b" * 64, "{}"),
        )
        conn.execute(
            "INSERT INTO evaluator_verifier_receipts VALUES(?,?,?,?,?,?,?,?,?)",
            ("receipt", "proposal", campaign_id, "a" * 64, baseline,
             "b" * 64, "APPROVE", "approval", "{}"),
        )
        active = champion or baseline
        conn.execute("INSERT INTO champion_state VALUES(1,?,?,?)",
                     (campaign_id, active, revision))
        if revision:
            evidence = {
                "campaign_id": campaign_id, "spec_hash": "a" * 64,
                "source_snapshot_id": baseline, "approval_digest": "b" * 64,
                "protocol_digest": "c" * 64, "candidate_snapshot_id": active,
                "metric_field": "score", "direction": "MAXIMIZE", "baseline_metric": 0.1,
                "candidate_metric": 0.2, "baseline_run_receipt_digest": "d" * 64,
                "candidate_run_receipt_digest": "e" * 64,
                "budget_settlement_digest": "f" * 64, "artifact_integrity_digest": "1" * 64,
                "regression_policy_digest": "2" * 64,
                "check_results": {name: True for name in _INTEGRATION_CHECK_NAMES},
                "decision": "PASS",
            }
            evidence["evidence_digest"] = _digest(evidence)
            receipt = {
                "campaign_id": campaign_id, "spec_hash": "a" * 64,
                "source_snapshot_id": baseline, "approval_digest": "b" * 64,
                "protocol_digest": "c" * 64, "candidate_snapshot_id": active,
                "core_evidence_digest": evidence["evidence_digest"],
                "verifier_job_id": "integration-job", "verifier_fence": 1,
                "verifier_role_instance_id": "verifier", "verifier_binding_digest": "3" * 64,
                "verifier_request_hash": "4" * 64, "verifier_output_digest": "5" * 64,
                "decision": receipt_decision, "checks": ["integration_core"],
            }
            receipt["receipt_digest"] = _digest(receipt)
            conn.execute("INSERT INTO evaluator_integration_evidence VALUES(?,?)",
                         (evidence["evidence_digest"], json.dumps(evidence)))
            conn.execute("INSERT INTO champion_promotion_history VALUES(?,?,?,?)",
                         (revision, campaign_id, active, receipt["receipt_digest"]))
            conn.execute("INSERT INTO evaluator_integration_receipts VALUES(?,?,?,?,?,?)",
                         (receipt["receipt_digest"], campaign_id, active, receipt_decision, json.dumps(receipt),
                          evidence["evidence_digest"]))
    return path


def _repo(root: Path) -> tuple[Path, str]:
    repo = root / "source"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    baseline = _commit(repo, "app.py", "verified baseline\n")
    return repo, baseline


@pytest.mark.parametrize("interrupted_stage", ["candidate_creation", "evaluator_verification"])
def test_timeout_recovers_verified_champion_and_materializes_exact_tree(tmp_path, interrupted_stage):
    repo, baseline = _repo(tmp_path)
    candidate = _commit(repo, "app.py", "verified champion\n")
    child_root = tmp_path / "campaigns" / CAMPAIGN
    stored = _snapshot(child_root, candidate, repo)
    assert not (child_root / "reports" / f"v2-optimization-{CAMPAIGN}.json").exists()
    assert interrupted_stage in {"candidate_creation", "evaluator_verification"}
    # Simulate an incomplete candidate/evaluator write in the working tree.
    (stored / "unverified.py").write_text("must not escape\n", encoding="utf-8")
    _database(child_root, baseline, candidate, revision=1)
    diagnostics = {}

    selected, outcome = resolve_champion(child_root, CAMPAIGN, diagnostics=diagnostics)
    recovered = materialize_snapshot(child_root, CAMPAIGN, selected,
                                     tmp_path / "arm" / "recovered-project")

    assert (selected, outcome) == (candidate, "CHAMPION_RECOVERED")
    assert diagnostics["selected_revision"] == 1
    assert _git(recovered, "rev-parse", "HEAD") == candidate
    assert (recovered / "app.py").read_text() == "verified champion\n"
    assert not (recovered / "unverified.py").exists()
    assert _git(recovered, "status", "--porcelain") == ""


def test_timeout_without_promotions_returns_only_proven_baseline(tmp_path):
    repo, baseline = _repo(tmp_path)
    child_root = tmp_path / "campaigns" / CAMPAIGN
    _snapshot(child_root, baseline, repo)
    _database(child_root, baseline)

    selected, outcome = resolve_champion(child_root, CAMPAIGN)

    assert selected == baseline
    assert outcome == "NO_IMPROVEMENT"


@pytest.mark.parametrize("damage", [
    "none", "missing_handoff", "bad_handoff", "bad_approval", "bad_lineage",
    "bad_baseline_sha", "promotion_without_pointer",
])
def test_pivot_child_recovers_parent_approved_baseline_through_bound_handoff(tmp_path, damage):
    from bananloop.contracts import parse_campaign_spec_document
    from bananloop.evaluator_verification import (
        EvaluatorProtocolV1, EvaluatorTierManifestV1, MetricDiscoveryProposalV1,
        ProtocolVerifierOutputV1, _digest, make_verifier_receipt,
    )

    arm_root = tmp_path / "arm"
    arm_root.mkdir()
    repo, baseline = _repo(arm_root)
    child_root = arm_root / "state" / "are-08" / "campaigns" / CAMPAIGN
    db_path = _database(child_root, baseline)
    parent_id = "c-" + "1" * 32
    parent_hash = "2" * 64
    allocation_id = "allocation-parent"
    bundle_digest = "3" * 64
    protocol = EvaluatorProtocolV1(
        protocol_id="public-dev", version=1, source_snapshot_id=baseline,
        evaluator_bundle_sha256=bundle_digest, entrypoint=("python", "evaluate.py"),
        metric_id="score", metric_field="score", direction="MAXIMIZE",
        aggregation="MEAN", tiers=(EvaluatorTierManifestV1(
            tier="dev", manifest_sha256="4" * 64, case_count=1,
        ),), repeatability_runs=1, timeout_seconds=120,
    )
    proposal_payload = {
        "schema_version": 1, "campaign_id": parent_id, "spec_hash": parent_hash,
        "source_snapshot_id": baseline, "source_node_id": "explore-initial",
        "source_job_id": "research-job", "source_fence": 1,
        "source_request_hash": "5" * 64, "source_output_digest": "6" * 64,
        "source_event_cursor": 1, "proposer_role_id": "researcher",
        "proposer_role_instance_id": "agent-" + "7" * 24,
        "proposer_binding_digest": "8" * 64,
        "protocol": protocol.model_dump(mode="json"),
        "evidence_refs": (f"artifact://sha256/{bundle_digest}",),
    }
    proposal = MetricDiscoveryProposalV1(
        proposal_digest=_digest(proposal_payload), **proposal_payload,
    )
    output = ProtocolVerifierOutputV1(
        proposal_digest=proposal.proposal_digest, decision="APPROVE",
        checks=("protocol_identity", "evaluator_bundle_review", "metric_contract",
                "tier_manifests", "frozen_case_scope", "no_hidden_data_dependency",
                "fair_comparison", "error_semantics"),
        rationale="Frozen public evaluator protocol reviewed.",
    )
    receipt = make_verifier_receipt(
        proposal, verifier_job_id="verifier-job", verifier_fence=1,
        verifier_role_id="independent_verifier", verifier_role_instance_id="agent-" + "9" * 24,
        verifier_binding_digest="a" * 64, verifier_request_hash="b" * 64,
        verifier_output_digest="c" * 64, review_material_digest="d" * 64,
        output=output,
    )
    handoff_payload = {
        "schema_version": 2, "parent_campaign_id": parent_id,
        "parent_spec_hash": parent_hash, "allocation_id": allocation_id,
        "proposal_digest": proposal.proposal_digest, "receipt_digest": receipt.receipt_digest,
        "approval_digest": receipt.approval_digest, "protocol_id": protocol.protocol_id,
        "protocol_version": protocol.version, "protocol_digest": protocol.content_digest(),
        "source_snapshot_id": baseline,
        "assets": [{"sha256": bundle_digest, "size": 1}],
    }
    handoff_digest = _digest(handoff_payload)
    child_spec = parse_campaign_spec_document({
        "schema_version": 2, "mode": "OPTIMIZATION", "goal": "Recover verified source",
        "source_repo": str(repo), "base_commit": baseline,
        "autonomy": {"mode": "SUPERVISED", "scope_digest": "e" * 64,
                     "scope_version": 1},
        "budget": {"max_experiments": 5, "max_attempts": 8, "max_agent_calls": 20,
                   "max_evaluator_calls": 10, "deadline_seconds": 600,
                   "plateau_experiments": 3},
        "role_registry_digest": "f" * 64,
        "evaluation": {"protocol_id": protocol.protocol_id, "version": protocol.version,
                       "content_sha256": protocol.content_digest(),
                       "approval_digest": receipt.approval_digest},
        "parent": {
            "parent_campaign_id": parent_id, "allocation_id": allocation_id,
            "parent_spec_hash": parent_hash, "pivot_proposal_id": "pivot-" + "a" * 24,
            "pivot_proposal_digest": "b" * 64, "pivot_decision_id": "auto:pivot",
            "protocol_handoff_digest": handoff_digest,
        },
    })
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE campaigns(id INTEGER PRIMARY KEY, spec_json TEXT, spec_hash TEXT)",
        )
        conn.execute(
            "INSERT INTO campaigns VALUES(1,?,?)",
            (json.dumps(child_spec.model_dump(mode="json")), child_spec.approved_hash()),
        )
        conn.execute("""CREATE TABLE evaluator_protocol_handoffs(
            handoff_digest TEXT, child_campaign_id TEXT, child_spec_hash TEXT,
            parent_campaign_id TEXT, parent_spec_hash TEXT, allocation_id TEXT,
            approval_digest TEXT, receipt_digest TEXT, protocol_id TEXT, protocol_version INTEGER,
            protocol_digest TEXT, payload_json TEXT)""")
        conn.execute(
            "UPDATE evaluator_protocol_proposals SET proposal_digest=?,campaign_id=?,spec_hash=?,"
            "source_snapshot_id=?,protocol_id=?,protocol_version=?,protocol_digest=?,proposal_json=?",
            (proposal.proposal_digest, parent_id, parent_hash, baseline, protocol.protocol_id,
             protocol.version, protocol.content_digest(),
             json.dumps(proposal.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))),
        )
        conn.execute(
            "UPDATE evaluator_verifier_receipts SET receipt_digest=?,proposal_digest=?,campaign_id=?,"
            "spec_hash=?,source_snapshot_id=?,protocol_digest=?,decision='APPROVE',approval_digest=?,receipt_json=?",
            (receipt.receipt_digest, proposal.proposal_digest, parent_id, parent_hash, baseline,
             protocol.content_digest(), receipt.approval_digest,
             json.dumps(receipt.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))),
        )
        conn.execute(
            "INSERT INTO evaluator_protocol_handoffs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (handoff_digest, CAMPAIGN, child_spec.approved_hash(), parent_id, parent_hash,
             allocation_id, receipt.approval_digest, receipt.receipt_digest,
             protocol.protocol_id, protocol.version, protocol.content_digest(),
             json.dumps(handoff_payload, sort_keys=True, separators=(",", ":"))),
        )

    with sqlite3.connect(db_path) as conn:
        # The interrupted pivot arm has not created a child pointer yet.
        conn.execute("DELETE FROM champion_state")
        if damage == "missing_handoff":
            conn.execute("DELETE FROM evaluator_protocol_handoffs")
        elif damage == "bad_handoff":
            conn.execute(
                "UPDATE evaluator_protocol_handoffs SET protocol_digest=?",
                ("f" * 64,),
            )
        elif damage == "bad_approval":
            conn.execute(
                "UPDATE evaluator_protocol_handoffs SET approval_digest=?",
                ("f" * 64,),
            )
        elif damage == "bad_lineage":
            conn.execute(
                "UPDATE evaluator_protocol_handoffs SET allocation_id=?",
                ("wrong-allocation",),
            )
        elif damage == "bad_baseline_sha":
            from bananloop.evaluator_verification import _digest
            row = conn.execute(
                "SELECT handoff_digest,payload_json FROM evaluator_protocol_handoffs",
            ).fetchone()
            payload = json.loads(row[1])
            payload["source_snapshot_id"] = "0" * 40
            damaged_digest = _digest(payload)
            conn.execute(
                "UPDATE evaluator_protocol_handoffs SET handoff_digest=?,payload_json=?",
                (damaged_digest, json.dumps(payload, sort_keys=True, separators=(",", ":"))),
            )
        elif damage == "promotion_without_pointer":
            conn.execute(
                "INSERT INTO champion_promotion_history VALUES(1,?,?,?)",
                (CAMPAIGN, baseline, "missing-integration-receipt"),
            )

    if damage != "none":
        with pytest.raises(ChampionRecoveryError):
            resolve_champion(child_root, CAMPAIGN)
        return

    diagnostics = {}
    selected, outcome = resolve_champion(child_root, CAMPAIGN, diagnostics=diagnostics)
    assert selected == baseline
    assert outcome == "NO_IMPROVEMENT"
    assert diagnostics["recovered_from"] == "validated_parent_protocol_handoff"
    recovered = materialize_snapshot(child_root, CAMPAIGN, selected, arm_root / "recovered")
    assert _git(recovered, "rev-parse", "HEAD") == baseline
    assert _git(recovered, "status", "--porcelain") == ""


@pytest.mark.parametrize("damage", ["bad_receipt", "missing_snapshot", "missing_pointer"])
def test_corrupt_recovery_state_fails_closed_without_baseline_fallback(tmp_path, damage):
    repo, baseline = _repo(tmp_path)
    candidate = _commit(repo, "app.py", "unverified candidate\n")
    child_root = tmp_path / "campaigns" / CAMPAIGN
    if damage != "missing_snapshot":
        _snapshot(child_root, candidate, repo)
    _database(child_root, baseline, candidate, revision=1,
              receipt_decision="FAIL" if damage == "bad_receipt" else "PASS")
    if damage == "missing_pointer":
        with sqlite3.connect(child_root / "campaign.sqlite3") as conn:
            conn.execute("DELETE FROM champion_state")

    if damage == "missing_snapshot":
        selected, _ = resolve_champion(child_root, CAMPAIGN)
        with pytest.raises(ChampionRecoveryError, match="missing or unsafe"):
            materialize_snapshot(child_root, CAMPAIGN, selected, tmp_path / "out")
    else:
        with pytest.raises(ChampionRecoveryError):
            resolve_champion(child_root, CAMPAIGN)


def test_baseline_pointer_with_promotion_history_is_corrupt_not_no_improvement(tmp_path):
    repo, baseline = _repo(tmp_path)
    child_root = tmp_path / "campaigns" / CAMPAIGN
    _snapshot(child_root, baseline, repo)
    _database(child_root, baseline)
    with sqlite3.connect(child_root / "campaign.sqlite3") as conn:
        conn.execute("INSERT INTO champion_promotion_history VALUES(1,?,'other','receipt')",
                     (CAMPAIGN,))

    with pytest.raises(ChampionRecoveryError, match="conflicts"):
        resolve_champion(child_root, CAMPAIGN)


def test_existing_destination_is_not_replaced(tmp_path):
    repo, baseline = _repo(tmp_path)
    child_root = tmp_path / "campaigns" / CAMPAIGN
    _snapshot(child_root, baseline, repo)
    destination = tmp_path / "out"
    destination.mkdir()
    (destination / "sentinel").write_text("preserve")

    with pytest.raises(ChampionRecoveryError, match="already exists"):
        materialize_snapshot(child_root, CAMPAIGN, baseline, destination)
    assert (destination / "sentinel").read_text() == "preserve"
