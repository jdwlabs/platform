# Job output freshness

## The failure this exists for

A Minecraft backup sidecar reported `Up` and ran on schedule twice daily for
months while producing zero backup archives. The container started, the
schedule fired, the process exited 0, the liveness probe passed. Every signal
the cluster collected said healthy. The only thing that was wrong was the one
thing nothing measured: whether any output appeared.

Scheduled work has two independent failure modes, and conflating them is why
this went unnoticed:

| Failure | Observable from | Covered by |
|---|---|---|
| The job stopped running or stopped completing | `kube-state-metrics` | `rules-job-freshness.yaml` (live today) |
| The job ran and completed, but produced nothing | nothing, unless something reports the artifact | `rules-job-freshness.yaml` (live since the first producer) |

Nothing kube-state-metrics knows can distinguish a backup that wrote a 4 GB
archive from one that wrote an empty file, because success is defined by the
process exit code and the process exited 0. **Only something that looks at the
artifact can report on the artifact.** A rule cannot be written for a signal
nobody emits, so the second row of that table stayed a contract for producers
to adopt until one adopted it.

## What is already alerting

`tenants/platform/services/kube-prometheus-stack/postInstall/rules-job-freshness.yaml`
covers every CronJob in the cluster with no opt-in:

- `CronJobHasNotSucceededRecently` — no successful completion in 24h
- `CronJobNeverSucceeded` — created over 24h ago, has never once completed
- `CronJobLastRunDidNotSucceed` — fired, and has not succeeded in the hour since

`CronJobFailingIntermittently`, in `rules-kube-job-failed.yaml` beside it, covers
a CronJob whose failures alternate with successes.

The 24h threshold is four times the interval of the slowest CronJob in the
repo (`postgres-backup`, every 6h). **A CronJob scheduled less frequently than
every 6h will false-positive against it** and needs either its own rule or a
schedule-aware threshold added when the first such job appears.

## The contract for output freshness

A job that produces an artifact publishes three gauges. All carry a
`backup_job` label naming the producer and, where more than one artifact class
exists, an `artifact` label.

| Metric | Type | Meaning |
|---|---|---|
| `backup_last_success_timestamp_seconds` | gauge | Unix timestamp when an artifact was last **verified written and non-empty**. Not when the job started, not when it exited. |
| `backup_last_artifact_bytes` | gauge | Size of that artifact in bytes. |
| `backup_max_age_seconds` | gauge | The producer's own freshness SLO, published as a metric. |
| `backup_state_reported` | gauge | Required of any producer whose metrics are served by a **long-lived exporter** rather than pushed by the run itself. `1` when the values beside it are state the producer wrote, `0` when they are placeholders the exporter is serving because nothing has written state yet. Publish it in **both** cases — a gauge that appears and disappears cannot be joined against, and its absence has to keep meaning "this producer never adopted it". |
| `backup_exporter_start_time_seconds` | gauge | Required alongside `backup_state_reported`. Unix time the exporter process began serving. It is what bounds the suppression that `backup_state_reported 0` buys: `BackupStateNeverReported` compares it against this producer's own budget, so a placeholder state can never be both permanent and silent. |
| `backup_min_artifact_bytes` | gauge | Optional. The size below which this producer's artifact is suspect, published as a metric like the age budget. Where an artifact's normal size is known — a database dump — a much smaller one means data is missing from it while every other gauge reads healthy. Omit it where size varies too much to set a floor; nothing then fires. |
| `backup_last_artifact_quiesced` | gauge | Optional. `1` if the newest artifact was taken with its **source at rest**, `0` if taken while the source was running and could not be stilled. Omit it entirely where the distinction does not apply, or where it is not known — never guess a value, since the point of the gauge is to make a degraded run distinguishable from a clean one. |
| `backup_last_artifact_source_replicas` | gauge | Optional, informational. The source workload's desired replica count at the time of the copy. No rule reads it; it is what lets a human tell a *held* source apart from a *stopped* one after the fact. Omit it when the count cannot be read. |

