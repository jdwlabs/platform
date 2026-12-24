# Status Page Incident and Maintenance Runbook

**Template wording below is a proposal until the owner approves it.** The
status-page host, domain, publishing tool, access path, and external fallback
are **To be decided**; use the approved choices when this runbook is put into
operation. Never put internal hostnames, IPs, secrets, player names, or admin
details on the public page.

## Quick reference

| Severity | Public meaning | Post/update cadence |
|---|---|---|
| SEV 1 — critical | A core service is broadly unavailable, or world data may be lost or damaged. | Post as soon as confirmed; update at least every 30 minutes. |
| SEV 2 — major | A major feature or service is unavailable for many users, with no known data loss. | Post as soon as confirmed; update at least hourly. |
| SEV 3 — minor | Limited impact, degraded behavior, or a single non-core feature is affected. | Post when useful; update at least every 4 hours while active. |
| Maintenance | Planned, bounded interruption with known affected services and timing. | Announce before the window; update at start, if it runs beyond expectation, and at completion. |

Cadence is the maximum gap between updates while an incident remains active.
If there is no change, say that investigation continues. Use UTC and plain
language. Severity and cadence are proposed operating defaults for owner
approval.

## Publish an incident

1. Confirm the affected public component and user impact using available
   evidence. If uncertain, say what is unknown; do not call it healthy.
2. **Who posts incidents: open question for the owner.** Until answered,
   publication ownership and the approved editor list are **To be decided**.
3. Acknowledge an automatic status promptly with a human incident update.
   Confirmed impact wins over a green automatic check. If the signal is stale,
   contradictory, or clearly wrong, mark the public state unknown/degraded,
   explain the check is being verified, and record the decision in the
   announcement. Only an authorized editor may override it; restore automatic
   reporting after the signal is verified. Exact control and audit mechanism:
   **To be decided** with the host/tool.
4. Use the incident template below, update at the severity cadence, then post
   resolved only after recovery is verified. Avoid promising an ETA unless it
   is confirmed.

### Announcement templates

Replace bracketed text with confirmed, public-safe details.

| State | Template |
|---|---|
| Investigating | **We’re investigating [service/feature].** Some people may be unable to [plain impact]. We’ll share another update by [UTC time]. |
| Identified | **We found the cause of [service/feature] trouble.** [Plain explanation of impact and current action, without internal details.] We’ll share another update by [UTC time]. |
| Monitoring | **[Service/feature] is working again, and we’re checking that it stays that way.** [Any remaining limitation.] We’ll update by [UTC time]. |
| Resolved | **The problem with [service/feature] is fixed.** It affected [plain impact] from [start UTC] to [end UTC]. [Mention confirmed data impact, or say none was found.] |
| Planned maintenance | **Planned work on [service/feature] starts [date/time UTC] and is expected to last [owner-confirmed duration].** It may be unavailable during that time. We’ll post if the work runs longer. |

## FWB daily restart and maintenance

The recurring FWB restart window begins at **16:40 UTC**, as recorded in
[status-page-design.md, §1](status-page-design.md#1-recommendation-and-content-split).
The design doc requires confirming the expected duration before configuring a
window. **Normal restart length is an open question for the owner.** Until
confirmed, do not invent a duration or suppress checks for a guessed interval;
publish a maintenance notice with the expected duration left pending owner
confirmation. The exact scheduling control is **To be decided** with the host.

- Before: confirm what is affected, the owner-approved duration, and whether
  an incident is already active. Announce the UTC window in advance.
- At 16:40 UTC: post that the restart has begun. Treat impact beyond the
  confirmed window as an incident, not routine maintenance.
- After: verify service recovery, post monitoring, then resolved. If recovery
  is not verified, keep the incident active and continue the normal cadence.

## Editor access and status-host outage

Only owner-designated editors may publish or override statuses. **Who is
authorized to edit and who posts incidents are open owner decisions.** Until
decided, editor identities, access method, and credential recovery are **To be
decided**. Editors should use least privilege and publish only verified,
public-safe information.

If the status page itself is unreachable, do not treat that as proof that
services are down or healthy. Verify the page from an independent connection
and check the host through its approved external monitoring path. The host,
monitor, alternate announcement channel, and recovery steps are all **To be
decided**. Once available, publish a status-host incident with the known
start/end times and any confirmed loss of status visibility. Do not disclose
private access details.

## Dry-run checklist

These are paper exercises; no dry run is claimed as completed. For each
scenario, name the public impact, choose severity, draft the first update,
identify the next update deadline, decide how automatic status is handled,
and state the recovery evidence needed before resolution. Do not invent
commands, destinations, or account names.

| Scenario | Paper walkthrough and ambiguity check |
|---|---|
| Scheduled restart | At 16:40 UTC the restart begins. Publish planned maintenance using only the owner-confirmed duration. If duration is not confirmed, the template cannot be completed: keep the recurring suppression unset and ask the owner for the duration before announcing an estimate. If service is still unavailable after the confirmed window, change to an incident and apply its severity cadence. Resolve only after join/service recovery is verified. |
| World loss | A world-loss signal or report is credible but not yet fully assessed. Treat possible data loss as SEV 1; say world data may be affected, avoid naming players or internal signals, and update within 30 minutes even if scope remains unknown. Acknowledge/override a green automatic state because confirmed evidence takes precedence; record why. Do not claim recovery until world integrity and the owner-approved recovery outcome are verified. If data loss is ruled out, correct the announcement plainly. |
| App outage | A public app is confirmed unavailable. Use SEV 2 unless impact is limited to one non-core feature (SEV 3); name the app in user terms, not its internal service. If an automatic check disagrees, verify from an independent public path and mark unknown/degraded meanwhile. Update hourly for SEV 2 or every 4 hours for SEV 3; resolve after a successful public-path check. |
| Collector outage | Monitoring pushes stop, so reported status may be stale. Do not leave the affected component green: mark it unknown/degraded, say monitoring data is delayed, and investigate the collector separately from service health. Use SEV 2 only if user-facing impact is confirmed; otherwise SEV 3 for loss of visibility. Follow that cadence, restore automatic reporting after fresh data is verified, and do not resolve a service incident based only on the collector recovering. |

## Owner decisions needed

- What is the normal FWB restart duration, including any grace before treating
  it as an incident?
- Who posts incidents, and which people may edit or override the page?
- Which independent status host, domain, publishing tool, access path, external
  monitor, and alternate announcement channel are approved?
- Are the proposed severity levels, update cadences, and template wording
  approved?
