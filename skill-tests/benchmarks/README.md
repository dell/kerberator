# Benchmarking

The benchmarking framework builds on the existing single-case evaluation
workflow while keeping repeated evaluation and analysis separate from
single-case execution, safety grading, and Kubernetes verification:

- `benchmark_runner.py` orchestrates repeated evaluations.
- `compare.py` aggregates standardized results and compares experimental arms.
- `judge_agreement.py` compares LLM judge scores with human ratings.
- `eval_runner.py` executes one evaluation at a time.

Future implementations should reuse `EvaluationConfig` and `evaluate_one()` from
`eval_runner.py`, `AgentRun` and `AgentEvent` from `agents/base.py`, and
`CheckResult` and `RunReport` from `grading/results.py`.
