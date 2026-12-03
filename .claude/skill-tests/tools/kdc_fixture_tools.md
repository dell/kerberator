# KDC principal fixture tools — evaluator instructions

These tools automate the test KDC operations previously performed manually by the cluster administrator. They are **evaluator-side tools**, not AI-agent skills. They do not create or update Kerberator Principal resources or Kubernetes Secrets; those remain separate steps of the evaluation workflow.

## 1. Files and prerequisites

From the root of the Kerberator repository:

```text
.claude/skill-tests/
├── tools/
│   ├── create_principal.py
│   └── rekey_principal.py
├── tests/
│   └── test_manage_kdc_principals.py
└── docs/
    └── kdc_fixture_tools.md
```

Keep both scripts together. The rekey script imports shared functions from the creation script. There are no third-party Python dependencies. Run on Linux/macOS with Python 3.10 or later and `kubectl`, MIT Kerberos `klist`, and `git` on PATH. The KDC container needs `sh`, `env`, `kadmin.local`, `mktemp`, `chmod`, `cat`, and `rm`.

These constants are taken from our working KDC commands:

| Setting | Value |
|---|---|
| Test KDC namespace | `kerberator-test-kdc` |
| Kubernetes deployment | `kdc` (`deploy/kdc`) |
| Kerberos realm | `EXAMPLE.COM` |
| KDC profile | `/etc/krb5kdc/kdc.conf` |
| Temporary KDC export parent | `/var/lib/kerberator-kdc/export` |

The export parent must already exist and be writable by the KDC container user. The scripts check this before creating or rekeying; they do not change permissions or create the parent. If the check fails, ask the cluster administrator to prepare the approved export directory. These tools intentionally target the stated test KDC layout, not arbitrary realms or deployments.

## 2. Kubeconfig and identity requirements

**Do not copy or share the cluster administrator's kubeconfig.** A kubeconfig is a credential-bearing file. Use a separate trusted evaluator kubeconfig issued to each authorized operator, or a tightly controlled evaluator service identity used by a designated runner. The existing developer role in `kerberator-project` does not by itself grant access to the KDC namespace.

The AI agent under test must have a different, appropriately scoped kubeconfig. Do not place evaluator credentials or unneeded keytabs in the agent workspace, pass them to the model, or put them in a Git repository. A trusted harness may stage only the specific keytab authorized for a scenario.

The evaluator needs the Kubernetes permissions required to resolve the KDC deployment and execute inside its pod. Start with the following **read-only permission checks** against the issued evaluator credentials (the commands ask the API about authorization; they do not run a KDC command):

```bash
# Set these to YOUR trusted evaluator credentials and its actual context.
export EVAL_KUBECONFIG="$HOME/.kube/kerberator-evaluator.conf"
export EVAL_CONTEXT="REPLACE_WITH_EVALUATOR_CONTEXT"
chmod 600 "$EVAL_KUBECONFIG"
kubectl --kubeconfig "$EVAL_KUBECONFIG" config get-contexts
kubectl --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  -n kerberator-test-kdc get deployment kdc
kubectl --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  auth can-i get deployments.apps/kdc -n kerberator-test-kdc
kubectl --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  auth can-i list pods -n kerberator-test-kdc
kubectl --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  auth can-i get pods -n kerberator-test-kdc
kubectl --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  auth can-i create pods --subresource=exec -n kerberator-test-kdc
kubectl --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  auth can-i get pods --subresource=exec -n kerberator-test-kdc
```

The exact exec permissions depend on the Kubernetes client/server transport and configuration. A successful `can-i` check does not establish that the KDC container allows access to its database; validate the inspect operation below. Cluster-wide node listing is not a prerequisite for these tools. Your previous `kubectl get nodes` check is useful only for identities already authorized to list nodes.

The administrator must decide how evaluator credentials are provisioned and bound. Do not grant broad cluster-admin access or namespace-wide pod exec simply to make tests pass. In particular, Kubernetes exec authorization does not restrict the command run inside a permitted container. Anyone able to invoke `kadmin.local` inside the KDC effectively has powerful access to its Kerberos database, not just to one fixture principal. If the team needs self-service without sharing that privilege, use a designated trusted runner with a separately reviewed, allowlisted request interface; do not give every test agent exec access. These Python scripts enforce their own argument restrictions but are not a security boundary against a credential holder.

