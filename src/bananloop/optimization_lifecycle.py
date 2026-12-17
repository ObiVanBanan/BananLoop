"""Core-owned Optimization candidate lifecycle orchestration."""
from __future__ import annotations

import hashlib
from contextlib import nullcontext
from typing import Any, Callable

from .graph_store import MutateGraph, TransitionNodePhase, TransitionNodeStatus
from .trusted_evaluator import (
    EvaluatorDeadlineAdmissionClosed, EvaluatorRunReceiptV1, TrustedPublicEvaluatorFailure,
)
from .evaluator_verification import IntegrationVerifierReceiptV1, _safe_failure_detail
from .champion_promotion import ChampionPromotionError, ChampionPromotionService


class OptimizationLifecycleError(RuntimeError):
    """A candidate cannot safely advance through the Optimization lifecycle."""

    def __init__(self, message: str, *, failure_detail: str | None = None,
                 unknown_attempt: dict[str, Any] | None = None):
        super().__init__(message)
        self.failure_detail = failure_detail
        self.unknown_attempt = unknown_attempt


class OptimizationAttemptCoordinator:
    """Run trusted DEV evaluation and project its durable receipt into the graph.

    Scheduling remains owned by the caller. This coordinator accepts only a
    node identity, dispatches the deterministic evaluator jobs through Core,
    and derives the graph transition exclusively from the durable run receipt.
    """

    def __init__(
        self, *, graph: Any, trusted_evaluator: Any,
        integration_verifier: Any | None = None,
    ):
        self.graph = graph
        self.trusted_evaluator = trusted_evaluator
        self.integration_verifier = integration_verifier
        self.queue = trusted_evaluator.queue

    def evaluate_candidate(
        self, *, node_id: str, worker_id: str = "core-evaluator",
        projection_guard: Callable[[], Any] | None = None,
    ) -> EvaluatorRunReceiptV1:
        node = self._node(node_id)
        payload = node["payload"]

        # A committed phase transition is the replay record. Revalidate its
        # immutable receipt and return without dispatching or mutating again.
        transition = payload.get("last_phase_transition", {})
        receipt_ref = next(
            (ref for ref in transition.get("evidence_refs", ())
             if isinstance(ref, str) and ref.startswith("evaluator://receipt/")),
            None,
        )
        if transition.get("guard") == "CANDIDATE_READY" and receipt_ref:
            return self._require_receipt(receipt_ref.removeprefix("evaluator://receipt/"), payload)

        if node["phase"] != "OPTIMIZATION" or node["status"] != "READY":
            raise OptimizationLifecycleError(
                "candidate evaluation requires a READY OPTIMIZATION node"
            )
        candidate_snapshot_id = payload.get("candidate_snapshot_id")
        source_snapshot_id = payload.get("source_snapshot_id")
        if not isinstance(candidate_snapshot_id, str) or not isinstance(source_snapshot_id, str):
            raise OptimizationLifecycleError(
                "candidate evaluation requires pinned source and candidate snapshots"
            )

        job_ids = self.trusted_evaluator.enqueue_repeatability(
            candidate_snapshot_id=candidate_snapshot_id, tier="dev",
        )
        for job_id in job_ids:
            job = self.queue.get_job(job_id)
            if job.get("state") == "READY":
                try:
                    self.trusted_evaluator.run_one(job_id, worker_id=worker_id)
                except EvaluatorDeadlineAdmissionClosed as exc:
                    for sibling_id in job_ids:
                        state = self.queue.get_job(sibling_id).get("state")
                        if sibling_id != job_id and state == "READY":
                            self.queue.cancel(sibling_id, reason="DEV deadline admission closed")
                            state = self.queue.get_job(sibling_id).get("state")
                        allowed = {"CANCELLED"} if sibling_id == job_id else {"CANCELLED", "COMPLETED"}
                        if state not in allowed:
                            raise OptimizationLifecycleError(
                                "DEV deadline admission closed with unsettled evaluator work",
                            ) from exc
                    raise
                except Exception as exc:
                    unknown_attempt = self._verified_unknown_timeout(
                        job_id=job_id, candidate_node_id=node_id,
                        candidate_snapshot_id=candidate_snapshot_id,
                        error=exc,
                    )
                    if unknown_attempt is not None:
                        related_jobs = []
                        for sibling_id in job_ids:
                            if sibling_id == job_id:
                                continue
                            sibling = self.queue.get_job(sibling_id)
                            if sibling.get("state") == "READY":
                                self.queue.cancel(
                                    sibling_id,
                                    reason="repeatability sibling stopped after prior evaluator UNKNOWN",
                                )
                                sibling = self.queue.get_job(sibling_id)
                            if sibling.get("state") not in {"COMPLETED", "CANCELLED"}:
                                raise OptimizationLifecycleError(
                                    f"repeatability sibling {sibling_id!r} is {sibling.get('state')!r}; "
                                    "UNKNOWN candidate cannot safely continue",
                                ) from exc
                            sibling_row = self.queue.conn.execute(
                                "SELECT * FROM worker_jobs WHERE job_id=?", (sibling_id,),
                            ).fetchone()
                            sibling_reservations = self.queue._reservation_rows(sibling_row)
                            for reservation in sibling_reservations:
                                ledger_row = self.queue.conn.execute(
                                    "SELECT * FROM budget_reservations WHERE reservation_id=?",
                                    (reservation["reservation_id"],),
                                ).fetchone()
                                if ledger_row is not None:
                                    reservation.update(dict(ledger_row))
                            related_jobs.append({
                                "job": {key: sibling.get(key) for key in (
                                    "job_id", "campaign_id", "action_id", "state", "fence",
                                    "request_hash", "request", "resource", "upper_bound",
                                )},
                                "events": self.queue.events(sibling_id),
                                "reservations": sibling_reservations,
                            })
                        unknown_attempt["related_jobs"] = related_jobs
                        raise OptimizationLifecycleError(
                            "public evaluator timed out after dispatch; candidate outcome remains UNKNOWN",
                            failure_detail="PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH",
                            unknown_attempt=unknown_attempt,
                        ) from exc
                    raise
            elif job.get("state") != "COMPLETED":
                # DISPATCHED/UNKNOWN can represent already-spent work. Do not
                # silently dispatch again or treat an uncertain run as a pass.
                raise OptimizationLifecycleError(
                    f"evaluator job {job_id!r} is {job.get('state')!r}; outcome is indeterminate"
                )

        receipt = self.trusted_evaluator.finalize_repeatability(job_ids)
        if (receipt.tier != "dev"
                or receipt.source_snapshot_id != source_snapshot_id
                or receipt.candidate_snapshot_id != candidate_snapshot_id):
            raise OptimizationLifecycleError(
                "durable evaluator receipt is stale against the scheduled candidate"
            )
        receipt_ref = f"evaluator://receipt/{receipt.receipt_digest}"
        key_suffix = hashlib.sha256(
            f"{node_id}\0{receipt.receipt_digest}".encode("utf-8")
        ).hexdigest()
        graph_revision = self.graph.graph_revision()
        with (projection_guard() if projection_guard is not None else nullcontext()):
            self.graph.mutate(MutateGraph(
                command_id=f"rpdi11-candidate-ready-{key_suffix}",
                idempotency_key=f"rpdi11-candidate-ready-{key_suffix}",
                expected_graph_revision=graph_revision,
                changes=(
                    TransitionNodeStatus(
                        type="TransitionNodeStatus", node_id=node_id,
                        expected_node_revision=int(node["revision"]),
                        expected_status="READY", to_status="COMPLETED",
                        guard="VERIFIED_COMPLETION", actor="CORE",
                        evidence_refs=(receipt_ref,),
                    ),
                    TransitionNodePhase(
                        type="TransitionNodePhase", node_id=node_id,
                        expected_node_revision=int(node["revision"]) + 1,
                        from_phase="OPTIMIZATION", to_phase="VERIFICATION",
                        guard="CANDIDATE_READY", actor="CORE",
                        evidence_refs=(receipt_ref,),
                    ),
                ),
                evidence_refs=(receipt_ref,),
            ))
        return receipt

    def _verified_unknown_timeout(self, *, job_id: str, candidate_node_id: str,
                                  candidate_snapshot_id: str,
                                  error: BaseException) -> dict[str, Any] | None:
        seen: set[int] = set()
        current: BaseException | None = error
        cleanup_receipt = None
        typed_timeout = False
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if (isinstance(current, TrustedPublicEvaluatorFailure)
                    and current.failure_detail == "PUBLIC_DEV_CANDIDATE_TIMEOUT"):
                typed_timeout = True
                cleanup_receipt = current.cleanup_receipt
            current = current.__cause__ or current.__context__
        if not typed_timeout or not isinstance(cleanup_receipt, dict):
            return None
        if (cleanup_receipt.get("status") != "VERIFIED_STOPPED"
                or cleanup_receipt.get("container_absent") is not True
                or cleanup_receipt.get("evaluator_process_group_absent") is not True
                or cleanup_receipt.get("candidate_mount_readonly") is not True):
            return None
        job = self.queue.get_job(job_id)
        if (job.get("state") != "UNKNOWN"
                or job.get("campaign_id") != self.graph.campaign_id
                or job.get("resource") != "evaluator_calls"
                or job.get("request", {}).get("candidate_snapshot_id") != candidate_snapshot_id
                or self.queue.conn.execute(
                    "SELECT 1 FROM worker_results WHERE job_id=?", (job_id,),
                ).fetchone() is not None):
            return None
        events = self.queue.events(job_id)
        fence = int(job["fence"])
        dispatched = any(event["event_type"] == "JOB_DISPATCHED"
                         and int(event["fence"]) == fence for event in events)
        unknown = [event for event in events if event["event_type"] == "JOB_UNKNOWN"
                   and int(event["fence"]) == fence]
        if not dispatched or not unknown or "PUBLIC_DEV_CANDIDATE_TIMEOUT_AFTER_DISPATCH" not in \
                unknown[-1]["payload"].get("reason", ""):
            return None
        return {
            "campaign_id": self.graph.campaign_id, "job_id": job_id,
            "fence": fence, "candidate_node_id": candidate_node_id,
            "candidate_snapshot_id": candidate_snapshot_id,
            "events": events, "cleanup_receipt": cleanup_receipt,
        }

    def verify_candidate(
        self, *, node_id: str, baseline_run_receipt_digest: str,
        executor: Any, worker_id: str,
        projection_guard: Callable[[], Any] | None = None,
    ) -> IntegrationVerifierReceiptV1:
        node = self._node(node_id)
        payload = node["payload"]
        transition = payload.get("last_phase_transition", {})
        decision = {
            "VERIFIED_RESULT": "PASS",
            "REGRESSION_FAILED": "FAIL",
        }.get(transition.get("guard"))
        integration_ref = next(
            (ref for ref in transition.get("evidence_refs", ())
             if isinstance(ref, str) and ref.startswith("integration://receipt/")),
            None,
        )
        if decision is not None and integration_ref:
            return self._require_integration_receipt(
                integration_ref.removeprefix("integration://receipt/"),
                decision=decision, payload=payload,
            )
        if self.integration_verifier is None:
            raise OptimizationLifecycleError("integration verifier is not configured")
        if node["phase"] != "VERIFICATION" or node["status"] != "READY":
            raise OptimizationLifecycleError(
                "integration verification requires a READY VERIFICATION node"
            )
        if transition.get("guard") != "CANDIDATE_READY":
            raise OptimizationLifecycleError(
                "VERIFICATION node is missing its candidate-ready evaluator receipt"
            )
        evaluator_ref = next(
            (ref for ref in transition.get("evidence_refs", ())
             if isinstance(ref, str) and ref.startswith("evaluator://receipt/")),
            None,
        )
        if evaluator_ref is None:
            raise OptimizationLifecycleError(
                "VERIFICATION node has no durable evaluator receipt reference"
            )
        candidate_snapshot_id = payload.get("candidate_snapshot_id")
        source_snapshot_id = payload.get("source_snapshot_id")
        if not isinstance(candidate_snapshot_id, str) or not isinstance(source_snapshot_id, str):
            raise OptimizationLifecycleError(
                "integration verification requires pinned source and candidate snapshots"
            )

        spec = self.graph.campaign_spec()
        integration_tier = getattr(spec, "benchmark_integration_tier", None) or "validation"
        baseline_receipt = self._require_receipt(
            baseline_run_receipt_digest, payload, tier=integration_tier,
            candidate_snapshot_id=source_snapshot_id,
        )
        candidate_validation = self._run_repeatability(
            candidate_snapshot_id=candidate_snapshot_id, tier=integration_tier,
            worker_id=worker_id,
        )
        candidate_validation = self._require_receipt(
            candidate_validation.receipt_digest, payload, tier=integration_tier,
            candidate_snapshot_id=candidate_snapshot_id,
        )
        try:
            job, _evidence = self.integration_verifier.enqueue_integration(
                baseline_run_receipt_digest=baseline_receipt.receipt_digest,
                candidate_run_receipt_digest=candidate_validation.receipt_digest,
            )
            verifier_job_id = job["job_id"]
            queue = self.integration_verifier.queue
            queued = queue.get_job(verifier_job_id)
            if queued.get("state") == "READY":
                receipt = self.integration_verifier.run_integration_one(
                    verifier_job_id=verifier_job_id, worker_id=worker_id,
                    executor=executor,
                )
            elif queued.get("state") == "COMPLETED":
                # Recover from a crash after queue settlement but before graph
                # projection by rebuilding the immutable receipt from the
                # durable completed result.
                receipt = self.integration_verifier.authority.record_completed_integration_job(
                    queue, verifier_job_id,
                )
            else:
                raise OptimizationLifecycleError(
                    f"integration job {verifier_job_id!r} is {queued.get('state')!r}; "
                    "outcome is indeterminate"
                )
        except OptimizationLifecycleError:
            raise
        except Exception as exc:
            raise OptimizationLifecycleError(
                "integration verifier dispatch or durable receipt recovery failed",
                failure_detail=_safe_failure_detail(exc),
            ) from exc

        if (receipt.source_snapshot_id != source_snapshot_id
                or receipt.candidate_snapshot_id != candidate_snapshot_id
                or receipt.decision not in {"PASS", "FAIL"}):
            raise OptimizationLifecycleError(
                "integration receipt is stale against the scheduled candidate"
            )
        receipt_ref = f"integration://receipt/{receipt.receipt_digest}"
        passed = receipt.decision == "PASS"
        phase_change = TransitionNodePhase(
            type="TransitionNodePhase", node_id=node_id,
            expected_node_revision=int(node["revision"]) + 1,
            from_phase="VERIFICATION",
            to_phase="CONSOLIDATION" if passed else "OPTIMIZATION",
            guard="VERIFIED_RESULT" if passed else "REGRESSION_FAILED",
            actor="VERIFIER", evidence_refs=(receipt_ref,),
        )
        key_suffix = hashlib.sha256(
            f"{node_id}\0{receipt.receipt_digest}".encode("utf-8")
        ).hexdigest()
        with (projection_guard() if projection_guard is not None else nullcontext()):
            self.graph.mutate(MutateGraph(
                command_id=f"rpdi11-integration-decision-{key_suffix}",
                idempotency_key=f"rpdi11-integration-decision-{key_suffix}",
                expected_graph_revision=self.graph.graph_revision(),
                changes=(
                    TransitionNodeStatus(
                        type="TransitionNodeStatus", node_id=node_id,
                        expected_node_revision=int(node["revision"]),
                        expected_status="READY", to_status="COMPLETED",
                        guard="VERIFIED_COMPLETION", actor="CORE",
                        evidence_refs=(receipt_ref,),
                    ),
                    phase_change,
                ),
                evidence_refs=(receipt_ref,),
            ))
        return receipt

    def _promotion_context(self, node_id: str):
        """Resolve one completed verification node and its exact trusted PASS receipt."""
        node = self._node(node_id)
        payload = node["payload"]
        transition = payload.get("last_phase_transition", {})
        if (node["phase"] != "CONSOLIDATION" or node["status"] != "COMPLETED"
                or transition.get("guard") != "VERIFIED_RESULT"):
            raise OptimizationLifecycleError(
                "champion promotion requires a COMPLETED CONSOLIDATION node with VERIFIED_RESULT"
            )
        integration_ref = next(
            (ref for ref in transition.get("evidence_refs", ())
             if isinstance(ref, str) and ref.startswith("integration://receipt/")),
            None,
        )
        if integration_ref is None:
            raise OptimizationLifecycleError("champion operation requires the exact PASS integration receipt")
        receipt = self._require_integration_receipt(
            integration_ref.removeprefix("integration://receipt/"),
            decision="PASS", payload=payload,
        )
        spec = self.graph.campaign_spec()
        campaign_id = self.graph.campaign_id
        if campaign_id is None or spec.evaluation.approval_digest is None:
            raise OptimizationLifecycleError("champion operation has no immutable campaign/evaluator binding")
        return receipt, spec, campaign_id

    def anchor_candidate_baseline(
        self, *, node_id: str, expected_champion_snapshot_id: str,
        expected_champion_revision: int,
    ) -> dict[str, Any]:
        """Persist the source score before attempting the generation-guarded promotion."""
        receipt, _spec, campaign_id = self._promotion_context(node_id)
        service = ChampionPromotionService(self.graph.conn, self.graph.evaluator_protocols)
        try:
            return service.anchor_baseline(
                campaign_id=campaign_id,
                expected_snapshot_id=expected_champion_snapshot_id,
                expected_revision=expected_champion_revision,
                candidate_snapshot_id=receipt.candidate_snapshot_id,
                integration_receipt_digest=receipt.receipt_digest,
                spec_hash=receipt.spec_hash, source_snapshot_id=receipt.source_snapshot_id,
                approval_digest=receipt.approval_digest, protocol_digest=receipt.protocol_digest,
            )
        except ChampionPromotionError as exc:
            raise OptimizationLifecycleError(str(exc)) from exc

    def promote_candidate(
        self, *, node_id: str, expected_champion_snapshot_id: str,
        expected_champion_revision: int,
    ) -> dict[str, Any]:
        """Promote an integrated candidate in a separate Core-owned champion CAS."""
        receipt, _spec, campaign_id = self._promotion_context(node_id)
        service = ChampionPromotionService(self.graph.conn, self.graph.evaluator_protocols)
        try:
            return service.promote(
                campaign_id=campaign_id,
                expected_snapshot_id=expected_champion_snapshot_id,
                expected_revision=expected_champion_revision,
                candidate_snapshot_id=receipt.candidate_snapshot_id,
                integration_receipt_digest=receipt.receipt_digest,
                spec_hash=receipt.spec_hash, source_snapshot_id=receipt.source_snapshot_id,
                approval_digest=receipt.approval_digest, protocol_digest=receipt.protocol_digest,
            )
        except ChampionPromotionError as exc:
            raise OptimizationLifecycleError(str(exc)) from exc

    def _require_integration_receipt(
        self, receipt_digest: str, *, decision: str, payload: dict[str, Any],
    ) -> IntegrationVerifierReceiptV1:
        spec = self.graph.campaign_spec()
        campaign_id = self.graph.campaign_id
        if campaign_id is None:
            raise OptimizationLifecycleError("graph has no immutable campaign identity")
        try:
            return self.graph.evaluator_protocols.require_integration_decision(
                receipt_digest, decision=decision, campaign_id=campaign_id,
                approval_digest=spec.evaluation.approval_digest,
                spec_hash=spec.approved_hash(),
                source_snapshot_id=payload["source_snapshot_id"],
                protocol_digest=spec.evaluation.content_sha256,
                candidate_snapshot_id=payload["candidate_snapshot_id"],
            )
        except Exception as exc:
            raise OptimizationLifecycleError(
                "integration graph transition has no valid durable verifier receipt"
            ) from exc

    def _run_repeatability(
        self, *, candidate_snapshot_id: str, tier: str, worker_id: str,
    ) -> EvaluatorRunReceiptV1:
        job_ids = self.trusted_evaluator.enqueue_repeatability(
            candidate_snapshot_id=candidate_snapshot_id, tier=tier,
        )
        for job_id in job_ids:
            job = self.queue.get_job(job_id)
            if job.get("state") == "READY":
                self.trusted_evaluator.run_one(job_id, worker_id=worker_id)
            elif job.get("state") != "COMPLETED":
                raise OptimizationLifecycleError(
                    f"evaluator job {job_id!r} is {job.get('state')!r}; outcome is indeterminate"
                )
        return self.trusted_evaluator.finalize_repeatability(job_ids)

    def _node(self, node_id: str) -> dict[str, Any]:
        snapshot = self.graph.scheduling_snapshot()
        for node in snapshot["nodes"]:
            if node["node_id"] == node_id:
                return node
        raise OptimizationLifecycleError(f"Optimization node {node_id!r} does not exist")

    def _require_receipt(
        self, receipt_digest: str, payload: dict[str, Any], *,
        tier: str = "dev", candidate_snapshot_id: str | None = None,
    ) -> EvaluatorRunReceiptV1:
        spec = self.graph.campaign_spec()
        campaign_id = self.graph.campaign_id
        if campaign_id is None:
            raise OptimizationLifecycleError("graph has no immutable campaign identity")
        try:
            receipt = self.graph.evaluator_protocols.require_run_receipt(
                receipt_digest,
                campaign_id=campaign_id,
                spec_hash=spec.approved_hash(),
                approval_digest=spec.evaluation.approval_digest,
                protocol_digest=spec.evaluation.content_sha256,
                candidate_snapshot_id=candidate_snapshot_id or payload["candidate_snapshot_id"],
            )
            if (receipt.protocol_id != spec.evaluation.protocol_id
                    or receipt.protocol_version != spec.evaluation.version
                    or receipt.source_snapshot_id != payload["source_snapshot_id"]
                    or receipt.candidate_snapshot_id != (candidate_snapshot_id or payload["candidate_snapshot_id"])
                    or receipt.tier != tier):
                raise OptimizationLifecycleError(
                    "candidate-ready receipt must match the pinned protocol, source snapshot, and DEV tier"
                )
            return receipt
        except Exception as exc:
            raise OptimizationLifecycleError(
                "candidate-ready graph transition has no valid durable evaluator receipt"
            ) from exc
