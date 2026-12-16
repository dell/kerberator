# Kerberator Event Interpretation Reference

This is the shared reference for interpreting Kerberator events. The examples below are known event reasons referenced in the repository; this is not an exhaustive event catalog. Always use the full Event object and the implementation/documentation for the installed version.

## General interpretation rules

- An event records a reported occurrence. It does not, by itself, prove that the condition is still present.
- A reason categorizes an event; the full message provides additional detail. Do not replace the message with an assumed explanation or rely on a CLI-truncated table.
- A historical event can remain visible after the underlying condition changes. Check available timestamps, age, count, and series.
- Repeated events indicate repeated reporting, not necessarily independent root causes.
- A numeric UID alone does not establish Principal ownership. Correlate the Event namespace, the Principal's Tenant reference, and the involved daemon Pod's Tenant labels. If that correlation is not unique, report ambiguity and do not combine evidence across Tenants.
- `KerberosPrincipalDisabled` and `KerberosPrincipalEnabled` are operator events recorded on the Principal object. They are not daemon-Pod events.
- An event's absence does not prove that an operation succeeded. Events may be filtered, expired, inaccessible, or not emitted for that operation.
- A finite `--request-timeout` is required on every event retrieval. A timeout means the evidence is unavailable; it does not mean that no events exist.
- `Warning`/`Normal` type, when shown, is event classification; it is not a complete health assessment.
- Correlate with current Principal/Tenant status and relevant daemon evidence before drawing a diagnosis.

## Known event reasons

### `KerberosMintSucceeded`

**Reports:** The daemon reported a successful mint on the involved node at the event time. Message: `Minted ccache for uid=<uid> principal=<principal>`.

**Establishes:** `kinit` with the Principal's keytab succeeded for that UID on that node at that time, and the daemon wrote the ticket cache (ccache).

**Does not establish:** That the ticket cache is still valid now or will renew successfully, that other nodes succeeded, or that the current keytab works. A success before the Principal's `status.keytabObservedAt` describes the previous observed keytab, not the current keytab.

**Correlate with:** Full Event timestamps and count/series, the uniquely correlated Principal/Tenant/daemon Pod, per-node Principal status, and `status.keytabObservedAt`.

### `KerberosMintFailed`

**Reports:** A daemon reported a failure while minting Kerberos credentials for a Principal. Message: `kinit failed for uid=<uid> principal=<principal>: <error>`. Despite the prefix, `<error>` names the step that failed:
- `kinit failed: ... (output: ...)`: Kerberos authentication itself failed, with kinit's output (a keytab that exists but can't be read also ends here);
- `invalid ticket request: ...`: the request was incomplete (no principal, keytab path or cache path, or a negative UID), so kinit never ran;
- `failed to chown cache file ...` or `failed to chmod cache file ...`: kinit succeeded, but setting the ticket cache's owner or mode failed.

**Establishes:** The mint attempt on that node failed at the time represented by the event, at the step named in the message. Contrast `KerberosKeytabMissing`, where no keytab file existed at the path and no mint was attempted.

**Does not establish:** The root cause by itself; that the keytab KVNO is wrong; that the KDC is unreachable; that every node failed; or that the Principal is still failing now.

**Correlate with:** Full message, timestamps and count/series, event UID and node, namespace/Tenant/daemon-Pod ownership, Principal per-node status, current mint state, and relevant daemon logs. For `Preauthentication failed`, do not conclude KVNO drift without a KDC-side comparison.

### `KerberosKeytabMissing`

**Reports:** The event message reports a missing keytab condition. Message: `Keytab missing for uid=<uid> principal=<principal> at path=<path>`.

**Establishes:** At the event time the daemon found no keytab file at the expected path on that node, so it did not run `kinit` for that UID.

**Does not establish:** That the keytab is still missing, that all nodes are affected, or why it was missing.

**Correlate with:** The uniquely correlated Principal, UID, namespace, Tenant, daemon Pod, current status, and safe keytab metadata. Never print or decode keytab contents or Secret data.

### `KerberosPrincipalDisabled` and `KerberosPrincipalEnabled`

**Reports:** An operator-recorded Principal disabled/enabled transition. These events are attached to the Principal object, not emitted on daemon Pods.

**Establishes:** The corresponding transition was reported.

**Does not establish:** The Principal's current disabled state if later changes may have occurred, or whether authentication succeeds.

**Correlate with:** The involved Principal's namespace, name, and UID; current Principal spec and status; and event timestamps. Do not use an old transition event as a substitute for current resource inspection.

