# BL-014 / BL-022 / BL-026 / BL-029: remaining policy decisions

Date: 2026-12-22
PR: #156, head `44e05b80e280d21cad4e0b15e9ced180642719a6`, base
`cbc99dd3cfab1fabc1c42be03743e9cad99e2273`.

This note separates checked software contracts from open product policy. It
does not promote offline or PUBLIC_DEV receipts into causal claims.

The production decision-trace report path now enforces exact coverage of
durable candidate nodes and resolves artifact, evaluator, and integration
references on AVAILABLE research-linked rows. The integrated acceptance test
checks a dropped row and a forged receipt reference both fail construction.

## BL-014 — trace coverage denominator

The current integrated acceptance trace walks every durable candidate node in
one acceptance campaign and rejects unresolved artifact/evaluator/integration
references. The source of that behavior is
`V2OptimizationRuntime` report assembly and
`tests/test_rpdi13_integrated_acceptance.py`. The card's checked criterion is
scoped to “100% of research decisions in the acceptance trace”; it does not
define whether the denominator includes every campaign/node type, legacy rows,
pending decisions, and UNKNOWN attempts. BL-011 remains a separate dependency.

Possible denominator policies:

1. **Acceptance-run scope:** count all durable candidate decisions in the
   selected acceptance campaign; render pending/UNKNOWN/legacy entries with
   explicit non-available trace status and fail only broken resolvable refs.
2. **All-campaign scope:** count every research decision in a campaign,
   including non-candidate and branch-parent decisions, and require every one
   to have a complete evidence/action/outcome chain before release.

Option 1 matches the existing card wording and implementation. Option 2 needs
an expanded trace schema and an explicit policy for pending/UNKNOWN decisions;
the current evidence cannot certify that wider release gate.

## BL-022 — tree merge semantics

`docs/contracts/research-tree.md` defines durable forks, lineage, branch limits,
revalidated evidence, parent follow-up decisions, and evaluator arbitration. It
does not define a merge operation. The card's acceptance test requires two
persisted branches and parent influence, while its unchecked plan line says
“define fork/merge”.

Possible merge policies:

1. **Provenance-preserving synthesis node:** create an immutable child that
   cites both branch findings, preserves contradictions, and cannot claim a
   combined measured result until separately evaluated.
2. **Selection merge:** choose one existing branch as the continuation and
   retain the other as provenance only; this needs a deterministic tie/conflict
   rule and operator visibility.
3. **Evaluated combined candidate:** construct a new candidate from both
   branches and require the independent evaluator to measure that exact
   combined snapshot.

These produce materially different research histories and evaluator scopes.
There is no primary source in the card or current contract that selects among
them, so no production merge behavior is added.

## BL-026 — campaign-wide stop and pivot

The implemented convergence path is branch-specific: comparable revalidated
PUBLIC_DEV scores produce an immutable event with receipt digests and a reason;
only the stagnant branch and descendants are excluded. The runtime's
BudgetLedger independently enforces global resource caps. The contract pins
automatic pivots off (`automatic_pivot_limit=0`). The card's checked branch
criterion is covered by `test_real_public_dev_receipts_drive_stagnation_probe_through_runtime_restart`;
budget exhaustion is covered by
`test_campaign_loop_stops_at_authoritative_agent_budget_and_persists_next_node`.
Neither establishes a global convergence stop policy.

Possible global-stop policies:

1. **Exhausted-tree stop:** stop only when no eligible branch remains after
   branch-local exclusions; persist a reason listing the stopped branches and
   their evidence events.
2. **Portfolio convergence stop:** stop when a configured count of eligible
   branches all fail to improve, with an explicit cross-branch comparison
   scope and minimum remaining-budget rule.
3. **Budget-only global stop:** reserve global stop for the existing
   authoritative BudgetLedger; keep convergence strictly branch-local.

Option 3 matches current architecture. Options 1 and 2 require a product choice
about what “all branches exhausted” means and whether remaining calls may be
spent on probes/pivots.

## BL-029 — failure taxonomy and strategy mapping

The current diagnostic contract has one verified signal:
`VERIFY_DEV_STAGNATION`, with a durable cause, bounded total probe limit,
improving-score control, and automatic pivots disabled. This covers the checked
fixture criterion and `tests/test_research_strategy.py` /
`tests/test_public_dev_restart_e2e.py` cases. The unchecked plan's retrieval,
idea-quality, optimizer, evaluator, and budget taxonomy does not specify
observable inputs, classification precedence, or allowed actions.

