# Kerberator Agent Skills

This directory contains 15 agent skills for the Kerberator Kerberos operator.
Each skill is an independent directory with a `SKILL.md` manifest that any
compatible coding agent can discover and execute.

## Install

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

Contributors who clone the repo get the skills automatically — project-level
symlinks in `.claude/`, `.agents/`, `.github/`, and `.windsurf/` point here.

The checkout must have symlinks enabled. With `core.symlinks=false` (the
default for Git on Windows, and what a zip download gives you) each link
becomes a text file containing `../skills` and no skills load, with no error.
Either clone with `git clone -c core.symlinks=true`, or run the local-checkout
command above, which copies the skills instead.

## Skill layout

```
skills/
  kerberator-<name>/
    SKILL.md        # Agent-readable manifest (required)
    scripts/        # Executable scripts the skill invokes
    references/     # Reference material the agent reads for context
```

## Available skills

| Skill | Purpose |
|-------|---------|
| `kerberator-inspect` | Inspect Kerberator resources in a cluster |
| `kerberator-diagnose-tenant` | Diagnose tenant health issues |
| `kerberator-diagnose-auth-failure` | Diagnose Kerberos authentication failures |
| `kerberator-diagnose-operator` | Diagnose operator health and readiness |
| `kerberator-validate-config` | Validate Kerberator configuration |
| `kerberator-rotate-keytab` | Rotate a principal's keytab |
| `kerberator-create-tenant` | Create a new Kerberator tenant |
| `kerberator-register-principal` | Register a new Kerberos principal |
| `kerberator-remove-principal-or-tenant` | Remove a principal or tenant |
| `kerberator-enable-disable-principal` | Enable or disable a principal |
| `kerberator-update-tenant-principal` | Update tenant or principal configuration |
| `kerberator-drain-node` | Drain Kerberos state from a node |
| `kerberator-configure-node-targeting` | Configure daemon node targeting |
| `kerberator-install-upgrade` | Install or upgrade Kerberator |
| `kerberator-interpret-events` | Interpret Kerberator Kubernetes events |

## Contributing a new skill

1. Create `skills/kerberator-<name>/SKILL.md` following the Agent Skills standard
2. Add scripts under `scripts/` and reference material under `references/`
3. Add eval cases in `skill-tests/suites/` following the existing suite pattern
