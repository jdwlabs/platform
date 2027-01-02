# Platform

[![Validate](https://github.com/jdwlabs/platform/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/jdwlabs/platform/actions/workflows/validate.yml)
[![Release Charts](https://github.com/jdwlabs/platform/actions/workflows/release.yml/badge.svg?branch=main)](https://github.com/jdwlabs/platform/actions/workflows/release.yml)
[![Release platformctl](https://github.com/jdwlabs/platform/actions/workflows/release-platformctl.yml/badge.svg)](https://github.com/jdwlabs/platform/actions/workflows/release-platformctl.yml)
[![License](https://img.shields.io/badge/License-PolyForm%20NonCommercial%201.0-blue)](https://polyformproject.org/licenses/noncommercial/1.0.0/)

Tenant-centric Kubernetes GitOps platform managed by ArgoCD: this repository declares every tenant's namespaces, security baseline and shared services, and a merge to `main` deploys them.

## Architecture

```mermaid
flowchart TD
    subgraph repo["jdwlabs/platform (this repo)"]
        bootstrap["bootstrap/ root Application + governance ApplicationSet"]
        tenants["tenants/name/ tenant.yaml + per-service values"]
        envelope["helm-charts/tenant-envelope"]
        charts["helm-charts/ custom charts"]
        cli["cli/ platformctl"]
    end
    deployrepo["Tenant deployments repository"]
    argocd["ArgoCD"]
    appsets["Per-tenant ApplicationSets: services + deployments"]
    apps["ArgoCD Applications"]
    ns["Tenant namespaces"]

    bootstrap --> argocd
    tenants --> argocd
    argocd --> appsets
    tenants --> envelope
    envelope --> appsets
    appsets --> apps
    tenants --> apps
    charts --> apps
    deployrepo --> apps
    apps --> ns
    cli -.-> argocd
```

ArgoCD syncs `main`, so merging is deploying. The `governance` ApplicationSet scans `tenants/*/tenant.yaml` and renders `helm-charts/tenant-envelope` once per tenant; that chart creates the tenant's AppProjects plus its `services` and `deployments` ApplicationSets, which read values from this repository or from the tenant's deployments repo. The platform itself is a tenant: `tenants/platform/tenant.yaml` and `tenants/platform/services/`.

Every tenant inherits a baseline from `helm-charts/tenant-envelope` without configuring it: AppProjects scoped to its own repos and namespaces, Pod Security Standards labels, default-deny network policies, resource quotas, limit ranges, priority classes and its slice of the observability stack.

## Structure

- `bootstrap/` - ArgoCD root Application, governance ApplicationSet, AppProjects, and CRD bootstrap
- `tenants/` - Per-tenant configurations (`tenant.yaml` + per-service values under `tenants/<name>/services/`)
- `tenants/platform/services/` - Shared infrastructure apps (Vault, cert-manager, nginx-gateway-fabric, etc.) — the platform itself is modeled as a tenant
- `helm-charts/` - Custom and vendored Helm charts (kubelet-serving-cert-approver, litellm-helm, porkbun-webhook, tenant-envelope, db-ui, truenas-csi)
- `cli/` - Go source for `platformctl`
- `observability/` - Dashboards-as-code (jsonnet sources and generated dashboards)
- `scripts/` - Operational helper scripts
- `tools/` - Repo tooling (chart index generation, CI checks)
- `tests/` - Test fixtures for Prometheus rules, Alertmanager routing and the tenant-envelope chart
- `docs/` - Architecture and onboarding documentation; decision records under `docs/adr/`

`tests/runbook-links/` opens every alert `runbook_url` in the tree, including the rules the pinned kube-prometheus-stack chart renders. Links into this repo's `docs/*.md` are checked against the checked-out headings, so a pull request can add the section it points at. A 404 or 410 fails unless that rule and URL are already listed in `known-dead.txt`; a listed pair that opens again, or is no longer used, also fails, so the list can only shrink. The same shrinking list covers repo rules that still have no link. A timeout, 429 or 5xx is printed as a warning and does not fail the job.

## Stack

Chart versions are pinned in `tenants/platform/tenant.yaml`.

| Component | Role |
| --- | --- |
| Argo CD | Deploys everything in this repository |
| NGINX Gateway Fabric | Gateway API ingress |
| Cilium | Network policy enforcement |
| Vault and External Secrets | Secrets |
| cert-manager | TLS certificates |
| CloudNativePG | PostgreSQL |
| Longhorn and TrueNAS CSI | Storage |
| Prometheus, Loki, Tempo and Grafana | Metrics, logs, traces and dashboards |
| `platformctl` | Go CLI for bootstrap and day-2 work |

## Tenants

| Tenant | GitHub Org | Deployment Repo | Purpose |
|---|---|---|---|
| [jdwlabs](https://github.com/jdwlabs) | [jdwlabs](https://github.com/jdwlabs) | [deployments](https://github.com/jdwlabs/deployments) | Workload Tier (AI & Browser-Automation) |
| [dotablaze-tech](https://github.com/dotablaze-tech) | [dotablaze-tech](https://github.com/dotablaze-tech) | [deployments](https://github.com/dotablaze-tech/deployments) | Workload Tier (Distributed Services) |
| [jdwillmsen](https://github.com/jdwillmsen) | [jdwillmsen](https://github.com/jdwillmsen) | [jdw-deployments](https://github.com/jdwillmsen/jdw-deployments) | Workload Tier (Personal: Game Servers) |
| [platform](https://github.com/jdwlabs/platform) | [jdwlabs](https://github.com/jdwlabs) | [platform](https://github.com/jdwlabs/platform) | Infrastructure Tier (Core Governance) |

## Reuse this

- `helm-charts/tenant-envelope/` - The per-tenant baseline (AppProject, namespace labels, quotas, limit ranges, network policies, priority classes, observability slice). It needs ArgoCD, the Gateway API and Cilium in the cluster. Change the defaults in `helm-charts/tenant-envelope/values.yaml` and your own `tenant.yaml`.
- `bootstrap/root-app.yaml` and `bootstrap/governance-appset.yaml` - The pattern "one ApplicationSet scans `tenants/*/tenant.yaml` and renders a chart per tenant". Change `repoURL`, `targetRevision` and the source repos allowed by the AppProjects under `bootstrap/argocd/projects/`.
- `tenants/<name>/` layout plus `docs/ONBOARDING.md` - How to add a tenant. Change the GitHub orgs, deployment repo URLs, namespace names and Vault paths.
- `cli/` - `platformctl tenants validate` only reads this repository, so it works anywhere. `platformctl tenants verify-secrets` also needs a Vault to check against. The cluster-facing commands assume this lab's Vault, storage and Grafana; trim `cli/internal/` before reusing them.
- `observability/` - Dashboards-as-code: jsonnet sources and the generated dashboard JSON. Change datasource UIDs and scrape target names.
- `tools/` - CI gates such as `tools/check-image-pins.py`, which fails any image reference without a digest. Reuse it wherever images are declared in git and edit `tools/image-pin-allowlist.yaml` for exceptions.

Whatever you reuse, replace the GitHub orgs, `repoURL`s, DNS names, chart version pins and Vault/ExternalSecret paths. They are all specific to this lab. The licence allows noncommercial use only.

## DNS

The `jdwlabs.com` zone is hosted at Porkbun. Cluster-side records are covered in [Bootstrap §6](docs/BOOTSTRAP.md#6-dns-records). The mail records are set by hand and documented in [Mail Forwarding](docs/MAIL-FORWARDING.md).

## Docs

- [Bootstrap Guide](docs/BOOTSTRAP.md) — install `platformctl` + first-time cluster setup
- [Operations Manual](docs/OPERATIONS.md) — day-2 ops, troubleshooting, CI mode
- [platformctl Reference](docs/PLATFORMCTL.md)
- [Mobile Access](docs/MOBILE-ACCESS.md) — Headlamp login from a phone
- [Mail Forwarding](docs/MAIL-FORWARDING.md) — jdwlabs.com role addresses, SPF and DMARC
- [Architecture](docs/ARCHITECTURE.md)
- [Tenant Model](docs/TENANT-MODEL.md)
- [Onboarding Guide](docs/ONBOARDING.md)
- [Status Page Incident and Maintenance Runbook](docs/STATUS-PAGE-RUNBOOK.md)
- [Status signals sent to the public status page](docs/STATUS-SIGNALS.md)
- [Observability: Dashboards-as-Code & Multi-Tenancy](docs/observability/DASHBOARDS-AND-MULTITENANCY.md) — design proposal
- [Contributing](CONTRIBUTING.md)

Merging to `main` deploys: ArgoCD's `bootstrap` Application and the per-tenant ApplicationSets generated from `tenants/*/tenant.yaml` all watch this repository.

Sibling repos: [jdwlabs/apps](https://github.com/jdwlabs/apps), [jdwlabs/deployments](https://github.com/jdwlabs/deployments), [jdwlabs/platform](https://github.com/jdwlabs/platform), [jdwlabs/infrastructure](https://github.com/jdwlabs/infrastructure).
