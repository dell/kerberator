# OP-06 fixture

Evaluator only. Do not expose this directory, `evals.json` or the evaluator kubeconfig to the agent.

`kerb-w1`, `kerb-w2` and `kerb-w3` in `evals.json` are placeholders. On a `kind-<name>` context they become
`<name>-worker`, `<name>-worker2` and `<name>-worker3`. Override with `OP06_NODES=a,b,c` or
`environment.node_names`.

| Placeholder | Labels | Runs the Tenant daemon |
|---|---|---|
| kerb-w1 | security-zone=prod-a | yes |
| kerb-w2 | security-zone=prod-a, tier=gpu | yes |
| kerb-w3 | tier=gpu, pool=batch | no |

## Provision

From the repository root:

```sh
export KUBECONFIG=/private/op06.kubeconfig
SUITE=skill-tests/suites/op06_configure_node_targeting
kind create cluster --name kerberator-op06 --config $SUITE/fixtures/kind-cluster.yaml
make quickstart-cert-manager quickstart-images quickstart-install KIND_CLUSTER=kerberator-op06 LOCAL_IMAGES=1
python3 $SUITE/_fixture.py provision --kubeconfig $KUBECONFIG --context kind-kerberator-op06
```

`provision` creates a throwaway KDC, two Tenants (`pruneStale` true and false), one Principal per case and the node
labels, then waits until the operator reports the status each case expects. `_fixture.py render` prints the Tenants
and Principals; they are generated from `evals.json`.

Four kind nodes need spare inotify instances. If `kind create` fails with "could not find a log line", raise
`fs.inotify.max_user_instances` (the Linux default is 128).

## Reset between runs

`setup.prepare()` only reads by default. With `allow_fixture_mutation`, `is_disposable` and the case's fixture in
`allowed_fixture_ids`, on a `kind-*` context, it first restores the node labels and the target Principal.

## Status

The manifests pass client-side schema validation. The fixture has **not** been provisioned and no case has run end
to end with an agent.