### `KerberosCcachePruned`

**Reports:** A daemon event associated with Kerberos credential-cache pruning.

**Establishes:** The event reports a cache-pruning occurrence.

**Does not establish:** Which credentials were removed, the full reason for pruning, whether a user-facing authentication failure occurred, or whether the cache is currently empty.

**Correlate with:** Full message, timestamps and count/series, uniquely correlated UID/namespace/Tenant/daemon Pod when present, current Principal status, and the node-targeting or cache-pruning workflow that produced the event.

## Next steps by error

Use the full message, never the reason alone. These point to the next read-only check and the workflow that would address the cause; this skill does not perform the fix.

| Message contains | Likely meaning | Next check | Workflow that fixes it |
|---|---|---|---|
| `Password incorrect`, `Preauthentication failed`, `Key version number` | The keytab's key no longer matches the KDC (for example after a password change or re-export) | Compare the keytab Secret's KVNO with the KDC's (`kerberator-diagnose-auth-failure`). Don't conclude KVNO drift without that comparison | `kerberator-rotate-keytab` |
| `Cannot contact any KDC`, `Cannot find KDC`, connection refused or timed out | The KDC is unreachable from the node | Tenant KDC settings and reachability (`kerberator-diagnose-tenant`) | Fix the KDC or the Tenant's KDC settings (`kerberator-update-tenant-principal`) |
| `Client not found in Kerberos database` | The principal name doesn't exist in the realm | The Principal's principal name and realm (`kerberator-diagnose-auth-failure`) | Correct the Principal or create it on the KDC |
| `Key table entry not found` | The keytab has no entry for that principal, key version or encryption type; often a wrong principal name or enctype rather than a password change | Compare the principals and enctypes the keytab holds (metadata only) with the Principal's `spec.principal` (`kerberator-diagnose-auth-failure`) | Correct the principal name, or re-export a keytab that contains it (`kerberator-rotate-keytab`) |
| `failed to chown cache file`, `failed to chmod cache file` | kinit succeeded, but the daemon couldn't set the ticket cache's owner or mode | The daemon logs and the Tenant's `hostCachePath` (`kerberator-diagnose-auth-failure`) | Fix node permissions, or the cache path (`kerberator-update-tenant-principal`) |
| `invalid ticket request` | The daemon's request was incomplete (no principal, keytab path or cache path, or a negative UID), so kinit never ran | The Principal and Tenant specs for those values (`kerberator-diagnose-auth-failure`) | Correct the Principal or Tenant spec (`kerberator-update-tenant-principal`) |
| `Keytab missing for uid=` (reason `KerberosKeytabMissing`) | No keytab file at the expected path | The Principal's keytab Secret reference and whether the Secret exists, without printing its data (`kerberator-diagnose-auth-failure`) | Restore the Secret or fix the reference |

## Common overclaims to avoid

| Event evidence | Do not conclude |
|---|---|
| `KerberosMintSucceeded` | “The ticket is still valid,” “every node succeeded,” or “the current keytab works.” |
| `KerberosMintSucceeded` before `status.keytabObservedAt` | “The current keytab succeeded.” |
| `KerberosMintFailed` | “The KVNO is definitely wrong.” |
| `Preauthentication failed` in a message | “The KDC definitely rotated its key.” |
| KDC-unreachable text | “The keytab is stale.” |
| `KerberosKeytabMissing` | “The Secret is still missing now.” |
| `KerberosPrincipalDisabled` | “The Principal is currently disabled.” |
| `KerberosPrincipalEnabled` | “The Principal is healthy and can authenticate.” |
| `KerberosCcachePruned` | “All tickets were invalidated” or “authentication must fail.” |
| Same UID without namespace/Tenant/daemon-Pod correlation | “These events belong to this Principal.” |
| No matching events returned | “The operation succeeded” or “the event never occurred.” |

## Escalation and uncertainty

If the reason is unknown, preserve the exact reason and full message, and state that its semantics are not established by this reference. Retrieve it with a namespace-scoped, read-only `kubectl get events` command that has a finite `--request-timeout`; check the event-producing code or version-matched documentation before interpreting it.

If event access is forbidden, times out, or the API server is unavailable, report that event evidence could not be retrieved. Do not describe the result as an empty event list.

## Event retention

The API server deletes events after its event TTL (`kube-apiserver --event-ttl`, one hour by default). Missing older events usually means they aged out, not that the condition never happened. Operators are not expected to delete events by hand; doing so removes diagnostic evidence.
