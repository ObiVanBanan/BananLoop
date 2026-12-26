# BL-043 independent protocol decisions

Two separate Full explorations received the same local image review evidence digest `505518507d93e9433c11f986b02283d9f2d2451280a8b8a4e6d6d9417675dfdc`. The earlier `execution-evidence` run received APPROVE for proposal `20347a85d33194c9ee54a676d16aae1f51703efb3ca3cdff0fb8d6e92c6f0adc`. The later `execution-pivot` run received REJECT for proposal `ff6fa4e6df769b155ab17a8a6671d28b6975be41057327904b021434f1793d5f`.

Both decisions acknowledged the local aux-cache padding evidence and absence of publisher authentication. Their judgements differed on whether that evidence sufficed for the scoped local DEV experiment. The proposals and review bindings are not identical, so these decisions do not by themselves prove contradictory judgments over identical full inputs. Neither decision may be transferred to another proposal. No publisher authentication or remote grader equivalence has been established.

The first run produced frozen scores, but Full stopped before optimization with BENCHMARK_PIVOT_SCOPE_MISMATCH. The second stopped after the Full verifier rejection with no paired score. Both claims are consumed. Saved evidence is under `/home/sonik/bananloop-benchmark-env/runs/bl043-early-20261226/` in `execution-evidence` and `execution-pivot` respectively.
