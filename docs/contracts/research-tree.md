# Research tree: bounded public-DEV exploration

A Full v2 Exploration campaign can opt into a durable tree with
`--idea-breadth 2 --idea-max-depth 1` on `bananloop v2 explore` (or `v2 run`).
The width (2–4) and maximum depth (1–20) are pinned in the campaign database;
omitting them on resume reuses the pinned policy. Enable it before a sequential
follow-up is created. Existing campaigns without this option retain their
sequential behavior. `bananloop graph fork --repo REPO --campaign-id ID
--parent-node-id NODE --candidate ID --candidate ID` can explicitly fork an
already completed portfolio before a sequential follow-up exists.

Each branch is a graph node and REQUIRES edge created by the existing graph
transaction. The portfolio is taken from the durable completed worker job;
its file bytes must match its recorded SHA-256 and its ledger source must
revalidate. Branch IDs are deterministic, repeat requests are idempotent, and
breadth/depth limits are enforced. The scheduler and existing budget ledger
remain in charge of dispatch. If the source job executed a registered
experiment, automatic branching requires distinct, explicitly identified
remaining experiment IDs. A bound branch restricts the registered experiment
catalog to that ID, and the ordinary execution path still meters the call.

When a sibling is prepared, completed branch findings are reconstructed through
the Research Ledger and their artifact bytes rechecked. An append-only,
content-addressed parent follow-up decision includes source node, job,
evidence IDs and artifact references; conflicting stances result in
`INVESTIGATE_CONFLICT`. Its digest and status enter the next sibling's
allowlisted DEV summary. Role-authored findings remain explicitly
`UNVERIFIED_ROLE_FINDING`; evaluator results do not turn an interpretation into
a verified causal claim. When every contested branch has one revalidated,
scope-matched PUBLIC_DEV evaluator receipt, the decision also records which
branch has the stronger measured metric (respecting direction). Missing or
incomparable receipts are recorded as such; ties have no winner. This
arbitration prioritizes a measured result for follow-up and never resolves the
underlying research claim.

For a child Optimization campaign, `bananloop graph record-evaluation` imports
an existing independent integration receipt into the research campaign. The
import reopens the child campaign read-only and binds the receipt to the exact
research job, portfolio artifact, selected hypothesis, parent campaign/spec,
child spec, evaluator pin, source/candidate snapshots and durable run receipts.
The immutable link is content-addressed and idempotent. Public DEV results can
enter a parent follow-up summary; validation results remain sealed and are
never projected into researcher context. Receipt creation and import are
separate durable operations, so retrying import after a crash revalidates the
same receipt without dispatching the evaluator again.

Optional convergence is pinned with `--idea-stagnation-patience`,
`--idea-min-improvement` and `--idea-probe-limit`. Only comparable, revalidated
public DEV scores count. A stale branch excludes its descendants while eligible
sibling branches remain schedulable. The bounded deterministic stagnation
probe records its evidence and reason; it does not automatically pivot. This
keeps pivot approval and optimization promotion outside the convergence rule.

These are offline contract checks using the normal CLI/runtime paths, durable
SQLite stores, and deterministic model/executor fixtures; they are not a live
model run and do not establish causal scientific truth or live optimization
effectiveness.
