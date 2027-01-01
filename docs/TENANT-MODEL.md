# Tenant Model

## What is a Tenant?

A tenant is a GitHub organization (or individual developer account) that:

1. Owns one or more Kubernetes namespaces with isolation boundaries
2. Has dedicated ARC runner sets registered to their GitHub org (dormant — CI runs on GitHub-hosted runners; see OPERATIONS.md "Self-hosted CI runners (ARC)")
3. Has their own database schemas within shared CNPG clusters
4. Has scoped secrets in Vault under a per-tenant path prefix
5. Has ArgoCD AppProjects restricting what deploys on its behalf

## Current Tenants

| Tenant         | GitHub Org     | Namespaces                                                           | Vault Prefix        | Deployment Repo              |
|----------------|----------------|----------------------------------------------------------------------|---------------------|------------------------------|
| jdwlabs        | jdwlabs        | `jdwlabs-non`, `jdwlabs-prd`, `jdwlabs-runners`                      | `kv/jdwlabs`        | `jdwlabs/deployments`        |
| dotablaze-tech | dotablaze-tech | `dotablaze-tech-non`, `dotablaze-tech-prd`, `dotablaze-tech-runners` | `kv/dotablaze-tech` | `dotablaze-tech/deployments` |
| jdwillmsen     | jdwillmsen     | `jdwillmsen-prd`                                                     | per app, e.g. `kv/minecraft-fwb` | `jdwillmsen/jdw-deployments` |

## Brand color

Every tenant declares one `brandColor` in its `tenant.yaml`, as a quoted
`#rrggbb` hex value. Quote it: an unquoted `#` starts a YAML comment and leaves
the field empty. `platformctl tenants validate` rejects a missing or malformed
value.

| Tenant         | `brandColor` |
|----------------|--------------|
| platform       | `#06b6d4`    |
| jdwlabs        | `#06b6d4`    |
| jdwillmsen     | `#dc2626`    |
| dotablaze-tech | `#f97316`    |

`tenant.yaml` is the source: anything that colors a tenant reads it from there
rather than keeping its own copy. Nothing renders it yet:

- **Grafana 13.2:** folders have no color attribute. A dashboard can only color
  individual panels, which would override colors that carry meaning.
- **Alertmanager 0.34:** `discord_configs` has no color setting. The embed color
  is fixed by alert status (red firing, green resolved).
- **Headlamp 0.46:** the accent color is per cluster and stored in each
  browser, not per tenant.

## Tenant Resources

Each tenant receives:

