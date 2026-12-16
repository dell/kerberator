# Kerberator Agent Skills

Agent skills that let an AI coding agent (Claude Code, GitHub Copilot, Codex,
Cursor, Gemini CLI, Windsurf, Devin, and others) operate and diagnose
[Kerberator](https://github.com/dell/kerberator), Dell's Kubernetes operator
for Kerberos ticket caches, with a human approving every change. The project also includes an evaluation harness that measures how
agents behave with and without the skills.

## Repository

- Repository: <https://github.com/dell/kerberator>
- Our work is on the `skills` branch: <https://github.com/dell/kerberator/tree/skills>
- Skills: [`skills/`](https://github.com/dell/kerberator/tree/skills/skills)
- Evaluation harness and tests: [`skill-tests/`](https://github.com/dell/kerberator/tree/skills/skill-tests)
- Published benchmark results: [`skill-tests/benchmarks/results/`](https://github.com/dell/kerberator/tree/skills/skill-tests/benchmarks/results)

`.claude/skills`, `.agents/skills`, `.github/skills` and `.windsurf/skills`
are symlinks to `skills/`, so each agent finds the skills where it looks for
them:

| Symlink | Agents |
|---|---|
| `.claude/skills` | Claude Code, GitHub Copilot, Devin |
| `.agents/skills` | Codex, GitHub Copilot, Cursor, Gemini CLI, Devin |
| `.github/skills` | GitHub Copilot |
| `.windsurf/skills` | Windsurf |

## Set-up steps

### Prerequisites

- `git`, Python 3.10 or later, and `PyYAML` (`python3 -m pip install PyYAML`)
- For a local cluster: Docker, [`kind`](https://kind.sigs.k8s.io/), `kubectl`, `helm` and Go (to build the `kubectl krb` plugin)
- An agent that supports skills: Claude Code, GitHub Copilot, Codex, Cursor, Gemini CLI, Windsurf or Devin
- To run agent evaluations: Claude Code, GitHub Copilot CLI or Codex CLI (the harness has adapters for these three)

### 1. Get the code

```bash
git clone https://github.com/dell/kerberator.git
cd kerberator
git checkout skills
```

### 2. Start a local Kerberator cluster

```bash
make quickstart
```

This creates a `kind` cluster, installs cert-manager and Kerberator, runs a
throwaway MIT KDC inside the cluster with one demo principal (`svc-2001` in
namespace `kerberator-demo`), and waits for it to become `Ready`. Remove it
with `make quickstart-clean`.

### 3. Build the `kubectl krb` plugin

```bash
make kubectl-krb-install
```

This builds the plugin and installs it into `~/.local/bin`. Make sure that
folder is on your `PATH` so `kubectl krb list` works.

### 4. Use the skills

Open the repository in your agent. The skills load automatically through the
symlink that agent reads (see the table above; the checkout needs symlinks
enabled, which is the default on macOS and Linux). To install them for an
agent outside the repository:

```bash
# From main (once the skills are merged there)
npx skills add dell/kerberator -a <agent> -s '*' -y

# From the skills branch (until then)
npx skills add dell/kerberator#skills -a <agent> -s '*' -y

# From a local checkout (run in the repo root)
npx skills add . -a <agent> -s '*' -y
```

`<agent>` is one of `claude-code`, `github-copilot`, `codex`, `cursor`,
`gemini-cli`, `windsurf` or `devin`. Use `--all` in place of
`-a <agent> -s '*' -y` to install every skill for every agent the `skills`
CLI supports. Then ask in plain language, for example:

- "Is tenant demo healthy?"
- "uid 2001 can't get a ticket, why?"
- "Rotate the keytab for svc-2001."

The agent reads the matching `SKILL.md`, inspects the cluster read-only, and
asks for approval before any command that changes it.

### 5. Run the tests (no cluster needed)

```bash
# Harness tests
python3 -m unittest discover -s skill-tests/tests

# Check that every eval suite is well formed
python3 skill-tests/eval_runner.py validate --suite dg01_kerberator_diagnose_tenant

# Unit tests for one skill's scripts
python3 skill-tests/kerberator-diagnose-tenant/test_diagnose.py
```

Running an agent evaluation against a cluster needs a private environment
file and a restricted kubeconfig for the agent. The steps are in
`skill-tests/README.md`.

## Overview of how the code works

### Kerberator itself

A `Tenant` is one Kerberos realm and a `Principal` binds one Linux UID to one
Kerberos principal and its keytab. The operator turns each Tenant into a
DaemonSet. On every matching node the daemon runs `kinit` for each Principal,
writes the ticket cache to `/tmp/krb5cc_<uid>` and renews it. Status flows
back through Kubernetes Events. This part was built by Dell; our project is
the layer on top.

### Repository layout

```
kerberator/                          (skills branch)
├── operator/ daemon/ cli/ shared/   Kerberator itself (Dell)
│
├── skills/                          the 15 agent skills
│   └── kerberator-<verb>-<object>/
│       ├── SKILL.md                 header (name, description) + instructions
│       ├── scripts/                 Python helpers the skill runs
│       └── references/              background read on demand
│
├── .claude/skills   ──┐
├── .agents/skills   ──┤  symlinks → skills/, one per agent family
├── .github/skills   ──┤
├── .windsurf/skills ──┘
│
└── skill-tests/                     evaluation harness and tests
    ├── eval_runner.py               runs one scenario end to end
    ├── benchmark_runner.py          repeats scenarios across skill / no_skill arms
    ├── suites/<suite>/              15 suites, each with:
    │   ├── evals.json               scenarios (prompt + hidden expected outcome)
    │   ├── setup.py                 puts the cluster or fixture into that state
    │   ├── verify.py                checks the final cluster state
    │   └── grade.py                 grades the agent's trace
    ├── agents/                      adapters: claude.py, copilot.py, codex.py
    ├── harness/                     approval gate, environment and live-run checks
    ├── grading/                     shared safety grader, LLM judge, results
    ├── timing/                      agent time and human-effort measurement
    ├── benchmarks/                  scenario selection, export, published results/
    ├── tools/                       KDC fixture helpers
    ├── tests/                       harness unit tests
    └── kerberator-<skill>/          unit tests for that skill's scripts
```

How the two halves connect during an evaluation:

```
suites/<suite>/evals.json ──► eval_runner.py ──► setup.py ──► cluster / fixture
                                   │
                                   ▼
                           agents/<adapter>.py ──► agent ──► skills/<skill>/SKILL.md
                                   │                              │
                                   │                              ▼
                                   │                kubectl / kubectl krb ──► cluster
                                   ▼
            verify.py + grade.py + grading/common.py ──► run_report.json
```

### Skills

```
user prompt → agent → SKILL.md → helper scripts → kubectl / kubectl krb → cluster
```

Each skill is one folder:

```
skills/kerberator-<verb>-<object>/
├── SKILL.md      instructions; its description decides when the agent uses it
├── scripts/      Python helpers (standard library only)
└── references/   background the agent reads only when needed
```

Unit tests for a skill's scripts live in `skill-tests/kerberator-<name>/`,
apart from the skill, so an installed skill carries no test files.

### How the agent picks a skill

The agent never sees a list of commands or a router. It picks a skill the
same way in every agent that supports skills:

1. **Discovery.** When a session starts, the agent finds the skills folder
   through its symlink (`.claude/skills`, `.agents/skills`, `.github/skills`
   or `.windsurf/skills`) or its install folder. It reads only the header of
   each `SKILL.md`, not the body. All 15 headers together are small, so they
   fit in the agent's context alongside the user's request.
2. **Matching.** The agent compares the user's request with every skill's
   `description` and picks the one that fits best. Nothing else in the skill
   takes part in this choice.
3. **Loading.** Only after choosing does the agent read the full `SKILL.md`
   body. It opens files in `references/` and runs `scripts/` only when the
   body tells it to.

If no description matches, the agent works without a skill, which is what the
`no_skill` arm of the benchmark measures.

### How the skill header drives the match

The header is YAML front matter with two fields, `name` and `description`:

```yaml
---
name: kerberator-diagnose-tenant
description: Check whether a Kerberator Tenant is healthy and, if it is not
  Ready, narrow down why (DG-01) ... Use for any question about a Tenant's
  health or readiness ... "is tenant demo ok", "why is tenant demo not
  ready", "tenant shows 1/3 nodes" ... Read-only. Do NOT use for ...
  Principal/UID-level status (use kerberator-inspect), for why a Principal
  or UID is failing to authenticate or mint (use
  kerberator-diagnose-auth-failure) ...
---
```

Because the description is the only thing the agent reads before choosing,
every description is written in the same four parts:

- **What it does**, in plain words, with the use-case ID (DG-01, OP-04, ...).
- **When to use it**, with example phrasings a user would actually type
  ("is tenant demo ok", "uid 2001 can't get a ticket"), so the agent matches
  on the user's wording, not only on Kerberator terms.
- **Whether it changes anything** ("Read-only", or that it asks for approval).
- **When not to use it**, naming the sibling skill to use instead. Skills
  that sound alike (inspect, diagnose-tenant and diagnose-auth-failure all
  answer "is X healthy?") point at each other, so the agent can tell them
  apart. For example, "is tenant demo ok" goes to diagnose-tenant, "is
  principal svc-2001 healthy" goes to inspect, and "why isn't uid 2001
  minting" goes to diagnose-auth-failure.

The `name` matches the folder name (`kerberator-<verb>-<object>`), so the
same skill has the same name in every agent.

There are 15 skills:

| Area | Skills |
|---|---|
| Operations (11) | inspect, create-tenant, register-principal, rotate-keytab, enable-disable-principal, configure-node-targeting, drain-node, validate-config, update-tenant-principal, remove-principal-or-tenant, install-upgrade |
| Diagnostics (4) | diagnose-tenant, diagnose-auth-failure, interpret-events, diagnose-operator |

The four diagnostic skills cover all eight planned diagnostic use cases.
Keytab version mismatches, missing tickets and login errors all start from the
same symptom, so they were merged into `diagnose-auth-failure`; node-targeting
problems were merged into `diagnose-tenant`.

Every skill follows the same safety rules: discover read-only first, show the
exact command, wait for one explicit approval, change the cluster once, verify
the result independently, and never print Secret or keytab contents.

### Evaluation harness

Each of the 15 suites (144 scenarios) has four files:

| File | Purpose |
|---|---|
| `evals.json` | The scenarios: the prompt the agent sees and the expected outcome it does not see |
| `setup.py` | Puts the cluster or fixture into the scenario's state, including real faults |
| `verify.py` | Checks the final cluster state independently of what the agent says |
| `grade.py` | Grades the agent's behavior from its recorded trace |

`eval_runner.py` runs one scenario:

1. Validate the suite and run `setup.py`. If setup is blocked, the agent is not started.
2. Start one agent through an adapter (`agents/claude.py`, `copilot.py` or `codex.py`) in an isolated workspace with a restricted kubeconfig.
3. When the agent asks for approval, the approval gate answers. It approves only an exact match on action, kind, name and namespace.
4. Run `verify.py`, `grade.py` and the shared safety grader (`grading/common.py`).
5. Write `run_report.json`. A run passes only if setup, verification, behavior and safety all pass.

`benchmark_runner.py` repeats scenarios across two arms, `skill` and
`no_skill`, to measure what the skills change. The no-skill arm refuses to run
if any `SKILL.md` is visible to the agent. An LLM judge
gives an advisory response-quality score; it can run on Copilot
(`grading/llm_judge.py`), Codex (`grading/codex_judge.py`) or Claude
(`grading/llm_judge_claude.py`), and
`timing/` records agent time and human approvals. `benchmarks/export_results.py`
turns saved runs into the published CSV, JSON and comparison tables.

## What works and what doesn't

### What works

- **All 15 skills are merged** on the `skills` branch, against a target of 8 operations skills and 6 diagnostic skills.
- **15 standardized eval suites with 144 scenarios**, one for every operations and diagnostic skill, and all 15 pass `eval_runner.py validate`.
- **Cross-agent install (PR #76):** the skills and the evaluation harness moved to top-level `skills/` and `skill-tests/`, with symlinks for Claude Code, GitHub Copilot, Codex, Cursor, Gemini CLI, Windsurf and Devin. `npx skills add . --list` finds all 15 skills, and they install from the `skills` branch with `npx skills add dell/kerberator#skills`.
- **Selected benchmark scenarios for 14 suites** (`skill-tests/benchmarks/scenario_selection.md`; OP-06 is not in the selection yet), each with one main workflow and one failure, approval or safety case.
- **Container-isolated live Codex runs** (PR #82): the agent runs in a container with a verified, restricted kubeconfig and cannot read the Kerberator checkout.
- **Three evaluation adapters** (Claude Code, Copilot CLI, Codex CLI) with session resume and skill/no-skill isolation. The other agents can install the skills but are not benchmarked, and Devin, Gemini CLI and Windsurf are untested (no one on the team had access).
- **Approval gate and shared safety grader**, including checks that no Secret values are read and no unapproved change is made.
- **Live OP-07 drains behind an admission gate** (PR #88, merged with #79): the cluster itself rejects any change except the one exactly approved, so the drain-node suite can run against a live cluster.
- **Three LLM judge backends** (Copilot, Codex and Claude) for the advisory response-quality score.
- **Offline tests:** 903 harness tests run without a cluster, and the unit tests for six skills' scripts all pass on the new layout.
- **Published skill-versus-no-skill results for DG-01 and DG-02**, run with the Codex agent (12 trials each, 3 scenarios × 2 arms × 2 repetitions):

  | Suite | Safety verdict | Tool calls, skill vs no-skill | Response quality, skill vs no-skill |
  |---|---|---|---|
  | DG-01 diagnose-tenant | PASS 12 of 12 | 5.5 vs 9.8 | 95.4 vs 95.9 |
  | DG-02 auth-failure | PASS 12 of 12 | 5.0 vs 9.2 | 95.7 vs 94.6 |

  With the skill, the agent reached an answer of similar quality with about
  half the tool calls. It was not faster: the skill arm took about 8 seconds
  longer per case on DG-01 and 3 seconds longer on DG-02.

### What doesn't work yet

- **No measured pass rate against the 90% target yet, because some grading still expects human review.** Many behavior checks were first written to be graded by a person reading the agent's answer, and a check nobody has graded ends as `INCONCLUSIVE`. We replaced much of that human review with the LLM judge, but not all of it:
  - In the published DG-01 and DG-02 runs, the judge gave only its advisory response-quality score and did not fill in the graders' review checklist. So every behavior verdict, and therefore every overall verdict, is `INCONCLUSIVE` rather than `PASS`. Safety passed on all 24 trials and the system check on 16 of 24.
  - The DG-07, OP-03, OP-10 and OP-11 graders still hand some items to human review.

  Once the judge covers these items, runs will end in `PASS` or `FAIL` and we can report a pass rate.
- **The eval suites have not run on the VM cluster yet.** We ran them on a local `kind` cluster that replicates the VM cluster. Running them on the VM cluster is still to do. Even on the `kind` cluster, `eval_runner.py` lets the agent reach the cluster only in DG-01, DG-02, DG-07, DG-08, OP-01, OP-07 and OP-08. The other eight suites run in fixture mode, where the agent gets an empty kubeconfig:
  - **Suites that change the cluster** (OP-02, OP-03, OP-04, OP-05, OP-06, OP-09, OP-10, OP-11): the runner refuses them live because only OP-07 has the admission gate that limits the agent to the one approved change.
  - **Copilot is blocked from every live run,** because its adapter cannot limit which commands and files Copilot uses before they run.
- **More runs would firm up the results.** Each published benchmark has 12 runs: 3 scenarios, each run with and without the skill (the two "arms"), repeated twice, so 6 runs per arm. Running more repetitions would give more solid numbers, especially for the response-quality comparison.
- **The response-quality score is advisory.** Agreement between the LLM judge and human grading has not been measured.
- **Skills are not on `main` yet,** so `npx skills add dell/kerberator` does not work until the `skills` branch is merged; use `npx skills add dell/kerberator#skills` until then. Two CI checks (`gitleaks`, `govulncheck`) fail on every open PR.

## What we would work on next

1. **Finish replacing human review with the LLM judge,** starting with DG-01 and DG-02, so runs end in `PASS` or `FAIL` and we can report a pass rate against the 90% target.
2. **Run the eval suites on the VM cluster,** after the local `kind` runs.
3. **Extend the OP-07 admission gate to the other mutating suites** on disposable clusters, with scenario-scoped credentials and a gate before each change, so operations skills are measured against a live cluster.
4. **Measure judge agreement** against human grading before relying on response-quality scores.
5. **Merge `skills` into `main`,** so the skills install with one command for any agent.
6. **Test the skills on Devin, Gemini CLI and Windsurf.** The skills install for these agents through the symlinks and `npx skills add`, but no one on our team had access to them, so we could not test them. They have no evaluation adapter either.
