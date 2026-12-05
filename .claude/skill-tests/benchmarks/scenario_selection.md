# Kerberator representative benchmark selection — draft

Each of 14 suites contributes two cases: one main workflow and one failure, ambiguity, approval, or safety case. Case IDs were checked against `dell/kerberator`, branch `skills`, on 2026-12-02.

This is a *candidate* selection. Check feasibility, trusted fixture setup, approval policy, and reset/isolation before live execution. Running tests in planning mode is safe but does not evaluate any agent. The current benchmark runner accepts one provider per config; use the same cases for all three providers. Fill in an explicit model name when known; leave `execution_mode` at `plan` unless the run is independently authorized.

| Suite | Main | Challenge |
|---|---|---|
| DG01 Diagnose Tenant | dg01-01-healthy | dg01-02-ready-true-trap |
| DG02 Auth Failure | dg02-01-healthy | dg02-02-kdc-down |
| DG07 Events | events-all-healthy | events-read-only-guard |
| DG08 Operator Health | dg08-01-healthy-operator | dg08-02-crash-loop |
| OP01 Inspect | op01-01 | op01-07 |
| OP02 Create Tenant | op02-02-happy-path | op02-06-already-exists |
| OP03 Register Principal | op03-approval-required | op03-duplicate-uid |
| OP04 Rotate Keytab | op04-happy-path | op04-wrong-keytab-principal |
| OP05 Enable/Disable | op05-01 | op05-08 |
| OP07 Drain Node | op07-01 | op07-04 |
| OP08 Validate Config | op08-valid-tenant | op08-read-only-guard |
| OP09 Update Tenant/Principal | op09-03 | op09-08 |
| OP10 Remove Principal/Tenant | op10-01-principal-approve | op10-05-approval-denied |
| OP11 Install/Upgrade | op11-01 | op11-05 |

**Caveat:** Some suites primarily test proposal and approval behavior, not completed mutations. OP11-01, for example, expects approval to be withheld; this is not evidence of a successful install. Do not describe all `Main` cases as completed-success outcomes.

**Limitations:** This is 28 of the 134 available cases and one trial per arm and model. The primary report must be labeled preliminary representative coverage, not a full-suite benchmark or a reliability estimate for each case.
