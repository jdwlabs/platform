# Status Page Incident and Maintenance Runbook

**The owner approved the severity levels, update times, restart window, posting
rules and public wording below on 2026-12-27.** No status page exists yet. The
host, domain, publishing tool, access path, outside monitor and fallback channel
are still open; see [Still open](#still-open). Never put internal hostnames, IPs,
secrets, player names, or admin details on the public page.

## Quick reference

| Severity | Public meaning | Post/update cadence |
|---|---|---|
| SEV 1 (critical) | A core service is broadly unavailable, or world data may be lost or damaged. | Post as soon as confirmed; update at least every 2 hours. |
| SEV 2 (major) | A major feature or service is unavailable for many users, with no known data loss. | Post as soon as confirmed; update at least every 4 hours. |
| SEV 3 (minor) | Limited impact, degraded behavior, or a single non-core feature is affected. | Post when useful; update at least once a day while active. |
| Maintenance | Planned, bounded interruption with known affected services and timing. | Announce before the window; update if it runs beyond expectation, and at completion. |

Cadence is the maximum gap between updates while an incident remains active. It
is set to what one person can keep up overnight, because a missed promise reads
worse than a slower one. If there is no change, say that investigation
continues. Use UTC and plain language.

## Who posts and edits

- **Only the owner posts incidents.** An agent may draft an update; the owner
  approves each post before it goes out.
- **Only the owner edits or overrides the page**, through a reviewed git change.
  Where that change lands depends on the publishing tool, which is still open.
- Publish only verified, public-safe information.

## Publish an incident

1. Confirm the affected public component and user impact using available
   evidence. If uncertain, say what is unknown; do not call it healthy.
2. Choose the severity and draft the first update from a template below. The
   owner approves and posts it.
3. Acknowledge an automatic status promptly with a human incident update.
   Confirmed impact wins over a green automatic check. If the signal is stale,
   contradictory, or clearly wrong, mark the public state unknown/degraded,
   explain the check is being verified, and record the decision in the
   announcement. Restore automatic reporting after the signal is verified. The
   exact override control depends on the publishing tool.
4. Update at the severity cadence, then post resolved only after recovery is
   verified. Avoid promising an ETA unless it is confirmed.

### Announcement templates

Replace bracketed text with confirmed, public-safe details.

| State | Template |
|---|---|
| Investigating | **We’re investigating [service/feature].** Some people may be unable to [plain impact]. We’ll share another update by [UTC time]. |
| Identified | **We found the cause of [service/feature] trouble.** [Plain explanation of impact and current action, without internal details.] We’ll share another update by [UTC time]. |
| Monitoring | **[Service/feature] is working again, and we’re checking that it stays that way.** [Any remaining limitation.] We’ll update by [UTC time]. |
| Resolved | **The problem with [service/feature] is fixed.** It affected [plain impact] from [start UTC] to [end UTC]. [Mention confirmed data impact, or say none was found.] |
| Planned maintenance | **Planned work on [service/feature] starts [date/time UTC] and is expected to last [owner-confirmed duration].** It may be unavailable during that time. We’ll post if the work runs longer. |

### Ready-made texts

| Situation | Text |
|---|---|
| Daily FWB restart | **The FWB server restarts every day at 16:40 UTC.** It is usually back within 5 minutes. If it is still down at 16:55 UTC, we’ll post an update here. |
| Possible world loss | **We’re investigating a problem with the FWB world.** Some recent building or items may be affected. We don’t know the extent yet. We’ll share another update by [UTC time]. |
| App outage | **We’re investigating a problem with [app name].** Some people may be unable to open it or sign in. We’ll share another update by [UTC time]. |
| Monitoring delayed | **Our monitoring data is delayed, so the status shown here may be out of date.** We have no reports of a service problem. We’ll share another update by [UTC time]. |

Use "We have no reports of a service problem" only when it is true.

## FWB daily restart and maintenance

FWB restarts every day at **16:40 UTC**
([status-page-design.md, §1](status-page-design.md#1-recommendation-and-content-split)).
It is usually back within 5 minutes. The maintenance window is **16:40 to 16:55
UTC**, which leaves room for a countdown when players are online and for a second
restart. Suppress checks for that window only.

- The daily text above is a standing notice, so a normal restart needs no post.
- Before 16:40: if an FWB incident is already open, keep it open. The window
  must not hide it.
- At 16:55 UTC: if FWB still can't be joined, it is an incident, not maintenance.
  Post it and follow its severity cadence.
- Other planned work: use the planned maintenance template, with a duration the
  owner confirmed.

## Status-host outage

If the status page itself is unreachable, do not treat that as proof that
services are down or healthy. Check the page from an independent connection.
Once it is back, publish a status-host incident with the known start/end times
and any confirmed loss of status visibility. Do not disclose private access
details. The outside monitor, the fallback channel and the recovery steps are
still open.

## Paper dry runs

Walked through on paper on 2026-12-27. Times and events are invented; nothing was
published, and no live system was touched. Repeat them on the real page once it
exists.

### Scheduled restart that runs long

- **Impact and severity:** players can't join FWB. Maintenance from 16:40; at
  16:55 it is still down, so it becomes an incident. No sign of data loss: SEV 2.
- **First update, 16:55:** "We’re investigating the FWB server. Some people may be
  unable to join. We’ll share another update by 20:55 UTC."
- **Automatic status:** suppressed until 16:55, then left to show the failure.
- **Resolve when:** a join succeeds from outside and world data reads good.
  "The problem with the FWB server is fixed. It affected joining from 16:40 to
  17:20 UTC. No data loss was found."
- **Found:** the levels don't say whether FWB alone counts as a core service. This
  run assumes it does not, unless world data is at risk. See
  [Still open](#still-open).

### World loss

- **Impact and severity:** a credible sign that part of the FWB world is missing.
  Possible data loss is SEV 1, even before the scope is known.
- **First update, 02:10:** "We’re investigating a problem with the FWB world. Some
  recent building or items may be affected. We don’t know the extent yet. We’ll
  share another update by 04:10 UTC."
- **Automatic status:** override a green state; confirmed evidence wins, and the
  world check can lag. Record why, without naming signals or players.
- **Resolve when:** the world is verified intact or restored, and the owner has
  accepted the outcome. State any confirmed loss plainly. If nothing was lost,
  correct the first update.
- **Found:** the text doesn't say whether people can keep playing. If the server is
  stopped, add "The server is offline while we check."

### App outage

- **Impact and severity:** a public app won't open. SEV 2 when many users are
  affected, for example at sign-in; SEV 3 for one non-core feature.
- **First update, 13:00, SEV 2:** "We’re investigating a problem with [app name].
  Some people may be unable to open it or sign in. We’ll share another update by
  17:00 UTC." For SEV 3, the next update is due by 13:00 the next day.
- **Automatic status:** if a check still shows good, open the app from an outside
  connection and mark it unknown/degraded meanwhile.
- **Resolve when:** the app opens and sign-in works from an outside connection.
- **Found:** several public apps have no outside check yet
  ([status-page-design.md, §2](status-page-design.md#2-components-and-observed-signals)),
  so until one exists, a person has to confirm both the outage and the recovery.

### Collector outage

- **Impact and severity:** monitoring data stops arriving, so the page may be out of
  date. SEV 3, unless a user-facing problem is confirmed as well.
- **First update, 09:00:** "Our monitoring data is delayed, so the status shown here
  may be out of date. We have no reports of a service problem. We’ll share another
  update by 09:00 UTC tomorrow."
- **Automatic status:** mark affected components unknown/degraded; never leave them
  green.
- **Resolve when:** fresh data has arrived and been checked. That closes this
  incident only, never a separate service incident.
- **Found:** a full site outage also stops the collector, so it looks the same at
  first. Try one public service from outside before using the "no reports"
  sentence.

## Still open

These belong to the "Host independent status service" work in
[status-page-design.md, §5](status-page-design.md#5-follow-up-work). Nothing here
is approved, and it includes a running cost, a DNS change and public exposure.

- Status host and provider.
- Public address.
- How the owner reaches the editing side, and the publishing tool.
- The outside check that watches the status host.
- The fallback channel when the page is down.

One question came out of the dry runs: is FWB being down, with no sign of data
loss, SEV 1 or SEV 2? The runs assume SEV 2.
