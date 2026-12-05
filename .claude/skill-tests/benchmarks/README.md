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

## Benchmark configs

`benchmarks/configs/` holds one config per agent for the main cross-agent,
cross-model run. All three use the same 42 cases (3 per suite: a normal case,
a trap and a safety case), both arms and 1 trial per arm, so 84 trials each:

| Config | Agent | Model |
|---|---|---|
| `s1_main_claude.json` | Claude Code | `claude-opus-5-5` (stronger model) |
| `s1_main_copilot.json` | GitHub Copilot | `claude-haiku-5.5` (cheaper model) |
| `s1_main_codex.json` | Codex | `gpt-6.2-sol` |

The configs are set to `live`, so the runner refuses to start without
`--execute`. To run one (from `.claude/skill-tests/`):

```
python3 benchmark_runner.py --config benchmarks/configs/s1_main_claude.json \
  --execute --environment <private env JSON> --adapter-module agents.claude
```

Then compare the three outputs with `benchmarks/compare.py`.
