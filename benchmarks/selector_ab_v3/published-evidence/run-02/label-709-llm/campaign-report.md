# BananLoop Campaign Report

- Outcome: **PAUSED_NEEDS_INPUT**
- Actual improvement: **NO_VALIDATED_IMPROVEMENT** (promoted candidate: False)
- Stop reason: **PAUSED_NEEDS_INPUT**
- Final assessment: **DEV_ONLY**
- Goal: Read TASK.md and improve analog matching on DEV
- Primary metric: `quality`
- Baseline → final: `0.4375` → `0.4375` (delta `0.0`)
- Baseline snapshot: `fc4e7d3ac94b774a495beef628b8119849eabefa`
- Champion snapshot: `fc4e7d3ac94b774a495beef628b8119849eabefa`

## Evaluation protocol

- Dev: `0.4375` → `0.4375`
- Validation: not configured
- Final holdout: not configured

## Experiments


## Evaluator signal sanity

- Status: `legacy/unspecified`; evidence level: `legacy/unspecified`
- Readiness receipt SHA-256: `-`
- #1 **REJECTED** — Extract possible values for each of the four attributes independently, intersect those constraints with catalog rows, and return only a unique surviving article.; delta=-0.4375; failure=PRIMARY_NOT_IMPROVED
  - Candidate proof: tree=`b35eba8ef557733f3bd39c816df4d57f3b81e93c`; diff=`3b8d14c2a4b1503ee32246ccd899ae670280c2ae532bff2952bff261851bff16`; paths=`["matcher.py"]`

## Evaluator provenance

- Binding: `4e702d0e470eace7791f0dfa0a940619314975dbb03ca85db925ad8e008cbc70`; hash=`a8c76adab22c6ced72d256913a94b395a7f56a819a18e333599068c26b01c12f`
- baseline:evaluate (dev): RECORDED; receipt=`a0bce4b4d774620cce1de59c1cc7895cf35f003308a649671b51e7c1b8b6759e`; binding=`4e702d0e470eace7791f0dfa0a940619314975dbb03ca85db925ad8e008cbc70`
- exp:1:evaluate (dev): RECORDED; receipt=`710fd0b3a6e122d2496f2a063cdf4775c033447f59749e093e9c1d1b9e9c8369`; binding=`4e702d0e470eace7791f0dfa0a940619314975dbb03ca85db925ad8e008cbc70`

## Attempt accounting

- Total attempts: 1
- Scientific trials: 1
- Stored experiment counter: 1 (matches classified rows: True)
- Ungrounded / redundant / no hypothesis: 0 / 0 / 0
- No changes / implementation blocked: 0 / 0
- Pre-evaluation rejects / infrastructure failures: 0 / 0
- Active / cancelled / other: 0 / 0 / 0

## Measurements (operator-only)

### dev / experiment None / fc4e7d3ac94b774a495beef628b8119849eabefa

Aggregate: `{"quality": {"n": null, "unit": null, "value": 0.4375}}`; reported units: `None`

| Case | Repetition | Input SHA-256 | Measurements |
|---|---:|---|---|
### dev / experiment 1 / f2280789335b416a6c893b1b8ade7c3580be9e63

Aggregate: `{"quality": {"n": null, "unit": null, "value": 0.0}}`; reported units: `None`

| Case | Repetition | Input SHA-256 | Measurements |
|---|---:|---|---|

## Research state

- Planning mode: `reframe`
- DEV non-improve streak: 1
- Failure classes: `{"DEV_NO_EFFECT": 1}`
- Remaining budget: `{"agent_calls": 0, "attempts": 1, "dev_experiments_until_reframe": 0, "evaluator_calls": 0, "experiments": 0}`
- Recent lessons:
  - constraint_intersection: DEV evidence did not meet the required minimum improvement.
- Recent DEV failure capsules:
  - [DEV_CHECK_FAILURE] Aggregate DEV failure; root cause not established: A DEV outcome is evidence about a candidate, not proof of a specific causal mechanism. Keep untested explanations uncertain.

### Planning portfolios

- Experiment 1 (exploit), selected `constraint_intersection`; trigger: DEV non-improve streak=0; Champion stagnation streak=0
  - `structured_regex` (structured_regex): admissible; Ranked below selected candidate by the recorded deterministic criteria.; estimated cost 1 agent calls + 1 evaluator calls + unknown work units
  - `alias_normalization` (alias_normalization): admissible; Ranked below selected candidate by the recorded deterministic criteria.; estimated cost 1 agent calls + 1 evaluator calls + unknown work units
  - `constraint_intersection` (constraint_intersection): selected; Selected by deterministic ordering: strategy-aware mechanism novelty, DEV evidence, falsifiability, budget feasibility, estimated cost, then a neutral stable content hash (candidate ID excluded; hash is not a quality score).; estimated cost 1 agent calls + 1 evaluator calls + unknown work units

### DEV lessons

- Experiment 1 / `constraint_intersection`: DEV outcome DEV_NO_EFFECT; primary delta -0.4375. Interpretation `unknown`; Available DEV evidence does not determine this mechanism. Next discriminator: The intersection accepts a row without explicit evidence for all four attributes or abstains on valid complete queries. (evidence: exp:1).
- Stop explanation: Plateau reached; no budget remains for one bounded reframe: BUDGET_EXHAUSTED

## Resources

- Agent calls: 2
- Evaluation calls: 2
- Evaluation units: reserved 0 / None; reported 0
- Scientific experiments: 1
- Attempts: 1
- Action wall time: 47.641 s
- Resource reservations: 4 (0 open)
- Unknown action outcomes: 0


### Calls by stage

- implement: 1 agent calls, 0 evaluator calls, 0 unknown outcomes
- evaluate: 0 agent calls, 2 evaluator calls, 0 unknown outcomes
- other: 1 agent calls, 0 evaluator calls, 0 unknown outcomes