# Status Page Design

Research note for public and internal status pages. **Observed**: queried
live 2026-12-24 around 07:56 UTC via the `monitoring` Prometheus service.
**Docs**: current upstream documentation. **Judgement**: recommendation or
inference. Public pages never show internal hostnames, IPs, ports, namespaces,
or admin tools.

## 1. Recommendation and content split

**Judgement.** Run a small VPS at a different provider from the home network,
hosting Gatus for the public page plus a second, detailed page reachable only
over Tailscale. Do not host either page behind the cluster gateway: all public
ingress, admin UIs, storage, and Proxmox/Talos share the home site
([GATEWAY-EXPOSURE.md](GATEWAY-EXPOSURE.md)), so a cluster, router, or ISP
outage would take an in-cluster page down too.

- **Public:** plain-language state only — FWB Minecraft (Join, World data,
  Backups current), FWB map, Crew Lab, jdwlabs apps/API, and high-level
  platform availability. No TPS, sizes, error text, targets, or node/DB/Argo
  CD details.
- **Internal:** all §2 signals, including TPS, join stage, chunk ledgers,
  backup ages/sizes, crew fleet/event-store state, CNPG, nodes, API servers,
  and Argo CD. Protect with Tailscale ACLs.
- **Maintenance:** show the nightly 16:40 UTC FWB restart as a recurring
  window once its expected duration is confirmed; suppress only that short
  window, not longer failures.

## 2. Components and observed signals

Queries below returned series unless marked as a gap.