Possible policy levels:

1. **Diagnostic-only taxonomy:** add named, evidence-bound classifications and
   probes; no strategy changes.
2. **Human-reviewed recommendations:** classify a failure and persist a
   suggested pivot with evidence, but require owner approval before changing
   the tree.
3. **Bounded automatic pivots:** map selected failure classes to pre-approved
   actions with an explicit attempt limit, budget reservation, and rollback
   behavior.

The current contract is closest to option 1. Options 2 and 3 need product
decisions on taxonomy, precedence, authorization, and budget. Protected
evaluator/validation/holdout evidence must remain sealed in every option.

## Verification state

At this revision, BL-024 real PUBLIC_DEV PASS/FAIL receipt restart scenario
and BL-025 missing-source rejection E2E are present in the local stack
targeting PR #156. For head `44e05b8`, dashboard run `50878943544` and tests
run `50878943592` succeeded, including Windows Python 3.12. This result is for
the older head only; it does not cover the newer local commits. No
live/HOLDOUT evidence is claimed.

## Recheck on current PR #156 head `aa0171c` · 22.12.2026

Primary card and contract recheck found no newly specified product behavior to
implement for merge, portfolio-wide convergence stop, or taxonomy-to-strategy
mapping. BL-022's checked two-branch persistence/parent-influence criterion is
distinct from its unchecked fork/merge design line; the contract provides fork
and arbitration behavior but no merge API or selected merge policy. BL-026
still has a specified branch-local stagnation stop and a separate authoritative
global budget cap, but no rule for stopping a non-exhausted portfolio or
allocating remaining budget to pivots. BL-029 specifies only
`VERIFY_DEV_STAGNATION` and its bounded probe/control; no precedence or action
mapping is specified for the broader classes.

BL-011 source card's offline acceptance assertions remain satisfied by the
composed-run and malformed Researcher tests. Rechecked locally with
`uv run pytest -q tests/test_v2_run_cli.py tests/test_v2_campaign_cli.py`
(exit 0) and `uv run pytest -q tests/test_public_dev_restart_e2e.py
tests/test_research_tree.py tests/test_research_strategy.py
tests/test_rpdi13_integrated_acceptance.py` (exit 0). The latter includes the
branch persistence/restart, evidence-bound stagnation/improving-control, and
candidate trace coverage/reference rejection paths. These are deterministic
offline/PUBLIC_DEV fixture paths, not live/HOLDOUT or causal evidence.

Current PR API reports head `aa0171c5bf5c7c5405096dd4509fc1713124cde9`, base
`8a42b0054c3aa69577ec43047ed689f66c9afb30`, OPEN/DRAFT. Exact integration tests
run [50889105840](https://github.com/ObiVanBanan/BananLoop/actions/runs/50889105840)
and dashboard run
[50889105931](https://github.com/ObiVanBanan/BananLoop/actions/runs/50889105931)
passed; tested merge `2f7531d9c2b123b4753ac5564ac3f7c58a9b5464` has the exact
head and base as parents. This is regression evidence, not closure of broad
policy or release gates.

## Trace reference ownership follow-up

The validator also requires integration receipts to match the trace row's
candidate snapshot, using the durable campaign receipt table's
`candidate_snapshot_id`. The integrated acceptance fixture supplies a valid
receipt belonging to a sibling candidate and confirms that the production
validator rejects it. This is a typed-reference integrity rule; it does not
expand the BL-014 denominator or close BL-011.

## BL-015 review-package gap · 22.12.2026

The next available P0 on the Obsidian board is BL-015. Added `acceptance/README.md` as a claim/evidence index for BL-011/012/013/014 and related Research evidence, with explicit PASS/UNVERIFIED/BLOCKED boundaries and a manual reviewer checklist. A targeted current-source suite passed 126 tests with zero failures and zero skips (JUnit summary `/tmp/bl015-review-acceptance.xml`, ephemeral). This does **not** close BL-015: the repository has no retained single-campaign bundle containing manifest, timeline, score table, and artifact bytes/digest index. Those files remain UNVERIFIED; the review package must not treat a fixture or test report as a campaign receipt. Exact CI cited in the index belongs to source head `aa0171c`, so CI for the documentation commit is pending separately.