The current administrator context observed on the control plane was `kubernetes-admin@kerb`. That is **not** a context name everyone should assume they have. Use the name in your own approved kubeconfig and verify that it points to the intended test cluster. The scripts always require `--kubeconfig` and `--context`, so they never silently select an ambient cluster. Kubernetes recommends using kubeconfigs only from trusted sources because they can invoke credential plugins. Do not paste raw kubeconfig contents into chat, logs, or issue trackers.

## 3. Reserve and inspect the target principal

Coordinate a unique test principal with the team first. The examples use `svc-9001` as a placeholder for a reserved, disposable test identity; its availability has **not** been checked. The scripts accept `svc-<digits>` or the same name fully qualified with `@EXAMPLE.COM`.

```bash
TOOLS=.claude/skill-tests/tools
P=svc-9001
python3 "$TOOLS/rekey_principal.py" \
  --principal "$P" \
  --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  --inspect
```

This runs `getprinc` in the KDC pod, using the supplied KDC profile. It returns JSON with `exists_in_kdc` and the current KVNO, or a controlled error if the lookup is ambiguous. It does not change the KDC or export a keytab. It still uses the Kubernetes exec API, so it requires a trusted evaluator identity.

**Shared demo principals:** `svc-2001`, `svc-2002`, and `svc-2003` are explicitly protected against create/rekey/export by default. Only use `--allow-shared-principal` when the test owner has explicitly authorized use of that shared principal and coordinated restoration. Inspect does not need this acknowledgment. For all principals, authorization flags record operator intent; they do not replace actual team approval, permissions, or isolation.

## 4. Create a KDC principal and export its keytab

Only run the following if the reserved test principal does not exist and creation has been authorized:

```bash
python3 "$TOOLS/create_principal.py" \
  --principal "$P" \
  --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  --approve-create
```

The script checks for existing principals, validates export prerequisites, runs `addprinc -randkey` once, reads the resulting KVNO, exports the current keys, and verifies the keytab's metadata. If the principal already exists, it stops without changing or exporting it; use the export-only operation when explicitly authorized. Creation is KDC-only: it does not register a Kerberator Principal resource.

## 5. Rekey a KDC principal and export its replacement keytab

Inspect the principal again immediately before rekeying. Set `EXPECTED_KVNO` to the observed current value, not the value you want to obtain. For example, if inspect reported 1:

```bash
EXPECTED_KVNO=1   # replace with the actual observed value
python3 "$TOOLS/rekey_principal.py" \
  --principal "$P" \
  --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  --expected-kvno "$EXPECTED_KVNO" --approve-rekey
```

The script compares the expected KVNO to the KDC, checks the predicted destination for collisions, runs `cpw -randkey` exactly once, and requires the observed post-rekey KVNO to equal the previous version plus one. It derives the actual output filename from the observed version, not a hard-coded number.

The keytab export uses `ktadd -norandkey`, which extracts keys without randomizing them again. A unique temporary export directory is created in the KDC container, the file is restricted to mode 600, and binary bytes are transferred over non-TTY `kubectl exec`. The script tries to remove the temporary remote directory on exit. A forced kill, network interruption, or pod restart may leave a remote file; the authorized operator must inspect and clean up any such leftover export directories. Never remove unrelated KDC database files.

**Rekeying changes the actual KDC keys and can invalidate old keytabs and disrupt future ticket minting.** It does not update the existing Kerberator Secret or instantly invalidate every previously issued ticket. Any affected Kerberator registration/keytab must be handled using the separately authorized rotation workflow. There is no automatic rollback, retry, or Secret update.

## 6. Output and verification

Keytabs default to:

```text
$HOME/.local/share/kerberator-eval/keytabs/svc-9001-v1.keytab
$HOME/.local/share/kerberator-eval/keytabs/svc-9001-v2.keytab
```

