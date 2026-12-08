# Benchmarking

The benchmarking framework builds on the existing single-case evaluation
workflow while keeping repeated evaluation and analysis separate from
single-case execution, safety grading, and Kubernetes verification:

- `benchmark_runner.py` orchestrates repeated evaluations.
- `compare.py` aggregates standardized results and compares experimental arms.
- `judge_agreement.py` compares LLM judge scores with human ratings.
- `eval_runner.py` executes one evaluation at a time.

Benchmark definitions may configure `judge_module` and `judge_model`; the
equivalent `--judge-module` and `--judge-model` CLI options override those
values. Judge settings are independent of the evaluated agent's `model`.
Planning mode does not load the judge module or create artifacts. Executed
trials pass the configured judge to `eval_runner.py` for both experimental
arms, with results saved in each run's private judge artifact.

The runner reuses `EvaluationConfig` and `evaluate_one()` from `eval_runner.py`,
`AgentRun` and `AgentEvent` from `agents/base.py`, and `CheckResult` and
`RunReport` from `grading/results.py`.

Executed trials use `timing.spans.collect_timing` and
`timing.human_effort.summarize_human_effort` by default. The optional CLI
module overrides remain available; plan mode does not invoke either collector.
The canonical `usage.tool_calls` metric is the number of attempted
`tool_call` events in a complete trusted trace, including denied attempts.
Executed, explicitly denied, not-executed, and unknown call counts are also
recorded separately. Incomplete traces retain observed counts for inspection
but leave aggregate counts null.

`human_effort.collector_metrics.interventions` counts trusted, request-correlated
harness decisions of `approve`, `deny`, or `reply`; `withhold` is automatic and
excluded. This is an observed interaction count, not proof a person supplied
the decision. `modeled_seconds` is the collector's estimated prompt-entry and
active-decision effort converted from milliseconds; automated semantic grading
adds no manual-review time. Missing prompt/effort inputs remain null.

Copilot CLI 1.0.117's observed `usage` fields are `premiumRequests` and
`totalApiDurationMs`. These represent neither tokens nor a billable dollar
amount, so Copilot token and `cost_usd` metrics remain null; the raw fields are
preserved. The judge's own usage is not combined with the evaluated agent's
usage. `cost_usd` is populated only from Claude's provider-reported
`total_cost_usd` field; other providers remain null unless a verified pricing
basis is added to their adapter.
