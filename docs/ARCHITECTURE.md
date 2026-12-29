# Platform Architecture

## Overview

`jdwlabs/platform` is a tenant-centric GitOps platform managing Kubernetes applications via ArgoCD. It enforces tenant boundaries, namespace isolation, and standardized resource controls.

## Layer model

The lab is split into four layers. Each has one job, and a layer can change
without the layers above it noticing: infrastructure could move from owned
hardware to a cloud provider and tenants would not change.

| Layer | Job | Repos |
|---|---|---|
| Infrastructure | The lab's own cloud provider: a control plane that provisions compute and clusters on whatever hardware is underneath | `jdwlabs/infrastructure` |
| Platform | The managed layer on top, comparable to a managed Kubernetes service: a security baseline every tenant inherits, plus shared services | `jdwlabs/platform` (this repo) |
| Delivery | Each tenant's GitOps declaration of what runs in its namespaces, kept apart from application code | one deployments repo per tenant |
| Applications | The software being built; it produces images and never deploys itself | one or more app repos per tenant |

Platform and Infrastructure are shared. Delivery and Applications belong to a
tenant, and the tenant boundary sits between them and the platform.

**Baseline a tenant inherits** from `helm-charts/tenant-envelope`, without
configuring it: ArgoCD AppProjects scoped to its own repos and namespaces,
Pod Security Standards labels on each namespace, network policies (default
deny once the namespace sets `enforce: true`), resource quotas, limit ranges,
priority classes, and its slice of the observability stack.

**Shared services** live under `tenants/platform/services/`: certificates,
secrets (Vault and External Secrets), PostgreSQL clusters, persistent storage, the ingress gateway, and metrics, logs, traces, dashboards and
alerting.

Where a change belongs: hardware or cluster lifecycle goes to infrastructure;
anything every tenant should get goes here; what one tenant runs goes to its
deployments repo; how the software behaves goes to its app repo.

## Repository Layout

```
platform/
├── bootstrap/        # ArgoCD root Application, governance ApplicationSet, AppProjects, CRDs
├── tenants/          # Per-tenant configurations; tenants/platform/services/ holds the
│                     # shared infrastructure apps (the platform is itself a tenant)
├── helm-charts/      # Custom, versioned Helm charts (porkbun-webhook, tenant-envelope, ...)
├── cli/              # Go source for platformctl
├── observability/    # Dashboards-as-code (jsonnet sources and generated dashboards)
├── scripts/          # Operational helper scripts
├── tools/            # Repo tooling (chart index generation)
└── docs/             # Documentation; decision records under docs/adr/
```

## Chart Management & Publishing
The platform manages custom Helm charts in the `helm-charts/` directory. These are versioned and published automatically to a GitHub Pages-hosted Helm repository:

- **Helm Repo URL**: `https://jdwlabs.github.io/platform/`
- **Automation**: Managed by the `.github/workflows/release.yml` workflow, which packages charts and updates the repository index when a `<chart>-<version>` tag is pushed.

## Bootstrap surface

`platformctl` is the only entry point for cluster lifecycle operations.
It coordinates these four surfaces:

```
platformctl
  ├─ Helm exec ─────────────► Kubernetes API (argocd install in phase 1)
  ├─ Dynamic client ─────────► Kubernetes API (Applications, AppProjects, ApplicationSets)
  ├─ Vault HTTP API ─────────► Vault (init, unseal, kv-v2 read/write)
  └─ Embedded YAML ──────────► bootstrap/root-app.yaml (in-memory --branch patch)
```

All four surfaces are read by both `bootstrap` and `bootstrap verify`;
mutating phases (1–5) write to them. `bootstrap heal` subcommands target
specific surfaces directly to recover from known-bad states.

## ArgoCD Model

### Governance ApplicationSet (`bootstrap/governance-appset.yaml`)
- Scans `tenants/*/tenant.yaml` via git file generator.
- Renders `helm-charts/tenant-envelope` for each tenant.
- That chart creates the tenant's `<name>-services` ApplicationSet, and a
  `<name>-deployments` one when `deploymentRepo.url` is set. The platform tenant
  has no deployments repo, so it has only `platform-services`.

The two sets are split by who owns the source, not by domain: `services` is what
the platform runs for a tenant, `deployments` is what the tenant runs for itself
([ADR-0036](adr/0036-applicationsets-follow-tenant-and-source-repo.md)).

Two Applications belong to no set: `bootstrap`, the root that `platformctl`
applies, and `platform-crds`, which `bootstrap` owns.

`syncWave` in either list is written onto the Application but does not make one
Application wait for another. An Application that starts too early is retried a
few times, then waits for a new revision or a manual sync.

### `extraSourceRepos` and multi-source Apps

Each ApplicationSet gets its own project with only what it deploys.
`tenant-<name>-services` takes this repo, the `repo` and `namespace` of every
`services` entry, and the kinds those entries need
(`project.extraServiceResources` adds more). `tenant-<name>` takes
`deploymentRepo.url` and the workload namespaces, without `arc: true` ones
unless `project.runnerNamespaces` is set. The elevated platform tenant has no
deployments set and keeps one project. A deployments Application that needs
another source repo declares it:

```yaml
project:
  extraSourceRepos:
    - https://charts.example.com
```

ArgoCD rejects an Application whose source is not allowed with "repo not
permitted" errors.

### Services Deployment
Entries under `services` in `tenant.yaml`. Each is one of three kinds:

| Kind | Fields | Source |
|---|---|---|
| Remote chart | `chart`, `repo`, `revision` | a Helm repository |
| Chart in this repo | `chartPath`, `repo`, `revision` | `helm-charts/<chart>` |
| Raw manifests | `rawManifests: true` | only `tenants/<tenant>/services/<name>/postInstall/` |

The two chart kinds read `tenants/<tenant>/services/<name>/values.yaml`, and add
`postInstall/` when `postInstall: true`:

```yaml
# tenants/platform/tenant.yaml
services:
  - name: metrics-server
    chart: metrics-server
    repo: https://kubernetes-sigs.github.io/metrics-server/
    revision: 3.14.0
    namespace: metrics-server
    postInstall: false
    syncWave: 2
```

### Deployments ApplicationSet
Reads every `argocd/<env>/config.yaml` in the tenant's deployments repo and
creates one Application, `<tenant>-<name>`, per entry:

```yaml
# argocd/non/config.yaml
apps:
  - name: usersrole-non
    namespace: jdwlabs-non       # a namespace the tenant owns
    chartPath: charts/usersrole  # in the deployments repo
    syncWave: "1"
    valueFiles:                  # relative to chartPath
      - values.yaml
      - values-non.yaml
```

## Traffic Routing
Traffic flows through DNS ➜ Router (NAT) ➜ HAProxy ➜ NGINX Gateway Fabric (NodePort) ➜ Backend Pods.

```
┌─────────────────────────────────────────────┐
│                  Internet                   │
└─────────────────────────────────────────────┘
                       │                       
              DNS: *.jdwlabs.com               
              CNAME ➜ jdwlabs.com              
            A ➜ <router public IP>             
                       │                       
                       ▼                       
┌─────────────────────────────────────────────┐
│          Router (NAT/Port Forward)          │
│                                             │
│             :80  ➜ <haproxy>:80             │
│            :443 ➜ <haproxy>:443             │
└─────────────────────────────────────────────┘
                       │                       
                       ▼                       
┌─────────────────────────────────────────────┐
│       HAProxy (Static IP, bare-metal)       │
│                                             │
│         :80/:443  ➜  nginx-gateway          │
│         :8443     ➜  internal gateway (LAN) │
│         :6443     ➜  Kubernetes API         │
│           :50000    ➜  Talos API            │
│         :9000     ➜  HAProxy stats          │
└─────────────────────────────────────────────┘
                       │                       
        ┌──────────────┼──────────────┐        
        │              │              │        
        ▼              ▼              ▼        
┌─────────────┐ ┌─────────────┐ ┌─────────────┐
│   Control   │ │   Control   │ │    Worker   │
│    Plane    │ │    Plane    │ │    Node     │
│             │ │             │ │             │
│ :30180 HTTP │ │ :30180 HTTP │ │ :30180 HTTP │
│ :30543 HTTPS│ │ :30543 HTTPS│ │ :30543 HTTPS│
│ :6443  K8s  │ │ :6443  K8s  │ │             │
│ :50000Talos │ │ :50000Talos │ │             │
└──────┬──────┘ └──────┬──────┘ └──────┬──────┘
       │               │               │       
       └───────────────┼───────────────┘       
                       │                       
             kube-proxy (iptables)             
               routes to pod IP                
                       │                       
                       ▼                       
┌─────────────────────────────────────────────┐
│          nginx-gateway-fabric Pod           │
│         (DaemonSet, one per worker)         │
│                                             │
│               Terminates TLS                │
│        Routes via Gateway + HTTPRoute:      │
│                                             │
│         argocd.jdwlabs.com   ➜ :443         │
│         vault.jdwlabs.com    ➜ :8200        │
│          grafana.jdwlabs.com ➜ :80          │
└─────────────────────────────────────────────┘
                       │                       
                       ▼                       
┌─────────────────────────────────────────────┐
│             Backend Service Pod             │
│         (argocd, vault, grafana...)         │
└─────────────────────────────────────────────┘                          
```

```mermaid
graph TB
    Internet --> Router
    Router --> HAProxy
    HAProxy --> CP1[Control Plane 1]
    HAProxy --> CP2[Control Plane 2]
    HAProxy --> Worker
    CP1 --> Ingress
    CP2 --> Ingress
    Worker --> Ingress
    Ingress --> Backend
```

### Components Summary

| Component | Purpose |
| :--- | :--- |
| **HAProxy** | External Load Balancer (Bare-metal) |
| **NGINX Gateway** | Gateway API Controller (DaemonSet) |
| **HTTPRoute** | Per-service host-based routing |
| **Internal gateway** | Second Gateway, one replica, on HAProxy `:8443` (LAN and tailnet sources only), not forwarded by the router: admin pages for the LAN and tailnet ([OPERATIONS.md §1.5](OPERATIONS.md#15-internal-gateway-lan-and-tailscale-only)) |
