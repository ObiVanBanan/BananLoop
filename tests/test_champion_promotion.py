from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from bananloop.champion_promotion import ChampionPromotionError, ChampionPromotionService
from bananloop.evaluator_verification import (
    EvaluatorVerificationError, IntegrationCoreEvidenceV1, _digest,
)


CAMPAIGN = "campaign-1"
SOURCE = "1" * 40
CANDIDATE = "2" * 40
SPEC = "3" * 64
APPROVAL = "4" * 64
PROTOCOL = "5" * 64
RECEIPT = "6" * 64


class _TrustedAuthority:
    """Test double for the already-tested durable integration authority boundary."""

    def __init__(self, *, accept: bool = True, variants=None):
        self.accept = accept
        self.variants = variants or {RECEIPT: CANDIDATE}
        self.calls = []

    def require_integration_decision(self, receipt_digest, **bindings):
        self.calls.append((receipt_digest, bindings))
        candidate = self.variants.get(receipt_digest)
        expected = {
            "decision": "PASS", "campaign_id": CAMPAIGN, "approval_digest": APPROVAL,
            "spec_hash": SPEC, "source_snapshot_id": SOURCE,
            "protocol_digest": PROTOCOL, "candidate_snapshot_id": candidate,
        }
        if not self.accept or candidate is None or bindings != expected:
            raise EvaluatorVerificationError("no exact trusted PASS receipt")
        return SimpleNamespace(core_evidence_digest=self.core_evidence_digests[receipt_digest])


def _service(path, authority=None, *, direction="MAXIMIZE", baseline_metric=1.0, candidate_metric=2.0):
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    authority = authority or _TrustedAuthority()
    authority.core_evidence_digests = {}
    conn.execute("CREATE TABLE IF NOT EXISTS evaluator_integration_evidence(evidence_digest TEXT PRIMARY KEY,evidence_json TEXT NOT NULL)")
    for receipt, candidate in authority.variants.items():
        digest = _digest({"receipt": receipt})
        fields = {
            "campaign_id": CAMPAIGN, "spec_hash": SPEC, "source_snapshot_id": SOURCE,
            "approval_digest": APPROVAL, "protocol_digest": PROTOCOL,
            "candidate_snapshot_id": candidate, "metric_field": "quality",
            "direction": direction, "baseline_metric": baseline_metric,
            "candidate_metric": candidate_metric + int(candidate[0] == "7"),
            "baseline_run_receipt_digest": "a" * 64, "candidate_run_receipt_digest": "b" * 64,
            "budget_settlement_digest": "c" * 64, "artifact_integrity_digest": "d" * 64,
            "regression_policy_digest": "e" * 64,
            "check_results": {name: True for name in (
                "candidate_identity", "protocol_identity", "evaluation_receipt",
                "budget_receipt", "artifact_integrity", "regression_policy",
            )},
            "decision": "PASS",
        }
        evidence = IntegrationCoreEvidenceV1(evidence_digest=_digest(fields), **fields)
        conn.execute("INSERT OR IGNORE INTO evaluator_integration_evidence VALUES(?,?)",
                     (evidence.evidence_digest, evidence.model_dump_json()))
        authority.core_evidence_digests[receipt] = evidence.evidence_digest
    return conn, ChampionPromotionService(conn, authority)


def _promote(service, **overrides):
    values = {
        "campaign_id": CAMPAIGN, "expected_snapshot_id": SOURCE, "expected_revision": 0,
        "candidate_snapshot_id": CANDIDATE, "integration_receipt_digest": RECEIPT,
        "spec_hash": SPEC, "source_snapshot_id": SOURCE,
        "approval_digest": APPROVAL, "protocol_digest": PROTOCOL,
    }
    values.update(overrides)
    return service.promote(**values)


def test_promotion_requires_exact_trusted_pass_receipt(tmp_path):
    conn, service = _service(tmp_path / "campaign.sqlite3", _TrustedAuthority(accept=False))
    try:
        service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
        with pytest.raises(ChampionPromotionError, match="exact trusted integration PASS"):
            _promote(service)
        assert service.current() == {
            "campaign_id": CAMPAIGN, "snapshot_id": SOURCE, "revision": 0,
        }
    finally:
        conn.close()


def test_promotion_passes_all_candidate_bindings_to_trusted_authority(tmp_path):
    conn, service = _service(tmp_path / "campaign.sqlite3")
    try:
        service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
        result = _promote(service)
        assert result == {
            "campaign_id": CAMPAIGN, "snapshot_id": CANDIDATE, "revision": 1,
        }
        receipt, bindings = service.authority.calls[0]
        assert receipt == RECEIPT
        assert bindings == {
            "decision": "PASS", "campaign_id": CAMPAIGN, "approval_digest": APPROVAL,
            "spec_hash": SPEC, "source_snapshot_id": SOURCE,
            "protocol_digest": PROTOCOL, "candidate_snapshot_id": CANDIDATE,
        }
    finally:
        conn.close()