- **Namespaces** with `platform.jdwlabs.io/tenant` labels
- **ArgoCD AppProjects**, one per ApplicationSet, each with only what that set deploys (no
  cluster-scoped resources; see [ARCHITECTURE.md](ARCHITECTURE.md#extrasourcerepos-and-multi-source-apps))
- **Vault path prefix** for secret isolation
- **ARC runner sets** registered to their GitHub org (dormant by default)
- **Database schemas** migrated by Flyway in shared CNPG clusters
- **NetworkPolicies** (default-deny + DNS + ingress controller). A workload's own flows are admitted per
  namespace from `tenant.yaml` (`extraNetworkPolicies`, `extraCiliumNetworkPolicies`), because the tenant
  AppProject denies both kinds to the tenant's own repositories
  `restrictedIngressApps` lists the `app` labels left out of the namespace's blanket ingress allows, so those
  workloads admit only what another policy names (and kubelet probes)
- **ResourceQuota** and **LimitRange** per namespace

## Directory Structure

Each tenant lives under `tenants/<name>/` in the platform repo:

```
tenants/<name>/
├── tenant.yaml             # Tenant definition (processed by governance ApplicationSet)
└── services/
    └── <service-name>/
        ├── values.yaml     # Helm values for the service (e.g. ARC runner set)
        └── postInstall/    # Optional raw manifests applied after Helm install
            └── ...
```

Tenants with a `deploymentRepo` also maintain a separate Git repository for application deployments.
See [ARCHITECTURE.md](ARCHITECTURE.md#deployments-applicationset) for the deployment repo structure and config schema.

## Isolation Boundaries

- **Namespace**: Per-tenant namespaces prevent resource collisions
- **Gateway configuration**: NGINX snippets (`SnippetsPolicy`, `SnippetsFilter`) are managed by
  the platform only. Tenants keep the typed `gateway.nginx.org` policies, such as
  `ClientSettingsPolicy`, on their own routes.
- **ArgoCD AppProject**: a tenant's deployments repo can only deploy to its own workload namespaces
- **NetworkPolicy**: The policy engine is live and **enforcing on 4 of the 5 tenant workload namespaces**; `jdwillmsen-prd` does not enforce yet (see [ADR 0032](adr/0032-jdwillmsen-prd-flow-inventory-and-staged-enforcement.md)). As of 2026-08-21 `jdwlabs-non`, `jdwlabs-prd`, `dotablaze-tech-non`, `dotablaze-tech-prd` each had `enforce: true`, no `allow-all-ingress`/`allow-all-egress` pair, and 100% `CiliumEndpoint` coverage (`platformctl cluster netpol coverage`). Chained Cilium is installed (see [ADR 0012](adr/0012-networkpolicy-enforcement-via-chained-cilium.md), [ADR 0013](adr/0013-chained-cilium-rollout-sizing-and-proof.md) and [ADR 0017](adr/0017-chained-cilium-rollout-corrections.md), which corrects 0013's rollout sequence and is the one to follow), and audit mode is off: `policy-audit-mode: false` in `cilium-config`.
  - **Root causes of the earlier gap, both fixed.** Two independent bugs blocked enforcement, tracked and root-caused on JDWLABS-355: (1) kubelet's probe traffic was never classified as Cilium's `host` entity under chained Flannel+Cilium networking, so `allow-kubelet-probes`' `fromEntities: [host]` rule never matched — fixed with a `fromCIDR` allow per node's actual gateway IP (PR #316). (2) the shared `database` namespace's own postgres pods were mostly unmanaged (no `CiliumEndpoint`), so cross-namespace egress to an unlucky backend got dropped even when the calling namespace's own coverage was 100% — fixed via a CNPG-safe promote+recreate sequence bringing all 6 postgres pods + `db-ui` under Cilium management. Both were caught live (two enforce attempts crashlooped and were reverted within ~90s each before the real fix landed) rather than assumed from config.
  - **Verification, not inference.** Watched via Hubble on the affected nodes through the final attempt: zero policy drops across 48+ seconds of stable pod restart counts, then a forced fresh-DB-reconnect test (`usersrole-prd` pod restart) confirmed zero denials — this is live evidence a real connection succeeded under the enforced policy, not just that `enforce: true` was set. `jdwlabs-runners`/`dotablaze-tech-runners` also carry `enforce: true` but have zero pods, so they were never the interesting case.

  **So every pod in those four namespaces is subject to a restrictive NetworkPolicy**, verified live rather than assumed from the `enforce: true` flag alone. Full evidence trail: JDWLABS-355 comments, PRs #314 (reverted #315), #316, #317, #318 (reverted #319), #320.
- **ResourceQuota**: Prevents resource exhaustion by any single tenant
- **Vault**: Tenant secrets are under separate KV path prefixes

## Confirming a deletion

Tenant namespaces and the generated ApplicationSets carry
`Prune=confirm,Delete=confirm`, so Argo CD asks before deleting them: when a
namespace entry is removed, when `deploymentRepo.url` or `services` is emptied,
and when the tenant file is removed.

It does **not** ask when:

- one entry leaves `services`, or one app folder leaves the deployment repo:
  the set stays, and its Application and workloads are deleted at once
- someone deletes an object with `kubectl`

What the chart puts inside a removed namespace (NetworkPolicies, quota, limit
range, ReferenceGrant, runner RBAC) is pruned last, so it stays until you
confirm.

### What waiting looks like

| Removed | `governance-<name>` shows | Alert after 15 minutes |
|---|---|---|
| Namespace entry, `deploymentRepo.url`, all services | `OutOfSync`, sync running, `waiting for pruning confirmation of ...` | `ArgoCDAppNotSynced` |
| Tenant file | Deleting, with nothing deleted yet. `Synced` at first, then `Unknown` once the failed render outlasts the grace period | `ArgoCDDeletionWaiting`, then also `ArgoCDAppNotSynced` |

A waiting sync stays on its old commit: **no** later change to that tenant's
file or to the chart applies, and self-heal stops. Waiting on a removed set also
holds back policy changes made in the same commit, and a waiting namespace holds
back every policy removal, so don't turn on `enforce` in the same change. A
namespace enforces only once its `allow-all-*` policies are gone. Don't leave a
deletion waiting for long.

### Confirm

Read the resources marked for deletion first: one confirmation covers
everything waiting on that Application. Then use **Confirm Pruning** or
**Confirm Deletion** in the UI, or `argocd app confirm-deletion governance-<name>`,
or:

```bash
kubectl -n argocd annotate application governance-<name> --overwrite \
  argocd.argoproj.io/deletion-approved=$(date -u +%Y-%m-%dT%H:%M:%SZ)
```

An older approval does not carry over to a later deletion.

### Back out

A revert on its own does not end the wait. If something else is urgent, put it
in the same PR as the revert.

- **Entry removed:** revert on `main`, then terminate the running sync (**Terminate**
  in the UI, or `argocd app terminate-op governance-<name>`).
- **Tenant file removed:** revert on `main` and check the file is back **first**.
  Then remove the Application's finalizer, which keeps everything it managed.
  The `governance` ApplicationSet recreates the Application and takes the
  resources over again:

  ```bash
  kubectl -n argocd patch application governance-<name> --type merge \
    -p '{"metadata":{"finalizers":null}}'
  ```

  Without the file, the same command leaves the tenant running and unmanaged.

## Tenant secret seeding

`platformctl bootstrap phase 4` discovers tenant-scoped kv paths from each
`tenant.yaml` and prompts for the required fields. For each tenant
`<name>` listed in `tenants/`, the following paths are populated:

| Path                          | Fields                                     |
|-------------------------------|--------------------------------------------|
| `kv/<name>-github-app`        | `github_app_id`, `github_app_installation_id`, `github_app_private_key` |
| `kv/<name>-ai-keys`           | `openai_api_key`, `anthropic_api_key`, `openrouter_api_key`, `nvidia_api_key` |
| `kv/<name>-discord-bot-token` | `token`                                    |

In non-interactive mode, each field reads from
`PLATFORMCTL_<NAME>_<FIELD>` (uppercase, `-` → `_`). See
[OPERATIONS.md §6](OPERATIONS.md#6-non-interactive--ci-mode) for the full env contract.

## `deploymentRepo.url`

A tenant may keep its application manifests in a separate repo.
Set `deploymentRepo.url` in `tenant.yaml`:

```yaml
deploymentRepo:
  url: https://github.com/<tenant>/deployments.git
  revision: main
```

When set, the tenant's `<tenant>-deployments` ApplicationSet auto-generates
Apps from that repo. Leave the field unset if all of the tenant's
workloads live in `tenants/<name>/services/`.

### Private deployment repos

A public repo needs nothing beyond the field above — ArgoCD clones it
anonymously. A **private** repo additionally needs a repository credential,
or the ApplicationSet renders Apps that cannot sync.

Register the credential as a Secret in the `argocd` namespace labelled
`argocd.argoproj.io/secret-type: repository`, sourced from Vault via an
ExternalSecret so no credential is committed. GitHub App is the preferred
mechanism — it does not expire, is scoped to the repos you grant it, and
matches how git access is already provisioned elsewhere in this repo.

Reuse the per-tenant `kv/<tenant>-github-app` path that bootstrap phase 4
already seeds rather than adding a parallel one: its `github_app_id`,
`github_app_installation_id` and `github_app_private_key` fields map directly
onto ArgoCD's `githubAppID`, `githubAppInstallationID` and
`githubAppPrivateKey`. Seed it with
`platformctl bootstrap seed <tenant>-github-app`, run from a tree that
contains `tenants/<tenant>/` — seed specs are derived from the tenants found
on disk, so the key does not resolve before the tenant directory exists. See
`tenants/platform/services/argo-cd/postInstall/` for a worked example.

The App needs Contents: Read on the deployment repo, and must be installed on
it — an App that exists but is not installed yields an installation ID that
resolves to nothing.

The `tenant-<name>` project's `sourceRepos` is derived from `deploymentRepo.url` by the
`tenant-envelope` chart, so no separate project change is required.

## Removing a service, namespace or tenant

Argo CD deletes what an entry of `tenant.yaml` deployed when the entry
disappears, so CI (`go-build-test`) fails unless the same change adds a line to
`tenants/removals.txt`:

```
remove service/<tenant>/<name>: <reason>     # removed or renamed
remove namespace/<tenant>/<name>: <reason>   # removed or renamed
remove tenant/<tenant>: <reason>             # covers everything in the tenant
remove deploymentRepo/<tenant>: <reason>     # url emptied
move service/<tenant>/<name>: <reason>       # namespace, repo, chart, chartPath or rawManifests
                                             # changed, or postInstall turned off or dropped
move tenant/<tenant>: <reason>               # name changed
move deploymentRepo/<tenant>: <reason>       # url or revision changed
move platformSource/<tenant>: <reason>       # _platform.repoURL or _platform.revision changed, in the
                                             # tenant file or as the chart's default
repair tenants/<tenant>/tenant.yaml: <reason>  # the copy on main cannot be read
```

The check compares what the envelope chart deploys, so an edit that does not
change that needs no line: `repo`, `chart`, `chartPath` and `postInstall` on a
`rawManifests` service, `chart` beside a `chartPath`, an empty string against an
absent field of a service, and `deploymentRepo.revision` spelling out or
dropping the chart's default. That default and the `_platform` ones are read
from `helm-charts/tenant-envelope/values.yaml`.

Only lines the change adds count, so keep the old ones; rewording one adds
nothing. A repaired file is compared with its last readable version. A service's
`revision` is not guarded, because that is how a service is upgraded. Tenant
files live only at `tenants/<tenant>/tenant.yaml`: Argo CD's `*` also matches
`/`, so CI rejects a deeper one. `services` and
`namespaces` must stay lists: removing the last entry leaves `[]`.

Rolling back a declared move or rename needs a new line of its own, so an urgent
rollback must include it: `move` with the same name for a move, `remove` with
the new name for a rename. Undoing a change that added an entry needs `remove`,
and undoing one that switched `postInstall` on needs `move`. Bringing back a
removed entry, or switching `postInstall` on again, needs none. `git revert`
also takes out the line the original change added; putting back that same text
alone is not a new line. To undo the commit that moved
`service/platform/pr-agent`:

```sh
git revert --no-commit <commit>             # may report a conflict in removals.txt
git checkout HEAD -- tenants/removals.txt   # keep the old lines; settles that conflict
echo 'move service/platform/pr-agent: roll back the namespace change' >> tenants/removals.txt
git add tenants/removals.txt
git commit
```

Before a merge, the check runs only on pull requests against `main`. It runs
again on each push to `main`, which is too late to prevent a deletion. A stacked
pull request has no result, and retargeting it to `main` does not start one: push
to it, or close and reopen it. A green result can also go stale when `main`
moves on. Re-running the job does not refresh it, because a re-run tests the same
commit against the same base.

A passing check does not cover every route to a deletion. Examples it does not
see:

- a service's `values.yaml` switching a component off, which removes that
  component's objects
- `project.elevated` being switched, which removes the priority classes or the
  services project
- an entry of a namespace's `extraNetworkPolicies` or
  `extraCiliumNetworkPolicies` being dropped, or its `networkPolicy`, `arc` or
  `quotaTier` being changed
- a quota or limit range tier being dropped from the envelope chart's
  `values.yaml`
- `observability.tenantId` being dropped or emptied; changing it deletes nothing,
  but points the tenant's data sources at another tenant's data
- a CRD being dropped from `bootstrap/crds`, which also deletes every object of
  that kind
- the envelope chart's templates dropping or renaming an ApplicationSet or a
  namespace
- a file being deleted from a `postInstall/` directory while its service entry
  stays
- the governance ApplicationSet in `bootstrap/governance-appset.yaml` being
  removed or renamed

## Removing a tenant

Removing `tenants/<name>/` is destructive. Once the change is on `main`, Argo CD
marks the tenant's `governance-<name>` Application for deletion and waits for
[a confirmation](#confirming-a-deletion). Once confirmed it deletes the
AppProjects, the ApplicationSets and their Applications, and the tenant's
namespaces with everything in them, PersistentVolumeClaims included.

Before you remove the folder:

1. Check what runs in each of the tenant's namespaces, and what its
   `tenant.yaml` services deploy into shared namespaces such as `database`.
2. Take backups of anything you need.
3. Check the reclaim policy of its volumes with `kubectl get pv`. A volume
   with `Retain` keeps its data; one with `Delete` (the `local-path` and
   `longhorn-static` classes) is destroyed with its claim.

Then delete the directory, add `remove tenant/<name>: <reason>` to
`tenants/removals.txt` in the same change, merge it, and confirm.

A retained volume is left `Released`. Reconnecting it is manual: clear the
PersistentVolume's `claimRef` and bind a new claim that names it straight away,
before another pending claim can take it. Until then
`platformctl`'s volume reclaim commands can treat it as orphaned, so preview
them with `--dry-run` before confirming.

Argo CD does not remove the tenant's Vault secrets, its data in the shared
database clusters, its Grafana folder, team and datasources, or its deployment
repo.