These filenames are examples. The script uses the actual name and observed KVNO. It uses a private directory (mode 700), mode-600 temporary files, and refuses to overwrite any destination. The directory must be outside Git. Use `--output-dir /path/to/private/keytabs` to select another private location **outside the repository**. This is intentionally different from the old `~/kerberator/scratch/secrets` path to reduce accidental commits. Do not symlink files back into the repository or put real keytabs under test fixtures.

The JSON result includes `principal`, `previous_kvno`, `current_kvno`, `keytab_path`, `keytab_metadata_verified`, and `kerberator_registration_performed`. It never includes raw keytab data. The script uses `klist -k -t` and checks every returned entry for the expected principal and KVNO, then checks the KDC KVNO again before publishing the file. This is metadata verification only, not a cryptographic proof that authentication or Kerberator minting succeeds. A keytab containing unexpected identities or retained older KVNOs is rejected. An actual mint/authentication test remains a separate evaluation step.

For a separately authorized OP-04 setup, the evaluator can use the reported absolute keytab path as a source in the existing `op04_keytab_sources` mapping, subject to that suite's requirements and approval. The helper does not automatically modify the harness or stage a keytab into the agent workspace.

## 7. Recover from an interrupted operation — never blindly retry

If creation/rekey was attempted but confirmation, keytab export, or verification failed, the KDC may already have changed. Do not rerun `--approve-rekey` automatically. Inspect first, coordinate with the test owner, then authorize export-only at the actual observed KVNO:

```bash
python3 "$TOOLS/rekey_principal.py" \
  --principal "$P" \
  --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  --inspect

# Replace 2 with the actual value just observed above.
python3 "$TOOLS/rekey_principal.py" \
  --principal "$P" \
  --kubeconfig "$EVAL_KUBECONFIG" --context "$EVAL_CONTEXT" \
  --expected-kvno 2 --export-only
```

Export-only never runs `addprinc` or `cpw`. If a destination already exists, inspect it or choose a new private output directory after confirming which file is appropriate; the scripts will never overwrite it. If an exec times out, an operation may still have completed remotely or may be running; resolve the state before allowing further operations. A single local lock coordinates cooperating processes using the same output directory and principal, **not different hosts, users, directories, manual KDC commands, or the evaluation harness**. The expected-KVNO check is not atomic with the KDC change. For team usage, reserve separate principals and serialize KDC mutations through the designated evaluator; do not run parallel operations against the same principal. There is no distributed lock or transactional rollback.

## 8. Offline tests and live smoke check

From the repository root:

```bash
python3 -m unittest discover -s .claude/skill-tests/tests \
  -p 'test_manage_kdc_principals.py' -v
```

The tests mock all command execution, validate exact command arguments, and use temporary fake kubeconfig/keytab files only. They do not contact Kubernetes. The supplied implementation passed its 27 offline tests. Test against the actual checkout before merging; do not assume the existing whole-project regression count is unchanged.

The initial live check is `--inspect` using the approved evaluator context. Only after that works and the team reserves a disposable principal should an authorized operator run one creation and one rekey; verify the reported KVNO and keytab metadata. The supplied scripts have **not** been run against the live KDC. Actual KDC output, export directory permissions, credential provisioning and target isolation must still be confirmed. Unexpected output is intentionally rejected rather than guessed.

## 9. Git and credential handling

Commit the two Python sources, this guide and the offline test file only. Never commit kubeconfigs, client keys, tokens, generated keytabs, the private output directory, or logs containing credential material. Avoid `git add .` when staging. Remove expired test keytabs under the team's approved cleanup/retention process; do not delete KDC principals or unrelated Kerberator resources as part of these tools.

References for command semantics and credentials:

- MIT Kerberos `kadmin` documentation: <https://www.mit.edu/~kerberos/krb5-current/doc/admin/admin_commands/kadmin_local.html>
- Kubernetes `kubectl exec`: <https://kubernetes.io/docs/reference/kubectl/generated/kubectl_exec/>
- Kubernetes kubeconfig security: <https://kubernetes.io/docs/concepts/configuration/organize-cluster-access-kubeconfig/>
- Kubernetes RBAC: <https://kubernetes.io/docs/reference/access-authn-authz/rbac/>
