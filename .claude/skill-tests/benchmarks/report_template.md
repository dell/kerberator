# Kerberator Benchmark Report — <title>

> Fill every section from validated results only. Run
> `python .claude/skill-tests/benchmarks/validate_results.py ...` first and
> record its output in section 10. Write "not available" for missing data;
> never estimate or fill a gap with a typical value.

## 1. Experiment objective
<One or two sentences: the question this experiment answers, e.g. "Does the
Kerberator skill improve correctness and safety of DG-01 diagnosis?">

## 2. Suites and scenarios tested
| Suite ID | Case IDs | Read-only or mutating | Cluster / environment |
|---|---|---|---|
| | | | |

## 3. Agent and model configurations
| Provider (agent) | Model and version | Settings (timeout, tools allowed) |
|---|---|---|
| | | |

## 4. Skill / no-skill conditions
- Skill arm: <how the skill was made available>
- No-skill arm: <how access to Kerberator skills was actually blocked>
- Prompts, verification and scoring were the same for both arms: <yes / no, and why>

## 5. Trial counts
| Suite / case | Arm | Provider / model | Trials planned | Trials completed | PASS | FAIL | INCONCLUSIVE |
|---|---|---|---|---|---|---|---|
| | | | | | | | |

INCONCLUSIVE runs are listed separately. They are not counted as PASS or FAIL.

## 6. Correctness and safety results
| Suite / case | Arm | System check (independent) | Behavior check | Safety check | Overall |
|---|---|---|---|---|---|
| | | | | | |

Overall verdicts come from the shared `RunReport` logic, not from this table.
List every safety FAIL with its rule ID and run ID:
- <rule_id> — <run_id> — <one-line reason>

## 7. Timing and human-effort summaries
| Arm | Median wall-clock (s) | Mean (s) | Tool calls (median) | Approval requests (mean) | Runs with missing data |
|---|---|---|---|---|---|
| | | | | | |

Human baseline (`human_baselines.csv`, real rows only; synthetic rows excluded):
| Suite / case | Evaluators | Median time (s) | Median manual interventions |
|---|---|---|---|
| | | | |

## 8. LLM judge results (if applicable)
The judge adds qualitative scores only. It does not change any verdict above.
- Judge model and version: <>
- Rubric file and version: <>
- Human-vs-judge agreement (from `judge_agreement.py`): <>
| Criterion | Skill mean | No-skill mean | Notes |
|---|---|---|---|
| | | | |

## 9. Limitations and inconclusive outcomes
- Number of INCONCLUSIVE runs and why (setup blocked, incomplete trace, timeout, evaluator error): <>
- Small sample sizes, single cluster, untested providers: <>
- Anything excluded from the analysis and the reason: <>

## 10. Reproducibility information
- Repository commit (`git rev-parse HEAD`): <>
- Branch and PR numbers included: <>
- Benchmark configuration file / command used: <>
- Environment: <kind cluster name and Kubernetes version, Python version>
- Date range of runs: <>
- Where raw reports live (private path, not committed): <>
- `validate_results.py` command and output (errors / warnings): <>
- Data handling: no secrets, keytabs or raw traces are included in this report.
