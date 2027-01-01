# Status signals

The cluster tells [Healthchecks.io](https://healthchecks.io/) which public
status checks are good. The public status page reads each check's state from
that service. Nothing comes in to the cluster.

Every five minutes the `status-signals` CronJob asks Prometheus for five
verdicts and calls `https://hc-ping.com/<ping-key>/<slug>` with an empty request
for each one that is currently 1. A bad, missing or stale verdict, or an error,
sends nothing, so silence turns the check red.

The service receives the check's name, the ping key and the time. Like any
site the cluster calls, it also sees the cluster's public IP address.

## What each public name means

| Check | Green means | Does not mean |
|---|---|---|
| `world-data` | The FWB world verdict (`fwb:world:ok`) reads good: no lost chunks or reported corruption, and a recent chunk count. | That players can join. Log-only corruption alerts do not reach it. |
| `backups` | The newest FWB world archive is recent, whole and counted (`fwb:backup:ok`). | A tested restore. Database backups are not part of it. |
| `crew-lab` | The console's front page answers inside the network, and at least 80% of the expected units are online. Expected means declared in the unit registry and not deliberately stopped. | That a person can join the lab, or that unit history is being saved. |
| `databases` | The production database primary answers queries, and one app answers its health check after running a query with its own credentials. | That every app can reach its database, that tables hold the right data, or anything about non-production databases. |
| `platform` | At least two API servers are up, at most one node is not Ready, and the gateway answers. | That any app works, or that it is reachable from outside. The gateway test loads the container app's page, so that one app being down also turns this check red. |

The verdicts are the `status:*:ok` recording rules in
[rules-status-signals.yaml](../tenants/platform/services/kube-prometheus-stack/postInstall/rules-status-signals.yaml).

## Timing

Each Healthchecks.io check has period 5 minutes and grace 15 minutes, so it
turns red about 20 minutes after its last ping. Rules that ride out restarts add
up to 10 minutes before a real outage stops the pings.

The daily FWB restart at 16:40 UTC leaves at most a short gap in the
`world-data` verdict, which the grace period covers.

## Switching on

The CronJob ships suspended, and its ExternalSecret is held under a file name
Argo CD does not read.

1. In Healthchecks.io, create the project `status` with five checks, slugs as in
   the table, each with period 5 minutes and grace 15 minutes.
2. Put the project's ping key in Vault at `status-signals`, property
   `healthchecks_ping_key`.
3. In one pull request, rename
   `tenants/platform/services/status-signals/postInstall/externalsecret.yaml.disabled`
   to `externalsecret.yaml`, and set `suspend: false` in `cronjob.yaml` beside it.
4. After the sync, check that each check has received a ping.

## Switching off

Set `suspend: true` in `cronjob.yaml` and merge. All five checks turn red about
20 minutes later, so pause them in Healthchecks.io first. The ExternalSecret can
stay.

## Undo

Revert the change that added the service. Removing the namespace waits for a
[deletion confirmation](TENANT-MODEL.md#confirming-a-deletion). Then delete the
Vault key and the Healthchecks.io project.

## The sender is failing

`StatusSignalsSenderFailing` means no run has succeeded for an hour. Read the
newest job's log: `kubectl -n status-signals logs job/<name>`. It prints one
line per check and never prints the key.

| Line | Look at |
|---|---|
| `query failed`, `error` | Prometheus, and the namespace's NetworkPolicy. |
| `good, but the ping failed` | Outbound 443, the key in Vault, and whether the check exists under that slug. |
| `no ping key` | The ExternalSecret. |

`bad`, `no data` and `stale` are not sender failures: the run succeeds and that
check is meant to turn red.