**"At rest" is not "held".** A source deliberately scaled to zero is at rest —
nothing is writing to it, and the copy is as consistent as one taken under an
application-level freeze. It publishes `1`. The gauge answers *was this copy
consistent*, not *did the job manage to issue a freeze command*; a producer
that conflates the two turns every planned shutdown into a degraded run, and
`BackupArtifactNotQuiesced` is a warning, which this cluster routes to the
AI-SRE receiver and repeats every 4h for the length of the outage.

Decide it from the source's **desired** state, not its observed health. A pod
present at one replica and crashlooping was never asked to be down, so its cold
copy is a symptom and must publish `0`. A replica count that cannot be read
publishes `0` too: the unknown case alerts rather than going quiet.

**Placeholder values must say that they are placeholders.** An exporter that
serves zeros when it has no state is right to do so — a backup deployed but
never run would otherwise look healthy until its first run — but a timestamp of
`0` is past every budget and a size of `0` is empty, so the two criticals fire
on a brand-new, entirely healthy deployment. That is not theoretical: the
Minecraft world backup paged `critical` for thirteen hours on a cluster whose
archives were fine, because its state ConfigMap is mounted `optional: true` and
a missing ConfigMap resolves to an empty mount rather than a failure.

Keep the zeros; publish `backup_state_reported 0` beside them. `never measured`
and `measured zero` are different conditions wanting different severities, and
nothing else in the gauge set can tell them apart.

`backup_max_age_seconds` may carry the `artifact` label or not, independently of
the other gauges. A producer with several artifact classes and one budget for
all of them publishes it once at job level; one with a different budget per
class publishes it per class. `BackupArtifactStale` matches both shapes, and
where both exist the per-artifact budget wins.

Publishing the SLO as a metric rather than hard-coding it into a rule is what
makes this reusable: a new producer adopts the pattern by emitting three
numbers, and needs no change to any PrometheusRule.

The timestamp must be written **after** verifying the artifact, not after the
upload command returns. `rclone copy` of an empty directory exits 0. `tar` of
a missing path can too. The precedent to avoid is exactly this: an exit code
treated as proof of output.

### Getting the metrics out of a job

A CronJob pod is gone before Prometheus can scrape it, so it cannot be scraped
directly. Either:

- push to a Pushgateway at the end of the run (needs a Pushgateway; none is
  deployed in this cluster today), or
- write a `.prom` file to a volume that a long-lived node-exporter or
  textfile-collector sidecar exposes, or
- have a long-lived companion process expose the values, reading the artifact
  store on its own schedule.

The third option is the most faithful to the failure being prevented, because
it observes the artifact store rather than trusting the job's own account of
itself. It is also the only one that reports the worst case: a job that never
ran at all pushes nothing, and a series that was never created is not a series
that went stale.

**But it is often not available, and the first producer could not use it.**
A long-lived reader has to mount the artifact store, and where that store is a
`ReadWriteOnce` claim on a driver with `attachRequired: true` — which is every
democratic-csi class in this cluster — the volume can only be attached to one
node at a time. The Minecraft backup needs its archive claim *and* the world
claim in the same pod, so it runs wherever the server holds the world; a
permanent second mounter of the archive claim would have to be pinned to that
node and follow it whenever it moved. That is the same "only works while the
server is up" coupling the producer existed to remove, one layer down.

Check the access mode before reaching for a long-lived reader. Where it rules
the option out, the workable shape is a **hybrid**: the job scans the artifact
store — it already has it mounted — and hands the resulting numbers to a
separate serving pod through a ConfigMap, which has no node affinity at all.
The values stay artifact-derived, and the serving pod stays schedulable
anywhere. What is lost is only the ability to notice artifacts deleted between
runs; a job that stops producing is still caught by staleness, which is the
case that actually recurred here.

That is what the first producer does: the job writes a `metrics.txt` key into a
ConfigMap, and a busybox `httpd` serves it, fronted by a Service and a
ServiceMonitor. Three details are worth copying:

- **Match the scheduled artifact naming exactly, not a loose prefix.** A manual
  rescue archive sitting in the same directory will otherwise satisfy the
  freshness check and make a dead job look healthy for as long as it stays
  there.
