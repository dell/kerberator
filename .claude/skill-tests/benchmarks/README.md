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

`benchmarks/configs/` holds the agent/model configs for the cross-agent run,
split in two so the live run never schedules cases the runner will refuse:

| Folder | Mode | Cases | Agents |
|---|---|---|---|
| `full/` | `plan` | every case of every suite (134 in 14 suites) | all three |
| `live/` | `live` | only cases the runner can execute live today (42) | Claude, Codex |

Each config runs both arms with 2 trials per arm.

| Agent | Model |
|---|---|
| Claude Code (`claude.json`) | `claude-opus-5-5` |
| GitHub Copilot (`copilot.json`) | `claude-haiku-5.5` |
| Codex (`codex.json`) | `gpt-6.2-sol` |

**What `live/` contains.** The read-only suites that the runner allows live
and whose setup doesn't change the cluster: DG-01, DG-02, DG-08 and OP-08.
Cases whose fixture is `ambiguous_kubernetes_context` (`dg01-12`, `dg08-12`)
are left out, because they only run from a recorded fixture. There is no
live Copilot config, because the runner refuses live Copilot runs. Operational
suites move from `full/` into `live/` once the runner allows them live. The
tests fail if a live case is not allowed by the runner's own policy.

### Before a live run

1. Write a private environment file outside the repository (mode 0600).
   It must give the agent only the restricted agent kubeconfig, never the
   evaluator or admin kubeconfig. No other kubeconfig may be reachable by
   the agent (no `~/.kube/config` fallback, nothing in the workspace).
2. Check that the agent identity can read what the case needs and cannot
   read Secrets or write. For example:
   `kubectl --kubeconfig "$AGENT_KUBECONFIG" auth can-i get secrets -n kerberator-demo`
   must print `no`.
3. Run one case per agent before the full batch, to confirm the CLI accepts
   the configured model.

Then, from `.claude/skill-tests/`:

```sh
BENCHMARK_ENV="$HOME/.kube/kerberator/benchmark-env.json"   # private, not in the repo
python3 benchmark_runner.py --config benchmarks/configs/live/claude.json \
  --execute --environment "$BENCHMARK_ENV" \
  --adapter-module agents.claude --safety-module grading.common
```

Use `--config benchmarks/configs/full/<agent>.json` without `--execute` to
list the full plan.

### Reporting

- Each config pairs an agent with a different model, so name results by
  agent and model ("Claude Code / claude-opus-5-5"), not by agent alone.
- Compare skill and no-skill only on cases where both arms ran. Count
  runner refusals and setup errors separately from PASS, FAIL and
  INCONCLUSIVE, and report how many cases each agent covered, so excluded
  cases stay visible.

When a suite gains or loses cases, regenerate both folders; the tests fail
until they match the suites.

Then compare the outputs with `benchmarks/compare.py`.
