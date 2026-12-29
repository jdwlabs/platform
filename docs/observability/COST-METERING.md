# Namespace cost metering

The **Namespace Cost** dashboard shows each namespace's share of CPU, memory and
storage, and an estimate of the electricity it uses. It is a homelab allocation
aid, not billing data.

## Metrics

| Series | Labels | Meaning |
| --- | --- | --- |
| `namespace:cpu_usage_share:ratio` | `namespace`, `tenant` | Share of CPU time spent on the node VMs |
| `namespace:memory_usage_share:ratio` | `namespace`, `tenant` | Share of memory in use on the node VMs |
| `namespace:storage_request_share:ratio` | `namespace`, `tenant` | Share of requested volume capacity |
| `namespace:nas_storage_request_share:ratio` | `namespace`, `tenant` | Same, for NAS-backed claims only |
| `namespace_resource:estimated_power_watts` | `namespace`, `tenant`, `resource` | Watts by `cpu`, `memory`, `storage` or `outside` |
| `namespace:estimated_power_watts` | `namespace`, `tenant` | Sum of the above |
| `namespace:estimated_cost_usd_per_hour` | `namespace`, `tenant` | Watts at the configured rate |
| `cluster:estimated_power_watts:sum`, `cluster:estimated_cost_usd_per_hour:sum` | none | Totals, computed independently of the rows |

`tenant` comes from the `platform.jdwlabs.io/tenant` namespace label and is
absent where a namespace has none. Two rows are not namespaces: `(system)` is
node CPU and memory used outside containers, and `(outside cluster)` is
hypervisor overhead plus VMs that are not Kubernetes nodes.

## Model

- A host draws `idle + (max - idle) * CPU utilisation`.
- The cluster's part of a host is its node VMs' CPU time over the host's CPU
  time, so idle draw follows usage.
- That compute power is split between namespaces by CPU share and memory share,
  weighted by `homelab:cost_cpu_weight:ratio`.
- NAS power is split across NAS-backed claims by requested bytes. Anything else
  the NAS serves, such as VM disks, is therefore charged to those claims.

Nothing measures wall power. The watts per host are estimates, scaled so that a
normal week adds up to the one reading there is: 375 W for the rack on
2026-11-06. About 34 W of that is the switch and the UPS, which the totals leave
out. Which devices that reading covers was never confirmed. Expect ±25% on the
total and ±50% on one host. GPU load is not modelled and would add several
hundred watts while busy. Shares are far more reliable than the dollar figures.

If a host's exporter is down, that host's power is missing, idle draw included,
and the totals drop without a warning until it reports again.

## Configuration

Everything that is not measured is in
[rules-cost-config.yaml](../../tenants/platform/services/kube-prometheus-stack/postInstall/rules-cost-config.yaml):
the electricity rate, the CPU weight, idle and maximum watts
per host, the NAS draw, and which host each node VM runs on. Update the node
mapping when a node is added or moved; an unmapped node's power lands in
`(outside cluster)`.

The rate is $0.1864 per kWh, the US average residential price for October 2026
(EIA Electric Power Monthly, Table 5.6.A, preliminary). To use your own, divide
the bill total without its fixed charges by the kWh billed. The dashboard's
month-to-date figures apply the current rate to the whole month; the
`*_cost_usd_per_hour` series keep the rate that applied when they were recorded.

## Month-to-date

Prometheus keeps about 15 days, so the dashboard cannot add up a whole month. It
averages the samples held since the 1st and multiplies by the hours elapsed, and
shows how many days of data that rests on. A finance service that needs exact
monthly figures has to store its own periodic totals.