- **Report zero, not nothing, for an empty artifact store.** Both gauges at `0`
  trip `BackupArtifactEmpty` and `BackupArtifactStale` together, so a freshly
  deployed producer alerts until it has actually produced something rather than
  starting out silently green. Mount the ConfigMap `optional: true` so the
  serving pod starts and says zero before the first run has ever happened.
- **Publish last, after every check that can still fail.** A freshness
  timestamp that advances for a run which then aborted is worse than no
  timestamp, because it reports success for an artifact that was never
  completed.

### The rules these feed

The rules driven by these gauges are live in
`tenants/platform/services/kube-prometheus-stack/postInstall/rules-job-freshness.yaml`
and are not restated here — one copy, so the two cannot drift:

| Alert | Fires when |
|---|---|
| `BackupArtifactStale` | no verified artifact within the producer's own `backup_max_age_seconds` |
| `BackupArtifactEmpty` | the newest artifact is zero bytes |
| `BackupFreshnessSignalMissing` | a producer that *was* publishing the gauges has stopped, so neither of the above can fire for it |
| `BackupBudgetMissing` | a producer publishes a timestamp but no `backup_max_age_seconds`, so `BackupArtifactStale` can never fire for it |
| `BackupArtifactSizeMissing` | a producer publishes a timestamp but no `backup_last_artifact_bytes`, so `BackupArtifactEmpty` can never fire for it |
| `BackupStateNeverReported` | a producer has served placeholder values for longer than its own `backup_max_age_seconds`, so the two criticals above are suppressed for it and nothing is watching its artifact |
| `BackupArtifactNotQuiesced` | the newest artifact was taken while its source was running and could not be stilled |
| `BackupArtifactBelowFloor` | the newest artifact is non-empty but smaller than the producer's own `backup_min_artifact_bytes` |

The two `…Missing` rules exist because the three gauges are required together
and adoption is easy to get half-right. Publishing a timestamp alone leaves the
matching critical permanently silent with no series to compare — a rule that
matches nothing, which is indistinguishable from a rule that passes. That is
the failure this whole document exists for, so partial adoption reports itself
rather than looking healthy.

They were deliberately held back until a producer existed. Until then they
would have matched nothing, and a rule that silently matches nothing looks
exactly like a rule that is passing — the same class of false assurance that
caused the original incident.

`BackupArtifactNotQuiesced` is optional and reads `backup_last_artifact_quiesced`.
A producer that degrades to an unquiesced copy rather than abandoning the run
should publish it, so the fallback cannot silently become the permanent state.
Omit the gauge and the alert simply never fires.

`BackupFreshnessSignalMissing` is per producer, not cluster-wide. An
`absent()` over the whole metric is satisfied by any one producer still
reporting, so the second producer to exist would let the first go dark
unnoticed — and staleness goes quiet with it, because a series that has
vanished cannot be compared against a budget. The rule instead compares each
`backup_job` still reporting against those that reported inside a two-day
lookback. Two consequences worth knowing:

- **It expires, and resolving is not recovery.** Fourteen days after a producer
  stops, its own samples age out of the lookback, the alert stops firing, and
  Alertmanager sends an explicit **resolved** notification for a backup that is
  just as dead as it was the day before. The window is sized against
  Prometheus' 15d retention, so it is as long as this shape can be — but no
  rule derived from a metric can do better, because once the series is gone
  there is no evidence left that it ever should have existed.
- **A producer that never published is not a producer that went missing.**
  Before the first exporter is deployed these rules are inert by design, which
  is why they ship paired with a producer rather than ahead of one.

### A transient gap and sustained blindness are not the same warning

`BackupStateNeverReported` is right about the condition it was reasoned
against — a producer whose exporter has not yet seen a completed run is young,
not broken — but the same reading held for days is the failure this whole
document exists for, recurring: a backup that is not observably failing
because nothing is observing it at all. Warning is the right severity for the
first case and the wrong one for the second, and the metric alone cannot say
which one is happening — a producer serving `backup_state_reported 0` looks
identical whether that has been true for ten minutes or ten weeks.

