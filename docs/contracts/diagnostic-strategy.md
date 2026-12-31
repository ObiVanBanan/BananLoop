# Diagnostic probes and strategy selection

Score convergence is opt-in and pinned per research campaign. Configure it
with a tree policy plus stagnation patience, minimum directional improvement,
and a probe limit. The strategy reads only durable, revalidated `PUBLIC_DEV`
evaluator outcomes. Scores must share protocol, source snapshot, metric field,
and direction; missing, ambiguous, stale, or incompatible evidence is not
treated as a score.

Convergence is evaluated independently along each branch lineage. Once the
configured number of successive comparable outcomes fails to improve by the
threshold, the scheduler excludes that branch and its descendants while
continuing eligible siblings. A content-addressed event records the score
history, receipt digests, threshold, reason, and selected strategy. Probe
execution is deterministic and bounded by the pinned total probe limit; after
the limit, later events record `LIMIT_REACHED`. Automatic pivots are disabled
(`automatic_pivot_limit=0`), so this path cannot create an unbounded strategy
loop or silently replace human/evaluator gates.

These probes diagnose verified DEV stagnation. They do not inspect HOLDOUT,
claim a causal mechanism, approve a candidate, or establish that a pivot is
effective. The control behavior when no convergence signal exists is to keep
eligible branches schedulable.
