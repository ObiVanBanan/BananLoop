"""Bounded, opt-in branch convergence over independently verified DEV evidence."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from .research_tree import ResearchTree, ResearchTreeError


def _encoded(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _diagnose(scores: list[dict[str, Any]], policy: dict[str, Any]) -> dict[str, Any]:
    """Independently recompute the trailing no-progress run from verified scores."""
    direction = scores[0]["direction"]
    best = scores[0]["candidate_metric"]
    stale = 0
    comparisons = []
    for item in scores[1:]:
        score = item["candidate_metric"]
        delta = score - best if direction == "MAXIMIZE" else best - score
        improved = delta > 0 and delta >= policy["min_improvement"]
        comparisons.append({"evidence": item["digest"], "score": score,
                            "previous_best": best, "delta": delta, "improved": improved})
        if improved:
            best, stale = score, 0
        else:
            stale += 1
    return {"result": "NO_PROGRESS" if stale >= policy["patience"] else "PROGRESS",
            "trailing_stale": stale, "best_score": best, "comparisons": comparisons}


class ResearchStrategy:
    def __init__(self, tree: ResearchTree):
        self.tree = tree
        self.conn = tree.graph.conn

    def policy(self, *, patience: int | None = None, min_improvement: float | None = None,
               probe_limit: int | None = None) -> dict[str, Any] | None:
        table = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_strategy_policy'").fetchone()
        row = self.conn.execute("SELECT policy_json FROM research_strategy_policy WHERE id=1").fetchone() if table else None
        if patience is None and min_improvement is None and probe_limit is None:
            return json.loads(row[0]) if row else None
        if (isinstance(patience, bool) or not isinstance(patience, int) or not 1 <= patience <= 20
                or isinstance(min_improvement, bool) or not isinstance(min_improvement, (int, float))
                or not math.isfinite(min_improvement) or min_improvement < 0
                or isinstance(probe_limit, bool) or not isinstance(probe_limit, int)
                or not 0 <= probe_limit <= 100):
            raise ResearchTreeError("strategy policy requires patience 1-20, finite nonnegative improvement, and probe limit 0-100")
        if self.tree.policy() is None:
            raise ResearchTreeError("score convergence requires a pinned research tree policy")
        policy = {"patience": patience, "min_improvement": float(min_improvement),
                  "probe_limit": probe_limit, "automatic_pivot_limit": 0}
        encoded = _encoded(policy)
        self.conn.execute("SAVEPOINT research_strategy_policy_pin")
        try:
            self.conn.execute("CREATE TABLE IF NOT EXISTS research_strategy_policy (id INTEGER PRIMARY KEY CHECK(id=1), policy_json TEXT NOT NULL)")
            self.conn.execute("CREATE TRIGGER IF NOT EXISTS research_strategy_policy_no_update BEFORE UPDATE ON research_strategy_policy BEGIN SELECT RAISE(ABORT,'strategy policy is immutable'); END")
            self.conn.execute("CREATE TRIGGER IF NOT EXISTS research_strategy_policy_no_delete BEFORE DELETE ON research_strategy_policy BEGIN SELECT RAISE(ABORT,'strategy policy is immutable'); END")
            self.conn.execute("INSERT OR IGNORE INTO research_strategy_policy VALUES (1,?)", (encoded,))
            saved = self.conn.execute("SELECT policy_json FROM research_strategy_policy WHERE id=1").fetchone()
            if saved is None or saved[0] != encoded:
                raise ResearchTreeError("strategy policy is already pinned")
            self.conn.execute("RELEASE SAVEPOINT research_strategy_policy_pin")
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT research_strategy_policy_pin")
            self.conn.execute("RELEASE SAVEPOINT research_strategy_policy_pin")
            raise
        return policy

    def _record(self, *, node_id: str, scores: list[dict[str, Any]], policy: dict[str, Any]) -> dict[str, Any]:
        payload = {"schema": "research-branch-stagnation-v1", "node_id": node_id,
                   "reason": "VERIFIED_DEV_NO_PROGRESS", "patience": policy["patience"],
                   "min_improvement": policy["min_improvement"], "evidence": [item["digest"] for item in scores],
                   "scores": [item["candidate_metric"] for item in scores],
                   "protocol_digest": scores[0]["protocol_digest"], "metric_field": scores[0]["metric_field"],
                   "direction": scores[0]["direction"], "strategy": "CONTINUE_ELIGIBLE_SIBLINGS",
                   "automatic_pivot": False}
        identity = hashlib.sha256(_encoded(payload).encode()).hexdigest()
        self.conn.execute("SAVEPOINT research_stagnation_event")
        try:
            self.conn.execute("CREATE TABLE IF NOT EXISTS research_strategy_events (event_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, probe_ran INTEGER NOT NULL, event_json TEXT NOT NULL)")
            self.conn.execute("CREATE TRIGGER IF NOT EXISTS research_strategy_events_no_update BEFORE UPDATE ON research_strategy_events BEGIN SELECT RAISE(ABORT,'strategy events are immutable'); END")
            self.conn.execute("CREATE TRIGGER IF NOT EXISTS research_strategy_events_no_delete BEFORE DELETE ON research_strategy_events BEGIN SELECT RAISE(ABORT,'strategy events are immutable'); END")
            existing = self.conn.execute("SELECT event_json FROM research_strategy_events WHERE event_id=?", (identity,)).fetchone()
            if existing is not None:
                result = json.loads(existing[0])
            else:
                probes_used = self.conn.execute("SELECT COUNT(*) FROM research_strategy_events WHERE probe_ran=1").fetchone()[0]
                ran = probes_used < policy["probe_limit"]
                diagnosis = _diagnose(scores, policy) if ran else {"result": "NOT_RUN"}
                result = {**payload, "event_id": identity, "probe": {
                    "name": "VERIFY_DEV_STAGNATION", "status": "COMPLETED" if ran else "LIMIT_REACHED",
                    **diagnosis, "evidence": payload["evidence"] if ran else [],
                }}
                self.conn.execute("INSERT INTO research_strategy_events VALUES (?,?,?,?)",
                                  (identity, node_id, int(ran), _encoded(result)))
            self.conn.execute("RELEASE SAVEPOINT research_stagnation_event")
            return result
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT research_stagnation_event")
            self.conn.execute("RELEASE SAVEPOINT research_stagnation_event")
            raise

    def blocked(self, node_ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """Block only descendants of a stagnant branch; revalidate source receipts each time."""
        policy = self.policy()
        if policy is None or not node_ids:
            return {}
        nodes, edges = self.tree._nodes()
        blocked = {}
        for candidate in node_ids:
            if candidate not in nodes:
                raise ResearchTreeError("scheduled node is absent from research graph")
            chain = []
            current = nodes[candidate]["payload"].get("parent_node_id")
            while current is not None:
                if current in chain or current not in nodes:
                    raise ResearchTreeError("research branch lineage is cyclic or missing")
                if (current, candidate if not chain else chain[-1], "REQUIRES") not in edges:
                    raise ResearchTreeError("research branch prerequisite is missing")
                chain.append(current)
                current = nodes[current]["payload"].get("parent_node_id")
            chain.reverse()
            records = self.tree._public_verified_for_nodes(set(chain))
            by_node = {node: [item for item in records if item["research_node_id"] == node] for node in chain}
            # A committed stop remains binding even if later results make ordering ambiguous.
            table = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_strategy_events'").fetchone()
            if table:
                for ancestor in reversed(chain):
                    event = self.conn.execute("SELECT event_json FROM research_strategy_events WHERE node_id=? ORDER BY event_id LIMIT 1", (ancestor,)).fetchone()
                    if event:
                        blocked[candidate] = json.loads(event[0])
                        break
                if candidate in blocked:
                    continue
            # Multiple results on one node have no frozen ordering contract.
            if any(len(items) > 1 for items in by_node.values()):
                continue
            history = [by_node[node][0] for node in chain if by_node[node]]
            if len(history) < policy["patience"] + 1:
                continue
            scope = {(item.get("protocol_digest"), item.get("source_snapshot_id"),
                      item.get("metric_field"), item.get("direction")) for item in history}
            if len(scope) != 1 or any(not isinstance(item.get("candidate_metric"), (int, float))
                                      or isinstance(item.get("candidate_metric"), bool)
                                      or not math.isfinite(item["candidate_metric"]) for item in history):
                continue
            direction = history[0]["direction"]
            if direction not in {"MAXIMIZE", "MINIMIZE"}:
                continue
            best = history[0]["candidate_metric"]
            stale = 0
            for item in history[1:]:
                score = item["candidate_metric"]
                delta = score - best if direction == "MAXIMIZE" else best - score
                if delta > 0 and delta >= policy["min_improvement"]:
                    best, stale = score, 0
                else:
                    stale += 1
            if stale >= policy["patience"]:
                blocked[candidate] = self._record(node_id=chain[-1], scores=history, policy=policy)
        return blocked