Telling them apart needs evidence the exporter's own gauges cannot supply: has
the CronJob actually completed a run? That comes from kube-state-metrics, not
from this contract, and reading it means naming the tenant's own CronJob — the
platform rule above stays generic across every producer that adopts this
contract and cannot do that join. The escalation is therefore a tenant-scoped
rule, `JdwillmsenMinecraftBackupVisibilityLost` (critical) in
`tenants/jdwillmsen/services/jdwillmsen-alerts/postInstall/prometheusrule.yaml`,
beside the CronJob it names — same placement reasoning as the static
expectations below. It fires once `backup_state_reported` has read 0 for over
**twice** the producer's own `backup_max_age_seconds` *and*
`kube_cronjob_status_last_successful_time` shows the CronJob has completed a
run in that time; without the second half a producer that has never once
succeeded — already `CronJobNeverSucceeded`'s and
`JdwillmsenMinecraftBackupCronJobAbsent`'s to describe — would also cross the
threshold and page a second, redundant critical under a name that implies the
backup ran fine and only reporting broke.

The two database dumps carry the same escalation in
`tenants/platform/services/kube-prometheus-stack/postInstall/rules-db-backup.yaml`
— `PostgresBackupPlaceholderStuck` and `LitellmDbBackupPlaceholderStuck`
(critical), placeholder state held past **26h** rather than a budget multiple:
both dumps publish the same 8h budget on the same 6h schedule, so a full day is
four runs that should each have published, and no ordinary gap reaches it. It
does not join `kube_cronjob_status_last_successful_time` the way the rule above
does. That join exists there so a producer that has never once succeeded pages
only the CronJob rules that describe it; for these dumps a payload that never
arrived is wrong whether the run never happened or happened without publishing,
so the description names both causes instead of the rule withholding the page
for one of them.

**The `backup_state_reported = 0` leg remains fixture-only.** No live
Prometheus has ever carried a sustained `backup_state_reported = 0` for this
producer — by the time the exporter shipped, state had already been written,
so it came up at `1` and the zero path has only ever been exercised by the
unit tests in `tests/prometheus-rules/rules-backup-visibility_test.yaml` and
`rules-job-freshness_test.yaml`. Deleting the state ConfigMap to force it live
would page for real and was correctly not done to prove a test. Whoever next
touches this exporter — a redeploy, a ConfigMap migration, a rebuilt tenant —
is well placed to confirm the zero path once, deliberately, against a
throwaway producer rather than the production one.

### Every producer needs a static expectation, and it cannot live with the producer

The two points above have the same consequence, and it is the one thing in this
document that is not optional. Every rule so far reads gauges the producer
publishes, so **all of them go quiet together the moment the producer stops
publishing** — exporter deleted, `enabled: false`, release removed,
ServiceMonitor no longer matching. If the CronJob went with the release, the
kube-state-metrics rules disappear too. After the lookback expires the cluster
is back to the exact posture that caused the original incident: nothing
produced, and nothing said.

The only shape immune to this is `absent()` over a **named** series, because it
asserts an expectation the repository holds rather than one Prometheus can
forget. What it must be pointed at is the part that is easy to get wrong.

### Point it at a series the watched thing does not produce

`absent()` tests for a series' **presence**, so the switch is only as good as
the question "who owns that presence?". Point it at a gauge the watched release
publishes about itself and the answer is "the thing being watched", which is not
a dead-man's switch at all — it is a liveness check on the publisher.

That mistake shipped here. The world backup's switch was:

```yaml
# WRONG as a dead-man's switch for the backup. Kept, but only as a check on the
# exporter — see below.
expr: absent(backup_last_success_timestamp_seconds{backup_job="jdwillmsen-minecraft-fwb-prd-backup"})
```

The producer of that series is a long-lived **exporter Deployment**, not the
backup CronJob. Delete the CronJob permanently and the exporter goes on
publishing the series at `0` forever, `absent()` stays empty, and the switch
never fires — the exact posture it was written to prevent, reached through a
different door.