def test_stale_expected_champion_conflicts_without_overwriting_winner(tmp_path):
    conn, service = _service(tmp_path / "campaign.sqlite3")
    try:
        service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
        with pytest.raises(ChampionPromotionError, match="stale champion expectation"):
            _promote(service, expected_snapshot_id="9" * 40)
        assert service.current()["snapshot_id"] == SOURCE
        winner = _promote(service)
        assert winner["snapshot_id"] == CANDIDATE
        replay = _promote(service)
        assert replay == {
            "campaign_id": CAMPAIGN, "snapshot_id": CANDIDATE,
            "revision": 1, "replayed": True,
        }
        assert service.current()["revision"] == 1
    finally:
        conn.close()


def test_concurrent_promotions_have_one_cas_winner(tmp_path):
    path = tmp_path / "campaign.sqlite3"
    conn, service = _service(path)
    service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
    conn.close()
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt():
        worker_conn, worker = _service(path)
        try:
            barrier.wait(timeout=5)
            result = _promote(worker)
            outcomes.append(("replayed" if result.get("replayed") else "won", result))
        except ChampionPromotionError as exc:
            outcomes.append(("conflict", str(exc)))
        finally:
            worker_conn.close()

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert [kind for kind, _ in outcomes].count("won") == 1
    assert [kind for kind, _ in outcomes].count("replayed") == 1
    final_conn, final = _service(path)
    try:
        assert final.current()["revision"] == 1
        assert final_conn.execute("SELECT COUNT(*) FROM champion_promotion_history").fetchone()[0] == 1
    finally:
        final_conn.close()



