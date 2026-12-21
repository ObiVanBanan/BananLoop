"""Durable research branches over the existing graph and evidence ledger.

Branching never approves candidates or promotes role-authored findings to facts.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path, PurePosixPath
from typing import Any

from .graph_store import GraphRepository
from .research_ledger import ResearchLedger, ResearchLedgerError
from .worker_queue import DurableWorkerQueue


class ResearchTreeError(ValueError):
    """The tree or its evidence lacks valid durable provenance."""


class InsufficientResearchBranches(ResearchTreeError):
    """A valid portfolio cannot produce the pinned number of distinct branches."""


class ResearchTree:
    def __init__(self, *, graph: GraphRepository, queue: DurableWorkerQueue,
                 campaign_id: str, state_root: str | Path):
        if graph.campaign_id != campaign_id:
            raise ResearchTreeError("graph campaign identity does not match")
        self.graph, self.queue = graph, queue
        self.campaign_id, self.state_root = campaign_id, Path(state_root)

    def policy(self, *, breadth: int | None = None, max_depth: int | None = None) -> tuple[int, int] | None:
        """Pin one immutable opt-in branching policy for the lifetime of a campaign."""
        conn = self.graph.conn
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_tree_policy'").fetchone()
        row = conn.execute("SELECT breadth,max_depth FROM research_tree_policy WHERE id=1").fetchone() if exists else None
        if breadth is None and max_depth is None:
            return (int(row[0]), int(row[1])) if row else None
        if (isinstance(breadth, bool) or not isinstance(breadth, int) or not 2 <= breadth <= 4
                or isinstance(max_depth, bool) or not isinstance(max_depth, int) or not 1 <= max_depth <= 20):
            raise ResearchTreeError("tree policy requires breadth 2-4 and depth 1-20")
        if row:
            if tuple(row) != (breadth, max_depth):
                raise ResearchTreeError("tree policy is already pinned")
            return breadth, max_depth
        nodes, _ = self._nodes()
        if any(node["payload"].get("parent_node_id") and
               "portfolio_candidate_id" not in node["payload"] for node in nodes.values()):
            raise ResearchTreeError("cannot enable branching after a sequential follow-up")
        conn.execute("SAVEPOINT research_tree_policy_pin")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS research_tree_policy ("
                         "id INTEGER PRIMARY KEY CHECK(id=1), breadth INTEGER NOT NULL, max_depth INTEGER NOT NULL)")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_tree_policy_no_update "
                         "BEFORE UPDATE ON research_tree_policy BEGIN SELECT RAISE(ABORT,'tree policy is immutable'); END")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_tree_policy_no_delete "
                         "BEFORE DELETE ON research_tree_policy BEGIN SELECT RAISE(ABORT,'tree policy is immutable'); END")
            conn.execute("INSERT OR IGNORE INTO research_tree_policy VALUES(1,?,?)", (breadth, max_depth))
            pinned = conn.execute("SELECT breadth,max_depth FROM research_tree_policy WHERE id=1").fetchone()
            if tuple(pinned) != (breadth, max_depth):
                raise ResearchTreeError("tree policy is already pinned")
            conn.execute("RELEASE SAVEPOINT research_tree_policy_pin")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT research_tree_policy_pin")
            conn.execute("RELEASE SAVEPOINT research_tree_policy_pin")
            raise
        return breadth, max_depth

    def fork_selected_portfolio(self, parent_id: str, *, breadth: int, max_depth: int) -> tuple[str, ...]:
        nodes, _ = self._nodes()
        parent = nodes.get(parent_id)
        if parent is None:
            raise ResearchTreeError("parent does not exist")
        job, result = self._completed(parent)
        portfolio = self._portfolio(result, job["job_id"])
        already_executed = self._executed_experiment_id(result, job["job_id"])
        candidates = portfolio["candidates"]
        selected = portfolio.get("selected_hypothesis_id")
        ordered = sorted(candidates, key=lambda item: (item.get("id") != selected, item.get("id", "")))
        chosen: list[str] = []
        tasks: set[str] = set()
        for item in ordered:
            task = item.get("next_experiment")
            candidate_id = item.get("id")
            if not isinstance(task, str) or not isinstance(candidate_id, str):
                raise ResearchTreeError("portfolio candidate has invalid identity or experiment")
            if already_executed is not None and (not item.get("experiment_id")
                                                  or item["experiment_id"] == already_executed):
                continue
            normalized = " ".join(task.casefold().split())
            if normalized and normalized not in tasks:
                chosen.append(candidate_id)
                tasks.add(normalized)
            if len(chosen) == breadth:
                break
        if len(chosen) != breadth:
            raise InsufficientResearchBranches("portfolio does not contain enough distinct branches")
        return self.fork(parent_id, candidate_ids=tuple(chosen), max_depth=max_depth)

    def record_branch_stop(self, parent_id: str, *, reason: str) -> dict[str, Any]:
        """Record that this branch cannot expand, without stopping its siblings."""
        if reason not in {"INSUFFICIENT_DISTINCT_PORTFOLIO", "MAX_DEPTH"}:
            raise ResearchTreeError("invalid branch stop reason")
        nodes, _ = self._nodes()
        parent = nodes.get(parent_id)
        if parent is None:
            raise ResearchTreeError("parent does not exist")
        job, result = self._completed(parent)
        projection = self._projection(job)
        if not any(item.source_job_id == job["job_id"] for item in projection.evidence):
            raise ResearchTreeError("parent completion has no verified source record")
        self._portfolio(result, job["job_id"])
        body = {"parent_id": parent_id, "job_id": job["job_id"],
                "portfolio_sha256": matches_digest(result),
                "reason": reason}
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"))
        conn = self.graph.conn
        conn.execute("SAVEPOINT research_branch_stop")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS research_branch_stops ("
                         "parent_id TEXT PRIMARY KEY, stop_json TEXT NOT NULL)")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_branch_stops_no_update "
                         "BEFORE UPDATE ON research_branch_stops BEGIN SELECT RAISE(ABORT,'branch stop is immutable'); END")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_branch_stops_no_delete "
                         "BEFORE DELETE ON research_branch_stops BEGIN SELECT RAISE(ABORT,'branch stop is immutable'); END")
            conn.execute("INSERT OR IGNORE INTO research_branch_stops VALUES (?,?)", (parent_id, encoded))
            saved = conn.execute("SELECT stop_json FROM research_branch_stops WHERE parent_id=?", (parent_id,)).fetchone()
            if saved is None or saved[0] != encoded:
                raise ResearchTreeError("branch stop conflicts with durable history")
            conn.execute("RELEASE SAVEPOINT research_branch_stop")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT research_branch_stop")
            conn.execute("RELEASE SAVEPOINT research_branch_stop")
            raise
        return body

    def _nodes(self) -> tuple[dict[str, dict[str, Any]], set[tuple[str, str, str]]]:
        snapshot = self.graph.scheduling_snapshot()
        return ({node["node_id"]: node for node in snapshot["nodes"]},
                {(edge["source_id"], edge["target_id"], edge["type"]) for edge in snapshot["edges"]})

    def _completed(self, node: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        completion = node["payload"].get("completion_evidence")
        if node["status"] != "COMPLETED" or not isinstance(completion, dict):
            raise ResearchTreeError("parent or child has no durable completion")
        job_id = completion.get("job_id")
        if not isinstance(job_id, str):
            raise ResearchTreeError("completion has no worker job")
        job = self.queue.get_job(job_id)
        result = self.queue.get_result(job_id)
        if job.get("campaign_id") != self.campaign_id or job.get("state") != "COMPLETED":
            raise ResearchTreeError("completion job is not in this campaign")
        if not isinstance(result, dict) or not isinstance(result.get("result"), dict):
            raise ResearchTreeError("worker result is missing")
        if result["result"].get("node_id") != node["node_id"]:
            raise ResearchTreeError("worker result belongs to another node")
        return job, result

    def _portfolio(self, result: dict[str, Any], job_id: str) -> dict[str, Any]:
        matches = [item for item in result["result"].get("artifacts", ())
                   if item.get("path") == "research/hypothesis-portfolio.json"]
        if len(matches) != 1:
            raise ResearchTreeError("completed job has no unique hypothesis portfolio")
        digest = matches[0].get("sha256")
        if not isinstance(digest, str) or len(digest) != 64:
            raise ResearchTreeError("invalid portfolio digest")
        raw = self._artifact_bytes(result, job_id, matches[0])
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ResearchTreeError("invalid portfolio artifact") from exc
        if not isinstance(value, dict) or not isinstance(value.get("candidates"), list):
            raise ResearchTreeError("invalid portfolio contents")
        return value

    def _artifact_bytes(self, result: dict[str, Any], job_id: str, artifact: dict[str, Any]) -> bytes:
        name, digest = artifact.get("path"), artifact.get("sha256")
        if not isinstance(name, str) or not isinstance(digest, str):
            raise ResearchTreeError("artifact identity is invalid")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in name.split("/")):
            raise ResearchTreeError("artifact path is invalid")
        target = self.state_root / "rpdi05" / "artifacts" / f"{job_id}-f{result['fence']}"
        for part in path.parts:
            target = target / part
        if any(part.is_symlink() for part in (target, *target.parents)) or not target.is_file():
            raise ResearchTreeError("artifact is missing or symlinked")
        if target.stat().st_size > 25_000_000:
            raise ResearchTreeError("artifact exceeds the size limit")
        raw = target.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ResearchTreeError("artifact digest mismatch")
        return raw

    def _executed_experiment_id(self, result: dict[str, Any], job_id: str) -> str | None:
        matches = [item for item in result["result"].get("artifacts", ())
                   if item.get("path") == "research/executed-experiment.json"]
        if not matches:
            return None
        if len(matches) != 1:
            raise ResearchTreeError("completed job has ambiguous experiment records")
        try:
            data = json.loads(self._artifact_bytes(result, job_id, matches[0]))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ResearchTreeError("invalid executed experiment record") from exc
        if not isinstance(data, dict) or not isinstance(data.get("experiment_id"), str):
            raise ResearchTreeError("executed experiment has no identity")
        return data["experiment_id"]

    def fork(self, parent_id: str, *, candidate_ids: tuple[str, ...], max_depth: int = 4) -> tuple[str, ...]:
        """Fork a completed portfolio into bounded, scheduler-visible children."""
        if (not isinstance(candidate_ids, tuple) or not 1 <= len(candidate_ids) <= 4
                or any(not isinstance(item, str) or not item for item in candidate_ids)
                or len(set(candidate_ids)) != len(candidate_ids)
                or isinstance(max_depth, bool) or not isinstance(max_depth, int)
                or not 1 <= max_depth <= 20):
            raise ResearchTreeError("invalid branch breadth or depth")
        policy = self.policy()
        if policy is not None:
            max_depth = min(max_depth, policy[1])
        nodes, edges = self._nodes()
        parent = nodes.get(parent_id)
        if parent is None:
            raise ResearchTreeError("parent does not exist")
        if any(node["payload"].get("parent_node_id") == parent_id
               and "portfolio_candidate_id" not in node["payload"] for node in nodes.values()):
            raise ResearchTreeError("parent already has a sequential follow-up")
        job, result = self._completed(parent)
        projection = self._projection(job)
        if not any(item.source_job_id == job["job_id"] for item in projection.evidence):
            raise ResearchTreeError("parent completion has no verified source record")
        portfolio = self._portfolio(result, job["job_id"])
        already_executed = self._executed_experiment_id(result, job["job_id"])
        candidates = portfolio["candidates"]
        by_id = {item.get("id"): item for item in candidates if isinstance(item, dict)}
        if len(by_id) != len(candidates) or any(candidate_id not in by_id for candidate_id in candidate_ids):
            raise ResearchTreeError("branch candidates must identify unique portfolio entries")
        existing_ids = {node["payload"]["portfolio_candidate_id"] for node in nodes.values()
                        if node["payload"].get("parent_node_id") == parent_id
                        and "portfolio_candidate_id" in node["payload"]}
        if len(existing_ids | set(candidate_ids)) > (policy[0] if policy else 4):
            raise ResearchTreeError("tree breadth limit reached")
        if policy is not None and len(existing_ids | set(candidate_ids)) != policy[0]:
            raise ResearchTreeError("fork must satisfy the pinned tree breadth")
        branch_tasks = [by_id[item].get("next_experiment") for item in existing_ids | set(candidate_ids)
                        if item in by_id]
        if (len(branch_tasks) != len(existing_ids | set(candidate_ids))
                or any(not isinstance(item, str) or not item.strip() for item in branch_tasks)
                or len({" ".join(item.casefold().split()) for item in branch_tasks}) != len(branch_tasks)):
            raise ResearchTreeError("branches must name distinct portfolio experiments")
        stops_table = self.graph.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_branch_stops'"
        ).fetchone()
        if stops_table and self.graph.conn.execute(
            "SELECT 1 FROM research_branch_stops WHERE parent_id=?", (parent_id,),
        ).fetchone():
            raise ResearchTreeError("branch has a durable stop")
        depth = int(parent["payload"].get("tree_depth", 0)) + 1
        if depth > max_depth:
            raise ResearchTreeError("tree depth limit reached")
        children = []
        changes = []
        for candidate_id in candidate_ids:
            candidate = by_id[candidate_id]
            task = candidate.get("next_experiment")
            if not isinstance(task, str) or not task.strip():
                raise ResearchTreeError("portfolio candidate has no experiment")
            experiment_id = candidate.get("experiment_id")
            if already_executed is not None and (not isinstance(experiment_id, str)
                                                  or experiment_id == already_executed):
                raise ResearchTreeError("branch experiment must be distinct from the completed experiment")
            child_id = "idea-" + hashlib.sha256((parent_id + "\0" + job["job_id"] + "\0" + candidate_id).encode()).hexdigest()[:32]
            children.append(child_id)
            if child_id in nodes:
                existing = nodes[child_id]["payload"]
                if (existing.get("parent_node_id") != parent_id or existing.get("portfolio_candidate_id") != candidate_id
                        or existing.get("hypothesis") != task
                        or existing.get("portfolio_sha256") != matches_digest(result)
                        or existing.get("registered_experiment_id") != experiment_id
                        or existing.get("tree_depth") != depth
                        or (parent_id, child_id, "REQUIRES") not in edges):
                    raise ResearchTreeError("persisted branch identity or lineage mismatch")
                continue
            changes.extend((
                {"type": "AddNode", "node_id": child_id, "phase": "EXPLORATION", "payload": {
                    "hypothesis": task, "parent_node_id": parent_id,
                    "portfolio_candidate_id": candidate_id, "portfolio_sha256": matches_digest(result),
                    "registered_experiment_id": experiment_id,
                    "tree_depth": depth, "iteration": int(parent["payload"].get("iteration", 0)) + 1,
                    "scheduler": {"priority": int(parent["payload"].get("scheduler", {}).get("priority", 0))},
                }},
                {"type": "AddEdge", "source_id": parent_id, "target_id": child_id, "edge_type": "REQUIRES"},
            ))
        if changes:
            key = "idea-fork-" + hashlib.sha256(json.dumps([parent_id, candidate_ids], separators=(",", ":")).encode()).hexdigest()
            self.graph.mutate({"command_id": key, "idempotency_key": key,
                               "expected_graph_revision": self.graph.graph_revision(), "changes": changes})
        return tuple(children)

    def _projection(self, job: dict[str, Any]):
        request = job["request"]
        try:
            return ResearchLedger(self.graph.conn).project(
                graph=self.graph, queue=self.queue, campaign_ids=(self.campaign_id,),
                source_snapshot_id=request["base_commit"],
                protocol_digest=ResearchLedger.protocol_digest_for_binding(request["role_binding"]),
            )
        except (ResearchLedgerError, KeyError) as exc:
            raise ResearchTreeError("research provenance cannot be verified") from exc

    def research_decision(self, node_id: str) -> dict[str, Any]:
        """Rebuild the original portfolio selection and resolve its evidence."""
        nodes, _ = self._nodes()
        node = nodes.get(node_id)
        if node is None:
            raise ResearchTreeError("research source node does not exist")
        job, result = self._completed(node)
        projection = self._projection(job)
        if not any(item.source_job_id == job["job_id"] for item in projection.evidence):
            raise ResearchTreeError("research source job has no verified ledger provenance")
        portfolio = self._portfolio(result, job["job_id"])
        evidence_by_id = {item.evidence_id: item for item in projection.evidence}

        def verify_artifact(ref: str, source_job_id: str) -> str:
            source = self.queue.get_result(source_job_id)
            matches = [artifact for artifact in source["result"].get("artifacts", ())
                       if "artifact://sha256/" + str(artifact.get("sha256")) == ref]
            if len(matches) != 1:
                raise ResearchTreeError("portfolio evidence artifact is missing or ambiguous")
            self._artifact_bytes(source, source_job_id, matches[0])
            return ref

        alternatives = []
        seen = set()
        for item in portfolio["candidates"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] in seen:
                raise ResearchTreeError("portfolio alternatives are malformed")
            seen.add(item["id"])
            refs = item.get("evidence_refs", ())
            if not isinstance(refs, (list, tuple)):
                raise ResearchTreeError("portfolio evidence references are malformed")
            resolved = set()
            for ref in refs:
                if not isinstance(ref, str):
                    raise ResearchTreeError("portfolio evidence reference is invalid")
                if ref in evidence_by_id:
                    evidence = evidence_by_id[ref]
                    resolved.update(verify_artifact(artifact, evidence.source_job_id)
                                    for artifact in evidence.evidence_refs)
                elif ref.startswith("artifact://sha256/"):
                    owners = [item.source_job_id for item in projection.evidence if ref in item.evidence_refs]
                    if not owners:
                        raise ResearchTreeError("portfolio artifact is absent from research evidence")
                    resolved.add(verify_artifact(ref, owners[0]))
                else:
                    raise ResearchTreeError("portfolio evidence reference does not resolve")
            alternatives.append({**item, "resolved_evidence_refs": sorted(resolved)})
        selection = portfolio.get("core_selection")
        if (not isinstance(selection, dict) or selection.get("selected_hypothesis_id") not in seen
                or not isinstance(selection.get("method"), str) or not isinstance(selection.get("reason"), str)):
            raise ResearchTreeError("portfolio selection is incomplete")
        return {"status": "AVAILABLE", "portfolio_sha256": matches_digest(result),
                "selected_hypothesis_id": selection["selected_hypothesis_id"],
                "researcher_preferred_hypothesis_id": portfolio.get("researcher_preferred_hypothesis_id"),
                "selection_method": selection["method"], "selection_reason": selection["reason"],
                "selection_scores": selection.get("scores", {}), "alternatives": alternatives}

    def _verified_evaluation(self, node_id: str, child_id: str, receipt_digest: str) -> dict[str, Any]:
        """Revalidate cross-campaign evaluator provenance without exposing private scores."""
        from .contracts import OptimizationCampaignSpecV2, RuntimePaths
        from .evaluator_verification import (
            EvaluatorProtocolAuthority, IntegrationCoreEvidenceV1,
            IntegrationVerifierReceiptV1,
        )
        from .registry import CampaignRegistry, assert_safe_campaign_db
        from .trusted_evaluator import TrustedEvaluatorAdapter

        nodes, _ = self._nodes()
        node = nodes.get(node_id)
        if node is None:
            raise ResearchTreeError("research source node does not exist")
        job, result = self._completed(node)
        if not any(item.source_job_id == job["job_id"] for item in self._projection(job).evidence):
            raise ResearchTreeError("research source job has no verified ledger provenance")
        portfolio = self._portfolio(result, job["job_id"])
        repo = Path(self.graph.campaign_spec().source_repo)
        registry = CampaignRegistry(repo, RuntimePaths.for_repo(repo, Path(self.queue.path).parent))
        try:
            child_state, resolved = registry.resolve_readonly(child_id)
            if resolved != child_id:
                raise ResearchTreeError("child campaign identity does not match registry")
            child_db = child_state / "campaign.sqlite3"
            assert_safe_campaign_db(child_db)
            if not child_db.is_file():
                raise ResearchTreeError("child campaign database is missing")
            child = GraphRepository.open(str(child_db))
            try:
                spec = child.campaign_spec()
                task = spec.optimization_task if isinstance(spec, OptimizationCampaignSpecV2) else None
                if (child.campaign_id != child_id or not isinstance(spec, OptimizationCampaignSpecV2)
                        or spec.parent is None or spec.parent.parent_campaign_id != self.campaign_id
                        or spec.parent.parent_spec_hash != self.graph.campaign_spec().approved_hash()
                        or task is None or task.source_campaign_id != self.campaign_id
                        or task.source_node_id != node_id or task.source_job_id != job["job_id"]
                        or task.source_snapshot_id != job["request"]["base_commit"]
                        or task.source_artifact_sha256 != matches_digest(result)
                        or task.hypothesis_id != portfolio.get("core_selection", {}).get("selected_hypothesis_id")):
                    raise ResearchTreeError("child task is not bound to the exact research source")
                selected = next((item for item in portfolio["candidates"]
                                 if item.get("id") == task.hypothesis_id), None)
                if not isinstance(selected, dict) or selected.get("hypothesis") != task.hypothesis:
                    raise ResearchTreeError("child hypothesis differs from its source portfolio")
                authority = EvaluatorProtocolAuthority(child.conn)
                authority.require_frozen_reference(
                    spec.evaluation.protocol_id, spec.evaluation.version,
                    spec.evaluation.content_sha256, spec.evaluation.approval_digest,
                    campaign_id=child_id, spec_hash=spec.approved_hash(),
                )
                row = child.conn.execute(
                    "SELECT receipt_json FROM evaluator_integration_receipts WHERE receipt_digest=?",
                    (receipt_digest,),
                ).fetchone()
                if row is None:
                    raise ResearchTreeError("independent integration receipt is missing")
                receipt = IntegrationVerifierReceiptV1.model_validate_json(row[0])
                authority.require_integration_decision(
                    receipt_digest, decision=receipt.decision, campaign_id=child_id,
                    approval_digest=spec.evaluation.approval_digest, spec_hash=spec.approved_hash(),
                    source_snapshot_id=receipt.source_snapshot_id,
                    protocol_digest=spec.evaluation.content_sha256,
                    candidate_snapshot_id=receipt.candidate_snapshot_id,
                )
                if authority.record_completed_integration_job(self.queue, receipt.verifier_job_id) != receipt:
                    raise ResearchTreeError("independent verifier receipt differs from its durable job")
                evidence_row = child.conn.execute(
                    "SELECT evidence_json FROM evaluator_integration_evidence WHERE evidence_digest=?",
                    (receipt.core_evidence_digest,),
                ).fetchone()
                if evidence_row is None:
                    raise ResearchTreeError("integration evidence is missing")
                evidence = IntegrationCoreEvidenceV1.model_validate_json(evidence_row[0])
                runs = [authority.require_run_receipt(
                    digest, campaign_id=child_id, spec_hash=spec.approved_hash(),
                    approval_digest=spec.evaluation.approval_digest,
                    protocol_digest=spec.evaluation.content_sha256, candidate_snapshot_id=snapshot,
                ) for digest, snapshot in (
                    (evidence.baseline_run_receipt_digest, evidence.source_snapshot_id),
                    (evidence.candidate_run_receipt_digest, evidence.candidate_snapshot_id),
                )]
                if runs[0].tier != runs[1].tier or runs[0].tier not in {"dev", "validation"}:
                    raise ResearchTreeError("evaluation tier cannot feed research memory")
                if runs[0].tier == "dev" and spec.benchmark_integration_tier != "dev":
                    raise ResearchTreeError("DEV integration is not approved by the frozen spec")
                if (runs[0].tier_manifest_sha256 != runs[1].tier_manifest_sha256
                        or runs[0].case_count != runs[1].case_count):
                    raise ResearchTreeError("evaluator comparison scopes differ")
                for run in runs:
                    self._verify_evaluator_run(run)
                evaluator = TrustedEvaluatorAdapter(graph=child, queue=self.queue,
                                                    campaign_id=child_id, state_root=child_state)
                rebuilt = evaluator.create_integration_evidence(
                    baseline_run_receipt_digest=runs[0].receipt_digest,
                    candidate_run_receipt_digest=runs[1].receipt_digest,
                )
                if rebuilt != evidence:
                    raise ResearchTreeError("Core evaluator evidence no longer matches source results")
                expected_guard = "VERIFIED_RESULT" if receipt.decision == "PASS" else "REGRESSION_FAILED"
                ref = "integration://receipt/" + receipt_digest
                matching_nodes = [item for item in child.scheduling_snapshot()["nodes"]
                                  if item["payload"].get("candidate_snapshot_id") == receipt.candidate_snapshot_id
                                  and item["payload"].get("source_snapshot_id") == receipt.source_snapshot_id
                                  and item["payload"].get("last_phase_transition", {}).get("guard") == expected_guard
                                  and ref in item["payload"].get("last_phase_transition", {}).get("evidence_refs", ())]
                if len(matching_nodes) != 1:
                    raise ResearchTreeError("independent receipt is not bound to a committed candidate decision")
                public_metrics = ({"metric_field": evidence.metric_field, "direction": evidence.direction,
                                   "baseline_metric": evidence.baseline_metric,
                                   "candidate_metric": evidence.candidate_metric}
                                  if runs[0].tier == "dev" else {})
                return {"schema": "research-verified-evaluation-v1", "research_campaign_id": self.campaign_id,
                        "research_node_id": node_id, "research_job_id": job["job_id"],
                        "optimization_campaign_id": child_id, "optimization_spec_hash": spec.approved_hash(),
                        "source_snapshot_id": receipt.source_snapshot_id,
                        "protocol_digest": receipt.protocol_digest,
                        "candidate_snapshot_id": receipt.candidate_snapshot_id,
                        "verifier_receipt_digest": receipt_digest,
                        "candidate_receipt_digest": runs[1].receipt_digest,
                        "baseline_receipt_digest": runs[0].receipt_digest,
                        "classification": "PUBLIC_DEV" if runs[0].tier == "dev" else "SEALED_VALIDATION",
                        "decision": receipt.decision, **public_metrics}
            finally:
                child.close()
        except ResearchTreeError:
            raise
        except Exception as exc:
            raise ResearchTreeError("independent evaluator provenance cannot be verified") from exc

    def _verify_evaluator_run(self, receipt: Any) -> None:
        def digest(value: Any) -> str:
            return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                             ensure_ascii=False, allow_nan=False).encode()).hexdigest()

        for proof in receipt.budget_proofs:
            job = self.queue.get_job(proof.job_id)
            durable = self.queue.get_result(proof.job_id)
            result = durable.get("result")
            response = durable.get("response")
            request = job.get("request")
            if not isinstance(result, dict) or not isinstance(response, dict) or not isinstance(request, dict):
                raise ResearchTreeError("evaluator job is missing its durable result")
            scope = {key: request[key] for key in (
                "campaign_id", "spec_hash", "approval_digest", "protocol_id", "protocol_version",
                "protocol_digest", "source_snapshot_id", "candidate_snapshot_id", "tier",
                "repeatability_runs", "resource_bounds",
            )}
            expected = digest({"job_id": proof.job_id, "request_hash": job["request_hash"],
                               "fence": proof.fence, "output_digest": durable["output_digest"],
                               "actual_usage": response.get("actual_usage")})
            if (job.get("state") != "COMPLETED" or job.get("campaign_id") != receipt.campaign_id
                    or job.get("fence") != proof.fence or durable.get("fence") != proof.fence
                    or digest(result) != durable.get("output_digest") or result.get("scope_digest") != digest(scope)
                    or result.get("result_digest") != receipt.result_digest
                    or request.get("candidate_snapshot_id") != receipt.candidate_snapshot_id
                    or request.get("tier") != receipt.tier or request.get("spec_hash") != receipt.spec_hash
                    or response.get("actual_usage") != proof.actual_usage
                    or response.get("actual_amount") != proof.actual_amount
                    or response.get("receipt_digest") != proof.receipt_digest
                    or durable.get("receipt_digest") != proof.receipt_digest or expected != proof.receipt_digest):
                raise ResearchTreeError("evaluator run settlement does not match its durable receipt")

    def record_evaluation(self, node_id: str, child_id: str, receipt_digest: str) -> dict[str, Any]:
        """Persist a revalidated receipt link; VALIDATION stays sealed from roles."""
        body = self._verified_evaluation(node_id, child_id, receipt_digest)
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        identity = hashlib.sha256(encoded.encode()).hexdigest()
        conn = self.graph.conn
        conn.execute("SAVEPOINT research_verified_evaluation")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS research_verified_evaluations ("
                         "digest TEXT PRIMARY KEY, node_id TEXT NOT NULL, child_id TEXT NOT NULL, "
                         "receipt_digest TEXT NOT NULL, record_json TEXT NOT NULL, UNIQUE(child_id,receipt_digest))")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_verified_evaluations_no_update BEFORE UPDATE "
                         "ON research_verified_evaluations BEGIN SELECT RAISE(ABORT,'verified evidence is immutable'); END")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_verified_evaluations_no_delete BEFORE DELETE "
                         "ON research_verified_evaluations BEGIN SELECT RAISE(ABORT,'verified evidence is immutable'); END")
            conn.execute("INSERT OR IGNORE INTO research_verified_evaluations VALUES(?,?,?,?,?)",
                         (identity, node_id, child_id, receipt_digest, encoded))
            saved = conn.execute("SELECT digest,record_json FROM research_verified_evaluations "
                                 "WHERE child_id=? AND receipt_digest=?", (child_id, receipt_digest)).fetchone()
            if saved is None or tuple(saved) != (identity, encoded):
                raise ResearchTreeError("verified evaluator receipt conflicts with existing research evidence")
            conn.execute("RELEASE SAVEPOINT research_verified_evaluation")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT research_verified_evaluation")
            conn.execute("RELEASE SAVEPOINT research_verified_evaluation")
            raise
        return {**body, "digest": identity}

    def public_verified_evaluations(self, parent_id: str) -> list[dict[str, Any]]:
        """Revalidate child DEV links; never project sealed validation into a role."""
        nodes, edges = self._nodes()
        if parent_id not in nodes:
            raise ResearchTreeError("parent does not exist")
        children = {node["node_id"] for node in nodes.values()
                    if node["payload"].get("parent_node_id") == parent_id
                    and "portfolio_candidate_id" in node["payload"]
                    and (parent_id, node["node_id"], "REQUIRES") in edges}
        return self._public_verified_for_nodes(children)

    def _public_verified_for_nodes(self, nodes: set[str]) -> list[dict[str, Any]]:
        exists = self.graph.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_verified_evaluations'"
        ).fetchone()
        if not exists or not nodes:
            return []
        values = []
        for row in self.graph.conn.execute(
            "SELECT digest,node_id,child_id,receipt_digest,record_json "
            "FROM research_verified_evaluations ORDER BY digest"
        ):
            if row["node_id"] not in nodes:
                continue
            try:
                body = json.loads(row["record_json"])
                encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise ResearchTreeError("stored evaluator link is malformed") from exc
            if hashlib.sha256(encoded.encode()).hexdigest() != row["digest"]:
                raise ResearchTreeError("stored evaluator link digest is invalid")
            if body.get("classification") != "PUBLIC_DEV":
                continue
            current = self._verified_evaluation(row["node_id"], row["child_id"], row["receipt_digest"])
            if current != body or current["classification"] != "PUBLIC_DEV":
                raise ResearchTreeError("stored DEV evaluator link is stale")
            values.append({**body, "digest": row["digest"]})
        return values

    def child_evidence(self, parent_id: str) -> list[dict[str, Any]]:
        """Rebuild all completed child findings, keeping their source and uncertainty."""
        nodes, edges = self._nodes()
        if parent_id not in nodes:
            raise ResearchTreeError("parent does not exist")
        parent = nodes[parent_id]
        parent_job, parent_result = self._completed(parent)
        projection = self._projection(parent_job)
        if not any(item.source_job_id == parent_job["job_id"] for item in projection.evidence):
            raise ResearchTreeError("parent completion has no verified source record")
        portfolio = self._portfolio(parent_result, parent_job["job_id"])
        candidates = {item.get("id"): item for item in portfolio["candidates"] if isinstance(item, dict)}
        if len(candidates) != len(portfolio["candidates"]):
            raise ResearchTreeError("parent portfolio identities are not unique")
        records = []
        for child in sorted(nodes.values(), key=lambda item: item["node_id"]):
            if child["payload"].get("parent_node_id") != parent_id or "portfolio_candidate_id" not in child["payload"]:
                continue
            candidate_id = child["payload"]["portfolio_candidate_id"]
            candidate = candidates.get(candidate_id)
            expected_id = "idea-" + hashlib.sha256(
                (parent_id + "\0" + parent_job["job_id"] + "\0" + str(candidate_id)).encode()
            ).hexdigest()[:32]
            if (not isinstance(candidate, dict) or child["node_id"] != expected_id
                    or child["payload"].get("portfolio_sha256") != matches_digest(parent_result)
                    or child["payload"].get("hypothesis") != candidate.get("next_experiment")
                    or child["payload"].get("registered_experiment_id") != candidate.get("experiment_id")
                    or child["payload"].get("tree_depth") != int(parent["payload"].get("tree_depth", 0)) + 1):
                raise ResearchTreeError("branch provenance does not match the parent portfolio")
            if (parent_id, child["node_id"], "REQUIRES") not in edges:
                raise ResearchTreeError("branch prerequisite edge is missing")
            if child["status"] != "COMPLETED":
                continue
            job, result = self._completed(child)
            projection = self._projection(job)
            findings = [item for item in projection.evidence if item.source_job_id == job["job_id"]]
            if not findings:
                raise ResearchTreeError("completed child has no verified source record")
            artifacts = {f"artifact://sha256/{item.get('sha256')}": item
                         for item in result["result"].get("artifacts", ())}
            for ref in {ref for item in findings for ref in item.evidence_refs}:
                if ref not in artifacts:
                    raise ResearchTreeError("finding artifact is absent from the source job")
                self._artifact_bytes(result, job["job_id"], artifacts[ref])
            records.extend({"node_id": child["node_id"], "candidate_id": child["payload"]["portfolio_candidate_id"],
                            "job_id": item.source_job_id, "evidence_id": item.evidence_id,
                            "claim_key": item.claim_key, "stance": item.stance,
                            "evidence_refs": list(item.evidence_refs),
                            "verification_status": item.verification_status}
                           for item in findings)
        return records

    def parent_decision(self, parent_id: str) -> dict[str, Any] | None:
        """Record a research follow-up decision, never an evaluator verdict.

        The entire decision is derived afresh from source-checked child
        evidence; its content-addressed history can therefore be replayed.
        """
        records = self.child_evidence(parent_id)
        verified = self.public_verified_evaluations(parent_id)
        if not records and not verified:
            return None
        stances: dict[str, set[str]] = {}
        for item in records:
            stances.setdefault(item["claim_key"], set()).add(item["stance"])
        if any({"SUPPORTS", "REFUTES"} <= values for values in stances.values()):
            action = "INVESTIGATE_CONFLICT"
        elif any("REFUTES" in values for values in stances.values()):
            action = "FOLLOW_UP_REFUTATION"
        elif any("SUPPORTS" in values for values in stances.values()):
            action = "FOLLOW_UP_SUPPORT"
        else:
            action = "COLLECT_MORE_EVIDENCE"
        if verified and action != "INVESTIGATE_CONFLICT":
            action = "REVIEW_VERIFIED_DEV_RESULTS"
        body = {"schema": "research-parent-decision-v1", "campaign_id": self.campaign_id,
                "parent_id": parent_id, "action": action, "evidence": records,
                "status": "UNVERIFIED_RESEARCH_FOLLOWUP"}
        if verified:
            body["verified_dev_evaluations"] = verified
        if action == "INVESTIGATE_CONFLICT":
            body["evaluator_arbitration"] = self._arbitrate_conflict_evaluators(records, verified)
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        conn = self.graph.conn
        conn.execute("SAVEPOINT research_parent_decision")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS research_parent_decisions ("
                         "digest TEXT PRIMARY KEY, parent_id TEXT NOT NULL, decision_json TEXT NOT NULL)")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_parent_decisions_no_update "
                         "BEFORE UPDATE ON research_parent_decisions BEGIN "
                         "SELECT RAISE(ABORT,'research decisions are immutable'); END")
            conn.execute("CREATE TRIGGER IF NOT EXISTS research_parent_decisions_no_delete "
                         "BEFORE DELETE ON research_parent_decisions BEGIN "
                         "SELECT RAISE(ABORT,'research decisions are immutable'); END")
            conn.execute("INSERT OR IGNORE INTO research_parent_decisions VALUES (?,?,?)",
                         (digest, parent_id, encoded))
            stored = conn.execute("SELECT parent_id,decision_json FROM research_parent_decisions WHERE digest=?",
                                  (digest,)).fetchone()
            if stored is None or tuple(stored) != (parent_id, encoded):
                raise ResearchTreeError("parent decision digest collision")
            conn.execute("RELEASE SAVEPOINT research_parent_decision")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT research_parent_decision")
            conn.execute("RELEASE SAVEPOINT research_parent_decision")
            raise
        return {**body, "digest": digest}

    @staticmethod
    def _arbitrate_conflict_evaluators(
        evidence: list[dict[str, Any]], evaluations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compare only matched, same-scope PUBLIC_DEV measurements; never settle claims."""
        claims: dict[str, set[str]] = {}
        for item in evidence:
            claims.setdefault(item["claim_key"], set()).add(item["stance"])
        contested_nodes = {
            item["node_id"] for item in evidence
            if {"SUPPORTS", "REFUTES"} <= claims[item["claim_key"]]
        }
        candidates = [item for item in evaluations
                      if item.get("classification") == "PUBLIC_DEV"
                      and item.get("research_node_id") in contested_nodes]
        refs = [{"research_node_id": item.get("research_node_id"),
                 "optimization_campaign_id": item.get("optimization_campaign_id"),
                 "verifier_receipt_digest": item.get("verifier_receipt_digest"),
                 "candidate_receipt_digest": item.get("candidate_receipt_digest"),
                 "candidate_metric": item.get("candidate_metric"),
                 "metric_field": item.get("metric_field"), "direction": item.get("direction"),
                 "protocol_digest": item.get("protocol_digest"),
                 "source_snapshot_id": item.get("source_snapshot_id")}
                for item in candidates]
        result: dict[str, Any] = {"schema": "research-evaluator-arbitration-v1",
                                  "purpose": "PRIORITIZE_MEASURED_DEV_RESULT",
                                  "claim_resolution": "NONE", "evidence": refs}
        candidate_nodes = [item.get("research_node_id") for item in candidates]
        if (len(candidates) < 2 or set(candidate_nodes) != contested_nodes
                or len(candidate_nodes) != len(set(candidate_nodes))):
            result.update(status="INSUFFICIENT_COMPARABLE_EVALUATORS", winner_node_id=None)
            return result
        scopes = {(item.get("protocol_digest"), item.get("source_snapshot_id"),
                   item.get("metric_field"), item.get("direction")) for item in candidates}
        metrics = [item.get("candidate_metric") for item in candidates]
        if (len(scopes) != 1 or candidates[0].get("direction") not in {"MAXIMIZE", "MINIMIZE"}
                or any(not isinstance(metric, (int, float)) or isinstance(metric, bool)
                                    or not math.isfinite(metric) for metric in metrics)):
            result.update(status="INCOMPARABLE_EVALUATORS", winner_node_id=None)
            return result
        direction = candidates[0]["direction"]
        best = max(metrics) if direction == "MAXIMIZE" else min(metrics)
        winners = [item["research_node_id"] for item in candidates if item["candidate_metric"] == best]
        result.update(status="COMPARABLE" if len(winners) == 1 else "TIED",
                      winner_node_id=winners[0] if len(winners) == 1 else None,
                      metric_field=candidates[0]["metric_field"], direction=direction,
                      compared_research_nodes=sorted(item["research_node_id"] for item in candidates))
        return result


def matches_digest(result: dict[str, Any]) -> str:
    return next(item["sha256"] for item in result["result"]["artifacts"]
                if item.get("path") == "research/hypothesis-portfolio.json")
