# BL-043 Direct evaluation timing

The 0c400c9 diagnostic Direct arm started at 2026-12-26 23:36:34 +05 and its Codex events file was created at 23:36:53. The public DEV request was recorded at 23:42:13 with 200 seconds remaining, less than the required 275 seconds. The proxy returned BUDGET_EXHAUSTED without grading. There was no paired score and Full was not dispatched.

The event log shows the model acknowledged the early-evaluation instruction, read repository guidance and the existing candidate, and requested a baseline evaluation before algorithm exploration. The event format does not provide timestamps for individual model and tool steps, so the 320-second interval before the evaluator request cannot be allocated among these actions from this evidence. Setup before the events file took approximately 19 seconds.

The stderr records an automatic permission approval review timeout at 23:43:55 +05, after the 23:42:13 evaluator request. It cannot explain the late request. The timeout reason did not classify the requested operation as unsafe. Usage is unknown because the model turn did not complete before the arm deadline.

Evidence is retained at `/home/sonik/bananloop-benchmark-env/runs/bl043-early-20261226/execution-final/pair-output-live/`. The prior claim remains consumed. Do not retry it or report a DEV score for this attempt.