def test_distinct_candidate_promotions_race_with_one_cas_winner(tmp_path):
    path = tmp_path / "campaign.sqlite3"
    second_candidate = "7" * 40
    second_receipt = "8" * 64
    authority = _TrustedAuthority(variants={
        RECEIPT: CANDIDATE, second_receipt: second_candidate,
    })
    conn, service = _service(path, authority)
    service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
    conn.close()
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt(candidate, receipt):
        worker_conn, worker = _service(path, authority)
        try:
            barrier.wait(timeout=5)
            result = _promote(
                worker, candidate_snapshot_id=candidate,
                integration_receipt_digest=receipt,
            )
            outcomes.append(("won", result))
        except ChampionPromotionError as exc:
            outcomes.append(("conflict", str(exc)))
        finally:
            worker_conn.close()

    threads = [
        threading.Thread(target=attempt, args=(CANDIDATE, RECEIPT)),
        threading.Thread(target=attempt, args=(second_candidate, second_receipt)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert [kind for kind, _ in outcomes].count("won") == 1
    assert [kind for kind, _ in outcomes].count("conflict") == 1
    final_conn, final = _service(path, authority)
    try:
        assert final.current()["snapshot_id"] in {CANDIDATE, second_candidate}
        assert final.current()["revision"] == 1
        assert final_conn.execute("SELECT COUNT(*) FROM champion_promotion_history").fetchone()[0] == 1
    finally:
        final_conn.close()

def test_candidate_graph_success_does_not_promote_champion_implicitly(tmp_path):
    conn, service = _service(tmp_path / "campaign.sqlite3")
    try:
        service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
        # The graph lifecycle only records node/integration success. Promotion
        # requires an explicit call to ChampionPromotionService.promote().
        assert service.current()["snapshot_id"] == SOURCE
        assert service.current()["revision"] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("direction,baseline,candidate", [
    ("MAXIMIZE", 1.0, 2.0), ("MINIMIZE", 10.0, 9.0),
])
def test_only_strict_primary_metric_improvement_promotes(tmp_path, direction, baseline, candidate):
    conn, service = _service(tmp_path / "strict.sqlite3", direction=direction,
                             baseline_metric=baseline, candidate_metric=candidate)
    try:
        service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
        assert _promote(service)["snapshot_id"] == CANDIDATE
    finally:
        conn.close()


@pytest.mark.parametrize("direction,baseline,candidate", [
    ("MAXIMIZE", 1.0, 1.0), ("MAXIMIZE", 1.0, 0.5),
    ("MINIMIZE", 1.0, 1.0), ("MINIMIZE", 1.0, 2.0),
])
def test_equal_or_worse_metric_never_promotes(tmp_path, direction, baseline, candidate):
    conn, service = _service(tmp_path / "reject.sqlite3", direction=direction,
                             baseline_metric=baseline, candidate_metric=candidate)
    try:
        service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
        with pytest.raises(ChampionPromotionError, match="strictly improve"):
            _promote(service)
        assert service.current()["snapshot_id"] == SOURCE
        assert conn.execute("SELECT COUNT(*) FROM champion_promotion_history").fetchone()[0] == 0
        assert conn.execute("SELECT snapshot_id,value FROM champion_metric_state").fetchone() == (SOURCE, baseline)
    finally:
        conn.close()


def test_sqlite_failure_before_promotion_commit_preserves_old_pointer_and_anchor(tmp_path):
    path = tmp_path / "crash.sqlite3"
    conn, service = _service(path)
    service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
    conn.execute("""CREATE TRIGGER abort_history BEFORE INSERT ON champion_promotion_history
                    BEGIN SELECT RAISE(ABORT,'simulated crash boundary'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated crash boundary"):
        _promote(service)
    assert service.current()["snapshot_id"] == SOURCE
    assert conn.execute("SELECT snapshot_id,value FROM champion_metric_state").fetchone() == (SOURCE, 1.0)
    conn.close()
    reopened, restored = _service(path)
    try:
        assert restored.current()["snapshot_id"] == SOURCE
        assert reopened.execute("SELECT snapshot_id,value FROM champion_metric_state").fetchone() == (SOURCE, 1.0)
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("crash_phase", "expected_snapshot", "expected_revision"),
    [("before", SOURCE, 0), ("after", CANDIDATE, 1)],
)
def test_process_termination_around_commit_recovers_a_complete_champion(
    tmp_path, crash_phase, expected_snapshot, expected_revision,
):
    path = tmp_path / f"kill-{crash_phase}.sqlite3"
    conn, _service_instance = _service(path)
    conn.close()
    script = r'''
import os, sqlite3, sys
from types import SimpleNamespace
from bananloop.champion_promotion import ChampionPromotionService

db_path, phase = sys.argv[1:]
class KillingConnection(sqlite3.Connection):
    kill_phase = None
    commit_count = 0
    def commit(self):
        self.commit_count += 1
        if self.kill_phase == "before" and self.commit_count == 2:
            os._exit(71)
        super().commit()
        if self.kill_phase == "after" and self.commit_count == 2:
            os._exit(72)

conn = sqlite3.connect(db_path, timeout=10, isolation_level=None,
                        factory=KillingConnection)
core_digest, = conn.execute(
    "SELECT evidence_digest FROM evaluator_integration_evidence LIMIT 1"
).fetchone()
class Authority:
    def require_integration_decision(self, receipt_digest, **_bindings):
        return SimpleNamespace(core_evidence_digest=core_digest)
service = ChampionPromotionService(conn, Authority())
service.initialize(campaign_id="campaign-1", source_snapshot_id="1111111111111111111111111111111111111111")
conn.commit_count = 0
conn.kill_phase = phase
service.promote(
    campaign_id="campaign-1", expected_snapshot_id="1111111111111111111111111111111111111111",
    expected_revision=0, candidate_snapshot_id="2222222222222222222222222222222222222222",
    integration_receipt_digest="6" * 64, spec_hash="3" * 64,
    source_snapshot_id="1111111111111111111111111111111111111111",
    approval_digest="4" * 64, protocol_digest="5" * 64,
)
'''
    env = dict(__import__("os").environ)
    src_path = str(__import__("pathlib").Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_path + (__import__("os").pathsep + env["PYTHONPATH"]
                                    if env.get("PYTHONPATH") else "")
    completed = subprocess.run(
        [sys.executable, "-c", script, str(path), crash_phase], env=env,
        capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode == (71 if crash_phase == "before" else 72), completed.stderr
    reopened, recovered = _service(path)
    try:
        state = recovered.current()
        assert (state["snapshot_id"], state["revision"]) == (expected_snapshot, expected_revision)
        metric = reopened.execute(
            "SELECT snapshot_id,value FROM champion_metric_state"
        ).fetchone()
        assert metric == ((SOURCE, 1.0) if crash_phase == "before" else (CANDIDATE, 2.0))
        assert reopened.execute("SELECT COUNT(*) FROM champion_promotion_history").fetchone()[0] == expected_revision
    finally:
        reopened.close()


def test_committed_promotion_survives_reopen(tmp_path):
    path = tmp_path / "committed.sqlite3"
    conn, service = _service(path)
    service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
    assert _promote(service)["snapshot_id"] == CANDIDATE
    conn.close()
    reopened, restored = _service(path)
    try:
        assert restored.current() == {
            "campaign_id": CAMPAIGN, "snapshot_id": CANDIDATE, "revision": 1,
        }
        assert reopened.execute(
            "SELECT snapshot_id,value FROM champion_metric_state"
        ).fetchone() == (CANDIDATE, 2.0)
    finally:
        reopened.close()


def test_missing_baseline_metric_fails_closed_without_moving_champion(tmp_path):
    conn, service = _service(tmp_path / "missing-baseline.sqlite3")
    service.initialize(campaign_id=CAMPAIGN, source_snapshot_id="9" * 40)
    try:
        with pytest.raises(ChampionPromotionError, match="baseline metric is unavailable"):
            _promote(service, expected_snapshot_id="9" * 40)
        assert service.current()["snapshot_id"] == "9" * 40
    finally:
        conn.close()


def test_corrupt_metric_evidence_fails_closed_without_moving_champion(tmp_path):
    conn, service = _service(tmp_path / "corrupt-evidence.sqlite3")
    service.initialize(campaign_id=CAMPAIGN, source_snapshot_id=SOURCE)
    core_digest = service.authority.core_evidence_digests[RECEIPT]
    conn.execute(
        "UPDATE evaluator_integration_evidence SET evidence_json='not-json' WHERE evidence_digest=?",
        (core_digest,),
    )
    try:
        with pytest.raises(ChampionPromotionError, match="evidence is corrupt"):
            _promote(service)
        assert service.current()["snapshot_id"] == SOURCE
    finally:
        conn.close()
