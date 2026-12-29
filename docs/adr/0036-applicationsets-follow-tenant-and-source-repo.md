# ADR: ApplicationSets are split by tenant and by source repository

Status: proposed, 2026-12-29. Changes nothing that runs.

## Question

Should there be one ApplicationSet per tenant, or one per domain area? Each
tenant has two today, `<tenant>-services` and `<tenant>-deployments`. Is that
split right?

## Why it is this way

**No reason for the split was written down when it was made.**

| Date | Change | Reason given |
|---|---|---|
| 2025-04-15 | `dotablaze-tech/deployments` carries [its own ApplicationSet](https://github.com/dotablaze-tech/deployments/blob/7a3759e/bootstrap.yaml), before this repo exists | none |
| 2026-03-30 | `1858baa`: this repo starts with two sets, `platform` and `tenants` | none |
| 2026-04-01 | `76dc547` "redesign tenants to be completely tenant driven with services support": the envelope chart, with today's two sets per tenant | none, the commit body is empty and there was no pull request |
| 2026-04-03 | `f247ab0` documents the second set: it "enables tenants to manage their own application deployments in a separate Git repository" | a purpose for one half, not a reason for two sets |
| 2026-04-29 | `9ab0cbf` removes that text while rewriting the architecture page | none |

Reasons written later explain what goes where, or why the two differ:

- [`tenants/jdwillmsen/tenant.yaml`](../../tenants/jdwillmsen/tenant.yaml), at
  `services`: a rule that watches a workload cannot live in that workload's
  repo, because "a rule shipped by the thing it watches disappears with it".
  Schema migrations run beside the shared database, so the workload "cannot
  reshape its own schema".
- [`deployments-appset.yaml`](../../helm-charts/tenant-envelope/templates/deployments-appset.yaml)
  and [`services-appset.yaml`](../../helm-charts/tenant-envelope/templates/services-appset.yaml):
  the sets use different diff and update rules "on purpose". Vault needs one
  of them ([ADR-0007](0007-vault-stays-on-ondelete.md)).
- [ARCHITECTURE.md, Layer model](../ARCHITECTURE.md#layer-model): what every
  tenant gets goes in this repo, what one tenant runs goes in its own.

**What the design implies**, which nobody had stated: the split is not by
domain. It follows who owns the source. `services` is what the platform runs
for a tenant, listed and reviewed here. `deployments` is what the tenant runs
for itself, listed and reviewed in its own repo.

## The map

Read from the cluster on 2026-12-29 (Argo CD v3.5.5) and compared with a render
of `main` at `ac05fbe`: 8 ApplicationSets, 6 AppProjects and 77 Applications,
no differences, all Synced and Healthy.

| Owner | Generator | List lives in | Project | Apps |
|---|---|---|---|---|
| `bootstrap` (Application, applied by `platformctl`) | none | `bootstrap/` | `default` | itself, `platform-crds`, `governance`, two AppProjects |
| `governance` | git files | `tenants/*/tenant.yaml` | `bootstrap` | 4, one envelope per tenant |
| `platform-services` | list | `tenants/platform/tenant.yaml` | `tenant-platform` | 41 |
| `jdwlabs-services` | list | `tenants/jdwlabs/tenant.yaml` | `tenant-jdwlabs` | 2 |
| `jdwlabs-deployments` | git files × list | `jdwlabs/deployments` | `tenant-jdwlabs` | 16 |
| `jdwillmsen-services` | list | `tenants/jdwillmsen/tenant.yaml` | `tenant-jdwillmsen` | 2 |
| `jdwillmsen-deployments` | git files × list | `jdwillmsen/jdw-deployments` | `tenant-jdwillmsen` | 4 |
| `dotablaze-tech-services` | list | `tenants/dotablaze-tech/tenant.yaml` | `tenant-dotablaze-tech` | 2 |
| `dotablaze-tech-deployments` | git files × list | `dotablaze-tech/deployments` | `tenant-dotablaze-tech` | 4 |

Two Applications belong to no set: `bootstrap`, the root, and `platform-crds`,
which `bootstrap` owns so that shared CRDs do not depend on any service. Every
Application prunes and self-heals. No set has a `syncPolicy`, so all use the
controller defaults. The platform tenant has no deployments repo and so no
second set.

## How Argo CD v3.5 behaves

These facts decide the comparison:

- A set, its Applications and their workloads
  [share one lifecycle](https://argo-cd.readthedocs.io/en/release-3.5/operator-manual/applicationset/Application-Deletion/).
  Deleting a set, or renaming it, removes the workloads unless it is prepared
  first.
- A generator or template error
  [stops that set's reconcile](https://github.com/argoproj/argo-cd/blob/v3.5.5/applicationset/controllers/applicationset_controller.go#L199-L213)
  before anything is created, changed or deleted. Existing Applications keep
  syncing. An empty list is not an error: it removes the Applications.
- An Application has one controlling owner, so
  [a second set cannot adopt it](https://github.com/argoproj/argo-cd/blob/v3.5.5/applicationset/controllers/applicationset_controller.go#L734)
  while the first still owns it.
- Applications have
  [no health check by default](https://argo-cd.readthedocs.io/en/release-3.5/operator-manual/health/#argocd-app),
  and ordering inside a set needs
  [Progressive Syncs](https://argo-cd.readthedocs.io/en/release-3.5/operator-manual/applicationset/Progressive-Syncs/),
  which is off here and would turn automated sync off. `syncWave` therefore
  records intent only. An Application that starts too early is retried a few
  times, then waits for a new revision or a manual sync. No layout below changes
  that.

## Options

| | Keep the split | One set per tenant | One per domain area | One per environment |
|---|---|---|---|---|
| A list error stops changes to | one owner's apps in one tenant | all of a tenant's apps, both repos | one domain, across tenants | one environment |
| Tenant access | project fixed per tenant | same | project must be templated, which Argo CD [warns about](https://argo-cd.readthedocs.io/en/release-3.5/operator-manual/applicationset/Security/#templated-project-field), or one set per tenant and domain | project fixed only if also per tenant |
| Review | follows the repo that holds the list | mixed in one set | one tenant's list spread over several | follows the repo |
| Diff and update rules | one block per set | conditions per app | one block per set | duplicated per environment |
| Promotion and drift checks | unchanged; they read files, not sets | unchanged | each app needs a domain label or folder | unchanged |
| Add an app | one entry in one file | same | choose a domain, then one entry | same |
| Add a tenant | one `tenant.yaml` | same | edit every domain set | same, more sets |
| Applications that change owner | 0 | 6, or 30 if the set gets a new name | up to 71 | 9, or 24 with new names |

The owner counts assume that the larger existing set keeps its name (first
number) or that every set gets a new one (second); the environment counts cover
the deployments lists only.

A template mistake reaches every tenant in all four, because one chart renders
every set. Splitting further does not make that smaller.

Changing an Application's owner does not have to recreate it. Merging the new
layout in one step would: pruning the old set removes its Applications and
their workloads before the new set can take them. A safe move first sets
`preserveResourcesOnDeletion`, then orphans the Applications by hand, then lets
the new set adopt them, once per tenant, on production. That sequence comes from
the documentation and source; nobody here has rehearsed it.

## Decision (proposed)

**Keep one pair of ApplicationSets per tenant, split by who owns the source.**

- Tenant is the first axis, because access, quota, review and removal all
  follow it. Source owner is the second.
- Domain areas stay a matter of namespaces, service names and labels. They do
  not become ApplicationSets.
- The names stay. "Platform-managed" and "tenant-managed" would say it better,
  but a rename deletes and recreates the set.
- Where something goes: into `services` if the platform must own it even when
  the tenant would rather not (schema migrations, alerts that watch the
  tenant's own delivery, runners); otherwise into the tenant's repo.

## Consequences

- No Application moves and no tenant changes anything.
- `platform-services` stays one set of 41. An error in one entry stops list
  changes for all of them until it is fixed; running services are not touched.
- The lifecycle rule above stays: removing a tenant's file, or emptying a list,
  removes what it created. That is the same in all four layouts.
- ARCHITECTURE.md describes both sets again.

## When to revisit

- Someone other than the platform owners becomes responsible for one part of
  the platform, for example observability. That part then gets its own project
  and list, and a set to match.
- Production needs different sync rules from non-production, such as no
  automatic pruning. That is the case for one set per environment.
- The platform needs a real rollout order between services.
- Tenants stop having their own delivery repos. The second axis then has no
  purpose, and one set per tenant is simpler.
