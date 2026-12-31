# Research decision trace

## Scope

An acceptance trace covers every durable Optimization candidate node in the
accepted campaign report. It is not a claim that every row in every campaign
has a complete result: pending work and legacy records without frozen research
provenance remain visible with a non-available status. UNKNOWN attempts remain
non-scoring and must not be rendered as accepted or rejected measurements.

For each candidate, `decision_trace` records the durable node and candidate
snapshot, source snapshot, hypothesis and rationale, changed paths, terminal
decision, evidence references, evaluator receipts, integration evidence, and
the originating research decision where the frozen child task provides one.
Candidate decisions are `ACCEPTED`, `REJECTED`, or `PENDING`; trace states are
`AVAILABLE`, `PENDING_EVALUATION`, or `UNAVAILABLE_LEGACY_FIELDS`.

Before a report is emitted, Core enforces exact one-to-one coverage between
durable candidate nodes and trace rows. For `AVAILABLE` research-linked rows,
Core also verifies that evaluator receipts belong to the row's candidate,
integration receipts resolve in the campaign store and bind to the same
candidate snapshot, and artifact references belong to that row's independently
rebuilt research decision. A missing row, duplicate row, or unresolved
reference fails report construction.

Exploration reports also include one trace row per Core-generated finding for
a registered experiment (`claim_key` prefixed with `core_experiment.`). Each
available row binds the durable finding and its node to the completed
`executed-experiment.json` artifact, the registered `experiment_id`, the
structured outcome when supplied, and the persisted SUPPORTS/REFUTES/UNCERTAIN
stance. Missing artifact refs, a detached completion, mismatched experiment
identity or changed artifact bytes fail report construction. Records without
frozen source-job provenance use `UNAVAILABLE_LEGACY_FIELDS`; this path does
not classify UNKNOWN attempts as measured decisions. Its denominator is the
Core registered-experiment findings present in that Exploration campaign, not
all Exploration findings or all campaign decision types.

## Parent campaign records

Exploration reports also include `parent_decision_trace`, a separate projection
of parent campaign records. It distinguishes evidence from decisions instead
of counting every durable row as a decision:

- `EXPLORATION_COMPLETION` is action evidence. It resolves the completion event
  to the completed research node, source job, output digest and evidence refs;
  its decision status is `NOT_A_DECISION`.
- `RESEARCH_FINDING` is evidence. Its durable refs and recorded verification
  status are preserved; an unverified finding has decision status `UNKNOWN`.
- `PROTOCOL_PROPOSAL` and `PROTOCOL_VERIFICATION` are separate decisions,
  linked by proposal and verifier receipt digests.
- `PIVOT_REVIEW_REQUEST` and `PIVOT_CHILD_HANDOFF_EVIDENCE` are evidence of
  review routing and saga progress, not additional owner decisions.
- `PIVOT_PROPOSAL` records the proposed next action and its lifecycle status.
  `OWNER_PIVOT_DECISION` is the distinct durable owner approval or rejection
  linked by request, proposal, digest and event sequence.
- `VERIFIED_EVALUATION` records the persisted ResearchTree evaluation decision
  and resolves its research record, child campaign, integration receipt, and
  baseline/candidate run receipts. Scores are not projected into this parent
  trace.

`coverage` reports each family as `AVAILABLE` when records resolve and
`UNAVAILABLE` with decision status `UNKNOWN` and zero records when no durable
record exists. It does not infer a cause for absence or synthesize an outcome.
An existing but detached/mismatched record fails report construction. The
registered-experiment trace and this parent trace have separate denominators.
Modern completed nodes carrying fenced source-job and digest provenance must
have exactly one matching `EXPLORATION_COMPLETED` event; a missing event fails
report construction. Older completed nodes without that provenance are emitted
as `UNAVAILABLE_LEGACY_FIELDS` with node-side counts, so the report exposes
partial coverage without treating those rows as modern event-backed records.
Child receipt lookup uses a read-only SQLite connection and does not create or
bind missing child database state. It validates the persisted integration
receipt and Core evidence against the same child campaign, spec, approval,
protocol, snapshots, decisions and baseline/candidate run receipt references.
SQLite read-only mode prevents logical database writes; while a WAL database is
open, SQLite may still update `-shm` bookkeeping, so this contract does not
promise byte-for-byte immutability of WAL shared-memory files.
The saved BoardGames campaign has five available completion rows and five
additional unverified role-finding rows, plus no pivot, owner-pivot, or
verified-evaluation records; the deterministic
RPDI-13 integration test exercises the latter record families. The BoardGames
replay is historical and offline, and the integration test uses test doubles
and a synthetic evaluator fixture; neither is a new live benchmark run.

## Evidence references

Trace references are typed and must resolve to their durable source before a
consumer treats a row as available:

- `artifact://sha256/<digest>` resolves to the content-addressed research
  portfolio or evidence artifact; source job and bytes are revalidated by the
  ResearchTree provenance path.
- `evaluator://receipt/<digest>` resolves to an evaluator run receipt in the
  candidate campaign and to the budget proofs and completed jobs bound by that
  receipt.
- `integration://receipt/<digest>` resolves to the independent integration
  receipt bound to the committed candidate transition.
- `evaluator-attempt://unknown/<job-id>` identifies a durable non-scoring
  UNKNOWN attempt and its preserved cleanup/disposition record.
- `optimizer-response://completed-invalid/<job-id>` identifies the durable
  completed optimizer response that failed output validation; it is not an
  evaluator score.
- `git://candidate/<snapshot-id>` identifies the candidate snapshot in the
  campaign's durable graph/Git lineage.

Unknown schemes, absent rows, mismatched campaign or candidate identity, and
altered artifact bytes invalidate the trace. `AVAILABLE` requires a resolved
research decision, a DEV metric with budget proofs, and independent integration
evidence for an accepted candidate. A rejected candidate can be available with
its measured outcome and rejection evidence; a pending or legacy row is
explicitly incomplete rather than fabricated into a complete chain.

## Acceptance check

For one accepted campaign, compare the set of durable candidate nodes with the
set of `decision_trace` node IDs. They must be equal, and each row's typed
references must resolve. The integrated acceptance fixture exercises rejected
and accepted candidates, then corrupts a copied receipt reference and requires
the trace-reference validator to fail. This is deterministic offline
acceptance evidence; it does not establish a live model result, causal truth,
or the completion of BL-011 and its release dependencies.

The captured BoardGames BG-01 replay in
`acceptance/evidence/bl014-boardgames-bg01-replay/` verifies the separate
registered-experiment path against a historical public campaign: five saved
Core results are re-evaluated with the pinned deterministic scorer and matched
to five generated trace rows. The test removes the primary result reference
from a copy of the captured database and requires report construction to
reject it. The original campaign used five model calls; the test replay makes
none and does not claim an official DiscoveryBench score.