Point it instead at **kube-state-metrics**, which produces a series per CronJob
and stops the moment the CronJob stops existing. Nothing in the watched release
can keep it alive:

```yaml
- alert: JdwillmsenMinecraftBackupCronJobAbsent
  expr: absent(kube_cronjob_spec_suspend{namespace="jdwillmsen-prd", cronjob="jdwillmsen-minecraft-fwb-prd-backup"} == 0)
  for: 1h
  labels:
    severity: critical
    namespace: jdwillmsen-prd
    cronjob: jdwillmsen-minecraft-fwb-prd-backup
```

Four things about it are deliberate:

- **The literal names.** It says "this specific backup must exist", so it fires
  on a cluster rebuilt from scratch where the producer was never deployed at
  all, and it never expires.
- **`== 0` inside `absent()`.** It collapses "deleted" and "suspended" into one
  rule. A deleted CronJob has no series; a suspended one has a series valued
  `1`, which the comparison filters away, leaving `absent()` with nothing
  either way. A suspended backup backs up exactly as much as a deleted one.
- **The labels are stated on the rule.** `absent()` derives output labels from a
  plain selector only, so wrapping a comparison yields **none at all** — no
  `namespace`, nothing. Alertmanager's grouping and inhibition are keyed on
  `alertname` and `namespace`, so a label-less alert routes unlike every other
  alert in the cluster. State them explicitly whenever there is a comparison
  inside `absent()`.
- **It lives in this repository, not the deployment repo.** A rule shipped by
  the thing it watches disappears together with it, which is the failure being
  closed. The Minecraft one is in
  `tenants/jdwillmsen/services/jdwillmsen-alerts/postInstall/prometheusrule.yaml`.
- **Decommissioning means deleting it in the same change.** That is a feature.
  Removing a backup should be a decision someone makes explicitly, not
  something that happens by a series quietly ceasing to exist.

### A second expectation, for the signal

"Is anything making backups?" and "is anything reporting on them?" have
different producers and need separate rules. kube-state-metrics can see a
perfectly scheduled CronJob while nothing publishes a word about what it
produced, so the `absent()` over the producer's own series is kept — scoped to
what it actually covers, which is the exporter being deleted, disabled, or no
longer scraped. Presence there means "somebody is reporting", never "the backup
is alive".

Verify it against a fixture where the exporter **is publishing**. A test that
models the producer's series as simply absent proves the mechanism in a world
production never reaches, and that is how the broken switch passed review.

## Adopting this

1. Make the job verify its own output — size, and ideally that the archive
   opens — before recording success.
2. Emit the three gauges by one of the transports above.
3. If the metrics are served by a long-lived exporter rather than pushed by the
   run itself, publish `backup_state_reported` and
   `backup_exporter_start_time_seconds` too, per the section above. Skipping
   them makes the exporter's placeholder values page `critical` on a healthy
   fresh deployment.
4. Land the rules alongside the producer. The generic rules already exist, so a
   second producer inherits them by emitting the gauges. It does need **one**
   rule of its own: the static `absent()` expectation naming it, in this
   repository, over a **kube-state-metrics** series and not over its own
   gauges, per the section above. Where a producer lives in another repository
   the two halves cannot be one PR, so open them together and reference each
   from the other; the pairing is what matters, not the single commit.
5. Prove the alert fires: point the producer at an empty source, confirm
   `BackupArtifactEmpty` goes pending, then restore it. An alert that has
   never been seen to fire is an assumption. Prove the static expectation the
   same way, and prove it **against a fixture where the exporter is
   publishing** — the state production is always in. A switch verified only
   against a silent producer is verified against nothing.
6. If the producer publishes `backup_last_artifact_quiesced`, prove the alert
   also stays *quiet* when it should. Stop the source deliberately and confirm
   the run succeeds, publishes `1`, and raises nothing; then make the source
   unreachable while it is still meant to be running and confirm the warning
   does fire. Both directions, or the gauge is untested in the direction that
   generates tickets.
