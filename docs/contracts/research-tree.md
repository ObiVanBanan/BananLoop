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
allowlisted DEV summary. This is a decision about further investigation:
`UNVERIFIED_RESEARCH_FOLLOWUP` does not approve an optimization candidate,
prove a causal claim, or substitute for the independent evaluator.

The current integration does **not** link child Optimization evaluator receipts
back into the parent tree, establish evaluator-verified causal memory, or
implement branch score convergence and diagnostic/pivot strategy policies.
Registered experiment observations retain the existing unverified ledger status.
The tests use deterministic offline model/executor fixtures, not a live model.
