# Causal memory and experience distillation

Researcher findings are append-only ledger records with a source job, evidence
IDs, artifact references, stance, and `UNVERIFIED_ROLE_FINDING` status. The
ledger retains supporting and refuting observations separately and reports
contradictions instead of collapsing them into a fact. Findings and their
source artifacts are revalidated when a parent decision is rebuilt and when a
later sibling receives the allowlisted DEV summary.

An independent evaluator receipt is a separate kind of evidence. The normal
Optimization runtime binds its receipt to the frozen research portfolio and
selected hypothesis, then stores an immutable link in the parent research
campaign. Each read revalidates the child campaign identity/spec, evaluator
protocol approval, baseline and candidate run receipts, job fences, budgets,
snapshots, and committed integration transition. Repeating the import is
idempotent; an absent or altered source fails closed.

Only `PUBLIC_DEV` links are included in a Researcher summary. Validation links
remain sealed from that role. A verified evaluator outcome establishes the
reported evaluation result under its pinned contract; it does not establish
that a proposed mechanism caused the result. Unverified interpretations stay
labelled as such and cannot be promoted merely because a candidate passed.

The parent follow-up decision is content-addressed and append-only. It retains
both source chains when findings conflict and records `INVESTIGATE_CONFLICT`.
The next iteration can read the prior finding and receipt identifiers together
with the explicit uncertainty. This is experience distillation for bounded
follow-up, not a causal proof system.
