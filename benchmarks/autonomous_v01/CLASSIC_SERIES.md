# Codex Direct versus classic Engine

Each arm gets the same starter file, public task, model and metric in an isolated
repository for up to 600 seconds. The Engine uses a specified evaluation command.
This experiment measures neither Full nor hidden-grader quality. Keep it separate.

Engine retains its champion. Direct preserves the submitted output as-is even
if DEV time runs out. The evaluator measures the single catalogue entrypoint.
Helpers outside that file are unsupported. DEV feedback during optimization
is distinct from scoring after global freeze. In the separate pilot, the first
Engine model request failed schema validation and was corrected inside the
original clock. Pilot Direct retained the last graded version. Neither pilot
result counts toward the twelve comparisons.

Use a clean checkout with frozen dependencies. Supply a new directory, the
root of the public tasks and the completed pilot. Check the plan digest.

    python -m benchmarks.autonomous_v01.classic_series prepare "$series" --source "$public" --pilot "$pilot"
    python -m benchmarks.autonomous_v01.classic_series execute "$series" --plan-sha256 "$digest"

The series uses an explicit extended accounting window of 43,200 seconds
including earlier ledger charges. Each pair reserves 1,200 seconds of model
time, 600 seconds for later scoring and 180 seconds for overhead. The ordinary
daily default remains unchanged. Each task folder is created once. An
incomplete pair blocks further dispatch until its state is reconciled. A
started score without a result must never be resubmitted. Completed pairs
can be skipped on re-entry. Keep raw Codex logs and databases local. Positive
gain favors Engine. Do not average raw scores across unrelated metrics.
