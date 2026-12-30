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
