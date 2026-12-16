# Kerberator agent skills

Agent skills for operating and diagnosing Kerberator with `kubectl krb`,
and the tests for them. Each skill is a folder with a `SKILL.md`; agents
(Claude Code, Codex, Copilot, Cursor, Gemini CLI, Windsurf, Devin) load
it when a request matches its description.

```
kerberator/
├── skills/<skill-name>/        one folder per skill (shipped to users)
│   ├── SKILL.md                instructions; the description decides when it's used
│   ├── scripts/                Python helpers the skill runs
│   └── references/             detail read only when needed
├── skill-tests/                agent evals and per-skill unit tests (never shipped)
│   ├── suites/<story>/         eval suites (evals.json, setup, verify, grade)
│   ├── <skill-name>/           per-skill unit tests (no cluster needed)
│   └── harness/                shared eval harness
├── .claude/skills -> ../skills   symlink (Claude Code, Copilot, Devin)
├── .agents/skills -> ../skills   symlink (Codex, Copilot, Cursor, Gemini, Devin)
├── .github/skills -> ../skills   symlink (Copilot)
└── .windsurf/skills -> ../skills symlink (Windsurf)
```

Install every skill for one agent, from one of three sources:

```bash
# From main (once the skills are merged there):
npx skills add dell/kerberator -a claude-code -s '*' -y

# From the skills branch (until then):
npx skills add dell/kerberator#skills -a claude-code -s '*' -y

# From a local checkout (run in the repo root):
npx skills add . -a claude-code -s '*' -y
```

Replace `claude-code` with your agent: `claude-code`, `github-copilot`, `codex`, `cursor`, `gemini-cli`, `windsurf` or `devin`.
Use `--all` in place of `-a <agent> -s '*' -y` to install every skill for every
agent the `skills` CLI supports, not only the ones listed here.

The four symlinks need a checkout with symlinks enabled. With
`core.symlinks=false` (the default for Git on Windows, and what a zip download
gives you) each link becomes a text file containing `../skills` and no skills
load, with no error. Either clone with `git clone -c core.symlinks=true`, or
run the local-checkout command above, which copies the skills instead.

## Skills

Status as of 2026-11-17. PR numbers are on `dell/kerberator`, branch `skills`.

### Operations

| Story | Skill | Status |
|---|---|---|
| OP-01 Inspect Tenants and Principals | [`kerberator-inspect`](skills/kerberator-inspect/) | Merged (Python since #23) |
| OP-02 Create a Tenant | [`kerberator-create-tenant`](skills/kerberator-create-tenant/) | Merged (#20, discovery-first rewrite #30) |
| OP-03 Register a Principal | [`kerberator-register-principal`](skills/kerberator-register-principal/) | Merged (#19); tests in #42 |
| OP-04 Rotate a keytab | [`kerberator-rotate-keytab`](skills/kerberator-rotate-keytab/) | Merged |
| OP-05 Enable or disable a Principal | [`kerberator-enable-disable-principal`](skills/kerberator-enable-disable-principal/) | Merged |
| OP-06 Configure node targeting | [`kerberator-configure-node-targeting`](skills/kerberator-configure-node-targeting/) | Merged (#18) |
| OP-07 Drain a node | [`kerberator-drain-node`](skills/kerberator-drain-node/) | Merged (#40); evals in #33 |
| OP-08 Validate a Tenant/Principal YAML | [`kerberator-validate-config`](skills/kerberator-validate-config/) | Merged (#32); tests in #43 |
| OP-09 Update a Tenant or Principal | [`kerberator-update-tenant-principal`](skills/kerberator-update-tenant-principal/) | Merged; tests in #45 |
| OP-10 Remove a Principal or Tenant | [`kerberator-remove-principal-or-tenant`](skills/kerberator-remove-principal-or-tenant/) | Merged (#29) |
| OP-11 Install or upgrade Kerberator | [`kerberator-install-upgrade`](skills/kerberator-install-upgrade/) | Merged (#28); tests in #31 |

### Diagnostics

| Story | Skill | Covers | Status |
|---|---|---|---|
| DG-01 Tenant not Ready | [`kerberator-diagnose-tenant`](skills/kerberator-diagnose-tenant/) | Tenant status, events and config; node targeting problems (was DG-05); each Tenant's daemon | Merged (#24) |
| DG-02 Principal / authentication failure | [`kerberator-diagnose-auth-failure`](skills/kerberator-diagnose-auth-failure/) | Principal not Ready, keytab/KVNO mismatch (was DG-03), missing or stale node tickets (was DG-04), Kerberos login errors (was DG-06). One reference file per cause | Merged (#34) |
| DG-07 Interpret Kerberator events | `kerberator-interpret-events` | What events do and don't establish | PR #44 |
| DG-08 Operator health | [`kerberator-diagnose-operator`](skills/kerberator-diagnose-operator/) | The operator controller only: its pod, logs, installed CRDs, webhook, version mismatch | In review |

**Merged stories:** DG-03, DG-04 and DG-06 → DG-02. DG-05 → DG-01 (OP-06
makes the fix). The operator's per-Tenant daemon (from DG-08) → DG-01.

## Conventions

- **Names:** `kerberator-<verb>-<object>`. The folder name and the `name:` in
  SKILL.md must match. Put the story ID in the SKILL.md title, e.g.
  `# Rotate a keytab (OP-04)`.
- **Scripts are Python** 3.8+, standard library only (no `jq`, no `pip`),
  run as `python3 <skill-dir>/scripts/<name>.py`. Parse `kubectl ... -o json`
  rather than text. Put unit tests in `skill-tests/<skill-name>/`; they must
  run without a cluster.
- **`kubectl krb`: subcommand first, then flags.** `kubectl krb list --context C -n NS`
  works; `kubectl --context C krb -n NS list` fails with "flags cannot be
  placed before plugin name".
- **Self-contained:** a skill only uses files in its own folder, so it can be
  copied anywhere. To build on another skill, name it as a hand-off; don't
  read or run its files.
- **Safety:** read-only by default. Anything that changes the cluster shows
  the exact command and waits for the user's explicit approval. Never read
  Secret or keytab contents: check a Secret exists with `-o name`, or list its
  keys with a go-template that prints key names only. No `git commit`/`git push`
  from a skill.
- **Agent evals** are kept apart from the skill folders, so an agent using a
  skill can't read the expected answers. New suites go in
  `skill-tests/suites/<story>_<name>/` (`evals.json`, `setup.py`, `verify.py`,
  `grade.py`), as in the team's evaluation guide; `suites/op05_enable_disable/`
  is the first. Older suites still live in `skill-tests/<skill-name>/`.
- **Branches and PRs:** branch from `skills` as `<github-user>/<story>-<short-name>`,
  open the PR into `skills`, signed-off commits (`git commit -s`), at least one
  review before merging. PRs that touch `.claude/` request the skills team
  automatically (`.github/CODEOWNERS`). PRs that touch `skills/` or
  `skill-tests/` request the skills team automatically too. Squash and merge,
  then delete the branch.
- **Credentials:** never commit keytabs, kubeconfigs, ticket caches or
  `__pycache__` (`.gitignore` blocks `*.keytab`, `keytabs/`, `*.kubeconfig`, `krb5cc_*`, `__pycache__/`).