| Component | Live signal (PromQL selector) | Value / gap |
|---|---|---|
| FWB join | `probe_success{job="probe/jdwillmsen-prd/jdwillmsen-minecraft-fwb-prd-nethernet"}`, `mc_joinprobe_joinable`, `mc_joinprobe_stage`, `mc_joinprobe_play_status` (job `jdwillmsen-minecraft-fwb-prd-join-probe`) | Probe/joinable/stage = 1; play status = -1 (does not prove an in-game join). `minecraft_status_healthy` = 0 despite healthy join/TPS, and `minecraft_status_players_online_count`/`minecraft_status_response_time_seconds` are absent although a dashboard references them: do not use `minecraft_status_healthy` until reconciled. |
| FWB server | `mc_agent_server_tps`, `mc_agent_connected`, `mc_agent_session_established_timestamp_seconds` | TPS ≈ 19.997; connected = 1. Internal detail only. |
| FWB world | `mc_console_bridge_world_corruption_detected`, `mcmap_world_chunks_lost`, `mcmap_world_chunks_missing`, `mcmap_world_census_last_success_timestamp_seconds` | Corruption = 0; loss/missing series exist for overworld, nether, end and read 0. Chunk loss is a sticky ledger [runbook](https://github.com/jdwillmsen/jdw-deployments/blob/main/charts/minecraft-fwb/README.md); freshness and acknowledgement must be handled explicitly. |
| FWB backups | `backup_last_success_timestamp_seconds{backup_job="jdwillmsen-minecraft-fwb-prd-backup",artifact="world"}`, `backup_max_age_seconds`, `backup_state_reported`, `backup_last_artifact_bytes`, `backup_retention_*` | Series exist; max age 172800 s (48 h), state reported = 1, newest world archive ≈ 899 MB. Proves freshness/size, not restoreability; archive-shrink/retention alerts remain separate. |
| FWB map | `mcmap_render_last_success_timestamp_seconds`, `mcmap_snapshot_last_success_timestamp_seconds`, `mcmap_history_last_success_timestamp_seconds`; public `https://fwb.prd.jdwlabs.com/` | Metrics exist; no `probe_success` targets this hostname, and its route is absent from this repo (follow-up in GATEWAY-EXPOSURE.md). |
| Crew Lab | `crew_fleet_units_online`, `crew_fleet_unit_health`, `crew_event_store_degraded`, `crew_prune_last_run_ok`, `crew_fleet_unit_state`; job `crew-control`; public `https://crew.prd.jdwlabs.com/` | Units online = 26, degraded = 0, prune ok = 1. Gap: no join/console `probe_success`, and multiple `crew_fleet_units` values leave the expected count ambiguous. No backup signal by design ([README](https://github.com/jdwillmsen/jdw-deployments/blob/main/charts/crew-lab/README.md)). |
| jdwlabs apps/API | `up{namespace=~"jdwlabs.*"}` | Only identity-service, profile-service, usersrole are scraped (both environments, all 1). No scrape or blackbox probe exists for authui, usersui, rolesui, container, servicediscovery, or any jdwlabs hostname. Use external anonymous HTTP checks with defined status/body; never auth or mutate. |
| Platform | `kube_node_status_condition{condition="Ready"}`, `up{job="kubelet"}`, `up{job="apiserver"}`, `probe_success{target=~"kube-api-lb|gateway-https-lb"}`, `argocd_app_info`, `cnpg_collector_up`, `cnpg_collector_last_collection_error`, `cnpg_pg_replication_lag`, `backup_last_success_timestamp_seconds{backup_job=~"postgres-backup|litellm-db-backup"}` | 8 nodes Ready, 8 kubelets, 3 apiservers, LB probes = 1; Argo CD jobs up = 1, none out of sync, one unrelated `dotablaze-tech-clipbot-non` app Degraded; CNPG up = 1, collection errors = 0, replication-lag series exist, DB backup max age 28800 s (8 h), state reported = 1. All vanish in a total outage: only external probes prove public availability. No end-to-end DB read probe exists. |

## 3. Options compared

| Option | Cost/licence | Incident posts & history | Uptime % | Maintenance | Subscriptions | Upkeep / fit |
|---|---|---|---|---|---|---|
| **Gatus** | Apache-2.0 self-hosted ([LICENSE](https://github.com/TwiN/gatus/blob/master/LICENSE)); Cloud pricing unverified (page did not render). | Docs: announcements for incident communications (`outage`/`warning`/`information`/`operational`/`none`), markdown, archived past announcements; result history in memory/SQLite/Postgres ([README](https://github.com/TwiN/gatus#announcements)). | Docs: uptime/response-time badges and API for 1h, 24h, 7d, 30d. | Docs: recurring global `start`/`duration`/`timezone`/`every` and per-endpoint `maintenance-windows`; fits nightly 16:40 UTC. | None found. | Single Go binary, config as code; pull checks plus token-authenticated external pushes with heartbeat failures and alerts ([push docs](https://gatus.io/docs/monitoring-push-based)). Status-page docs rendered only metadata: confirm custom-domain/multi-page setup when implementing. |
| **Uptime Kuma** | MIT self-hosted ([docs](https://uptime.kuma.pet/docs)). | Status pages and monitor history; no dedicated incident-post workflow found in the docs index. | Badges and uptime APIs ([Badge](https://uptime.kuma.pet/docs/Badge)). | GUI schedules suppress notifications and show a status-page message; recurring windows supported ([Maintenance](https://uptime.kuma.pet/docs/Maintenance)). | None found. | Friendly GUI, Node/SQLite; push monitors documented by the [Terraform provider](https://registry.terraform.io/providers/breml/uptimekuma/latest/docs/resources/monitor_push) (20 s minimum), but no dedicated official Push doc page found. Best if GUI maintenance editing matters more than incident writeups. |
| **Upptime** | MIT, free; GitHub Actions/Issues/Pages ([How it works](https://upptime.js.org/docs/), [FAQ](https://upptime.js.org/docs/faq)). | GitHub Issues auto-open/close incidents (short ones deleted by default); site/graphs on GitHub Pages. | Generated uptime/response graphs and badges. | Manual issue labelled `maintenance` with start/end HTML comment ([docs](https://upptime.js.org/docs/scheduled-maintenance)); no native recurring scheduler found. | None found; GitHub notifications only. | Low server upkeep, but tied to GitHub, 5-minute Actions minimum, private-repo publishing needs a proxy, and poor fit for private cluster signals. |
| **Cachet v3** | Open source self-hosted ([Introduction](https://cachethq.io/docs/v3.x/introduction)); free per docs; licence file unverified. | Best editorial workflow: components, incident posts/updates/statuses, pinning ([Incidents](https://cachethq.io/docs/v3.x/guide/incidents)). | No automatic uptime metric; metrics are arbitrary values ([Metrics](https://cachethq.io/docs/v3.x/guide/metrics)). | Schedule lifecycle with affected components ([Schedules](https://cachethq.io/docs/v3.x/guide/schedules)). | Yes: verified email subscribers notified on incidents/maintenance ([Subscribers](https://cachethq.io/docs/v3.x/guide/subscribers)); needs mail and queue worker. | No built-in monitoring: needs a custom collector/API integration plus app, DB, queue, and mail upkeep. Docs call v3 incomplete and warn to host on independent infrastructure. |
| **Grafana panels** | Grafana OSS self-hosted free; Cloud/IRM paid ([IRM](https://grafana.com/docs/grafana-cloud/alerting-and-irm/irm/)); Cloud pricing unchecked. | Status-history/state panels; no editorial incident posts in OSS ([status history](https://grafana.com/docs/grafana/latest/visualizations/panels-visualizations/visualizations/status-history/)). | Only custom queries/panels; no native status-page uptime % found. | Mute timings/silences suppress notifications, not evaluation; no maintenance banner ([mute timings](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/mute-timings/)). | None for visitors; alert notifications only. | Shared external dashboards are read-only links with tag-annotation exposure concerns ([sharing docs](https://grafana.com/docs/grafana/latest/visualizations/dashboards/share-dashboards-panels/)); on-cluster fails independence, Cloud adds cost/export. |
| **Custom page** | Engineering time plus hosting. | Build everything. | Build and store checks. | Build. | Build mail/consent. | Only for bespoke branding/workflow; otherwise extra maintenance and outage-testing burden for little gain. |

**Judgement.** Gatus is the default: one config-driven process, pull checks
plus authenticated push, heartbeat failure on missed pushes, recurring
maintenance, archived announcements, and local persistence on the VPS. Use
Cachet only if non-engineer incident editing and email subscribers are firm
requirements, at the cost of a custom collector and higher upkeep.

## 4. Hosting and data flow

```
VPS: public Gatus (443) + Tailscale-only internal page
  ├─ pulls existing public HTTP/TCP endpoints and game ports (no new home ingress)
  └─ receives outbound HTTPS pushes from an in-cluster collector (existing egress)
```

**Observed:** cluster, storage, ingress, and admin UIs share the home site;
tenant egress already exists. The VPS needs only public 443, a provider
firewall, and persistent SQLite storage for history/announcements. The
collector posts to `/api/v1/endpoints/{key}/external` with a bearer token from
Vault, never git or a public payload; internal detail goes only to the
Tailscale listener, over a separate token/page. Admin access is Tailscale or
provider console, not open SSH. The VPS pulls public targets, so no new home
inbound port is opened. Gatus heartbeat creates a failed result/alerts when
pushes stop; stale/missing data must show failed or unknown, never green.
Monitor the status host externally: it cannot report its own outage. Rehearse
collector-stop and cluster-outage cases.

## 5. Follow-up work

| Title | Scope | Done when | Risk |
|---|---|---|---|
| Host independent status service | VPS/provider, TLS/DNS, persistent disk, firewall, Tailscale ACL, separate internal page, Vault push token. | Survives cluster/gateway outage simulation; internal page tailnet-only; no new home port; token not in git. | R3 (DNS, secrets, exposure) |
| Add missing public probes | Anonymous read-only URL/status/body checks for five unscraped apps, API endpoints, FWB map, Crew Lab console; use external checker and blackbox where useful. | Every public component has pass/fail tests; no auth/mutations; no internal targets public. | R3 (production monitoring) |
| Repair FWB status metrics | Reconcile absent/mismatched `minecraft_status_*`; define canonical join/world/backup contract. | Dashboards, alerts, exporter agree; no false healthy/down. | R3 (production monitoring) |
| Add Crew Lab and DB checks | Independent join/console checks, expected unit count, read-only DB/app path; state no-backup rule for Crew Lab. | Outages visible externally; unit count unambiguous; DB failure not inferred only from in-cluster collectors. | R3 (production monitoring) |
| Build outbound collector | Map approved signals to external pushes; redact public payload; ≤60 s heartbeat; explicit no-data handling. | Pushes work over 443; failures degrade page; stopped collector degrades page; public render contains no internal names/IPs/admin tools. | R3 (secrets, production) |
| Incident/maintenance runbook | Severity/update cadence, announcement templates, 16:40 UTC duration/grace, ack/override, editor workflow, status-host-down procedure. | Dry run covers restart, world loss, app outage, collector outage; owner approves public wording. | R1 docs; deploy config R3 |

Operational procedure and paper dry-run steps: [Status Page Incident and
Maintenance Runbook](STATUS-PAGE-RUNBOOK.md).

Existing dependency: admin UIs remain internet-exposed until the Tailscale-only
plan lands; the public page must never link them.

## 6. Open questions and recommendations

| Question | Recommendation |
|---|---|
| Status host and domain? | Small VPS at a different provider/region; `status.jdwlabs.com` if the wildcard DNS setup preserves an explicit record, else a dedicated status domain. DNS/Vault changes need owner approval. |
| Public detail level? | Publish Join / World data / Backups current only; hide TPS, sizes, targets, CNPG, nodes, Argo CD. |
| Email subscriptions? | Defer; Gatus has none found. Add Cachet only if required, or choose it up front for editorial/subscriber needs. |
| Who edits incidents, and where? | Start with reviewed git announcements plus runbook. If non-engineers must publish live without a PR, choose Cachet. |
| Expected FWB restart duration? | Owner confirms normal downtime/grace; then set the recurring 16:40 UTC window without masking longer failures. |
| Public history window? | Show 24h/7d first; retain raw results at least 30 days, then decide 30d uptime after measuring storage. |
| Include proving-grounds? | Leave the test server off the public page unless external testers depend on it; optionally include internally. |
| Status host dies? | Missing/stale appears failed or unknown, never operational; use an external dead-man check and rehearse failure. |
