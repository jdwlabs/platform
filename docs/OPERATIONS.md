# Platform Operations

Day-2 operations, troubleshooting, and CI-mode reference. See
[BOOTSTRAP.md](BOOTSTRAP.md) for first-time bring-up, and
[ARCHITECTURE.md](ARCHITECTURE.md) for the structural model.

## 0. Installing / upgrading `platformctl`

`platformctl` has no auto-update path: a merge to `main` only reaches an
operator's workstation once someone rebuilds and reinstalls it there. Always
check the build identity after installing — a stale binary silently keeps
running old behavior with no error.

```bash
cd cli
make build              # writes ./bin/platformctl (or bin/platformctl.exe on Windows)
make install            # installs to /usr/local/bin, override with PREFIX
make install PREFIX=~/bin
```

`PREFIX` defaults to `/usr/local/bin`; set it to wherever `platformctl` is
actually on your `PATH` (e.g. `PREFIX=~/bin` for a per-user install with no
`sudo`).

Verify the install picked up the change you expect:

```bash
platformctl --version
# platformctl version <git-describe> (commit <short-sha>, built <UTC timestamp>)
```

If the commit shown is older than `main`, the install did not take — rerun
`make install` and re-check, rather than assuming the new behavior is live.

**Windows:** `make`/`install` work if you have both on `PATH` (e.g. via Git
Bash, which ships `/usr/bin/install`); otherwise build directly and copy the
binary by hand:

```powershell
cd cli
go build -buildvcs=false -o bin\platformctl.exe .\cmd\platformctl
Copy-Item bin\platformctl.exe C:\Users\<you>\bin\platformctl.exe -Force
```

Always give the output an explicit `.exe` name. A build written to an
extensionless path can sit next to an existing `platformctl.exe` on the same
`PATH` directory — `Get-Command`/`which` will resolve the new extensionless
file, but Windows still launches the old `.exe` when you type `platformctl`,
so the stale binary keeps running invisibly. Overwriting `platformctl.exe`
in place removes the ambiguity.

## 1. Day-2 access

| Service   | URL                            | Get credentials                                                                                                       |
|-----------|--------------------------------|-----------------------------------------------------------------------------------------------------------------------|
| ArgoCD UI | `https://argocd.jdwlabs.com`  | `kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' \| base64 -d`               |
| Headlamp  | `https://dashboard.jdwlabs.com` | Log in via Dex: credentials stored in `kv/argocd-dex` (see §1.2 for password rotation)                             |
| Grafana   | `https://grafana.jdwlabs.com` | `admin` / value at `kv/grafana` field `admin_password`                                                                |
| db-ui     | No public address. `kubectl -n database port-forward svc/db-ui 8081:80`, then `http://localhost:8081` | Database login, entered in Adminer |
| Vault     | `https://vault.jdwlabs.com`   | Root token in `secret/vault/vault-init` (offline copy required for break-glass)                                       |
| Proxmox   | `https://pve<1-5>.attlocal.net:8006` (LAN); Tailscale subnet router off-LAN — route live, off-LAN access not yet demonstrated (§1.3) | Proxmox's own local auth — not gitops-managed |

> `platformctl` does not currently expose URL/credential lookup commands.
> Adding `platformctl access <service>` is a tracked v2 feature.

### 1.1 ArgoCD initial login (fresh cluster)

On a fresh bootstrap the HTTPS HTTPRoute may not be fully up yet (wildcard
cert still issuing). Use a port-forward to reach ArgoCD before the ingress is
ready:

```bash
kubectl -n argocd port-forward svc/argocd-server 8080:80
# then open http://localhost:8080 in a browser
```

Get the auto-generated admin password:

```bash
# Linux / macOS
kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' | base64 -d && echo

# Windows PowerShell
kubectl -n argocd get secret argocd-initial-admin-secret `
  -o jsonpath='{.data.password}' | ForEach-Object { [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($_)) }
```

Log in with username `admin` and the password above. Change the password in
**User Info → Update Password** immediately; ArgoCD automatically deletes the
`argocd-initial-admin-secret` Secret once you do.

> **Secret gone already?** If the initial-admin-secret was deleted (password
> already changed or manually removed), reset the password via the `argocd`
> CLI:
> ```bash
> argocd account update-password --account admin --new-password <new-password>
> ```
> or patch the bcrypt hash directly:
> ```bash
> # generate bcrypt hash
> htpasswd -nbBC 10 "" <new-password> | tr -d ':\n' | sed 's/$2y/$2a/'
> # patch the argocd-cm ConfigMap
> kubectl -n argocd patch cm argocd-cm \
>   -p '{"data":{"accounts.admin":"apiKey,login"}}'
> kubectl -n argocd patch secret argocd-secret \
>   -p "{\"stringData\":{\"admin.password\":\"<bcrypt-hash>\",\"admin.passwordMtime\":\"$(date +%FT%T%Z)\"}}"
> kubectl -n argocd rollout restart deploy/argocd-server
> ```


### 1.2 Headlamp mobile login (OIDC via Dex)

Open `https://dashboard.jdwlabs.com` on any device. You are redirected to the
Dex login form at `https://argocd.jdwlabs.com/api/dex/auth`. Enter the
credentials you seeded in `kv/argocd-dex`. 1Password autofill works on mobile.
For the full phone workflow — home-screen setup, session/refresh-token
lifetimes, and the auth options evaluated — see
[MOBILE-ACCESS.md](MOBILE-ACCESS.md).

**Rotate the Dex admin password:**

1. Generate a new bcrypt hash (cost 10):
   ```bash
   # Linux / macOS
   htpasswd -bnBC 10 "" <new-password> | tr -d ':\n'
   ```
2. Update Vault:
   ```bash
   platformctl bootstrap seed argocd-dex
   # PLATFORMCTL_ARGOCD_DEX_ADMIN_PASSWORD_HASH=<new-hash>
   # PLATFORMCTL_ARGOCD_DEX_HEADLAMP_CLIENT_SECRET=<keep-existing-or-rotate>
   ```
3. Wait ~1 min for the `dex-secrets` ExternalSecret to refresh, then restart Dex:
   ```bash
   kubectl rollout restart deploy/argocd-dex-server -n argocd
   ```

> Note: Headlamp forwards your Dex id_token as the bearer token on every
> Kubernetes API call — it does NOT proxy through a service account. The
> kube-apiserver must therefore trust the Dex issuer (Talos
> `cluster.apiServer.extraArgs` `oidc-*` flags, managed in the
> infrastructure repo), and access is granted by the `headlamp-oidc-admin`
> ClusterRoleBinding mapping `oidc:admin@jdwlabs.com` to cluster-admin.
> Full cluster-admin for the single Dex user is intentional for a
> single-operator homelab.

### 1.3 Proxmox cluster UI (hypervisor management)

Proxmox (`:8006` on each of the five `pve*` hosts) is **not** a platform
service — it is the hypervisor layer this cluster runs on, owned by the
`infrastructure` repo, not by any Helm chart or `tenant.yaml` entry here.
It is documented in this table because it is still part of day-2 admin
access, and because the access-model decision below was made while working
this ticket.

**Access model: VPN-only via the Tailscale subnet router, not a public
`nginx-gateway-fabric` reverse-proxy subdomain.**

Reasoning:

- Proxmox is a privileged management surface (VM console access, storage,
  backups, cluster settings) — the same category of exposure risk as the
  Kubernetes (`6443`) and Talos (`50000`) APIs, which were deliberately
  pulled off the public internet, with a Tailscale subnet router on the
  HAProxy VM as the replacement path. Reversing that call for
  Proxmox — a surface with *more*
  blast radius than either API — would be inconsistent with that posture.
- The subnet router advertises the whole `192.168.1.0/24` LAN, not just the
  HAProxy VM. Every `pve*` host's `:8006` is therefore covered by the same
  approved route — a second, separate access mechanism
  (reverse proxy + its own auth layer, a second TLS cert, a second set of
  credentials to rotate) would duplicate a path that standing up the subnet
  router already provides for free.
- A reverse-proxy subdomain would need its own auth layer in front of
  Proxmox's own login (Proxmox has no OIDC/Dex-style delegation this repo
  could reuse today, unlike Headlamp/ArgoCD), which is meaningfully more to
  build and maintain than documenting the VPN path.

**Current state (verified 2026-08-05):** Proxmox UI is LAN-only. Port `8006`
on the WAN IP refuses the connection — the same signature as the already
closed `6443`/`50000` — while `443` on the same IP answers normally. No
router change is required by this decision; there is nothing to close.

**How to reach it today (LAN):** `https://pve<1-5>.attlocal.net:8006`,
resolved by the gateway's own DNS at `192.168.1.254` — see
[`infrastructure/docs/host-addressing.md`](https://github.com/jdwlabs/infrastructure/blob/main/docs/host-addressing.md)
for the full host/address table. The `pve5` record currently answers with
two addresses; only `192.168.1.204` is live — retry if a `pve5` connection
is refused.

**How to reach it off-LAN:** over the same Tailscale subnet router stood up for
cluster admin — see
[`infrastructure/docs/tailscale-subnet-router.md`](https://github.com/jdwlabs/infrastructure/blob/main/docs/tailscale-subnet-router.md).
As of 2026-08-13 the HAProxy VM (`192.168.1.199`) is on the tailnet as
`haproxy-1` and its `192.168.1.0/24` route is approved, so the path exists on
paper. It has **not** been exercised from off-LAN yet — no tailnet device on a
different network has used the route — so treat off-LAN Proxmox access as
unproven rather than working, and expect to debug it on first use. This is a
documented dependency, not a gap in this repo.

**What "reachable via a stable domain name" still needs:** the
`pve*.attlocal.net` names only resolve when a client
queries the gateway (`192.168.1.254`) directly; Tailscale does not forward
DNS queries to it by default (the subnet router install intentionally sets
`--accept-dns=false`). An off-LAN tailnet client therefore needs either a
[Tailscale split-DNS nameserver](https://tailscale.com/kb/1054/dns#nameservers-and-split-dns)
pointed at `192.168.1.254` for the `attlocal.net` domain, or a small set of
MagicDNS/internal-DNS records for the `pve*` hosts — both are Tailscale
admin-console / DNS-server changes with no Terraform or platformctl
surface, so they belong to the infrastructure repo alongside the rest of
the subnet-router runbook, not to this repo. No public `jdwlabs.com` DNS
record is needed or planned for Proxmox under this decision.

### 1.4 Opening an admin page from the internet

The "Admin page access" workflow opens one admin page on its normal hostname
for 30, 60 or 120 minutes. Why it is built this way:
[ADR 0034](adr/0034-on-demand-admin-page-access.md).

**Open:** Actions → *Admin page access* → *Run workflow* on `main`, pick the
page and the minutes. Then sign in as `jdwlabs-root` and approve the waiting
deployment within 30 minutes: later approvals open nothing, and the account that
started the run cannot approve it. The page answers within about 2 minutes and
closes by itself. A Discord notice is posted.

Vault is not among the pages; it is only for the private network. The workflow
still lists `vault`, but an approved request for it opens nothing: the cluster
refuses the route, and the switch retries until the window ends, still serving
the other pages but raising the `AdminPageSwitchCannotWriteRoutes` warning.

**Close now:** run it again with *Close all open pages now* ticked, and approve.

Headlamp signs in through `argocd.jdwlabs.com` (§1.2). Once Argo CD is off the
public listener, open `argocd` as well as `headlamp`.

While open, the page is on the internet for everyone, behind its own login
only. `dbui` is not offered. Do not use *Re-run jobs*: a re-run of an open
request is ignored and closes its page. A re-run of a close-all counts only once
it succeeds.

**A connection already open at the close lasts at most 5 more minutes.** This
covers live streams, websockets and pod shells. The limit comes from the
`platform-gateway-connection-limit` SnippetsPolicy, so it applies to every site
on `platform-gateway`: after any reload (a route change, or a backend pod being
replaced) older connections are closed within 5 minutes, and clients must
reconnect.

To end one sooner, check that `Programmed` is `True` (below), then delete the
`platform-gateway-nginx` pods one at a time, waiting for each replacement to be Ready (the DaemonSet recreates them; see the
`platform-gateway-nginx` row in §5). This also drops every other connection
through the gateway, and all of the pods must be replaced, since any of them may
hold it.

The same applies, with no time limit, to a connection that was already open
before the policy first loaded.

If route changes stop taking effect, check that the gateway accepted its last
configuration. When it did not, `Programmed` is `False` with the nginx error, and
the Argo CD application stays `Progressing`; nothing alerts on either. **Never
delete a gateway pod while `Programmed` is `False`:** the running pods keep the
last good configuration, but a new one cannot load it and never becomes Ready.

```bash
kubectl get gateway -n nginx-gateway platform-gateway \
  -o jsonpath='{.status.conditions[?(@.type=="Programmed")]}'
```

**One-time GitHub setup** (Settings → Environments → *New environment*), needed
before the first run. Without it GitHub creates the environment with no rules
on the first run, and the switch ignores the unapproved run:

| Setting | Value |
|---|---|
| Name | `admin-page-access` |
| Required reviewers | `jdwlabs-root` only, the account in `OWNER_LOGIN` and `OWNER_ID` in the switch's `deployment.yaml` |
| Prevent self-review | **on**; start runs from another account |
| Wait timer | 0 |
| Allow administrators to bypass configured protection rules | **off**; GitHub's default is on (a bypassed run has no approval and is ignored) |
| Deployment branches and tags | Selected branches and tags → one **branch** rule, `main`; no tag rule |
| Custom protection rules | none |
| Environment secrets and variables | none |

**Check before the first use.** Nobody runs the workflow until GitHub shows what
the table says:

```bash
gh api repos/jdwlabs/platform/environments/admin-page-access --jq '{can_admins_bypass,
  deployment_branch_policy, rules: [.protection_rules[] | {type, wait_timer,
  prevent_self_review, reviewers: [.reviewers[]?.reviewer | {login, id}]}]}'
gh api repos/jdwlabs/platform/environments/admin-page-access/deployment-branch-policies \
  --jq '[.branch_policies[] | {type, name}]'
gh api repos/jdwlabs/platform/environments/admin-page-access/deployment_protection_rules \
  --jq .total_count
```

Expect `can_admins_bypass` false, `custom_branch_policies` true, `jdwlabs-root`
(278698442) as the only reviewer with `prevent_self_review` true, no `wait_timer`
rule, one policy: branch `main`, and `0` custom protection rules. A `404` means
the environment does not exist yet.

To change the approver, change `OWNER_LOGIN`, `OWNER_ID` (`gh api users/<login>
--jq .id`), the environment's reviewer and the `AdminPageOpen` alert text together.

**Before putting a released digest in `deployment.yaml`,** check that it was built
from `main`. Anyone with write access can push a release tag on another commit, or
push the same version again:

```bash
gh run list -R jdwlabs/platform --workflow release-admin-page-switch.yml \
  --json databaseId,headBranch,headSha,conclusion
git fetch origin refs/heads/main && git merge-base --is-ancestor <headSha> FETCH_HEAD && echo on main
gh run view <databaseId> -R jdwlabs/platform --log | grep 'Resolve pushed digest' \
  | grep -m1 -o '"digest": *"sha256:[0-9a-f]*"'
```

Use the digest printed by the run whose commit is on `main`, never the one the
registry currently shows for the tag.

**Trial, while Grafana still has its permanent route:** open `grafana-trial`
for 30 minutes and browse to `https://grafana-trial.jdwlabs.com` from a phone
off Wi-Fi. No DNS or certificate step is needed: the wildcard record already
resolves the name and the gateway's `*.jdwlabs.com` certificate covers it.
Check the login, then that it answers 404 after the limit. Run it again and
use close all. The other names keep resolving to their permanent routes until
those are removed, because the older route wins a tie, so opening them changes
nothing until then. Remove `grafana-trial` once the trial has passed.

**When it does not work:**

```bash
kubectl -n admin-switch get httproute                 # what is open
kubectl -n admin-switch logs deploy/admin-page-switch # why not
kubectl -n admin-switch delete httproute --all        # close by hand, see below
```

**Closing by hand does not last while the request is still in its window:** the
switch opens the page again at its next poll, about 2 minutes later. To close it
for good, use close all; deleting the request's workflow run in GitHub also
works. Past its limit a page is not opened again.

| Symptom | Cause |
|---|---|
| Run succeeded, nothing opens | Not approved by the account in `OWNER_LOGIN` and `OWNER_ID`, approved more than 30 minutes after the request, not from `main`, or the run is a re-run |
| `approved in the future` in the log | The cluster clock is more than 2 minutes behind GitHub's; the page opens once it catches up |
| `refusing to open` in the log | The pod lacks `POD_NAME` or `POD_UID` |
| `403 rate limit exceeded` in the log | Unauthenticated GitHub allows 60 requests an hour per source address, shared by everything behind the home connection |
| Route exists, page answers 500 | Its `ReferenceGrant`, or for Longhorn its auth filter or secret, is missing |
| `AdminPageOpenPastLimit` | The controller is down or cannot delete: close by hand |
| `AdminPageRouteMetricsMissing` | kube-state-metrics exports no routes, so the two page alerts are blind: fix it, and check `get httproute` by hand meanwhile |

Each route is owned by the switch's pod, so Kubernetes removes it when the pod
is deleted. That is not a way to close a page: the replacement pod opens it again
if the request is still in its window. After a node dies, a replacement pod
should start elsewhere within several minutes and close the page on time. Close by
hand only if none can start.

The switch needs GitHub and a working cluster. It is not a way back into a
broken one.

### 1.5 Internal gateway (LAN and Tailscale only)

Admin pages move to a second Gateway, `nginx-gateway/internal-gateway`, with
its own one-replica data plane. It currently carries `vault.jdwlabs.com`.

```
https://vault.jdwlabs.com:8443
client ──▶ HAProxy 192.168.1.199:8443 ──▶ NodePort 30643 ──▶ internal gateway
```

The router forwards neither port. HAProxy passes TLS through and accepts only
LAN and tailnet sources; that frontend is set up in the `infrastructure` repo
and is off until configured there.

How a device resolves the name:

- **LAN resolver (`192.168.1.199`)**: nothing to do, it already answers every
  `jdwlabs.com` name with HAProxy.
- **Tailnet, away from home**: split DNS for `vault.jdwlabs.com` pointing at
  `192.168.1.199`, and the subnet route accepted.
- **Neither**: the device gets the public address, which does not lead to this
  gateway.

**Without HAProxy or DNS**, or with this gateway down:
`kubectl -n vault port-forward svc/platform-vault-ui 8200`, then
`http://127.0.0.1:8200`.

Only the `vault` namespace can attach a route, and only for that hostname.
Adding another page means widening the listener in
`tenants/platform/services/nginx-gateway-fabric/postInstall/gateway-internal.yaml`.

## 2. Vault lifecycle

**A Vault pod is sealed after a restart.** The CronJob `vault-auto-unseal` tries
every two minutes, so wait five minutes first. Then look:

```bash
kubectl -n vault get pods
kubectl -n vault get jobs --sort-by=.metadata.creationTimestamp | tail -3
```

`1/1` means unsealed. If a pod stays `0/1`, read the log of the last job, then
unseal that pod by hand. The pods are `platform-vault-0`, `-1` and `-2`:

```bash
kubectl -n vault exec -it platform-vault-0 -- vault operator unseal
```

It asks for a key and does not show it; never put a key on the command line.
Repeat until the output says `Sealed  false`. Do one pod at a time.

Keys live at `secret/vault/vault-init` (Kubernetes Secret) and in your
offline `vault-init.json` backup. If both are gone, you have lost the
keys — restore Vault from a snapshot or reinstall.

**Root token rotation, re-key:** see upstream Vault docs. `platformctl`
does not orchestrate these yet.

**Reading the `vault-pod` health check:** it asserts pods are *Ready*, not
merely Running. Readiness is the seal signal — the chart's readiness probe
runs `vault status`, whose exit code encodes seal state — so a sealed Vault
shows as `Running, not Ready` and fails the check. A partially-ready set
warns rather than fails, because a raft quorum of unsealed members still
serves reads.

## 3. PostgreSQL operations

### Backups

**What exists today, and what does not.** The only database backup is a logical
`pg_dumpall` every 6 hours, gzipped and copied to Google Drive, kept for 3 days.
The newest four dumps of a plausible size are kept whatever their age, and only
a run that has just verified its own upload deletes anything, so an outage of
the job never costs the last good backups. A run never deletes the dump it has
just uploaded. A dump stamped later than the current time takes none of the four
places and is not deleted while its stamp is ahead: the `upload` container logs
`WARN: <name> is stamped in the future`. Check it and the clock of the node that
made it, then remove or rename it by hand; once its stamp is in the past it
counts, and expires, like any other. Only names in the `<stamp>` form
below are counted or deleted; remove any other copy by hand. There is no WAL
archive, no base backup, and no point-in-time recovery: a restore brings a
cluster back to the moment of the dump it is made from, so up to 6 hours of
writes can be lost, more if the latest runs failed.

| CronJob | Source cluster | Drive path | Schedule (UTC) |
|---|---|---|---|
| `database/postgres-backup` | `platform-postgresql-cluster-prd` | `gdrive:postgres-backups/prd-<stamp>.sql.gz` | `0 */6 * * *` |
| `ai-sre/litellm-db-backup` | `platform-litellm-db-cluster` | `gdrive:postgres-backups/litellm/litellm-<stamp>.sql.gz` | `30 */6 * * *` |

The non-prd cluster is deliberately not backed up; it holds nothing that cannot
be recreated.

Two things look like more coverage than there is:

- **`ContinuousArchiving=True` on the CNPG clusters is a false green.** No
  `ObjectStore` or `ScheduledBackup` exists, so CNPG's `archive_command`
  succeeds without archiving anything. No `Backup` object exists to recover a
  `Cluster` from.
- **The barman-cloud plugin is installed but attached to no cluster.** The
  WAL-archiving alerts (`CNPGWALArchiveStale`, `CNPGWALArchiveFailing`,
  `CNPGWALVolumeUsageHigh`) are staged for it and stay inert until a cluster
  exports the plugin's metrics. That they never fire today means nothing.

**How a backup failure is noticed.** Each job counts a run as successful only
once Drive reports the new object at the same size as the local dump; `rclone
copy` exiting 0 is not enough. It then publishes the freshness gauges of
[docs/observability/JOB-OUTPUT-FRESHNESS.md](observability/JOB-OUTPUT-FRESHNESS.md)
through a `<job>-metrics` ConfigMap, served by a `<job>-exporter` Deployment in
the same namespace. Budget 8h, so `BackupArtifactStale` pages about 8.5h after
the last verified dump; `BackupArtifactBelowFloor` pages on a dump under 50 MiB
(prd) or 5 MiB (LiteLLM), roughly a tenth of their size in 2026-11. The
`postgres-backup` job also publishes the Drive's free space from `rclone about`
after each run, which the `BackupDrive…` alerts read (§5); a failed reading
never fails the backup. Check the current state with:

```bash
kubectl -n database get configmap postgres-backup-metrics -o jsonpath='{.data.metrics\.txt}'
kubectl -n ai-sre get configmap litellm-db-backup-metrics -o jsonpath='{.data.metrics\.txt}'
```

**Manual backup trigger:**

```bash
kubectl -n database create job --from=cronjob/postgres-backup postgres-backup-manual-$(date +%s)
kubectl -n ai-sre create job --from=cronjob/litellm-db-backup litellm-db-backup-manual-$(date +%s)
```

**Restore:** download the dump from Drive and replay it with `psql`.
**[RESTORE.md](RESTORE.md)** is the step-by-step procedure, from fetching the
file to resetting the `app` password afterwards.

**Failover:** CNPG promotes a healthy replica automatically when the
primary fails. Force a manual switchover with:

```bash
kubectl -n database cnpg promote <cluster-name> <replica-pod-name>
```

(requires the `cnpg` kubectl plugin)

### Off-site backups

`database/offsite-sync` makes two encrypted copies of the database dumps away
from the primary Drive folder. Both are encrypted client-side with rclone
`crypt`; neither provider ever sees a key or a plaintext name. Until the
secrets exist it ships **suspended**, with its exporter at zero replicas, and
every alert below is gated on it being unsuspended, so nothing pages for it.

| Copy | Holds | Expiry | Write path |
|---|---|---|---|
| Google Drive, folder `jdwlabs-offsite` (`drive.file` scope) | newest 3 dumps per database under `db/`; the world archive job adds `world/` | the job deletes older copies permanently, inside its own folder only | read-write |
| Backblaze B2, object-locked bucket, spending cap $0 | a weekly and a monthly dump per database | bucket lifecycle rules, after the 35-day object lock ends | a key that cannot delete |

The sync reads the primary dumps from `gdrive:postgres-backups`, so it adds no
load on the databases. Each destination is judged alone: a failure is recorded,
the other destination still runs, and the `publish` step then fails the Job
after publishing what verified. A copy counts only once it is listed off-site
at the source's exact size. Size guards refuse an upload that would push the
Drive folder past 6 GiB or leave under 4 GiB of the account free, or B2 past
8 GB of its 10 GB free tier; a refusal is a failed run, never a partial upload.

Owner setup (B2 account, Google OAuth client, crypt passwords, seeding) is in
[OFFSITE-BACKUP-SETUP.md](OFFSITE-BACKUP-SETUP.md). To enable once
`kv/rclone-offsite` is seeded and `kubectl -n database get externalsecret
rclone-offsite` reads `SecretSynced`:

1. In one reviewed change set `suspend: false` on the CronJob and `replicas: 1`
   on `offsite-sync-exporter` (`tenants/platform/services/offsite-backup/`).
2. After ArgoCD syncs, run it once and read both steps:

   ```bash
   job=offsite-sync-manual-$(date +%s)
   kubectl -n database create job --from=cronjob/offsite-sync "$job"
   kubectl -n database wait --for=condition=complete job/"$job" --timeout=2h
   kubectl -n database logs job/"$job" -c sync
   kubectl -n database get configmap offsite-sync-metrics -o jsonpath='{.data}'
   ```

   Six `verified off-site` lines in `sync` (two Drive, four B2 on a first run)
   and four artifacts in the metrics are the finished state.

**World archives.** The newest two FWB world archives go to the same Drive
folder (`world/`) from a CronJob in the minecraft-fwb chart, not from here:
the archives sit on a namespaced ReadWriteOnce claim that no job in `database`
can mount. It ships off (`backup.offsite.enabled: false`), reads the same
`kv/rclone-offsite` field `drive_conf` through its own ExternalSecret, and
counts against the same 6 GiB folder budget. Its alerts here are
`OffsiteWorldBackup*`; they stay silent until that CronJob exists unsuspended.

**Restoring from an off-site copy.** Both configs are attached to the
password manager entry `jdwlabs offsite backup crypt`
(OFFSITE-BACKUP-SETUP.md, section 3). Write them out on your own machine and
fetch with `rclone copyto offsite-drive-crypt:db/prd/<name> ./<name>` or
`offsite-b2-crypt:weekly/prd/<name> ./<name>`, then continue with
[RESTORE.md](RESTORE.md). The Drive token only sees files its own OAuth client
wrote, so restore with that same client or with `scope = drive`. From paper
alone the store settings are written on the sheet, and the B2 crypt must be
configured with `directory_name_encryption = false` or `weekly/` will not
decode. The B2 key is write-only: reading B2 needs your own B2 login or a read
key made for the occasion.

**Alerts.** The stale, empty and size-floor alerts are the generic ones in
`rules-job-freshness.yaml`, per artifact (`drive-prd`, `drive-litellm`,
`b2-prd`, `b2-litellm`). `OffsiteBackupArtifactMissing` fires for a destination
that has never verified, and `OffsiteBackupB2BudgetNearlyUsed` /
`OffsiteBackupDriveFreeLow` warn before a guard starts refusing. First read the
failing Job's `sync` log; every refusal and every recorded failure names its
cause (`exceeds the ... byte budget`, `leaves less than`, `cannot list`).

### 3.1 Moving the backup Drive remote off rclone's shared client_id

The `[gdrive]` remote that uploads the dumps carries no `client_id`, so rclone
authenticates with the OAuth credentials bundled in its binary. Google is
retiring those during 2026 and every backup run says so:

```text
NOTICE: gdrive: This remote uses rclone's shared Google Drive client_id, which
is being retired and will stop working during 2026.
```

Uploads still succeed today. When the retirement lands they stop, with no
warning beyond that NOTICE — and job logs are garbage-collected within a day,
so `platformctl cluster status` asserts the state instead (Secrets →
`rclone-gdrive-client-id`, ⚠ until this procedure is done).

**This is one atomic credential swap, not two changes.** A Google refresh token
is only valid for the OAuth client that issued it, so pasting a new `client_id`
next to the existing `token` breaks the remote at its first token refresh. The
client, the secret and a freshly authorized token are written together or not
at all — `platformctl` rejects a block carrying only half a credential.

Steps 1-6 need a browser and the Google account whose My Drive holds the
backups; the rest is CLI.

1. **Google Cloud Console**, signed in as the Google account that owns
   `postgres-backups`. The remote targets that account's My Drive, not a
   shared drive, so no sharing role is involved. Create a
   project dedicated to this remote (e.g. `jdwlabs-backups`) — nothing else on
   the platform uses Google Cloud, and a project of its own keeps the consent
   screen scoped to this one job.
2. **APIs & Services → Library → Google Drive API → Enable.**
3. **APIs & Services → OAuth consent screen.** User type *External* (*Internal*
   if the account is Google Workspace); fill in app name and support email.
   Then set **Publishing status to "In production"**. Leaving it in *Testing*
   caps refresh tokens at 7 days, which would stop the backups a week after the
   rotation looked successful.
4. **Data access → Add scopes:** `https://www.googleapis.com/auth/drive`
   (matches the remote's `scope = drive`). rclone's guide also lists
   `.../auth/docs` and `.../auth/drive.metadata.readonly`; adding all three
   matches upstream and costs nothing.
5. **Credentials → Create credentials → OAuth client ID → Application type
   "Desktop app".** Desktop clients accept rclone's loopback redirect with
   nothing to type in. If you pick *Web application* instead, you must add the
   redirect URI `http://127.0.0.1:53682/` exactly. Copy the client ID and
   client secret.
6. On a workstation with `rclone` and a browser, authorize against the new
   client and keep the token JSON it prints:

   ```bash
   rclone authorize "drive" "<client-id>" "<client-secret>"
   ```

7. Assemble the replacement block. Read the current one and carry its
   non-credential lines over verbatim — `team_drive` is empty here, because the
   remote targets the account's My Drive rather than a shared drive:

   ```bash
   kubectl -n database get secret rclone-gdrive \
     -o jsonpath='{.data.rclone\.conf}' | base64 -d
   ```

   ```ini
   [gdrive]
   type = drive
   scope = drive
   team_drive =
   client_id = <new client id>
   client_secret = <new client secret>
   token = <JSON printed by rclone authorize>
   ```

8. Write it to `kv/rclone-gdrive` property `rclone_conf` — the only place this
   credential lives. The seed validates the block before it reaches Vault and
   merges over the path, so nothing else there is disturbed:

   ```bash
   platformctl bootstrap seed rclone-gdrive --field rclone_conf --from-file gdrive.conf
   rm gdrive.conf
   ```

   `--from-file` reads the block's bytes directly. Prefer it over
   `PLATFORMCTL_RCLONE_CONF="$(cat gdrive.conf)"`: command substitution strips
   every trailing newline and the value lands in the environment, where the
   whole block is visible to anything that reads `/proc/<pid>/environ`.

9. The ExternalSecret refreshes hourly; force it rather than wait:

   ```bash
   kubectl -n database annotate externalsecret rclone-gdrive \
     force-sync="$(date +%s)" --overwrite
   ```

10. Confirm, in this order — the check reads the synced Secret, the job run
    proves Google accepts the credential:

    ```bash
    platformctl cluster status          # Secrets → rclone-gdrive-client-id: ✓
    job=postgres-backup-manual-$(date +%s)
    kubectl -n database create job --from=cronjob/postgres-backup "$job"
    kubectl -n database wait --for=condition=complete job/"$job" --timeout=10m
    kubectl -n database logs job/"$job" -c upload
    ```

    A completed job with no `shared Google Drive client_id` NOTICE is the
    finished state.

### 3.2 Draining a node that hosts a single-instance CNPG cluster

`platform-postgresql-cluster-non` and `platform-litellm-db-cluster` both run at
`instances: 1` on purpose. A single-instance CNPG cluster has no standby to
promote, so its `<cluster>-primary` PodDisruptionBudget reports **0 allowed
disruptions permanently** — not transiently. `kubectl drain` retries the
eviction until its `--timeout` expires, then fails, leaving the pod running and
the node half-drained:

```
error when evicting pods/"platform-litellm-db-cluster-1" -n "ai-sre":
  Cannot evict pod as it would violate the pod's disruption budget.
```

Waiting longer does not help. Delete the pod directly instead — a delete is not
an eviction, so it is not checked against the PDB, and the pod keeps its own
grace period, so Postgres can shut down cleanly. Do not pass `--grace-period`:
the operator may wait 180 seconds for clients to disconnect before it stops
Postgres, and a shorter limit kills it mid-shutdown, which means crash recovery
on the way back up.

If the Minecraft server runs on that node, read its row in §9.2 before
draining.

```bash
# 0. See what will block before starting. drain-check reports these as
#    `pdbAtZero` — it models placement, not eviction pacing, so a node can be
#    "drainable" here and still hang on a PDB. See
#    docs/memory-efficiency/07-drain-feasibility.md.
platformctl cluster drain-check

# 1. Drain everything that CAN move. Expect failures on the single-instance
#    clusters and on the Longhorn instance-managers, which are also PDB-bound.
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --force --timeout=360s

# 2. List the database pods still on the node. They move between workers, so
#    never reuse pod names from an earlier drain. An empty list means there is
#    nothing to delete.
kubectl get clusters.postgresql.cnpg.io -A \
  -o custom-columns=NAMESPACE:.metadata.namespace,CLUSTER:.metadata.name,WANTED:.spec.instances,RUNNING:.status.instances
kubectl get pods -A -l cnpg.io/podRole=instance \
  --field-selector spec.nodeName=<node> -L cnpg.io/cluster

# 3. Shut down gracefully each listed pod whose cluster shows 1 for both counts. The
#    node stays cordoned from step 1, so it goes Pending rather than
#    rescheduling onto a node about to reboot.
kubectl delete pod -n <namespace> <pod>

# 4. Confirm they are gone before touching the host.
kubectl get pods -A --field-selector spec.nodeName=<node> | grep -v Completed
```

Multi-instance clusters need none of this: `platform-postgresql-cluster-prd`
has replicas, so CNPG fails the primary over by itself and the drain evicts it
without complaint. If one of its pods is still listed in step 2, do not delete
it; find out why it did not drain.

After the host returns, `kubectl uncordon <node>`, then confirm each cluster
reports `1/1 Running` again and that `platform-vault-*` still has quorum.

## 4. TLS certs

**A certificate expires soon, or has expired.** cert-manager renews by itself 30
days before the end. An alert at 21 days means that renewal has been failing for
more than a week: find out why before you force anything. The old certificate
keeps working until it expires.

1. Which one, and since when:

   ```bash
   kubectl get certificate -A
   kubectl describe certificate <name> -n <namespace>
   ```

2. What stops it. The last line of a request usually names the reason:

   ```bash
   kubectl get certificaterequest,order,challenge -A
   kubectl get pods -n cert-manager
   kubectl get pods -n porkbun-webhook
   ```

   A webhook pod that keeps restarting stops every new certificate. Fix that
   first.

3. Then renew this one certificate. The old one stays in place until the new one
   is ready ([`cmctl`](https://cert-manager.io/docs/reference/cmctl/) is a
   separate download):

   ```bash
   cmctl renew <name> -n <namespace>
   kubectl get certificate <name> -n <namespace> -w
   ```

**ClusterIssuer health:**

```bash
kubectl get clusterissuer letsencrypt-prod -o yaml | yq '.status.conditions'
```

**DNS-01 troubleshooting:** read the log of the webhook that writes the DNS
record:

```bash
kubectl -n porkbun-webhook logs deploy/platform-porkbun-webhook
```

**Last resort: re-issue every certificate.**

> **This takes every website down until new certificates arrive.** It deletes all
> TLS Secrets that cert-manager manages, in the whole cluster. Never use it for
> one certificate or for an expiry warning, and never while the webhook or the
> issuer is failing: then nothing comes back.

```bash
platformctl bootstrap heal --tls-reissue
```

## 5. Troubleshooting symptom → fix

| Symptom                                                           | Fix                                                                                                        |
|-------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------|
| `applicationset/platform-services` stuck terminating             | `platformctl bootstrap heal --stuck-finalizer --kind ApplicationSet --name platform-services`              |
| `governance-<tenant>` waits for a deletion confirmation, or `ArgoCDDeletionWaiting` fires | Nothing is deleted until confirmed. Check what is listed, then confirm or back out: [Confirming a deletion](TENANT-MODEL.md#confirming-a-deletion). A revert alone does not end the wait |
| Pods CrashLoop with `Error: secret "<name>" not found`           | `platformctl tenants verify-secrets` — reports every ExternalSecret ref that fails to resolve against live Vault (missing kv path or missing field). Scans the `tenants/` tree by default; `--source cluster` scans applied state. The summary names any ref class it did not check |
| ArgoCD App stuck `OutOfSync` after manual edit                   | `kubectl annotate app <name> -n argocd argocd.argoproj.io/refresh=hard`                                    |
| `ArgoCDAppSetNotUpToDate`                                        | `kubectl -n argocd describe applicationset <name>` and fix the error in its conditions (generator, template or repo access) |
| `ArgoCDAppSetLostApplications`                                   | Check recent merges to `tenants/` or `bootstrap/` and, for a `-deployments` set, to `argocd/` in the tenant's deployments repo. Planned removal: nothing to do, clears within a day (silence it to stop repeats). Otherwise revert the merge, or `kubectl -n argocd describe applicationset <name>` to see why it stopped |
| Cert is `Pending` for >10 minutes                                | `kubectl describe certificate <name> -n <ns>` → look at events; usually DNS-01 propagation                 |
| ARC runners offline in GitHub                                    | ARC is dormant by default (CI runs on GitHub-hosted runners — see "Self-hosted CI runners (ARC)" below). If re-enabled: check `kv/<tenant>-github-app` field `installation_id`; check ARC controller logs in `arc-systems` |
| New tenant ns won't reconcile                                    | Re-run `platformctl tenants validate tenants/`                                                             |
| "Immutable field" errors during GitOps takeover                  | Delete the conflicting Deployments/StatefulSets/Pods so ArgoCD re-creates them                             |
| Vault kubernetes auth backend / `vault-admin` policy missing     | Re-run `platformctl bootstrap phase 3` on a fresh cluster (admin bootstrap is now part of phase 3, not a postInstall Job) |
| CNPG clusters not healthy                                        | Check Longhorn pods in `longhorn-system`; check PVC binding                                                |
| Pod stuck in `CrashLoopBackOff` 100+ restarts, no logs          | Liveness restarts reuse same overlay fs; stale state survives. **Not the Minecraft server pod:** never delete it. If its log mentions a read-only file system, follow [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only); otherwise [Superseded revision](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#superseded-revision). For any other pod, a full delete breaks the cycle: `kubectl delete pod <name> -n <ns>`. If pod is a CNPG standby with I/O errors, also delete its PVC — CNPG will pg_basebackup from primary. |
| CNPG standby `input/output error` on pgdata chmod               | Longhorn remount stuck. Delete pod + PVC: `kubectl delete pod <name> -n database && kubectl delete pvc <name> -n database`. CNPG creates replacement via pg_basebackup automatically. |
| `postgres-backup` / `litellm-db-backup` fail with `storageQuotaExceeded` | The Drive remote is full. Check with `rclone about gdrive:` from a pod mounting `rclone-gdrive`: a large `Trashed` figure is dumps deleted before the jobs used `--drive-use-trash=false`, still counted for 30 days. Freeing it is a permanent delete of expired backups, so it needs the owner's go-ahead: purge only the backup folder's trash with `rclone delete gdrive:postgres-backups --drive-trashed-only --drive-use-trash=false` (preview with `--dry-run`). `rclone cleanup gdrive:` empties the whole account's Drive trash, including files unrelated to backups; use it only when this Drive account holds nothing but backups. A full quota blocks the self-clean: the upload runs before the delete by design, so the jobs cannot free space on their own once quota is exhausted. Then trigger a manual run (§3). If `Trashed` is small, the live 3-day set itself has outgrown the quota — shorten retention or add storage. |
| Pod crashlooping on `EROFS`, PVC not full, device reads clean    | An iSCSI session drop aborted the ext4 journal and the mount latched read-only; it stays that way after the session comes back. Since Linux 6.12 the kernel no longer flips the superblock flag when it does this, so `/proc/mounts` still says `rw` and `node_filesystem_readonly` stays 0 — confirm from the node instead: `talosctl -n <node-ip> dmesg \| grep -E 'EXT4-fs error\|Remounting filesystem read-only\|session recovery timed out'`. The recurring `I/O error ... comm kubelet` lines afterwards are the volume-stats poll hitting an already-aborted filesystem, not a failing device. **Not the Minecraft world volume:** copy the world off first and never delete that pod, see [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only). For anything else, recover by deleting the **pod** (`kubectl delete pod <name> -n <ns>`) — restarting the container reuses the same read-only mount and can never fix it. See "Volumes that latch read-only" in §8. |
| `platformctl bootstrap heal --cert-approver` fails "not found"  | ArgoCD app is named `platform-kubelet-serving-cert-approver`, not `kubelet-serving-cert-approver`. Refresh directly: `kubectl annotate application platform-kubelet-serving-cert-approver -n argocd argocd.argoproj.io/refresh=normal --overwrite` |
| `platform-nginx-gateway-fabric` stuck `OutOfSync` / `Running`   | Helm cert-generator Job TTL race; run `platformctl bootstrap heal --stuck-sync --sync-app platform-nginx-gateway-fabric`. Not for a `governance-<tenant>` sync waiting on a deletion: it clears only `.operation`, so the old commit resumes ([Back out](TENANT-MODEL.md#back-out)) |
| Gateway HTTPS listener `InvalidListener` / all HTTPS routes failing | `wildcard-jdwlabs-tls` secret missing; `kubectl apply -f tenants/platform/services/nginx-gateway-fabric/postInstall/certificate.yaml` then wait 5–15 min for DNS-01 |
| One new pod has no working network (DNS fails, or `no route to host` to the kube API) or its node gets `connection refused` from it, while the same pod answers from inside and its neighbours are fine; container restarts do not help | The pod was given the address Cilium uses for `cilium_host` on that node. Cilium takes it from the node's pod range and Flannel's IPAM does not know it is in use. Confirm: the pod's `status.podIP` equals the `(router)` address from `kubectl exec -n kube-system <cilium pod on that node> -c cilium-agent -- cilium-dbg status --all-addresses`. Fix: delete the pod so it gets a new address; a pod owned by a Job is replaced only while the Job has retries left, otherwise wait for the next run or start a new Job. Every node has one such address, so any new pod can hit this. |
| `IngressPathProbeFailed` (critical) or `PublicGamePageProbeFailed` (warning, FWB map and Crew Lab console) fires for one production component while the others stay green | The component itself: no ready pod, a release serving the wrong content, or for `usersrole` a health check reporting something other than `UP`. The alert's `target` and `app` labels name it. Each probe's expected status and content are its module in `tenants/platform/services/blackbox-exporter/values.yaml`; check the app's pods and last release before the network row below. A deliberate change to a page title, a health answer or the `main.<hash>.js` bundle name the frontends must reference needs the module changed together with the build. The `profile-service` probe is a CORS preflight told apart from `usersrole` only by the spacing of its allowed-methods header and by the `usersui` origin being allowed; it does not show that the database is reachable. |
| `IngressPathProbeStale` or `PublicGamePageProbeStale` fires | No exporter replica has reported that target for 3 minutes, so its state is unknown rather than down. Check both blackbox-exporter replicas are running and that the target's `ServiceMonitor` exists. A target removed or renamed on purpose fires this until its last sample is an hour old. |
| `platform-gateway-nginx` ingress intermittently `ETIMEDOUT` (not connection-refused) into an `enforce: true` namespace after a cluster-wide Cilium agent restart/upgrade, unenforced namespaces stay reachable, and the affected pods' own health/readiness probes keep passing | A Cilium endpoint desync: the agent restart left most `platform-gateway-nginx` replicas with stale endpoint/policy state, so the NetworkPolicy they should be enforcing against silently drops real traffic while a kube-probe (pod-direct, off-node) never crosses that policy and keeps reporting healthy — zero alerts fire on their own. `IngressPathProbeFailed`/`IngressPathProbeMissing` (`tenants/platform/services/blackbox-exporter/values.yaml`) exist to catch this by probing through the real ingress path rather than trusting kube-probe health. Fix: delete the affected `platform-gateway-nginx` pods so the DaemonSet recreates them with regenerated Cilium endpoints, then verify every replica by hand — a connectivity matrix (`nc`/`curl` from each replica to the backend pod IP) — since the DaemonSet reports `Running` regardless of whether a given pod's endpoint has actually regenerated. This is a different trigger and mechanism from §9's managed-endpoint gap (a pod predating cilium-agent's own startup never gets an endpoint at all); this is a previously-managed endpoint going stale after the agent itself restarts. Live Hubble/`cilium endpoint` confirmation of the exact desync mechanism is still open — it needs an actual agent restart to observe and is deferred to the next natural occurrence. **A benign cause produces the identical `probe_success==0`-with-healthy-backend signature and has actually fired live: this cluster's router cannot hairpin a LAN client back to the cluster's own public IP through its port-forward rule, so any request to a `*.jdwlabs.com` hostname made from a device on the same LAN as the cluster — including, at the time, the blackbox-exporter pod itself — fails identically to a real desync while every backend pod, NodePort, and pod-to-pod path is 100% healthy.** `IngressPathProbeFailed`/`IngressPathProbeMissing` now probe `platform-gateway-nginx`'s in-cluster Service directly rather than the public hostname specifically to rule this out, so a firing of those two alerts can no longer be the hairpin. The hairpin can still mislead a human troubleshooting by hand, though: a manual `curl`/browser check of the public hostname from a LAN workstation reproduces it every time and is not evidence of a cluster-side problem. Distinguish the two before assuming desync: pod-to-pod connectivity to the backend healthy + all 5 gateway replica NodePorts reachable from every node + only the public-hostname path (tested from a LAN client) fails → hairpin, not desync; the same devices reachable off-LAN (e.g. over cellular) confirms it further. Only conclude desync once those checks pass and the Service-targeted probe is still failing. |
| `statefulset-revisions` warns `N/M pending roll` | A StatefulSet has an applied revision its pods have not adopted — expected under `updateStrategy: OnDelete`, where the controller records a new `updateRevision` but never rolls pods. Nothing is broken; the change is simply not running yet. **Not the Minecraft server pod:** never delete it. If its log mentions a read-only file system, follow [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only); otherwise [Superseded revision](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#superseded-revision). Adopt it elsewhere by deleting the pods deliberately, one at a time, verifying health between each. For Vault, expect a seal after each delete until the auto-unseal CronJob catches up. |
| `image-drift` warns `declared X, running Y` for a workload, or `DaemonSet update(s) unfinished` | An ArgoCD Application's Deployment/StatefulSet/DaemonSet spec asks for one image tag, but a pod matched by that workload's own selector is still running another. ArgoCD reports the Application Synced regardless — sync only confirms the spec was applied, not that any pod picked it up. Same root cause class as `statefulset-revisions` (stuck rollout, `OnDelete`, or an evicted-but-not-recreated DaemonSet pod), generalized to every workload kind. `DaemonSet update(s) unfinished: N/M pods updated` means some nodes still run the previous pod template, which is expected under `updateStrategy: OnDelete` until each pod is deleted. **Not the Minecraft server pod:** never delete it. If its log mentions a read-only file system, follow [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only); otherwise [Superseded revision](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#superseded-revision). Fix any other workload by recreating the stale pod(s) (`kubectl delete pod <name> -n <ns>`) and re-running `cluster status` to confirm the running tag now matches. For `kube-system/cilium`, do not recreate the pods together: follow [7.1](#71-updating-cilium-one-node-at-a-time), one node at a time. |
| `limitrange-adoption` warns `N container(s) predate their namespace LimitRange` | A namespace's `LimitRange` only defaults `resources.requests`/`limits` at pod admission — a one-time mutation on create, not a continuously enforced rule. Pods that existed before the `LimitRange` was applied keep running without the default forever; nothing later reconciles them, and ArgoCD reports the `LimitRange` resource itself Synced regardless. The listed pods are naked (often `BestEffort`) despite the namespace looking policy-governed. Leave the Minecraft server pod alone; it picks the default up when a StatefulSet change next replaces it; the planned restart keeps the same pod. Fix any other pod by recreating the named pod(s) so they re-admit under the current `LimitRange` — for a Deployment/StatefulSet-owned pod, `kubectl delete pod <name> -n <ns>` is enough; for Longhorn `engine-image-*`/`instance-manager-*` pods this happens naturally on the next node drain or Longhorn manager restart. |
| Detached Longhorn volumes accumulate after a StatefulSet is rebuilt | `longhorn-single` uses `Retain`, so a volume outlives the claim it was created for and never ages out. `platformctl cluster volumes list --class orphaned` reports which are genuinely unclaimed; `platformctl cluster volumes reclaim --all-orphaned --dry-run` shows exactly what a reclaim would delete and mutates nothing; re-run with `--confirm` to delete. Do **not** identify candidates by name or by the volume's own `status.kubernetesStatus.pvcName` — that field records the claim the volume was created for and repeats across every generation of the same StatefulSet, so several volumes carry the identical name and only one is live. The command resolves the claim the other way round, from each PVC's `spec.volumeName`, and refuses any volume a PVC or a `Bound` PersistentVolume still points at. Deleting the `volumes.longhorn.io` object cascades to its replicas and its `Released` PV. |
| TrueNAS zvols/datasets accumulate after PVCs are deleted | Both TrueNAS classes use `Retain`, so deleting a PVC deletes nothing on the NAS: one `truenas-iscsi` PVC leaks a zvol, an extent, a target and the target-extent mapping; one `truenas-nfs` PVC leaks a dataset and its export. None of it is visible to `kubectl`. `platformctl cluster volumes truenas list --class orphaned` reports what is genuinely unreferenced, `... reclaim --all-orphaned --dry-run` prints the exact per-object delete plan and mutates nothing, and `--confirm` deletes. Do **not** identify candidates by name — a provisioned object is named for the PVC UID it was created for and that name outlives the PV, the PVC and the workload. Liveness is proved only from a PersistentVolume that names the object or an open iSCSI session on a target that exports it; if the session list is unreadable, every zvol is refused. The NAS reports no client state for an NFS export, so that class has no session rung and the PV side is the whole of the evidence. See "Reclaiming leaked TrueNAS volumes" below. |
| `TrueNASCPUPackageHot` fires, or the TrueNAS host (192.168.1.205) is hot or has power-cycled unexpectedly | Read the current reading over SSH first — `ssh truenas_admin@192.168.1.205 sensors` (k10temp `Tctl`/`Tccd1`, mapped to `truenas_cpu_temperature_celsius{sensor="package"}`). A healthy read on this host (AMD Ryzen 7 7700X, 95C Tjmax) is 35-40C under a full pool scrub; the warning tier fires above 80C sustained for 5m and the critical tier above 90C for 2m, both below Tjmax, because by the time the part is regulating at its 95C limit the margin is already gone. Sustained heat under routine ZFS IO is a cooling-capacity fault, not a workload one — check the fan is actually spinning, the fan header/curve, dust in the heatsink, and chassis airflow; none of this is remotely fixable and needs a physical visit. `TrueNASUnexpectedReboot` (`truenas_uptime_seconds < 600`) fires independently on any reboot, planned or not, since a thermal cause cannot always be assumed — this same host has also returned on its own after a multi-hour absence with no thermal signature. Neither TrueNAS's own `alert.list` nor its journal reliably carries a thermal-shutdown record for a hard power-off (no IPMI on this board), so cross-check `probe_success{host="truenas"}` gaps and `truenas_uptime_seconds` resets in Prometheus/Grafana rather than expecting NAS-side confirmation. Pausing a running scrub/resilver from the TrueNAS UI sheds load and buys time but is not a fix. |
| `TrueNASExporterCollectorFailing` fires, or a TrueNAS metric family is missing while `TrueNASPrometheusExporterDown` is quiet | The exporter is up but one sub-collector's middleware call fails on every scrape, so every rule built on that family is silent. `kubectl -n monitoring logs deploy/truenas-prometheus-exporter \| grep sub-collector` names the collector and the error. `Method does not exist` (rpc `-32601`) means a TrueNAS upgrade removed or renamed the method: read the matching `release/<version>` tag of `truenas/middleware` for its replacement and change `cli/internal/truenasexporter/collector.go`, as was done when 25.10 removed `smart.test.results.query`. A permission error means the `prometheus-readonly` user lost its Readonly Admin privilege; restore it in the TrueNAS UI. Restarting the pod fixes neither and spends an auth attempt, and repeated auth attempts are what invalidated a key before (ADR 0025). `Not authenticated` is the exception; see the next row. |
| `TrueNASExporterAllCollectorsFailing` fires, or the exporter log says `[ENOTAUTHENTICATED] Not authenticated` | Every call is failing: the NAS is down, or the session is dead. Check the NAS first. TrueNAS expires a session after 30 days; from image v0.3.0 the exporter renews it at 14 days and reconnects by itself, at most one login per 2h, so read `kubectl -n monitoring logs deploy/truenas-prometheus-exporter \| grep -E 'logged in\|rejected\|failed to connect'` and `truenas_exporter_last_login_success` before acting. `TrueNASExporterLoginFailing` is the early warning: renewal has failed for 5h while the old session may still work, so fix what the log names before day 30 ([ADR 0033](adr/0033-truenas-exporter-renews-its-own-session.md)). On v0.2.0, or if the NAS is healthy and it has not recovered after 2h, restart the pod **once**. If the log says the key was rejected, do not restart: fix the user or key in the TrueNAS UI, rotate `kv/truenas-prometheus`, then restart once. |
| `TrueNASCSILoginRejected` fires | TrueNAS refused a login from `truenas-csi`. Each of its pods (the `truenas-csi-controller` Deployment and every `truenas-csi-node` pod) retries the same key with no attempt limit, after 1s doubling to 60s, and repeated failures invalidate a key (ADR 0025), so the key may already be gone when you read this. **Stop the driver first:** `kubectl -n truenas-csi create quota stop-logins --hard=pods=0 --dry-run=client -o yaml \| kubectl apply -f -`, then `kubectl -n truenas-csi delete pods --all`. Scaling down or suspending auto-sync does not hold: ArgoCD and the ApplicationSet controller revert both, while a quota absent from Git is left alone. Mounted volumes keep serving, but until the driver is back nothing on its StorageClasses can be provisioned, attached or detached: a restarted consumer pod cannot mount its volume and a deleted one may hang in Terminating. The alert then resolves because the logins stopped, not because the key works; `kubectl get pv` shows which volumes use `csi.truenas.io`. The driver has its own key, so democratic-csi and the exporter are not using the refused one. Then check the key and its user in the TrueNAS UI, rotate `kv/truenas-csi-driver` if it was invalidated, wait for the `truenas-csi-driver-api-key` Secret to sync, and `kubectl -n truenas-csi delete quota stop-logins`. |
| `HardwareHostTemperatureHigh` / `HardwareHostTemperatureCritical` / `HardwareHostTemperatureElevated` fires, or a Proxmox host has stopped abruptly with nothing in its logs | Read it live first — `ssh root@<host> 'cat /sys/class/hwmon/hwmon*/name; cat /sys/class/hwmon/hwmon*/temp1_input'` (millidegrees; `k10temp` is the CPU) — and compare with `host:hardware_cpu_temperature_celsius:max{host="<host>"}`. The warning tier is a 10m average at or above 90C, the critical tier a 5m average at or above 95C (not evaluated for pve5, whose CPU holds 95C under load by design), and `Elevated` a 6h average at or above 80C — chronic heat from a degrading cooler, the state pve1 was in when it powered off at 85-88C, below both acute tiers; pve1's thermal trip points are 105C and 110C and a thermal power-off leaves no log, which is why the history in Prometheus is the only record. On critical, shed load before anything else: migrate or stop VMs on that host. One host carries the HAProxy VM at 192.168.1.199 (pve5 since 2026-11-08), so losing that host also takes the Kubernetes API and ingress off the LAN — `LoadBalancerAddressUnreachable`. Then treat it as a cooling fault, not a workload one: these are small-form-factor machines whose only remedies are physical — fan actually spinning, dust in the heatsink, blocked intake, ambient temperature. After an abrupt stop with no alert, graph the series up to the gap: a climb into the 90s points at thermal, a flat line at ordinary temperature points elsewhere (power, firmware). `smartctl -a /dev/nvme0` on the host shows whether the unsafe-shutdown count moved. See "Hypervisor hosts and the load-balancer address" in §8. |
| `HardwareHostNvmeFailing` (critical) fires | Read the drive: `ssh root@<host> 'smartctl -A -H /dev/nvme0'` (a non-zero exit is normal for a drive past its rating). It means one of: media errors rose in the last 7 days; available spare is below 90%; a critical warning that temperature and passed rated wear do not explain; or a failed health check that they do not explain. Check the drive, make sure a fresh cluster backup exists, and ask the owner about a replacement. The host has one drive, so a replacement is that host's outage: move its guests first, and on pve5 that includes the HAProxy VM. A media error clears after 7 days without a new one; the other reasons last as long as the reading does. If the host is down for more than about an hour, the alert resolves and fires again when it returns: that is not a repair. It re-notifies every 120h. **Wear alone is deliberately silent, at any percentage**: a worn drive is kept until it shows trouble. Read it by hand with the same `smartctl` command (`Percentage Used`, `Available Spare`, `Critical Warning`, `Media and Data Integrity Errors`), or in Prometheus as `nvme_smart_percentage_used{job="pve-node"}`; it is the vendor's estimate and can pass 100%. Critical warning value 4 (with heat, 6) is expected from 100% wear and raises nothing there; below 100%, or with no wear reading, it does. Known gap: past 100% wear, that same bit set for another reason is not noticed; media errors and available spare are what cover it. |
| `HypervisorOOMKill` (critical) or `HypervisorMemoryPressure` fires | A Proxmox host ran out of memory, or is close to it. Look first, change nothing yet: `ssh root@<host> 'qm list; free -m; journalctl -k --since -24h \| grep -iE -e "out of memory" -e "oom-kill"'`. The kernel line names the process. A killed `kvm` is a guest VM; its id is in the `oom-kill:` line, as `/qemu.slice/<id>.scope`. Prometheus runs on a guest too, so the alert can come late, once that guest is back. Start a stopped guest only once `free -m` shows room for its full memory, because guests here have fixed memory. If there is none, shut down the least important guest first. A killed control plane or a killed guest that holds a database comes before everything else. |
| `HardwareHostNvmeWearMetricsMissing` fires | No reading newer than an hour. Check `HardwareHostUnreachable` and `HardwareHostMetricsDown` first; otherwise `ssh root@<host> 'systemctl list-timers nvme-wear.timer; journalctl -u nvme-wear -n 20 --no-pager; cat /run/nvme-wear/nvme.prom'`. A run that cannot read the drive leaves the old file, so a dead drive shows here. Install and repair: `scenarios/pve-nvme-wear-metrics.md` in `jdwlabs/infrastructure`. |
| `HardwareHostMetricsDown`, `HardwareHostMetricsMissing` or `HardwareHostTemperatureMissing` fires | Telemetry fault, most likely not a host fault. `MetricsDown` is suppressed only while that host's `:22` probe is *failing*, so it means the host is not known to be down — confirm with `probe_success{host="<host>"}`, which should read `1`; if that one host's series is missing, its reachability is unknown, and `HardwareHostProbeStale` is the alert that says so (`HardwareHostProbeMissing` fires only when every `-mgmt` probe is gone). `MetricsDown`: node-exporter is stopped, not installed, or not listening on the LAN address; `ssh root@<host> 'systemctl status prometheus-node-exporter; ss -ltnp \| grep 9100'`, then `scenarios/pve-node-exporter-install.md` in `jdwlabs/infrastructure`. All five hosts firing together right after this scrape config first deploys means the exporters were never installed. `MetricsMissing`: no `up{job="pve-node"}` at all — the `pve-node` ScrapeConfig is gone or Prometheus is not loading it; `kubectl -n monitoring get scrapeconfig pve-node`. `TemperatureMissing`: the exporter is scraped but exports nothing the recording rule selects; compare `node_hwmon_chip_names{job="pve-node",host="<host>"}` with the `chip_name` regex in `rules-hardware-hosts.yaml`. Until fixed, that host has no thermal alerting and no history. |
| `HardwareHostProbeStale` fires, or a blackbox-exporter replica is `Pending` | No replica has reported a probe result for that host in 3m, so its state is unknown — neither up nor down has been observed. `kubectl -n monitoring get pods -l app.kubernetes.io/name=prometheus-blackbox-exporter -o wide`: there should be two `Running` pods on two different worker nodes. Both gone at once: check pod status and events (`kubectl -n monitoring describe pod`, `rollout status`) and the hosting nodes' conditions (`kubectl get nodes`) before treating it as a host incident — a bad rollout or config change takes both pods with every host healthy. Only if their nodes are `NotReady`, check the hypervisors directly (`scenarios/host-remote-power-recovery.md` in `jdwlabs/infrastructure`). One `Pending` with `didn't match pod anti-affinity rules` or `Insufficient memory` is the expected state while one of the two large workers is down — the small workers cannot fit the replica — and clears when the node returns; it does not raise this alert, because the surviving replica keeps reporting. Do not relax the anti-affinity to get the second pod scheduled: two replicas on one node are lost together. |
| `LoadBalancerAddressUnreachable` fires, or `kubectl`/`talosctl`/every `*.jdwlabs.com` hostname times out from the LAN while pods are healthy | 192.168.1.199 is one HAProxy VM with no standby. It has run on pve5 since 2026-11-08; if it is not there, look in the Proxmox UI of any host for the VM `haproxy-1`. Check its hypervisor first — `HardwareHostUnreachable{host="pve5"}` firing means the VM went down with the host and comes back with it (`scenarios/host-remote-power-recovery.md` in `jdwlabs/infrastructure`). Host up but address dark: the VM is stopped or HAProxy is — `ssh root@192.168.1.204 'qm list'`, then `ssh haproxy-admin@192.168.1.199 'systemctl status haproxy'`; rebuild path is `scenarios/haproxy-vm-rebuild.md`. The cluster itself keeps running throughout — nodes do not reach the API through this address. A passing `kube-api-lb` does not rule out HAProxy: it proves only that something accepts TCP on `:6443`, not that the API backend answers and not that the separate `:443` frontend works. `gateway-https-lb` is the probe for `:443`; if it alone fails, check HAProxy's `:443` frontend and backend mapping first, then the gateway behind it (see the `IngressPathProbeFailed` row above). |
| `Released` PVs on `local-path` linger after a node is lost | The provisioner reclaims by scheduling a busybox helper pod **onto the volume's own node** to `rm -rf` the directory. The helper tolerates everything, so a cordoned or tainted node still reclaims normally, but a node that is `NotReady` or removed from the cluster can never run it — the PV stays `Released` and the on-disk `_work` stays on that node's `/var` forever. Longhorn's `Delete` needed no node scheduling, so this failure mode is new since CI `_work` moved to `local-path`. See "Self-hosted CI runners (ARC)" below for the post-incident check. |
| Grafana dashboards stop syncing from git, or `platform-grafana` goes red with `never became healthy` in the hook log | `platformctl gitsync status` reports each Connection and Repository with `health` and `sync.state`; it exits non-zero when any is unhealthy and prints the full health message. These resources live in Grafana's own API server, so `kubectl` and ArgoCD cannot see them and a red `platform-grafana` sync here means Git Sync is reporting itself broken, not that the deploy failed. Read the message on the **repository**, not the connection: a connection saying `GitHub App lacks required 'webhooks' permission` is describing a requirement derived from a bound repository's `write` workflow, and the App needs no webhooks grant. An empty result means Git Sync is credentialed but not connected. |
| An edit to `gitsync-resources.yaml` merged but changed nothing | The apply Job creates and never updates, so the next run finds the resources present and skips them. `platformctl gitsync recreate --repository <name> --dry-run`, then `--confirm`, deletes the repository **before** the connection (the repository references it) and requests an ArgoCD refresh of `platform-grafana` so the Job re-runs. `--repository` is required because more than one exists, and the shared connection is deleted only when no other repository still binds to it — recreating one folder leaves the others syncing. Both delete paths refuse while the repository still owns dashboards, because its remove-orphan-resources finalizer collects whatever it owns — `--allow-owned-dashboards` overrides that only when losing them is intended. **Adding** a repository is not this procedure: an absent resource is created by the ordinary sync, so a new folder needs no `recreate` at all. |
| Tenant dashboards sync into a folder of their own instead of the tenant folder that carries the tenant team's RBAC | Working as built, not drift. With `sync.target: folder` a repository's `metadata.name` *is* the created folder's UID, there is no field to aim it at an existing folder, and a repository cannot adopt a folder created outside provisioning — the tenant folder from `tenant.yaml` is made through the classic folders API by tenant-envelope, so it is exactly that kind. Naming the repository after the bare tenant would collide and stop the sync outright rather than merge the two. Both folders carry the same team grant, so the boundary holds and only the navigation is split; unifying them needs a folder Git Sync owns from creation, see `observability/README.md`. |
| A tenant's `<tenant>-dashboards` folder is readable by another tenant's team | The folder Git Sync creates has no folder-RBAC of its own, so it inherits Grafana's default Viewer/Editor grants — a synced tenant folder is instance-wide readable until something replaces its permission list. tenant-envelope's observability Job does that, keyed off `observability.grafana.gitSyncFolder` in the tenant's `tenant.yaml`; an unset key means no such Job is rendered at all. The grant is a `PostSync` hook, `tenant-<t>-grafana-gitsync-folder-rbac` in `monitoring`; look for `folder <uid> permissions set` in its log, and for `no gitSyncFolder set for this tenant` in the `Sync`-phase Job when the key is missing. It waits up to 4m10s for the folder on each of its two attempts (`backoffLimit: 1`, inside a 1000s `activeDeadlineSeconds`) and fails rather than skipping, because "the folder is not there yet" and "the folder is there and open" are the same observation without asking. A 403 on the permissions write means the `provisioningFolderMetadata` feature toggle is off — Grafana refuses permission writes on provisioned folders without it. The most common cause is a repository added without its `tenant.yaml` key; `python3 tools/check-gitsync-tenant-folders.py` gates that in CI. |
| A tenant folder went world-readable after someone deleted its repository | Expected consequence, and the reason `gitsync delete` refuses it. With `sync.target: folder` the folder is a resource the repository owns, so the remove-orphan-resources finalizer takes it, and the one Grafana recreates carries the inherited Admin/Editor/Viewer grants until that tenant's PostSync hook runs again — which nothing schedules on its own, because a hook Job's absence is not drift and `selfHeal` never fires. The remedy is a **sync**, not a refresh: `argocd app sync governance-<tenant>`. A hard-refresh annotation re-renders the manifests and re-runs the comparison and nothing else, and nothing about that Application changed when the repository was deleted — so it compares `Synced`, no sync operation is created, and the hook still never runs. `platformctl gitsync recreate --repository <name> --confirm` issues that sync itself and names every Application it synced. |
| A rotated GitHub App key or an edited `connection.json` will not take effect | `recreate` retains a shared connection and `gitsync delete --kind connection` is refused while any repository references it, so with several folders the connection is unreachable by default — that is the guard working, not a missing path. `platformctl gitsync recreate --repository <name> --with-connection --dry-run`, then `--confirm`, widens the plan to every repository bound to that connection and then the connection last, and the apply Job brings all of them back in one run. Expect every folder to stop syncing for one sync interval, not just the named one. |
| A credential must be rotated from a script or an agent, with no terminal | `platformctl bootstrap seed <spec> --field <name> --from-file <path>` (`--from-file -` reads stdin) writes one field with no TTY. With no value source the command refuses before it connects to Vault, exits 1, and prints the command that would have worked — it never blocks on a prompt it cannot display. The value is stored byte-for-byte apart from one trailing newline; see §6.1 for the full rule and why no `--value` flag exists. |
| A new field must be added to an already-seeded Vault path | `platformctl bootstrap seed <spec> --field <name>` writes that property alone, merging over what is there, so the other credentials are neither re-supplied nor prompted for. An unknown spec key or field name is refused with the valid set listed — a mistyped key used to select an empty spec, write nothing and still report success. |
| `CronJobHasNotSucceededRecently` / `CronJobNeverSucceeded` / `CronJobLastRunDidNotSucceed` | The named CronJob is failing, not being scheduled, or its jobs never complete. `kubectl get cronjob <name> -n <ns>` for `LAST SCHEDULE`, then `kubectl get jobs -n <ns> --sort-by=.metadata.creationTimestamp \| tail` and read the last pod's logs. A CronJob scheduled less often than every 6h will trip these on a healthy run — the 24h threshold assumes nothing slower exists, so such a job needs its own rule rather than a bumped threshold. |
| `CronJobFailingIntermittently` | At least 3 runs of the named CronJob failed in 6h with successes in between, so `KubeJobFailed` keeps clearing itself. `kubectl get jobs -n <ns> --sort-by=.metadata.creationTimestamp` shows only what the history limits kept; read the logs of deleted runs in Loki and look for what the failed runs share (node, time, a dependency). Clears once the window holds fewer than 3 failures or no success between them. |
| `BackupArtifactStale` (critical) | The producer has published no verified artifact inside the budget it publishes for itself as `backup_max_age_seconds`. The archive store is what to look at, not the job's exit code — the whole point of the rule is that a job can exit 0 having written nothing. Check the CronJob's last runs first (the rules above usually fire alongside), then list the artifact directory. Do not silence this by widening the budget; widen it only if the schedule genuinely changed. |
| `BackupArtifactEmpty` (critical) | The newest artifact is zero bytes: the job **ran, reported, and wrote nothing**. This is the JDWLABS-338 shape. It no longer fires on a producer that has never written any state — an exporter serving placeholder zeros publishes `backup_state_reported 0` and both criticals are suppressed for it, because "never measured" and "measured zero" are different conditions and only the second is this. Read the last job's logs for a failed archive step, and confirm the source it was reading is where it is supposed to be. |
| `BackupArtifactNotQuiesced` (warning) | The newest artifact was taken while its source was running and could not be stilled — the copy is usable, the unreachable source is the problem. Not raised for a source deliberately scaled to zero: that counts as at rest and publishes `1`. So this firing means something was meant to be running and was not — treat it as a pointer at the workload, not at the backup. |
| `BackupFreshnessSignalMissing` (warning) | A producer that was publishing freshness gauges has stopped, so its staleness and empty-artifact alerts can no longer fire. Check the producer's exporter pod and its ServiceMonitor target in Prometheus. **It expires 14d after the last sample and Alertmanager then sends an explicit `resolved` notification — that is the lookback running out, not the backup recovering.** Never read a resolve on this alert as recovery; confirm the target is scraping again. A producer that must never disappear silently also needs a static `absent()` expectation naming it, which cannot expire — see `docs/observability/JOB-OUTPUT-FRESHNESS.md`. |
| `BackupStateNeverReported` (warning) | A producer's exporter has been serving placeholder values for longer than the freshness budget that producer publishes for itself, and still nothing has written real state. **`BackupArtifactStale` and `BackupArtifactEmpty` are suppressed for it while this fires**, so the artifact is unmonitored — that is why this exists rather than letting the suppression be silent. Normal only for a backup deployed but not yet run; past the budget it means the job is completing without publishing its metrics. Check that the job's last step actually wrote its state (for the Minecraft world backup, the `…-backup-metrics` ConfigMap in `jdwillmsen-prd`) and that its ServiceAccount may still create it. |
| `JdwillmsenMinecraftBackupVisibilityLost` (critical) | The escalation of the warning above: `backup_state_reported` has read 0 for over **twice** the producer's own budget, and `kube_cronjob_status_last_successful_time` proves the CronJob has actually completed a run in that window — so this is not a young deployment waiting on its first run, it is a reporting path that broke while the backup itself kept succeeding. Not a failing backup — a backup nobody has been able to see for days, the exact sustained-blindness shape a warning alone cannot distinguish from a routine startup gap. Follow the same remediation as `BackupStateNeverReported` above. If the CronJob has never once succeeded, this rule stays silent by design — that case is `CronJobNeverSucceeded`'s and `JdwillmsenMinecraftBackupCronJobAbsent`'s to describe, not a reporting-path failure. |
| `JdwillmsenMinecraftBackupCronJobAbsent` (critical) | The dead-man's switch for the world backup itself: its CronJob in `jdwillmsen-prd` is suspended, deleted, or was never created. Read from kube-state-metrics, **not** from the backup's own gauges, which is the whole point — the exporter Deployment outlives the CronJob and goes on publishing the freshness series on its behalf, so nothing derived from those gauges can see the CronJob disappear. Check `kubectl get cronjob -n jdwillmsen-prd` and that ArgoCD has the tenant's deployment repo synced. A static expectation, so it keeps firing indefinitely and cannot resolve itself. If the backup is being retired on purpose, delete the rule in the same change — it exists to force that decision, not to be silenced. |
| `JdwillmsenMinecraftBackupProducerAbsent` (critical) | The static expectation that something **reports on** the Minecraft world backup — the exporter Deployment, not the backup. It is not the dead-man's switch for the backup itself and must not be read as one: the exporter publishes the freshness series whether or not any backup is happening, so a deleted CronJob leaves this perfectly quiet. `JdwillmsenMinecraftBackupCronJobAbsent` above is the switch that covers that. Not derived from the producer's own metrics, so it fires on a cluster where the exporter was never deployed and keeps firing indefinitely. Check the backup exporter Deployment, its Service and ServiceMonitor in `jdwillmsen-prd`, and that ArgoCD has the deployment repo synced. If the world backup is being decommissioned on purpose, delete the rule in the same change — it is meant to force that decision, not be silenced. |
| `JdwillmsenMinecraftServerRolloutWedged` (critical) | The server's StatefulSet wants a newer revision than its pod runs, and has for thirty minutes. Never delete the pod or run a rollout restart. Read the server's log first. If it mentions a read-only file system, copy the world off before anything restarts it: [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only). Otherwise follow [Superseded revision](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#superseded-revision). |
| `JdwillmsenMinecraftVolumeRecoveryAbsent` (critical) | No scheduled volume check exists in `jdwillmsen-prd` — its CronJob is suspended, deleted, or was never created. The check only reports: nothing deletes or restarts the server automatically. It feeds `JdwillmsenMinecraftWorldVolumeReadOnly` and `JdwillmsenMinecraftServerStaleRevision`, so both are silent while this fires. `NodeKernelFilesystemFault` and `NodeKernelISCSISessionRecovery` read the node's kernel log instead and do not depend on this check, but confirm kernel lines are reaching Loki before trusting their silence. Check `kubectl get cronjob -n jdwillmsen-prd`, and that ArgoCD has the tenant's deployment repo synced. Until it is back, look for `Read-only file system` in the server's log yourself. If the volume is read-only, **copy the world off it before anything restarts it**: do not send `stop`, delete the pod or restart anything. Steps: [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only). Like the producer-absent rule above, this is a static expectation and not a measurement, so it keeps firing indefinitely and cannot resolve itself. If the check is being retired on purpose, delete the rule in the same change — it exists to force that decision, not to be silenced. |
| `JdwillmsenMinecraftVolumeRecoveryFailing` (critical) | The volume check is scheduled, and its runs are failing, so a read-only world volume or a server stuck on an old revision may go unreported. A failed Job means the run could not start, errored or overran its deadline (`backoffLimit: 0`, so there is no retry). A run that finds a fault still exits 0 and logs `read_only_volume` or `stale_revision`; a healthy one logs `{"event":"healthy"}`. A run that cannot read what it needs, such as after a revoked grant, fails and names no cause: `state_unknown` means the server pod or its StatefulSet could not be read, and `volume_unknown` means the server is not ready and its log could not be read, so the volume may be read-only. Find the last failed run with `kubectl get jobs -n jdwillmsen-prd --sort-by=.metadata.creationTimestamp \| tail` and read its pod log, then look for `Read-only file system` in the server's log yourself. If the volume is read-only, **copy the world off it before anything restarts it**: do not send `stop`, delete the pod or restart anything. Steps: [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only). The alert clears on its own once runs stop failing — it is bounded to failures started in the last 30 minutes, because a CronJob retains its last failed Jobs and nothing evicts them once failures stop. |
| `JdwillmsenMinecraftWorldArchiveShrank` (critical) | Defined in the FWB chart in `jdwillmsen/jdw-deployments`, not in this repo. The newest world archive is more than 2% smaller than the **median** of the past week's archives. A played-in world grows, so falling below its own recent middle means bytes went missing between the world volume and the tarball. Read the server log for `Corruption: N missing files` and the CSI driver's log for an fsck that recovered a journal, and **stop the next backup before it rotates the last good archive away** — the claim keeps 14 and takes one a night. The baseline is the median and not the peak on purpose: the world is a LevelDB, and a backup that lands mid-compaction captures both generations of the tables being merged, which inflates that one archive and makes the next honest one look like a loss against it. That shape paged for a day on 2026-09-05 over a world that had lost nothing. To tell them apart, diff the save-time file lists the server prints under `Data saved. Files are now ready to be copied.` for the two backups: compaction removes `.ldb` tables and re-creates them at the same sizes and grows the `MANIFEST`, and no chunk data leaves. Real loss removes tables without replacing them. This rule stays silent when the exporter is serving placeholder zeros (`backup_state_reported 0`) or a genuinely empty archive — those are `BackupStateNeverReported`/`JdwillmsenMinecraftBackupVisibilityLost` and `BackupArtifactEmpty`, so each condition pages once from the rule that can describe it. |
| `JdwillmsenMinecraftAgentDisconnected` (critical) | The chat agent's desired presence is `present` and it has been out of the world for most of the last ten minutes. Run `tools/mc presence ls` first: if the agent is meant to be out, park it (`tools/mc presence park agent --for 2h --reason <text>`) and the page resolves on the next evaluation. Otherwise the known cause is Xbox Live holding the account in abuse mode: sign into the agent's Microsoft account in a browser and clear the security challenge, and the agent's own retry loop logs it back in. A parked agent never raises this. Whether the agent is in the world is read from `mc_agent_connected` rather than the presence loop's observed state, so a presence store that goes unready and freezes the presence gauges cannot hide a lost session. A leader handover is bridged if the new leader's presence series appear within three minutes of the old one's; a longer gap resolves the page, and it re-fires at least five minutes after the new series appear. While the leader exports no presence series (no leader yet, presence switched off, or its tables not yet migrated) the rule falls back to `mc_agent_connected` alone, averaged over the same ten minutes, so it pages on a session that stays down and also on one that keeps flapping. The page then carries no `actor` label. That fallback cannot tell a parked agent from a disconnected one, because `mc_agent_connected` reads 0 for both. So a parked agent can page while its presence series are missing: check `tools/mc presence ls` and the agent's leader and presence-store logs before chasing Xbox Live. With no agent metrics at all it is silent and `JdwillmsenMinecraftAgentConnectionSignalAbsent` pages instead. |
| `JdwillmsenMinecraftAfkBotsDegraded` (warning) | Two shapes, told apart by the label. With `actor`: that bot should be present and has been out of the world for most of the last thirty minutes. This includes a bot pod that died, since the agent ages a silent bot's status out after a minute. `protocol_spoofed` log lines followed by short sessions mean a protocol-schema change the spoof cannot bridge. With `deployment`: that bot's pod has had no available replica for most of thirty minutes while the agent exports no presence series for it (agent down, no leader yet, presence switched off, or its tables not yet migrated). Whenever a bot's presence series exist this shape stands down and the `actor` one pages instead, so one dead pod raises one alert. When the page switches branches, because the agent or its presence series vanish while an `actor` page is firing, the `actor` page resolves and the `deployment` one only fires after its own fifteen-minute hold: expect about fifteen minutes with no page before it does. A leader handover is bridged if the new leader's presence series appear within three minutes of the old one's. A parked bot raises neither shape, and neither does a Deployment set to `replicas: 0` in git, including the minutes spent at zero once it is scaled back up. Park bots for gameplay and keep `replicas: 0` for maintenance. A presence store the agent cannot read can raise the `actor` shape for bots that are fine, since a status table it cannot read turns every bot's observed state to 0: if `JdwillmsenMinecraftPresenceStale` is firing too, fix the store first. |
| `JdwillmsenMinecraftActorParkedLong` (warning) | An actor has held a presence override with no `until` for over 24 hours, and nothing clears one of those on its own. If the override is still wanted, make it that actor's default in the minecraft-fwb chart's actor list so git says so, then run `tools/mc presence unpark <actor>` once that change has synced: changing the default does not clear the override, and the warning stays until it is cleared. Otherwise clear it with `tools/mc presence unpark <actor>`; the warning resolves within about three minutes, since the rule bridges a leader handover of that length. |
| `JdwillmsenMinecraftPresenceStale` (warning) | The presence leader has not completed a tick that read both its overrides and the actor statuses for over five minutes, and has held that for five more. The leader agent's log says which read fails, and the two fail differently. `presence_tick_skipped` is a failed override read: parks, expiries and wakes are frozen, and desired state and override ages hold their last values. `presence_status_read_failed` is a failed status read: the loop still evaluates, expires and kicks, but reads every bot as out of the world, so `JdwillmsenMinecraftAfkBotsDegraded` may page for bots that are fine once the outage passes thirty minutes. Either way, check the Postgres cluster behind it. `store_open_failed` at startup is the likeliest production cause: Postgres was unreachable when the agent started, so it runs without a store for the life of the process, its stamp stays at the seed of 0, and the warning never clears on its own. Restart the agent pod once Postgres is back. `presence_store_unready` means its presence tables are not migrated. A new leader seeds its stamp at 0, so one that never reads the store warns too; one that reads it within the hold does not. With no stamp at all (presence switched off, no leader yet, or the agent gone) it is silent, and the agent connection rules cover the last. |
| `BackupBudgetMissing` / `BackupArtifactSizeMissing` (warning) | A producer publishes a success timestamp but not `backup_max_age_seconds` / `backup_last_artifact_bytes`. The matching critical (`BackupArtifactStale` / `BackupArtifactEmpty`) has nothing to compare against and can never fire for that producer, so it is unmonitored while looking healthy. Fix the producer's gauge set rather than the rule; the contract's three gauges are all required. |
| `BackupDriveSpaceLow` / `BackupDriveFillingUp` (critical) | The Drive holding both dumps has under 6 GiB free, or at the past week's rate fills within 7 days. Once full, both backup jobs fail and cannot clean up after themselves. Normal free space is near 9 GiB (three days of dumps is about 6 GiB of 15), and four runs a day add about 1.9 GiB, so if expiry stops the 6 GiB line is crossed about a day and a half later with some three days left. See what uses the space with `rclone about gdrive:` from a pod mounting `rclone-gdrive` (the `dump-fetch` pod in [RESTORE.md](RESTORE.md) Step 0): `used` is this Drive's files, `trashed` is deleted files still counted, `other` is Gmail and Photos. Compare the dump sizes with `rclone lsl gdrive:postgres-backups`. The fix is the owner's call: add storage, remove unrelated files, or shorten retention, which deletes backups. Do not delete dumps to quiet this. |
| `BackupDriveQuotaMissing` / `BackupDriveQuotaStale` (warning) | Free space has not been measured for over 13h, so the two alerts above are blind; it says nothing either way about how full the Drive is. Check the last `database/postgres-backup` runs: a `WARN: could not read the Drive quota` line in the `upload` container means `rclone about gdrive:` failed. No warning and no `backup_drive_` lines in the `postgres-backup-metrics` ConfigMap means the remote reports no total or free (unlimited storage or a shared drive). If the job itself is not completing, follow the backup alerts firing beside this. It waits 13h before firing, so the first rollout, whose first reading comes within 6h, stays silent. |
| `BackupArtifactBelowFloor` (critical) | The newest artifact is non-empty but smaller than the floor its producer publishes as `backup_min_artifact_bytes`. For the database dumps that means data is missing from it: a database dropped, or the wrong cluster dumped. Compare with the earlier dumps (`rclone lsl` from the `dump-fetch` pod in [RESTORE.md](RESTORE.md) Step 0) and read the job's `dump` container log. Lower the floor only if the database genuinely shrank. |
| `PostgresBackupCronJobAbsent` / `LitellmDbBackupCronJobAbsent` (critical) | The CronJob that is the only backup of that cluster is suspended, deleted or was never created. Read from kube-state-metrics, so the job's exporter cannot hide it. Check `kubectl get cronjob -n database postgres-backup` (or `-n ai-sre litellm-db-backup`) and the `platform-postgres-backup` / `platform-litellm-db-backup` Applications. If the backup is being retired on purpose, delete the rule in the same change. |
| `PostgresBackupProducerAbsent` / `LitellmDbBackupProducerAbsent` (critical) | Nothing publishes that job's freshness gauges, so its stale, empty and size-floor alerts cannot fire. Check the `<job>-exporter` Deployment, Service and ServiceMonitor in the job's namespace. Not evidence that backups are running: the exporter publishes whether or not they are. |
| `PostgresBackupPlaceholderStuck` / `LitellmDbBackupPlaceholderStuck` (critical) | The exporter is up but has served placeholder state (`backup_state_reported 0`) for over 26h — four scheduled runs at the 6h cadence — so `BackupArtifactStale` and `BackupArtifactEmpty` are suppressed for it and nothing has been watching the artifact. This is the escalation of `BackupStateNeverReported` (warning) for the two database dumps: past a full day a placeholder payload cannot be a fresh exporter waiting on its first run. State is not reaching the exporter either way — check the job's last runs, then its `…-metrics` ConfigMap in the job's namespace. Unlike `JdwillmsenMinecraftBackupVisibilityLost` it does not require a past successful run: a dump that has never published leaves the artifact equally unwatched, and `CronJobNeverSucceeded` / the `…CronJobAbsent` criticals describe the schedule side. |
| `CNPGWALArchiveStale` / `CNPGWALArchiveFailing` / `CNPGWALVolumeUsageHigh` | Staged for WAL archiving with the barman-cloud plugin and inert until a cluster has it attached (§3, Backups). Stale: no segment archived from the primary for 15m, so point-in-time recovery stops at the last one. Failing: archive attempts have been failing for 15m; read the plugin sidecar's log and check the ObjectStore's credentials and space. Volume: pg_wal is over 70% of the data volume, usually a stuck archive or an inactive slot (`CNPGReplicationSlotInactive`). |
| A pod reports `Read-only file system` while every layer above the kernel looks healthy | The filesystem is latched read-only without `/proc/mounts` ever changing: since Linux 6.12 ext4's error handler sets an internal emergency-RO bit instead of `SB_RDONLY`, so `node_filesystem_readonly` stays 0, the `VolumeAttachment` stays `true`, and the CSI node pod logs nothing. The evidence is in the node's kernel ring buffer only. Query it in Loki: `{job="integrations/talos/kernel", node="<node>"} \|~ "(?i)ext4-fs error"`. `NodeKernelFilesystemFault` fires on this within a minute, but only for a node that ships its kernel log (see "Node kernel logs" in §8); check the node is sending before trusting the absence. **Not the Minecraft world volume:** copy the world off first and never delete that pod, see [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only). For anything else, recovery is a remount, which in practice means deleting the pod (and, if the journal aborted, detaching/reattaching the volume). |

### Refused sign-ins in production (`JdwlabsSignInRefusalsHigh`)

More than 20 sign-ins refused (`401` or `429`) on `/auth/authenticate` in
`jdwlabs-prd` within an hour. Normal is a handful a day at most; one person
mistyping does not get near 20. It goes to Discord only, as do the two alerts
below, which read `sign_in_refusals_total` from the services themselves:

- `JdwlabsPasswordRefusalsSteady`: more than 15 counted tries on one surface
  (`sign_in`, or `current_password` for the check before a password change)
  within two hours. After the alert above has fired it stays quiet about sign-in
  for up to three hours, so look at the graph once more before calling it over.
- `JdwlabsPasswordChecksBusy`: more than 10 checks turned away as `busy` within
  10 minutes while enforcing. A replica is at its cap, so other people may be
  unable to sign in even with the right password.

The services have a per-account limit with a mode: `off`, `report` (the default)
or `enforce`, set by `UR_SIGN_IN_LIMIT_MODE` (`usersrole`) and
`ID_SIGN_IN_LIMIT_MODE` (`identity-service`). The counter's `reason` reads
differently by its `mode` label:

| `reason` | `mode="enforce"` | `mode="report"` |
|---|---|---|
| `wrong_password` | a password was checked and was wrong | the same |
| `waiting` | refused unchecked, the account is in a pause | would have been refused; the check ran and was answered as usual, right or wrong |
| `busy` | refused unchecked, the replica is at its cap | would have been refused; the check ran |

With the mode `off`, or on a release without the limit, nothing is counted and
these two alerts cannot fire.

Look, without reading any logs, at this graphed over the last two hours:

```
sum by (job, pod, status) (http_server_requests_seconds_count{namespace="jdwlabs-prd", uri="/auth/authenticate"})
sum by (job, pod, surface, reason, mode) (sign_in_refusals_total{namespace="jdwlabs-prd"})
```

These are plain counts since each container started, so even a pod's first
request shows. A count that drops means a restart, not that anything stopped.

- `401` and `429` flat for the last few minutes: it has stopped. Note the time and size.
- Still climbing with no new `200`: someone is guessing and not getting in.
  Keep watching. Only `mode="enforce"` slows them, per account and per replica;
  `report`, `off` and older releases refuse nothing.
- `surface="current_password"`: these are not in the request counts above.
  Someone who is already signed in is guessing that account's password, so the
  session may be stolen. Find `actorUserId` on the "credential change was
  checked" lines of the `usersrole` or `identity-service` log and reset that
  account.
- `busy` climbing with `mode="enforce"` and real people cannot sign in: switch
  the limit off by setting both variables to `"off"` (keep the quotes, YAML reads a
  bare `off` as false) in the production values in `jdwlabs/deployments`. The
  restart also clears the pauses. This removes the protection and the two
  alerts above, so keep watching the request counts and set it back once it is
  over.
- A `200` that rose or first appeared during or after the burst, even if the
  refusals have stopped: a guess may have worked. Find the targeted account in
  the `usersrole` log (or `identity-service`, once it serves sign-in) and reset
  its password. A token the attacker already holds keeps working for up to two
  hours after the reset.

Those logs name who tried to sign in. Read them on screen only: do not copy
lines or addresses into chat, tickets, PRs or AI tools.

### Not enough memory to lose a worker (`KubeMemoryOvercommit`)

**The three game servers (crew lab, FWB family world, proving grounds) are tied
to the largest worker. If it fails they stay down until it is back, however much
memory is free elsewhere.**

The alert means that memory requests, not counting `tenant-low` pods (the crew
units, stopped by hand), exceed what the nodes hold without the largest one. It
also counts control plane memory, which ordinary pods cannot use, so **a quiet
alert does not promise that everything else fits**. It goes to `ai-sre` only.

**What happens when the largest worker fails**

- The old pods show `Terminating`. Deployments start replacements, which may
  stay `Pending`; StatefulSet pods are not replaced until the old pod or the node
  is removed by hand.
- Prometheus and Alertmanager run on it, so there may be no alert at all.

**What to do first**

1. Open a PR in `jdwillmsen/jdw-deployments` setting `crew.replicas: 0` in
   `charts/crew-lab/values.yaml`. Merged and synced, it stops the units and
   `crew-control`; allow about 15 minutes. A unit with its own `replicas` needs
   0 too (also `values-fwb-seed-unit.yaml` if that unit is up).
2. Tell the owner the crew is stopped and why.
3. Check that the other services start. Revert once the worker is `Ready`.

If the alert fires with every worker healthy, lower requests that are far above
real use, or add worker memory.

**What not to do**

- `kubectl scale` the crew deployments: Argo CD self-heal puts them back.
- Set `crew.enabled: false`: that deletes the units' volumes.
- Delete volumes, or remove a stuck pod or the node before the worker is
  confirmed off and the owner agrees.
- Silence the alert, or move a service to `tenant-low` to clear it.

## 6. Non-interactive / CI mode

Two non-interactive paths exist, for two different jobs. `--non-interactive`
supplies **every** prompt from environment variables and is what a full CI
bootstrap uses. `bootstrap seed --from-file` supplies **one** field's value
from a file or stdin, and is what rotating a single credential uses — see
§6.1.

When `--non-interactive` is set, `platformctl` reads every prompt value
from environment variables. The contract:

| Phase / prompt                                    | Env var                                          |
|---------------------------------------------------|--------------------------------------------------|
| Vault addr override                               | `PLATFORMCTL_VAULT_ADDR`                         |
| Vault token (post-init)                           | `PLATFORMCTL_VAULT_TOKEN`                        |
| `kv/porkbun` `api-key`                            | `PLATFORMCTL_PORKBUN_API_KEY`                    |
| `kv/porkbun` `secret-key`                         | `PLATFORMCTL_PORKBUN_SECRET_KEY`                 |
| `kv/grafana` `admin-user`                         | `PLATFORMCTL_GRAFANA_ADMIN_USER`                 |
| `kv/grafana` `admin-password`                     | `PLATFORMCTL_GRAFANA_ADMIN_PASSWORD`             |
| `kv/longhorn` `htpasswd_string`                   | `PLATFORMCTL_LONGHORN_HTPASSWD`                  |
| `kv/alertmanager` `discord_webhook_url`           | `PLATFORMCTL_ALERTMANAGER_DISCORD_WEBHOOK`       |
| `kv/alertmanager` `htpasswd_string`               | `PLATFORMCTL_ALERTMANAGER_HTPASSWD`              |
| `kv/holmes` `webhook_token`                       | `PLATFORMCTL_HOLMES_WEBHOOK_TOKEN`               |
| `kv/usersrole` `jwt_secret`                       | `PLATFORMCTL_USERSROLE_JWT_SECRET`               |
| `kv/argocd-dex` `admin-password-hash`             | `PLATFORMCTL_ARGOCD_DEX_ADMIN_PASSWORD_HASH`     |
| `kv/argocd-dex` `headlamp-client-secret`          | `PLATFORMCTL_ARGOCD_DEX_HEADLAMP_CLIENT_SECRET`  |
| `kv/argocd-dex` `github-client-id`                | `PLATFORMCTL_ARGOCD_DEX_GITHUB_CLIENT_ID`        |
| `kv/argocd-dex` `github-client-secret`            | `PLATFORMCTL_ARGOCD_DEX_GITHUB_CLIENT_SECRET`    |
| `kv/argocd-dex` `google-client-id` (optional)     | `PLATFORMCTL_ARGOCD_DEX_GOOGLE_CLIENT_ID`        |
| `kv/argocd-dex` `google-client-secret` (optional) | `PLATFORMCTL_ARGOCD_DEX_GOOGLE_CLIENT_SECRET`    |
| `kv/<tenant>-github-app` `github_app_id` (optional) | `PLATFORMCTL_<TENANT>_GITHUB_APP_ID`           |
| `kv/<tenant>-github-app` `github_app_installation_id` (optional) | `PLATFORMCTL_<TENANT>_GITHUB_INSTALLATION_ID` |
| `kv/<tenant>-github-app` `github_app_private_key` (optional) | `PLATFORMCTL_<TENANT>_GITHUB_PRIVATE_KEY`  |
| `kv/<tenant>-ai-keys` `openai_api_key` (optional) | `PLATFORMCTL_<TENANT>_OPENAI_API_KEY`            |
| `kv/<tenant>-ai-keys` `anthropic_api_key` (optional) | `PLATFORMCTL_<TENANT>_ANTHROPIC_API_KEY`      |
| `kv/<tenant>-ai-keys` `openrouter_api_key` (optional) | `PLATFORMCTL_<TENANT>_OPENROUTER_API_KEY`   |
| `kv/<tenant>-ai-keys` `nvidia_api_key` (optional) | `PLATFORMCTL_<TENANT>_NVIDIA_API_KEY`            |
| `kv/<tenant>-discord-bot-token` `token` (optional) | `PLATFORMCTL_<TENANT>_DISCORD_BOT_TOKEN`       |
| `kv/rclone-gdrive` `rclone_conf` (Phase 5; re-seedable, §3.1) | `PLATFORMCTL_RCLONE_CONF`            |

Tenant name in env-var keys is uppercased, with `-` → `_`. So tenant
`dotablaze-tech` maps to `PLATFORMCTL_DOTABLAZE_TECH_GITHUB_APP_ID`.

Every `kv/<tenant>-*` path is optional: a tenant is not obliged to deploy the
service that consumes one, and the ARC runner sets that consume `-github-app`
are dormant. Seeding skips an unsupplied tenant path and says so rather than
prompting. Naming a field with `--field` writes it regardless.

### 6.1 Seeding one credential with no TTY

`platformctl bootstrap seed` used to drive an interactive form unconditionally,
so with no terminal it failed inside the form library naming `/dev/tty`, or
blocked. An automated actor facing a bad credential therefore had no sanctioned
way to replace it. `--from-file` is that way:

```bash
# from a file
platformctl bootstrap seed truenas-csi --field api_key --from-file ./api-key
rm ./api-key

# from stdin — "-" is the path
some-secret-source | platformctl bootstrap seed truenas-csi --field api_key --from-file -
```

It takes exactly one spec and exactly one field; `--field` may be omitted when
the spec has only one field. There is no `--value` flag on purpose: argv is
readable through `/proc` and the shell records it in history, so a credential
passed that way outlives the rotation meant to retire it.

**What is stored.** The bytes exactly as supplied, minus one trailing line
terminator (`\n` or `\r\n`), which `printf`, `echo` and every editor append and
no seeded credential ends in by intent. `--keep-trailing-newline` keeps it.
Quotes and leading, interior or trailing whitespace are never stripped — they
can be part of a secret, and nothing at write time can distinguish a deliberate
quote from an accidental one. So do not wrap the value in quotes the shell will
not itself remove: `--from-file` receives whatever the file holds.

**When nothing can supply the value**, the command refuses before it connects
to Vault or opens a port-forward, exits 1, and prints the command that would
have worked. It never blocks on a prompt it cannot display:

```
error: "seed truenas-csi/api_key has no value source: no terminal is attached and PLATFORMCTL_TRUENAS_CSI_API_KEY is unset"
help[3]:
  - platformctl bootstrap seed truenas-csi --field api_key --from-file <path>
  - platformctl bootstrap seed truenas-csi --field api_key --from-file -   # reads the value from stdin
  - or set PLATFORMCTL_TRUENAS_CSI_API_KEY in the environment
```

The value itself never reaches stdout, stderr or the event stream. Success
names the path, the field, and whether it was `created` or `updated`.

**`--json` event stream:** every state transition emits one
newline-delimited JSON line. Schema:

```json
{"ts":"2026-05-12T18:00:00Z","phase":"bootstrap","name":"vault-init","status":"ok","message":"applied"}
```

`status` is one of `info | progressing | ok | broken | failed`. Exit codes:

| Code | Meaning                       |
|------|-------------------------------|
| 0    | Done                          |
| 1    | Hard failure                  |
| 2    | Still progressing (timed out) |
| 3    | Broken state                  |
| 4    | User aborted                  |

**Example GHA workflow:**

```yaml
jobs:
  bootstrap-staging:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Install platformctl
        run: |
          curl -fsSL https://github.com/jdwlabs/platform/releases/latest/download/platformctl-linux-amd64 \
            -o /usr/local/bin/platformctl
          chmod +x /usr/local/bin/platformctl
      - name: Bootstrap
        env:
          KUBECONFIG: ${{ secrets.STAGING_KUBECONFIG }}
          PLATFORMCTL_VAULT_ADDR: ${{ secrets.STAGING_VAULT_ADDR }}
          PLATFORMCTL_PORKBUN_API_KEY: ${{ secrets.PORKBUN_API_KEY }}
          # ... every PLATFORMCTL_* var the seed specs need
        run: platformctl bootstrap --non-interactive --branch ${{ github.sha }} --json
```

## 7. Cluster lifecycle

etcd is backed up daily to the NAS; restoring it when the control servers are
lost is in [ETCD-BACKUP.md](ETCD-BACKUP.md).

**Drain a node:** `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`
If the Minecraft server runs on that node, read its row in §9.2 first.

**Rolling Talos upgrade:** see `jdwlabs/infrastructure` README. After
the upgrade completes, `platformctl bootstrap verify` should report all
gates green.

**Disaster recovery (rebuild from this repo):**

1. Restore the Vault snapshot (if available) into a fresh cluster.
2. `platformctl bootstrap --non-interactive` with the env vars supplied
   from the operator's offline backup.
3. PostgreSQL clusters come up **empty**: nothing restores them
   automatically, because no CNPG backup exists to bootstrap from. Once
   `rclone-gdrive` is seeded, restore each backed-up cluster from its newest
   dump on Drive with [RESTORE.md](RESTORE.md) before letting applications
   write to it. Expect to lose up to 6 hours of data (§3, Backups).

### 7.1 Updating Cilium one node at a time

The agent DaemonSet uses `updateStrategy: OnDelete`
(`tenants/platform/services/cilium/values.yaml`). Merging a change syncs the new
template, but a node keeps its old agent until that pod is deleted. The
`cilium-operator` Deployment is not covered: it rolls as soon as the change
syncs.

**Before merging, read the chart diff.** Render the current and the new version
with this repo's values and compare them. Certificates the chart generates
differ on every render; ignore those.

```bash
for v in <current> <new>; do
  helm template cilium cilium --repo https://helm.cilium.io --version "$v" \
    -n kube-system -f tenants/platform/services/cilium/values.yaml > "cilium-$v.yaml"
done
diff -u cilium-<current>.yaml cilium-<new>.yaml
```

For a new Cilium version, read the upstream upgrade guide for it, including its
version notes, and meet its three requirements:

- **One minor release at a time.** Move to the latest patch of the current
  minor first, then to the next minor. Upstream tests no other upgrade or
  rollback path.
- **`upgradeCompatibility`.** For a minor upgrade, set it to the minor first
  installed here (`upgradeCompatibility: "1.20"` in the values file), in the
  same change.
- **Pre-flight check**, before merging. It pre-pulls the new images and checks
  the existing policies:

  ```bash
  helm template cilium cilium --repo https://helm.cilium.io --version <new> \
    -n kube-system -f tenants/platform/services/cilium/values.yaml \
    --set preflight.enabled=true,agent=false,operator.enabled=false > cilium-preflight.yaml
  kubectl create -f cilium-preflight.yaml
  kubectl -n kube-system get ds cilium cilium-pre-flight-check    # READY equal on both
  kubectl -n kube-system get deploy cilium-pre-flight-check       # READY 1/1
  kubectl delete -f cilium-preflight.yaml
  ```

**Record the baseline** before merging: the pod hash, and what these report.

```bash
kubectl -n kube-system get pods -l k8s-app=cilium -o wide -L controller-revision-hash
platformctl cluster status
platformctl cluster netpol coverage
```

**Plan one window for the whole update, with no node reboots in it** (no Talos
upgrade, drain or power work). A rebooted node re-reads the Cilium ConfigMap
while keeping its old agent image, and the operator has already moved to the
new version. Upstream expects all components to run the same version, so finish
or go back within the window.

**Expected warning:** after a change to the agent's pod template, `image-drift`
in `platformctl cluster status` warns from the merge until the last agent pod
is deleted. That warning alone does not count as "worse" for the fourth gate in
§9.3.

A change to the Cilium ConfigMap alone does not change the pod template, so
`UP-TO-DATE` stays at 8/8 and `image-drift` stays quiet. Every agent still has
to be deleted for the change to take effect.

**Silence the rollout alert.** `KubeDaemonSetRolloutStuck` fires after 15
minutes (`for: 15m`) with the update unfinished and no pod updated in the last
five minutes, so a slow node or a pause raises it. Silence that one alert for
this DaemonSet, for the length of the window only:

```bash
kubectl -n monitoring port-forward svc/platform-kube-prometheus-s-alertmanager 9093
# in a second terminal
amtool --alertmanager.url=http://localhost:9093 silence add \
  alertname=KubeDaemonSetRolloutStuck namespace=kube-system daemonset=cilium \
  --duration=3h --author=<you> --comment="Cilium node-by-node update"
# when done, with the ID printed above
amtool --alertmanager.url=http://localhost:9093 silence expire <id>
```

If the work runs longer than planned, add a new silence. If it is abandoned
half-way, expire the silence so the alert can do its job.

**Node order:** control plane first (`talos-6iz-oey`, `talos-fow-vbk`,
`talos-oam-s4g`), then the workers, with the two busiest last
(`talos-4h8-zy6`, `talos-lx0-6a4`). Confirm the list with `kubectl get nodes`.

**For each node:**

1. Delete its agent pod and wait for the replacement to be Ready. `kubectl
   rollout status` does not work with `OnDelete`. If `wait` reports no matching
   resources, the new pod does not exist yet; run it again.

   ```bash
   kubectl -n kube-system delete pod -l k8s-app=cilium --field-selector spec.nodeName=<node>
   kubectl -n kube-system wait pod -l k8s-app=cilium --field-selector spec.nodeName=<node> \
     --for=condition=Ready --timeout=5m
   kubectl -n kube-system get pods -l k8s-app=cilium --field-selector spec.nodeName=<node> \
     -L controller-revision-hash
   kubectl -n kube-system exec <new-pod> -c cilium-agent -- cilium-dbg status --brief   # OK
   ```

2. **Gateway check.** Wait two minutes (two scrapes), then query Prometheus.
   Every target must read `1`, and `IngressPathProbeFailed` must not be pending:

   ```bash
   platformctl observability query --datasource prometheus \
     --query 'probe_success{target=~".*-ingress"}'
   platformctl observability query --datasource prometheus \
     --query 'ALERTS{alertname="IngressPathProbeFailed"}'          # no matching series
   ```

   Those probes reach one gateway replica at random, so on a node that hosts a
   replica also call `jdwlabs-container-prd`, the service behind
   `container-prd-ingress`, from that replica and expect `200`:

   ```bash
   kubectl -n jdwlabs-prd get endpointslices -l kubernetes.io/service-name=jdwlabs-container-prd
   kubectl -n nginx-gateway get pods --field-selector spec.nodeName=<node> \
     -l gateway.networking.k8s.io/gateway-name=platform-gateway
   kubectl -n nginx-gateway exec <gateway-pod> -- \
     curl -sS -o /dev/null -w '%{http_code}\n' --max-time 5 http://<backend-ip>:8080/
   ```

   If it fails, see the `platform-gateway-nginx` row in §5.

3. **Pod-to-pod and DNS check**, from a new pod on the node. Use the IP of a
   CoreDNS pod on a different node:

   ```bash
   kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide
   kubectl -n default run netcheck --image=busybox:1.36 --restart=Never --rm -i \
     --overrides='{"spec":{"nodeName":"<node>"}}' -- sh -c \
     'nslookup kubernetes.default.svc.cluster.local && wget -qO- -T 5 http://<coredns-ip>:8181/ready'
   ```

4. Check the four gates in §9.3, then move to the next node.

**Stop** when any step or gate fails: the new agent is not Ready within the
5 minutes, `cilium-dbg status` is not `OK`, a probe reads `0` or its alert is
pending, or the pod check fails. Delete no further agent pod. The upgraded node
is not a sample to leave running while you investigate: fix it inside the
window, or go back as below.

**Finishing**, after the last node:

```bash
kubectl -n kube-system get ds cilium          # UP-TO-DATE 8 of 8, READY 8
platformctl cluster status                    # no worse than the baseline, image-drift warning gone
platformctl cluster netpol coverage           # no lower than the baseline
amtool --alertmanager.url=http://localhost:9093 silence expire <id>
```

**Pausing:** stop deleting pods, for as short a time as possible. No further
agent is replaced, but this is not a stable state: an agent that is evicted, or
a node that joins, starts with the new version, and a node that reboots gives
its old agent the new config. Finish or go back within the same window.

**Going back:** revert the change in git and merge the revert. Do not use
`kubectl rollout undo` or `helm rollback`: Argo CD self-heals the DaemonSet back
to what git says. For a minor version, read the upstream rollback notes first.
Once the revert has synced, list the agents:

```bash
kubectl -n kube-system get pods -l k8s-app=cilium -o custom-columns=\
'NODE:.spec.nodeName,CONFIG_READ:.status.initContainerStatuses[?(@.name=="config")].state.terminated.startedAt'
```

Delete the pod on every node whose `CONFIG_READ` (UTC) is later than the
original merge, one node at a time with the same checks. That covers replaced
agents and rebooted nodes, including after a ConfigMap-only change, where the
pod hash never changes. Write the node list down first: a replacement pod also
shows a later time. If the agent on a node cannot become Ready, revert first
and then delete that pod. Then run the finishing checks.

## 8. Observability quick-refs

**A node short of page cache:** `NodePageCacheThrashing` names a node that has
been re-reading its running programs from disk for an hour. `MemAvailable`
looks normal while it happens, and the next burst of load can stall the whole
node. List what it hosts with `kubectl get pods -A -o wide --field-selector
spec.nodeName=<node>`. If a database primary runs there, plan a switchover to a
larger node before the next backup run: `kubectl cnpg promote <cluster>
<replica> -n database`. It drops open connections once, and in production it
needs the owner's approval. Then move what can run elsewhere. It can clear
by itself after hours: `rate(node_vmstat_pgmajfault{job="node-exporter"}[15m])`
is under 30 on a healthy node.

**Loki queries:**

```
{namespace="argocd"} |= "ERROR"                               # ArgoCD errors
{namespace="vault"} | json | __error__=""                     # Structured Vault logs
{namespace="cert-manager", container="cert-manager"} |= "DNS" # DNS-01 detail
{job="integrations/talos/kernel"}                             # Node kernel ring buffer
{job="integrations/talos/kernel", node="<node>"} |~ "(?i)ext4-fs error|i/o error"
```

**Node kernel logs.** Talos has no journald, so nothing tails these off disk —
the node pushes its ring buffer to a listener on the `alloy-logs` DaemonSet on
that same node, and the `node` label is only meaningful because of that. The
stream carries `facility`, `priority` and `level` as structured metadata, so
filter on those with `| priority="crit"` rather than expecting stream labels.

> **The `NodeKernel*` fault alerts are blind until the nodes have their
> `KmsgLogConfig`.** The platform side only listens. Each node needs the
> document applied from `jdwlabs/infrastructure` ("Kernel log rollout plan" in
> its `docs/OPERATIONS.md`), and until then an empty result and a quiet alert
> say nothing about that node.

`NodeKernelLogsMissing` names a node whose collector has taken in no kernel
line for about 15 days (359h, just inside Prometheus retention). It counts
lines at the `alloy-logs` listener, so it does not prove they reached Loki. It
stays inactive until some node has sent a line more than a day ago, so it
starts by itself with the rollout: a day after the first node, it names every
node still unconfigured. It goes inactive again 15 days after the last
collector that has counted a line is gone.

The window is long because a healthy node can be silent that long, and a new
collector pod starts from 0: Talos does not send old lines again. The price is
that a node whose path breaks after it has sent lines is named only about 15
days after the last one, and a `NodeKernel*` alert can miss a fault on it in
that time. After changing a node or the listener, check for new lines yourself
rather than waiting for this alert. A healthy node silent for longer than the
window still warns. A rebuilt node that keeps its name is covered by its old
lines for as long; check it by hand.

If Prometheus ever keeps less than 15 days (its size limit can cut retention
short), shorten the window with it. Otherwise a node that stops sending is
never named while its collector pod lives, and a new pod can warn once the old
lines are gone.

When it fires, or when `{job="integrations/talos/kernel"}` is empty, check in
order: the node's `talosctl -n <node-ip> get kmsglogconfig -o yaml`, then the
`alloy-logs` pod on that node.

The receiving port is unauthenticated and bound on every node address (Talos
offers no auth for log shipping, and the collector chart cannot express a
loopback-only bind), so this stream is *injectable* — a line in it is not proof
the kernel emitted it. When a `NodeKernel*` alert fires with nothing corroborating
it, confirm against the node itself with `talosctl dmesg` before acting on it.

**Log-derived alerts.** These are LogQL, so they are *not* `PrometheusRule`
objects and do not appear in Prometheus. They live as ConfigMaps in
`tenants/platform/services/loki/postInstall/`, are delivered to the Loki ruler
by the Loki chart's rules sidecar, and post to the same Alertmanager as every
metric-derived alert. To see what the ruler actually loaded and its evaluation
state — the sidecar failing to deliver a file is otherwise silent:

```
kubectl -n monitoring exec sts/platform-loki -c loki -- \
  wget -qO- --header 'X-Scope-OrgID: platform' \
  http://127.0.0.1:3100/prometheus/api/v1/rules
```

The ruler's rule store keys tenants by *directory*: files sitting directly in
the watch folder are ignored, not loaded into a default org. The sidecar mounts
at `/rules/platform` precisely so that directory is the org name.

`LiteLLMModelGone` (`rules-litellm.yaml`) names the LiteLLM route to an AI model
that its provider answers with HTTP 410 or 404. The route name says which entry
in `model_list` to replace. Each dead model raises one notice:

| Failure | Routes named |
|---|---|
| Dead primary, a fallback answers | the primary |
| Dead fallback, a later one answers | the dead fallback |
| Every model dead | each of them |

A fallback is only tried when the models before it fail, so a dead one is
reported the first time it is needed, not when the provider drops it.

LiteLLM's own lines do not say this reliably: it logs nothing about a model that
a fallback covers for. The rule reads two lines the gateway's callback
(`custom-callbacks-configmap.yaml`) prints, for any provider:

```
litellm_attempt_failed status=500 model_group=pr-reviewer
litellm_fallback_failed status=404 model_group=pr-reviewer-fb1
```

Neither carries anything from the request or the error text but the route name.

- `litellm_attempt_failed` is a request's first failed attempt, whatever its
  status, at most once per request. A request with a bad key, for a route its
  key may not use, or with a prompt over the limit prints `status=none` or
  `status=400`. A request for an unknown model prints nothing.
- `litellm_fallback_failed` is printed for a fallback that answers 404 or 410,
  and for no other status. A `/v1/messages` request prints it twice.
- A model LiteLLM is cooling down after an error is not called, so it prints
  nothing: a dead model shows one line per cooldown, not one per request.

The same provider model listed under two routes is reported once for each.

Replace the model in `tenants/platform/services/litellm/values.yaml`. Test the
replacement with a real request first: a model can be in the provider's public
list and still answer 404.

**Prometheus alert routes:** the Discord receiver reads `kv/alertmanager`
`discord_webhook_url`; the config is the `alertmanager-config` **Secret**,
rendered by the ExternalSecret of the same name — there is no ConfigMap to
inspect. Which receivers an alert actually resolves to is a property of the
route tree, not of the receiver list, so read it from the routing matrix in
`tests/alertmanager-routing/routing-matrix.yaml` rather than by eye. That
matrix is resolved by Alertmanager's own engine in CI on every PR, so it is
the citation for every routing claim in this section — including the ones
below. `tests/alertmanager-routing/run.sh` renders the ExternalSecret the way
ESO does and re-runs the whole matrix locally; a routing question the matrix
does not already answer is a case to add to it.

**Who gets what:** `severity: critical` reaches both the `ai-sre` relay and
Discord. `severity: warning` **without a `tenant` label** reaches the relay
only — deliberately, because mirroring the chart's warning population into
Discord as well would bury the criticals. A `warning` that *does* carry a
`tenant` label also reaches Discord, via its tenant route; see "Tenant alert
routing" below. Anything else (`info`, no `severity`) falls through to the root
`discord` receiver. `Watchdog` and `InfoInhibitor` are dropped at `null`
routes that sit at the top of the list, so they are dropped whatever other
labels they carry. A `continue: true` route resumes at the next *sibling*
only; it never falls back to the parent's receiver, so an alert that matches a
child route and no later sibling reaches that child's receiver and nothing
else.

An untenanted critical therefore produces **two** Discord messages, from two
independent senders on unrelated schedules:

| Sender | Carries | Timing |
|---|---|---|
| Alertmanager `discord` receiver | the raw alert — labels, summary, runbook link | Alertmanager's `group_wait`/`repeat_interval` (30s / 4h; 24h for `jdwillmsen` warnings) |
| `ai-sre` relay's own Discord post | **the Holmes RCA**, plus any Jira ticket and gated PR it opened | whenever the investigation finishes, and only once per dedupe window |

The RCA is only ever in the relay's message. The Alertmanager one arrives
first and is the page; the relay one arrives later and is the analysis.
Neither deduplicates the other — that duplication is accepted so a dark relay
still leaves a human notified.

A `critical` alert is also a **source** in the `inhibit_rules` block (it
suppresses a `warning` sharing the same `alertname` and `namespace`), so
raising a rule's severity to `critical` changes what it inhibits as well as
where it routes.

`HardwareHostNvmeFailing` and `HardwareHostNvmeWearMetricsMissing` are the
exception to both tables' defaults: they reach Discord and the relay at any
severity and repeat every 120h, because they can stay true for weeks.

**Tenant alert routing:** a `PrometheusRule` alert only reaches a tenant's
route if the rule's `labels` block sets `tenant: jdwlabs` or
`tenant: dotablaze-tech` — the namespace-level `platform.jdwlabs.io/tenant`
label used elsewhere in the observability stack is not visible to
Alertmanager. Both tenant routes currently resolve to the shared `discord`
receiver (see `alertmanager-config-externalsecret.yaml`). A tenant route sits
above the critical fallback route and does not continue, so a tenant alert
reaches Discord at any severity — including `warning`, which an untenanted
alert does not. To verify a tenant's route live, fire a test alert carrying
the label (e.g. `amtool alert add tenant=jdwlabs alertname=Test` against the
Alertmanager API) and confirm it lands under the `tenant = "jdwlabs"` route in
the Alertmanager UI's Status → routing tree before checking it reached
Discord.

**Tracing (Tempo) — `TempoNoSpansReceived`:**

Tempo ingesting nothing is invisible by default: a counter that never
increments publishes no series, so an ordinary threshold alert cannot fire on
it. That is why the rule pairs a rate check with `absent()`, and why an empty
query result below is a finding rather than a tooling failure.

The metric to use is `tempo_distributor_traces_per_batch_count`. Do not reach
for a spans-received counter — this Tempo publishes no metric containing
"received" or "span", so querying one returns empty no matter how many spans
are flowing, and any alert keyed on it can never clear. Confirm the name
against the running version before trusting it; it has changed across Tempo
releases:

```
kubectl -n monitoring exec deploy/platform-grafana -c grafana -- curl -sG \
  "http://platform-kube-prometheus-s-prometheus.monitoring.svc:9090/api/v1/label/__name__/values" \
  | tr ',' '\n' | grep tempo_distributor
```

1. Distinguish the two failure modes:

   ```
   sum(tempo_distributor_traces_per_batch_count)
   ```

   A **value of 0** means Tempo is up and scraped but nothing is emitting — an
   emitter problem, which is the common case. An **empty vector** means the
   metric itself is gone: either Tempo is not being scraped, or the name moved
   in an upgrade. That is a Tempo/monitoring problem, not an emitter one, so
   check step 2 before hunting for services.

2. Rule out a scrape problem before chasing emitters — `up{job="platform-tempo"}`
   should be `1`. If Tempo itself is down, the alert is a symptom, not the cause.

3. Identify what is supposed to be emitting. Tracing is opt-in per service; the
   set of instrumented services is small and deliberate, so "nothing is sending"
   is usually the removal of the one service that was.

4. If the emitting service was decommissioned on purpose, instrument a
   replacement — do not silence the alert. An empty tracing backend that nobody
   is told about is the exact condition this rule exists to surface.

**AI-SRE relay (`AiSreRelay*` alerts):**

The relay receives every critical/warning alert from Alertmanager and decides
whether it becomes an investigation, a Jira ticket, and possibly a remediation
PR. It exposes hand-written counters on `:8080/metrics` — no `go_*` or
`process_*` series, so `up` is the only health signal about the target itself.

Every `Handle()` increments exactly one of two counters, so their sum is
"alerts the relay processed" and the pair partitions every delivery:

| Metric | Meaning |
|---|---|
| `ai_sre_relay_investigations_run_total` | Alerts investigated |
| `ai_sre_relay_repeats_skipped_total` | Refires deduplicated against an open ticket |
| `ai_sre_relay_investigations_total{result}` | Finished investigations, `ok` or `failed` |
| `ai_sre_relay_jira_upsert_failures_total` | Alerts whose ticket could not be filed or updated |
| `ai_sre_relay_repo_rejections_total` | Remediations discarded at the repository allowlist |
| `ai_sre_relay_path_rejections_total` | Remediations aimed at a file nothing reconciles: outside the path globs, on the denylist, a release not listed in its `tenant.yaml`, or a file not on `main` |
| `ai_sre_relay_content_rejections_total` | Remediations whose body was a `kind: Secret` manifest or a placeholder credential |
| `ai_sre_relay_unverified_rejections_total` | Remediations that could not quote a live read from the investigation showing the defect |

The `path`, `content` and `unverified` counters are refusals the relay makes
in code before it writes anything.
Treat any remediation PR as a claim to check, never as a fix to trust:

- It edits exactly one existing file under
  `tenants/<t>/services/<release>/` that the release's `tenant.yaml` entry
  actually reads. It never creates files.
- It never contains a Secret or a credential value. A missing Secret is fixed
  by seeding Vault behind the existing ExternalSecret, never by committing one.
- Its body carries a **Live-state verification** section: the Holmes read it
  cites and the output it quoted. The relay has checked that the quote really
  appears in that read. It has not checked that the quote shows what the PR
  claims. Compare the claim with the quote, and with the cluster, before you
  approve.

The guard table and the runbook for a dropped remediation are in the relay's
README (`apps/backend/ai-sre-relay/README.md` in `jdwlabs/apps`). These
refusals only exist in the relay version that is actually deployed. Check the
image in `tenants/platform/services/ai-sre-relay/postInstall/ai-sre-relay.yaml`
before assuming a guard was in force.

Diagnosing a quiet relay — the three states look identical from Discord, and
these queries separate them:

```
up{job="ai-sre-relay", namespace="ai-sre"}                          # 1 = scraped
sum(increase(ai_sre_relay_investigations_run_total[6h]))            # work done
sum(increase(ai_sre_relay_repeats_skipped_total[6h]))               # work deduplicated
```

- Both counters flat while alerts fire → the webhook path is broken. Check the
  Alertmanager `ai-sre` receiver and the relay's bearer token, not the relay's
  own logic.
- Skips climbing, investigations flat → dedupe is swallowing everything,
  usually a Jira ticket left open past the end of its firing episode. Close it.
- `up` empty rather than 0 → the ServiceMonitor has stopped selecting the
  Service; every other relay alert is blind until it is restored.

A dark relay costs visibility, not just automated remediation. `continue: true`
on the `ai-sre` route resumes at the next sibling, never at the parent, so an
untenanted `warning` reaches the relay and no one else — the relay is the sole
recipient of every warning a tenant route does not also claim, which is every
platform warning. That is why the two dead-man's
switches, `AiSreRelayProcessingNothing` and `AiSreRelayMetricsTargetDown`, are
`critical`: at `warning` the alert reporting the relay dark would be delivered
only to the dark relay. The others stay `warning` because the relay is
still handling traffic in those states and fans the alert out itself.

`AiSreRelayJiraWritesFailing`: two or more ticket writes failed in 12h, the
latest within 5h. A single failure does not alert. The relay log has the Jira
error:

```
{namespace="ai-sre", container="relay"} |= "jira upsert failed"
```

While a dead-man's switch is firing, treat the Alertmanager UI as the warning feed.

Being `critical` also makes those two inhibit sources (see "Who gets what"
above). No warning currently shares an `alertname` with either, so nothing is
suppressed in practice today — but the promotion is a change to the inhibit
graph, not only to the route tree.

**Alert investigator (`AiSreHolmesDown`, `AiSreHolmesInvestigationsFailing`):**

Holmes does the investigating; the relay only calls it. Without it, warnings
reach nobody, so both alerts are `critical` and reach Discord from Alertmanager
directly. They still go to the relay too: it cannot investigate them, but it
posts its own failure notice.

- `AiSreHolmesDown`: `platform-holmes-holmes` has had no available replica, or
  its metric has been absent, for 15m. It inhibits the other alert. If the
  metric is absent, check kube-state-metrics before Holmes.

  ```
  kubectl -n ai-sre get deploy,pods -o wide
  kubectl -n ai-sre describe pod -l app=holmes
  ```

- `AiSreHolmesInvestigationsFailing`: three or more investigations failed in
  2h, with failures still arriving for 50m, while Holmes looks up. It clears
  40m after the last failure. It does not check whether others succeeded. It
  reads `ai_sre_relay_investigations_total{result="failed"}`. The error on each line says where to look:

  ```
  {namespace="ai-sre", container="relay"} |= "holmes investigation failed"
  ```

  `connection refused` or `context deadline exceeded` is the path to Holmes or
  Holmes hanging: check both pods' addresses against the "address Cilium uses"
  row in §5. `status 500` is Holmes failing, usually its model backend: check
  the Holmes and LiteLLM logs.

**What these cannot report.** Prometheus, Alertmanager and Loki each run one
replica. Without Prometheus, neither alert is evaluated; without Alertmanager,
neither is delivered. Nothing inside the cluster reports that. All three can sit on the
same node, and losing it then silences everything at once, including any alert
about Holmes. The failure alert needs three failures in 2h, so a broken Holmes
that is still running goes unreported while few alerts arrive. It needs the
relay to be scraped (`AiSreRelayMetricsTargetDown` reports that), and failures
counted by a relay pod that dies before its next scrape are lost.

**Volumes that latch read-only — `FilesystemReadOnly`, `CSIVolumeStagingFailing`:**

**Stop here if this is the Minecraft world volume.** Nothing recovers it
automatically, and a restart or remount can start a disk repair that drops
files. Do not delete the pod or follow the recovery steps in this section. Copy
the world off the volume before anything restarts it: [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only).

> **Neither alert in `storage-integrity` detects an ext4 emergency-RO latch on
> these nodes.** Nodes run 6.18.34-talos, so the kernel takes the no-`SB_RDONLY`
> path described below and `node_filesystem_readonly` reads 0 throughout;
> `CSIVolumeStagingFailing` needs a CSI call to fail, and no CSI call is made
> while an already-staged volume latches. **The only thing that detected either
> occurrence was the workload's own stdout** — `Read-only file system` from the
> entrypoint. The check that reads that message lives with the workload in the
> deployments repo, not here. It only reports: it raises
> `JdwillmsenMinecraftWorldVolumeReadOnly` and changes nothing. The broader
> "every layer we collect reported green through a total data-path failure" gap
> is addressed below in "Health signal semantics — what an assertion is allowed
> to claim," which is also where `NodeKernelFilesystemFault` — the first alert
> in this stack that reads the kernel directly instead of the CSI layer — is
> covered. Do not read a quiet Alertmanager as a healthy volume.

A filesystem that has gone read-only under its workload is close to invisible
here, and the shape of that blind spot decides how you diagnose it.

When an iSCSI session drops for longer than the initiator's replacement
window, the SCSI layer stops queueing and starts returning `EIO`. ext4 reacts
by aborting its journal and refusing further writes. Nothing undoes that when
the session recovers — the filesystem stays unwritable until it is unmounted
and the journal replayed — so a network-length event becomes an outage that
lasts until someone intervenes.

The obvious detector does not work. Since Linux 6.12 ext4's error handler sets
an internal emergency-read-only flag rather than `SB_RDONLY`, because flipping
the superblock needs a lock it cannot safely take from an error path. Writes
fail with `EROFS` exactly as before, but `/proc/mounts` still reports `rw`, and
node-exporter builds `node_filesystem_readonly` from that string. The
`FilesystemReadOnly` alert is therefore real but partial: it covers a genuine
remount and a LUN presented read-only, not this. Treat a firing
`FilesystemReadOnly` as conclusive and a silent one as no evidence either way.

That alert reads the CSI staging mounts, which the chart's stock node-exporter
arguments exclude along with the rest of `/var/lib/kubelet`; the narrowed
`collector.filesystem.mount-points-exclude` in the kube-prometheus-stack values
is what makes them visible. Measured against the live cluster before that
override existed:

```
count(node_filesystem_readonly)                                    -> 146
count(node_filesystem_readonly{mountpoint=~"/var/lib/kubelet.*"})  ->   0
```

so the rule was an empty vector cluster-wide and could not fire for any reason.
If the override is ever reverted it returns to exactly that: silent
permanently rather than noisily. A silent `FilesystemReadOnly` is only "no
evidence" while the override is in place — re-run the second query before
concluding anything from silence.

`CSIVolumeStagingFailing` does not close that gap either, and it matters not to
read it as though it did. Observed twice: while a volume is latched read-only
the CSI layer sees nothing at all. The volume is already staged, so no CSI call
is made — the node plugin's logs stay empty, its restart count stays 0, and the
`VolumeAttachment` stays `true` throughout. That alert keys on `NodeStageVolume`
failures, so it fires when the *recovery* cannot complete, not when the latch
happens. Read it as "this volume could not be brought back", never as detection.

Root cause is still unexplained. Both occurrences landed in the hour after the
04:00 backup, but the second was ~10 minutes after the backup pod had already
exited, and the NFS-backed backup PVC wrote 386 MB successfully in the same
window — so "backup teardown disturbs the surviving mount" fits the timing
poorly, and the NAS was reachable throughout. Do not treat the timing
correlation as a diagnosis.

**A container restart cannot fix this. Only removing the pod remounts the
volume, which is safe for any volume except the Minecraft world.** The kubelet
re-running the entrypoint reuses the same already-mounted filesystem, so a
crashlooping container grinds against a read-only mount indefinitely; one
occurrence burned 7 restarts over ~13 minutes that way. Only removing the pod
triggers `NodeUnpublishVolume`/`NodeUnstageVolume` and a fresh mount on
recreate. For the same reason, do not reach for a liveness probe to automate
this: a probe restarts the container, never the pod, so it would spend the
restart budget and still never remount.

To confirm it directly, query the kernel ring buffer shipped to Loki (see
"Node kernel logs" above):

```
{job="integrations/talos/kernel"} |~ "(?i)ext4-fs error|remounting filesystem read-only|journal has aborted|detected conn error|session recovery timed out"
```

That stream is unauthenticated and bound on every node address, so treat a hit
there as a lead, not proof — corroborate straight from the node itself before
acting on it:

```
talosctl -n <node-ip> dmesg | grep -E 'EXT4-fs error|Remounting filesystem read-only|Journal has aborted|detected conn error|session recovery timed out'
```

That command needs a populated `~/.talos/config` with a context selected; an
unconfigured `talosctl` cannot reach the node, which is exactly what happened
during the 2026-08-19 occurrence — Loki had no kernel-log pipeline yet either,
so that occurrence had no evidence path at all until the node was reached some
other way. Confirm `talosctl -n <node-ip> version` works *before* you need it.
The read-only (`os:reader`) talosconfig this repo already knows about is the one
seeded to Vault as the `holmes` spec's `talosconfig` field; it is not written to
an operator workstation by anything here.

`FilesystemReadOnly` names a node and a staging path, not a workload: the path
segment under `plugins/kubernetes.io/csi/` is a hash of the volume handle, so
identify the affected volume from the `EROFS` crashloops on that node rather
than by reading the mountpoint.

Recovery for any other volume, in order:

1. Delete the pod: `kubectl delete pod <name> -n <ns>`. Its controller recreates
   it, and the unmount and remount in between is the entire repair when
   the filesystem is only latched. Do not restart the container instead; see
   above.
2. If it returns read-only, the filesystem is damaged rather than merely
   latched. Suspend auto-sync on the workload's ArgoCD Application so scaling it
   down is not immediately reverted, then scale to 0 and wait for its
   `VolumeAttachment` to disappear. The unmount is what makes repair possible;
   nothing can fix the filesystem while it is still mounted.
3. Scale back up. The driver runs `fsck -f -p` before mounting. A journal
   replay reports "errors corrected", which is a non-zero exit and fails that
   staging attempt — the retry then finds a clean filesystem and mounts it, so
   the volume returns after one backoff without anyone touching it.
4. Only if staging keeps failing does the filesystem need `e2fsck -fy` by hand
   against the LUN. `fsck -p` deliberately refuses anything requiring a
   decision, so persistent failure means real damage, not a stuck retry.
5. Restore auto-sync.

Note that the automatic repair in step 3 is a configuration choice, not driver
default behaviour: this driver's fsck-before-mount is opt-in and is enabled in
the iSCSI driver config. It is not the Go mount helper that does this for
in-tree volumes — that code is not on this driver's path at all, so do not
assume a clean detach repairs anything on a driver where the option is off.

That gap closes once the nodes have their `KmsgLogConfig`; until then the two
alerts below cannot fire. `nodeLogs` stays disabled in the monitoring collector for
the reason given above — Talos has no journald for it to read — but the
kernel's ring buffer reaches Loki over the separate `alloy-logs` DaemonSet
listener described under "Node kernel logs" earlier in this section, and the
ruler's `rulerConfig` now supplies real rule storage and an
`alertmanager_url` (`tenants/platform/services/loki/values.yaml`).
`NodeKernelFilesystemFault` and `NodeKernelISCSISessionRecovery`
(`tenants/platform/services/loki/postInstall/rules-node-kernel.yaml`) page
directly off the kernel's own `EXT4-fs error` and iSCSI session-recovery
lines — the moment they happen, not one pod restart later — and neither
depends on the CSI layer noticing anything, which is what makes this the one
signal in the stack that would have caught the 2026-08-19-shaped latch
directly. See "Health signal semantics" below for how this fits the rest of
the audit. A node-level exporter for `/sys/fs/ext4/<dev>/errors_count` would
still be a useful second instrument, built from a metric rather than a log,
but the log path is no longer a gap.

**Health signal semantics — what an assertion is allowed to claim:**

Every signal in this stack is one of two kinds, and conflating them is how
"every layer we collect reported green" happens through a total data-path
failure. **Point-in-time** signals assert that one specific operation
succeeded once — an attach call, a bind, a Job's `Complete` condition — and
then sit there unchanged regardless of what happens to the thing they
described afterward. **Live** signals are re-evaluated on a schedule short
enough to catch a fault while it still matters, which is what makes
Kubernetes readiness a live signal rather than a point-in-time one: kubelet
re-runs the readiness probe on every `periodSeconds` tick for the life of the
pod, not once at container start — which is why `vault-pod` readiness in the
table below is audited as Live, not point-in-time. (A `startupProbe` really is
point-in-time by contrast: it runs once, hands off to liveness/readiness, and
never re-fires.) `VolumeAttachment` and a PVC's
`status.phase == Bound` are both point-in-time: the control plane sets them
once, at attach or bind, and has no reason to ever revisit them, so both held
`true`/`Bound` through the full read-only latch described above. Read either
as "storage works" and the result is exactly the false-green this incident
produced.

The rule this repo writes to, on that evidence: a point-in-time signal is
never read, alerted on, or surfaced as "healthy" by itself. It is either
paired with a live signal for the same fault class before anyone treats it as
coverage, or — where no live signal exists yet — it is documented, at the
point it gets read, as covering only the instant it fired rather than the time
since. `FilesystemReadOnly` and `CSIVolumeStagingFailing` above are the model
either way: both are live, and both carry an explicit statement of the fault
class they do *not* cover instead of being left to imply full coverage.

Audited against that rule, scoped to the volume/storage-attach-time signals
implicated in the 2026-08-19 incident, plus `vault-pod` readiness as a
comparison point for what a genuinely live signal looks like:

| Signal | Kind | Where it's read | Note |
|---|---|---|---|
| `VolumeAttachment.status.attached` | Point-in-time | Nowhere in this repo's alerts or dashboards | Named directly above so silence here is never mistaken for evidence |
| PVC `status.phase == Bound` | Point-in-time | ArgoCD's built-in per-resource health assessment, rolled into `checkAllApplicationsHealthy` (`cli/internal/cluster/checks.go`) — the "applications" row `platformctl cluster status` prints, and the Healthy/Degraded badge ArgoCD's UI shows | The one place in this repo a bind-time success reads as "Healthy" with no live signal behind it. ArgoCD's `PersistentVolumeClaim` health assessment is built into the tool, not configurable per-field from here — overriding it is a separate, larger piece of work than this decision covers, so it is named as an open gap rather than left silent |
| `node_filesystem_readonly` (`FilesystemReadOnly`) | Live | `storage-integrity` `PrometheusRule` | Live but partial — misses the emergency-RO bit on 6.12+ kernels; caveat documented above |
| `csi_operations_seconds_count` (`CSIVolumeStagingFailing`) | Live | `storage-integrity` `PrometheusRule` | Live but only sees a failing *recovery*, never the initial latch; caveat documented above |
| Kernel ring buffer (`NodeKernelFilesystemFault`, `NodeKernelISCSISessionRecovery`) | Blind until the nodes apply `KmsgLogConfig` | Loki ruler, `rules-node-kernel.yaml` | Reads the kernel directly; does not depend on the CSI layer noticing anything |
| `jdwillmsen-minecraft-fwb-prd-volume-recovery` CronJob presence/success | Live | `JdwillmsenMinecraftVolumeRecoveryAbsent` / `...Failing` | Watches the check that reports a latch, not the latch itself |
| `vault-pod` readiness | Live | `checkVaultPodReady` (`cli/internal/cluster/checks.go`) | Continuously-probed seal state, not pod phase — documented under Vault above |

Within that scope, no `PrometheusRule` or Loki-ruler alert asserts health from
a point-in-time success alone. The one instance this audit found is the
ArgoCD-derived PVC health folded into `checkAllApplicationsHealthy` — a
status-CLI/UI surface rather than an alert, and not remediated in this pass:
overriding ArgoCD's built-in `PersistentVolumeClaim` health assessment is
larger and riskier than this decision's scope, so it is recorded here as a
named, open gap rather than left for someone to rediscover during the next
outage.

This is not a repo-wide sweep, and nothing above should be read as one. TLS/
cert readiness, `Gateway` `Programmed`, `HTTPRoute` `Accepted`,
`limitrange-adoption`, `cilium-endpoint-coverage`, and image-drift — all in
`cli/internal/cluster/checks.go` alongside `checkVaultPodReady` and
`checkAllApplicationsHealthy` above — have not been walked through the
point-in-time/live test here, nor have the other `PrometheusRule` files
outside `rules-storage-integrity.yaml` and `rules-node-kernel.yaml` (argocd,
longhorn, truenas, cnpg, job-freshness, cert-manager, tempo, and the
per-tenant alert rules, among others). Whether any of those assert health
from a point-in-time success alone is an open question this pass did not
answer.

**Where to look first when X is broken:**

| Subsystem        | Start here                                           |
|------------------|------------------------------------------------------|
| GitOps reconcile | `kubectl get app -n argocd`, then `argocd app get`   |
| Secrets          | `kubectl get clustersecretstore`, then ExternalSecret |
| Certs            | `kubectl get clusterissuer,certificate -A`            |
| Postgres         | `kubectl get cluster -n database -o wide` (CNPG plugin) |
| ARC runners      | Dormant by default — `arc-systems` should be empty; see "Self-hosted CI runners (ARC)" |
| Gateway (NGF)    | `kubectl get pods -n nginx-gateway`, then check `NginxGatewayFabricDown`/`NginxGatewayFabricReconcileErrorsHigh` alerts (control-plane health only, not request-level) |
| Read-only volume | `talosctl -n <node-ip> dmesg` for `EXT4-fs error` — `node_filesystem_readonly` cannot see ext4's emergency read-only state; see "Volumes that latch read-only" above |
| Tracing (Tempo)  | `sum(tempo_distributor_traces_per_batch_count)` — 0 means nothing is emitting, empty vector means the metric itself is gone; see the `TempoNoSpansReceived` steps above |
| AI-SRE relay     | `up{job="ai-sre-relay", namespace="ai-sre"}` first, then the two processing counters; see the `AiSreRelay*` steps above |

**Control-plane metrics — etcd, kube-scheduler, kube-controller-manager:**

These three ship with no telemetry by default: etcd's metrics live only
behind its mTLS client port, and both scheduler and controller-manager bind
their metrics port to loopback. The Talos machine config widens all three
(etcd gains a dedicated metrics-only listener; the other two move off
`127.0.0.1`), and this chart's `kubeEtcd` / `kubeScheduler` /
`kubeControllerManager` blocks scrape them. This is a two-repo, ordered
rollout — the machine-config side is human-applied, and the scrape config
here must not merge until it has, on all control-plane nodes, or Prometheus
records `up == 0` and the newly-enabled alert rules fire on a fault that does
not exist. Talos does not restart etcd when `cluster.etcd.extraArgs` changes,
so etcd needs a manual `talosctl service etcd restart` per node (one at a
time, confirming quorum and `HEALTH OK` between each) even after the machine
config has already rolled out to all three.

Endpoints — reachable from the node network only, not from outside the
cluster:

```
http://<control-plane-ip>:2381/metrics   # etcd — plain HTTP, no client API
https://<control-plane-ip>:10259/metrics # kube-scheduler — self-signed cert
https://<control-plane-ip>:10257/metrics # kube-controller-manager — self-signed cert
```

Prometheus discovers all three via Kubernetes service/node discovery — no
addresses are committed to git. Job names: `kube-etcd`, `kube-scheduler`,
`kube-controller-manager`.

Verification queries, run via the Prometheus API (e.g.
`kubectl port-forward -n monitoring svc/platform-kube-prometheus-s-prometheus 9090:9090`):

```
count by (job) (up)
# expect kube-etcd, kube-scheduler, kube-controller-manager present, 3 targets each

etcd_server_leader_changes_seen_total
histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))
# both should return data, not an empty vector
```

Then confirm the alert rules loaded rather than merely being absent:
`/api/v1/rules`, filter for `etcd`, `KubeScheduler`, `KubeControllerManager`
— every one should read `inactive`, never `firing` on a healthy cluster.

**Hypervisor hosts and the load-balancer address (`HardwareHost*`, `LoadBalancer*` alerts):**

The five Proxmox hosts (`pve1`–`pve5`, 192.168.1.200–204), the NAS and the
HAProxy VM at 192.168.1.199 all sit underneath or beside the cluster, so
nothing in-cluster discovers them: every target below is a literal address in
this repo. Four independent signals cover them, and each has its own
dead-man's-switch because a series that stops existing does not read `0`.

| Signal | Source | Alerts | Defined in |
|--------|--------|--------|------------|
| Host answers at all | blackbox TCP `:22`, targets `*-mgmt` (`host` label) | `HardwareHostUnreachable` (critical, 5m), `HardwareHostProbeStale` (critical, one host silent for 3m), `HardwareHostProbeMissing` (every host silent for 10m) | `tenants/platform/services/blackbox-exporter/values.yaml` |
| Load-balancer address answers | blackbox TCP `192.168.1.199:6443` (`kube-api-lb`) and HTTPS `https://192.168.1.199/` with `container.prd.jdwlabs.com` pinned as Host/SNI (`gateway-https-lb`) | `LoadBalancerAddressUnreachable` (critical, 2m — fires within about four minutes), `LoadBalancerProbeMissing` (per target) | same file |
| Host telemetry | node-exporter on each hypervisor's `:9100`, job `pve-node` (`host` label) | `HardwareHostTemperatureHigh` (warning), `HardwareHostTemperatureCritical` (critical), `HardwareHostTemperatureElevated`, `HardwareHostNvmeTemperatureHigh`, `HardwareHostTemperatureMissing`, `HardwareHostMetricsDown`, `HardwareHostMetricsMissing` (all warning) | `tenants/platform/services/kube-prometheus-stack/postInstall/scrapeconfig-pve-hosts.yaml`, `rules-hardware-hosts.yaml` |
| Drive health | a textfile collector on each hypervisor, scraped by the same job | `HardwareHostNvmeFailing` (critical; wear alone never raises it), `HardwareHostNvmeWearMetricsMissing` (warning); both reach Discord | `rules-nvme-wear.yaml` beside them; collector in `jdwlabs/infrastructure` |

blackbox-exporter runs as two replicas that are required to sit on different
worker nodes, and therefore on different Proxmox hosts — workers are one per
host; control-plane VMs share hosts with workers and are excluded. A single
replica is a guest of what it watches: when its own host powers off, that
host's probe stops existing rather than reading `0`, and
`HardwareHostUnreachable` has no sample to act on until a replacement pod is
running and has failed for a fresh 5m. With two replicas the survivor keeps
probing the dead host, its `probe_success == 0` stays in the `max`, and the 5m
hold starts without waiting for a replacement pod; only if no replica reports
at all is there nothing to act on, which is what `HardwareHostProbeStale`
covers. Each replica is scraped separately,
so every target has one `probe_success` series per pod; the probe alerts take
`max` across them, which means a target is down only when *no* replica can
reach it, and a replica with a broken network cannot raise an alert alone.

Placement is tighter than five workers suggests. The exporter requests 48Mi
and three of the workers (pve2–pve4) have less than that unrequested, so in
practice the replicas land on the pve1 and pve5 workers and there is no spare
node: if one of those is lost its replica stays `Pending` until the node
returns. That is still the designed degradation — one replica keeps probing
— and the rollout strategy replaces pods in place rather than surging for
the same reason. Check placement with:

```
kubectl -n monitoring get pods -l app.kubernetes.io/name=prometheus-blackbox-exporter -o wide
count by (target) (probe_success)        # 2 per target when both replicas report
```

`HardwareHostProbeStale` is the per-host dead-man's-switch: a `-mgmt` target
that reported within the last hour and has produced no sample from any
replica for three minutes. It means reachability is *unknown*, which is a
different statement from down.

`kube-api-lb` is a plain TCP connect: it proves a listener accepts on `:6443`, and says nothing about whether HAProxy's API backend answers behind it. `gateway-https-lb` completes a real request through `:443`, so it is the stronger of the two.

The load-balancer probes exist because the host probe cannot stand in for
them: the VM can be down with its hypervisor up, and when it is the cluster
looks healthy from the inside — nodes reach the API through their own local
proxy, and Prometheus reaches Alertmanager without touching that address —
while `kubectl`, `talosctl` and every ingress hostname on the LAN are dead.
If `gateway-https-lb` fails while `IngressPathProbeFailed` is also firing,
the gateway behind the VM is a possibility, not a conclusion: check
pod-to-pod connectivity and every gateway replica's NodePort before
assigning the fault, and HAProxy's `:443` frontend before that.

node-exporter is not deployed from this repo. It is an apt package installed
by hand on each host — `scenarios/pve-node-exporter-install.md` in
`jdwlabs/infrastructure` — bound to the host's LAN address only. A host that
is scraped here but has no exporter reads `up == 0` and raises
`HardwareHostMetricsDown`, which is deliberately a warning (agent-only route,
see `tests/alertmanager-routing/routing-matrix.yaml`) so that getting the two
repos' order wrong does not page. The chart's own `TargetDown` warning fires
for the job in the same state.

The thermal alerts read one recorded series per host,
`host:hardware_cpu_temperature_celsius:max` — the hotter of the `k10temp`
hwmon sensors and, where the firmware publishes one, the ACPI thermal zone.
Only pve1 has a thermal zone (trip points 105C hot / 110C critical); pve2–pve5
are carried by `k10temp` alone. The window is inside `avg_over_time`, not in
a `for:` clause, because a temperature under bursty load dips below any
threshold often enough that `for:` never completes. pve5 is left out of the
critical tier: its desktop CPU regulates at 95C by design and holds there
under sustained load, so that reading is not a step towards a power-off on
that host and would page on any long all-core job. The warning tier still
covers it:

| Alert | Condition |
|-------|-----------|
| `HardwareHostTemperatureHigh` | 10m average ≥ 90C, at least 5 samples in the window |
| `HardwareHostTemperatureCritical` | 5m average ≥ 95C, at least 3 samples in the window; pve1–pve4 only |
| `HardwareHostTemperatureElevated` | 6h average ≥ 80C, at least 300 samples in the window; every hypervisor plus TrueNAS (from `truenas_cpu_temperature_celsius{sensor="package"}`) |
| `HardwareHostNvmeTemperatureHigh` | NVMe Composite (`temp1`) 10m average ≥ 75C, at least 5 samples; hypervisors only (TrueNAS's NVMe is `TrueNASDiskTemperatureHigh`'s) |

```
host:hardware_cpu_temperature_celsius:max
# one series per host; a host missing here while up{job="pve-node"} == 1 is
# what HardwareHostTemperatureMissing reports

host:hardware_cpu_temperature_celsius:max{host="pve1"}
# graph this over the hours before an unexplained power-off: where the line
# ends is when sampling stopped, and the values before it are how hot it got

max_over_time(host:hardware_cpu_temperature_celsius:max{host="pve1"}[6h])
# the peak in the preceding six hours only; evaluated after the host has gone
# silent it keeps returning that peak, so it cannot say when sampling stopped

node_hwmon_chip_names{job="pve-node"}
node_thermal_zone_temp{job="pve-node"}
# what each host actually exports, when the recorded series is missing

probe_success{target=~".*-lb"}
```

A thermal power-off writes nothing to disk, so after an abrupt stop the
last samples of that series before the gap are the evidence; a host that was
climbing through 90C when it vanished and one that was sitting at 70C are
different incidents.

**TrueNAS metrics (`truenas-*` alerts):**

TrueNAS SCALE 25.10.4 exposes no Prometheus endpoint. Its API offers exactly
one metrics export type — `GRAPHITE`, a push — so the cluster runs a
`graphite-exporter` in `monitoring` that receives the push and is scraped
normally. Metrics flow NAS → node:30203 → `truenas-graphite-exporter` →
Prometheus. This is the opposite direction to every other target here, which
has two consequences worth remembering when reading an alert:

- The NAS being healthy and the NAS *reporting* are independent. Host
  reachability for 192.168.1.205 is owned by blackbox-exporter
  (`HardwareHostUnreachable`, TCP :22); `TrueNASMetricsStale` means only that
  metrics stopped arriving.
- **A TrueNAS update resets the reporting exporter configuration.** If NAS
  alerting goes quiet after an upgrade, re-add it under Reporting → Exporters
  before looking anywhere else. Required settings, as carried by exporter
  `id=1` (`prometheus-graphite-ingest`):

  | Field | Value | Notes |
  |---|---|---|
  | `exporter_type` | `GRAPHITE` | the only type this version offers |
  | `destination_ip` | any cluster node IP | currently `192.168.1.87` |
  | `destination_port` | `30203` | pinned NodePort, see `service.yaml` |
  | `prefix` | `truenas` | first path segment |
  | `namespace` | `truenas` | second path segment; **the field is `namespace`, not "hostname"** — `GraphiteExporter` has no `hostname` field. This is what the mapping captures as `host=`, which is why it matches blackbox-exporter's `host="truenas"`. |
  | `update_every` | `30` | seconds between pushes — **not yet applied, still `1` on the NAS**, see below |
  | `buffer_on_failures` | `10` | pushes buffered while the sink is unreachable |
  | `send_names_instead_of_ids` | `true` | yields the `_serial_lunid_…` chart ids the mapping parses |
  | `matching_charts` | `*` | filtering happens in the mapping, not here |

  `update_every` should be `30`, not the default `1`. At 1s the NAS pushes
  ~476 samples every second for data that changes on the order of minutes; the
  mapping keeps 75 of those and Prometheus scrapes the result once a minute,
  so everything pushed in between is overwritten unread. 30s keeps two samples
  per scrape — enough that one dropped push does not open a gap — at a
  thirtieth of the traffic. It is a NAS-side field, not a repo one, and it is
  still at `1` because the API key needed to change it is currently invalid
  (see `docs/adr/0025-…`). Change it alone, and read it back with
  `GET /api/v2.0/reporting/exporters`; revert the whole exporter with
  `DELETE /api/v2.0/reporting/exporters/id/1`.

What the push carries is **not** what the alert names suggest it used to.
TrueNAS SCALE 25.10 replaced the stock netdata collectors with
TrueNAS-specific ones, and the charts the original mapping matched
(`zfspool`, `disk_space`, `smart_log_smart`) are not emitted at all — 100% of
samples were being dropped. The mapping now matches the chart names captured
off the live stream and keeps 75 series: per-disk I/O and busy percent, ARC
size and hit rates, per-core CPU, CPU package temperature, memory, load,
uptime, nfsd, and per-interface throughput and drops. See
`docs/adr/0025-truenas-metrics-what-the-graphite-push-can-and-cannot-carry.md`
for the capture and the full reasoning.

Two consequences of that, which are the reason NAS alerting is thinner than
it looks:

- **Pool health, pool/dataset capacity and SMART are not in the push on this
  version, in any form.** `truenas-prometheus-exporter` polls them from the
  TrueNAS API instead (`pool.query`, `pool.dataset.query`,
  `disk.temperatures`). SMART has no results API on 25.10: the NAS's own SMART
  check raises `SMART*` alert classes, which the exporter reads through
  `alert.list` as `truenas_alert_active{klass,level}` — see
  `docs/adr/0031-truenas-smart-health-from-alert-list.md`.
- `graphite_dropped_samples_total` climbing is **normal**. The mapping ignores
  401 of the 476 pushed paths on purpose, so that counter rises continuously
  on a healthy pipeline and is not a health signal.

Units are whatever the NAS sends, confirmed against `/reporting/graphs`
`vertical_label`: memory and ARC are bytes, disk and NFS throughput are
**Kibibytes/s**, interface throughput is **Kilobits/s**. netdata signs
outbound dimensions negative, so `truenas_network_transmit_*`,
`truenas_nfsd_write_*` and `truenas_network_transmit_drops_*` arrive as
negative numbers — take `abs()` at query time.

Verification queries:

```
time() - graphite_last_processed_timestamp_seconds{job="truenas-graphite-exporter"}
# seconds since the last sample the mapping ACCEPTED. This is what
# TrueNASMetricsStale reads. A value of time() itself means the exporter has
# accepted nothing since it started — the mapping is matching nothing.

count by (__name__) ({__name__=~"truenas_.+"})     # expect 28 metric names, 75 series
truenas_memory_available_bytes / truenas_memory_total_bytes
# /proc/meminfo MemAvailable over total. Useful for a dashboard, but this does
# NOT account for ZFS ARC as reclaimable (openzfs/zfs#10255) — it drops as ARC
# grows even though that memory is reclaimable on demand. Do not alert on it
# alone; see truenas_arc_available_memory_bytes below and
# TrueNASMemoryAvailableLow in rules-truenas.yaml.
truenas_arc_available_memory_bytes
# ZFS's own free-memory-outside-ARC accounting. Negative means ARC itself has
# concluded it needs to shrink; sustained negative is the actual pressure
# signal, independent of how large ARC has grown.
count by (serial) (truenas_disk_busy_percent)      # expect one series per physical disk
```

If the first query returns a large number while
`graphite_dropped_samples_total` is still climbing, samples are arriving and
no longer matching — a TrueNAS upgrade renamed the charts again. Re-capture
the stream before editing the mapping; every pattern in it was written
against real captured path strings and a replacement should be too:

```
# temporary sink on any host the NAS can reach, then point exporter id=1 at it
python3 -c "import socketserver
class H(socketserver.StreamRequestHandler):
    def handle(self):
        for l in self.rfile: print(l.decode().rstrip())
socketserver.ThreadingTCPServer(('0.0.0.0',2003),H).serve_forever()"
```

### Longhorn volume faulted or degraded

**Delete no volume, no copy and no claim.** A copy on a server that is down may
be the only good one left.

- `LonghornVolumeFaulted` (critical): the program that uses the volume cannot read
  or write its data. Longhorn calls the volume `unknown` when the server it is
  attached to died, and `faulted` when no copy works. The copies are not
  necessarily lost: a server that is away takes its copies with it.
- `LonghornVolumeDegraded` (warning): it still works, but a copy has been missing
  for 30 minutes. Longhorn starts a rebuild by itself after 10 minutes at most, and
  small volumes then take a few minutes, so something is in the way.

1. Which volumes, and is a server down?

   ```bash
   kubectl get nodes
   kubectl get volumes.longhorn.io -n longhorn-system
   kubectl get replicas.longhorn.io -n longhorn-system -o wide
   ```

2. **A server is down:** bring it back first. Longhorn uses the copies on it again
   by itself. Every volume in use on that server raises this alert. The three Vault
   volumes have one copy each, so theirs stays away with the server; the other
   Vault members keep working.
3. **All servers are up:** look for a full or failing disk
   (`LonghornNodeStorageLow`) and read the events of the volume:

   ```bash
   kubectl describe volumes.longhorn.io <volume> -n longhorn-system
   ```

4. **Still faulted with every server up:** look for the newest backup before you
   change anything. Databases: [Backups](#backups). Then ask the owner.

### Reclaiming leaked TrueNAS volumes

Both TrueNAS classes use `reclaimPolicy: Retain`. That is the right call for
data safety and it means **nothing is cleaned up when a PVC is deleted**.
Deleting one `truenas-iscsi` PVC leaves four objects on the NAS — a zvol, an
iSCSI extent, an iSCSI target and the target-extent mapping — plus a `Released`
PV in the cluster. One `truenas-nfs` PVC leaves a dataset and its NFS export.
None of it is visible to `kubectl`, and none of it ages out.

This supersedes the manual `midclt` procedure for NFS, which had no notion of an
extent, a target or the mapping between them and so never transferred to iSCSI.

The credential comes from `PLATFORMCTL_TRUENAS_API_KEY`, and it should be a
throwaway read-only key minted in the TrueNAS UI. The key inside the
`democratic-csi` driver-config Secret is **not** used unless
`--truenas-use-csi-api-key` says so. An authentication attempt against it is a
mutation with a cluster-wide blast radius: four rejected ones invalidated it and
took provisioning, deletion, expansion and snapshots down on both classes until
it was regenerated in the UI (ADR-0025). That is the whole reason it is opt-in,
and it holds whether or not the attempt would succeed — ADR-0025's
"cannot authenticate over WebSocket" finding describes the key as it was before
that incident, not the regenerated one. A rejection prints help saying not to
re-run — follow it.

```
# what is out there, and what the tool thinks of it
export PLATFORMCTL_TRUENAS_API_KEY=<throwaway read-only key>
platformctl cluster volumes truenas list
platformctl cluster volumes truenas list --class orphaned --full

# preview — mutates nothing, prints the exact per-object delete plan
platformctl cluster volumes truenas reclaim --all-orphaned --dry-run

# delete
platformctl cluster volumes truenas reclaim --all-orphaned --confirm

# one volume at a time; still checked against the same rules
platformctl cluster volumes truenas reclaim --name pvc-<uid> --confirm
```

`--storage-class truenas-iscsi|truenas-nfs` narrows the report to one driver.
While the NAS presents its stock self-signed certificate, add
`--truenas-ca-file <pem>` or `--truenas-insecure-skip-tls-verify`.

**Do not identify candidates by name.** Provisioned objects are named after the
PVC UID they were created for, and that name outlives the PV, the PVC and the
workload — the same trap as Longhorn's `status.kubernetesStatus.pvcName` above.
The command resolves liveness from the other side, and only two things count as
proof that storage is still in use:

- a PersistentVolume whose CSI volume handle, volume attributes, NFS path or
  iSCSI IQN names the object, with claims resolved from each PVC's
  `spec.volumeName`, and
- an open iSCSI session on a target that exports it — the only evidence that
  survives the cluster having no record of the volume at all.

If the session list cannot be read, every zvol is refused rather than reported
orphaned: unknown liveness is not idle. Anything still claimed, still `Bound`,
or reachable through a target that also exports another volume is reported as a
`refused` row and exits non-zero — never skipped quietly.

**The second proof exists only for iSCSI.** The middleware keeps no client state
for an NFS export, so there is nothing to read that would show a dataset being
used: for `truenas-nfs` the PersistentVolume side is the whole of the evidence,
and a dataset an outside client mounts directly — or one whose PV a partial
resync has not recreated yet — is indistinguishable from an idle one. The one
NAS-side signal that does survive is an export **above** the dataset, which
makes everything beneath it reachable; a dataset covered by one is refused. Take
that asymmetry into account before reclaiming NFS datasets on a cluster whose
PVs are not fully synced.

The gap cannot be closed from the NAS, so it is disclosed where the decision is
made rather than only here: any run whose selected set contains a `truenas-nfs`
candidate emits a standing `warnings` entry saying the class has no session
rung, under `--dry-run` and `--confirm` alike.

A reclaim that stops part-way is resumable, and says so. The candidate whose
plan failed is in neither the `deleted` nor the `refused` table — part of its
object graph is gone and part is not — so it is reported on its own
`incomplete` line. Deleting an object that is already absent succeeds, and a
re-run re-classifies everything from live state, so resuming is the same
command again.

A dataset under the driver's `detachedSnapshotsDatasetParentName` is refused
outright. This command has no delete plan for a snapshot tree, and when that
parent is nested under the volume parent its dataset otherwise arrives as an
ordinary unreferenced child.

`--all-orphaned` selects by verdict, so a `claimed` or `attached` candidate is
simply not selected — it was never asked for. A candidate classed `other` is
different: that is the classifier refusing to conclude, so it is reported as a
`refused` row and the command exits non-zero even under `--all-orphaned`. A
degraded read that changes what the verdicts mean — an unreadable session list
above all — is reported as a `warnings` line at the top of the output.

The iSCSI objects are joined by **numeric ID, not by name**. An extent's `disk`
field is the only statement of which zvol it actually exports, and a target
reaches its zvol only through a mapping row, so a target named for one volume
can be mapped to an extent exporting another. Deletes run in dependency order
(mapping → extent → target → export → dataset → `Released` PV) and every object
is re-read and matched on its exact name immediately before it is deleted.

Reclaim stays **operator-initiated**. It is not wired to a CronJob: the refusals
above depend on live session state and on PVs that a partially-synced cluster
may not have recreated yet, and an unattended run that guesses wrong deletes
data no backup of the leaked object exists for.

**Upgrade gate — the NAS does not go past 25.10.x:**

TrueNAS removes the REST API in 26. Both democratic-csi releases reach the
NAS over it (`freenas-api-nfs` and `freenas-api-iscsi`, `protocol: http` to
192.168.1.205:80), and **no released or unreleased build of democratic-csi
can speak the replacement JSON-RPC-over-WebSocket API** — verified against
driver source, not release notes, in
`docs/adr/0024-truenas-rest-removal-blocks-democratic-csi.md`.

Upgrading the NAS to 26.x therefore takes out the CSI control plane for both
`truenas-nfs` and `truenas-iscsi`. Already-bound, already-mounted volumes
keep serving — the NFS and iSCSI data paths never touch the API — but
provisioning, expansion, snapshotting and deletion all fail, and the only
remedy is downgrading the NAS.

Before any TrueNAS major upgrade, confirm the gate has lifted:

```
kubectl -n democratic-csi get secret democratic-csi-driver-config \
  -o jsonpath='{.data.driver-config-file\.yaml}' | base64 -d | head -6
# an `httpConnection` block at all -- regardless of `protocol: http` or
# `protocol: https` -- means the gate still applies: this driver still
# speaks REST, just optionally TLS-wrapped. The gate lifts only once the
# config's connection block changes shape entirely, to a `wss://` JSON-RPC
# endpoint. `protocol: https` alone (landed after the NAS revoked the key
# for plain-HTTP auth) does NOT mean the gate lifted -- it is still the
# REST API, just over TLS.
```

The standing REST-deprecation alert on the NAS is the live signal that the
dependency is still there. Leave it alone — it self-clears 24h after the
last REST call, and dismissing it destroys the only evidence available.

`platformctl cluster volumes truenas` is deliberately **not** part of that
dependency: it speaks JSON-RPC 2.0 over `wss://<host>/api/current`, the API
that replaces REST in 26, behind a single `Caller` interface. So the reclaim
tooling already works on a 26.x NAS, it does not reset the deprecation alert's
24h timer, and the alert continues to measure only the CSI drivers. The gate
above is about the drivers alone.

The ADR's R1-R4 triggers say what has to become true before the gate lifts,
and record a second, opposite hazard: the driver image runs from an unpinned
`latest` tag, and upstream's announced next version drops REST support and
requires 26.x. That one breaks provisioning with no commit in this repo.

### Loki log retention alerts

Loki's compactor marks chunks older than their retention period, and a sweeper
deletes them two hours later. `LokiRetentionNotRunning`,
`LokiRetentionDeletesBehind` and `LokiRetentionMetricMissing` mean old logs are
not being removed, or that nobody could tell. The 32.2 GB volume fills at about
0.17 GB a day, and `PVCUsageHigh` warns at 85%, so there are days to find the
cause, not minutes.

Read the log first:

```
kubectl logs -n monitoring platform-loki-0 -c loki --since=6h \
  | grep -E 'failed to (apply retention|compact files|delete key|process marks)|mark processor|compactor'
```

Do not restart Loki repeatedly. Marks are kept on the volume, but after each
start nothing is marked or deleted for at least ten minutes, and a restart also
resets the six hour wait of `LokiRetentionDeletesBehind`.

| Metric | What it means |
|---|---|
| `loki_compactor_apply_retention_last_successful_run_timestamp_seconds` | End of the last successful marking run. 0 from a start until the first run ends |
| `loki_compactor_apply_retention_operation_total{status}` | Finished marking runs since the start, `success` or `failure` |
| `loki_boltdb_shipper_compactor_running` | This instance holds the compactor role. Not that a run is in progress or succeeding |
| `loki_boltdb_shipper_retention_sweeper_marker_files_current` | Files of marks older than the delay and not yet cleared. Newer files are not counted |
| `loki_boltdb_shipper_retention_sweeper_marker_file_processing_current_time` | Creation time of the file the sweeper last started on, 0 when none is due. Failed deletes do not hold it back, the sweeper moves on |
| `loki_boltdb_shipper_retention_sweeper_marker_files_deleted_total` | Files fully cleared since the start |
| `loki_boltdb_shipper_retention_sweeper_chunk_deleted_duration_seconds_count{status}` | Chunk delete attempts: `success`, `notfound` (already gone) or `failure` |

## 9. Closing the Cilium managed-endpoint gap

Cilium only manages a pod whose sandbox it created. Every pod that was already
running when the `cilium-agent` on its node started never received a
`cilium-cni` ADD, so it has no `CiliumEndpoint`, no security identity, and
every NetworkPolicy selecting it resolves against nothing — while the namespace
still reports its policies applied and the agent still reports Ready. A pod is
enrolled only by being **recreated**; nothing reconciles it in place.

### 9.1 Measuring it

```
platformctl cluster netpol coverage                 # cluster-wide, exits non-zero below 100%
platformctl cluster netpol coverage --by node       # which nodes still carry pre-agent pods
platformctl cluster netpol coverage --unmanaged     # the restart worklist, pod by pod
platformctl cluster netpol coverage -n <ns>         # per-namespace, for the step gate below
```

`platformctl cluster status` runs the same join as its `cilium-endpoint-coverage`
check, so a regression shows up in the routine health report rather than only
when someone remembers to look.

Fallback when no `platformctl` binary is available — same join, two API reads:

```
comm -13 \
  <(kubectl get ciliumendpoints -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}' | sort) \
  <(kubectl get pods -A --field-selector status.phase=Running \
      -o go-template='{{range .items}}{{if not .spec.hostNetwork}}{{.metadata.namespace}}/{{.metadata.name}}{{"\n"}}{{end}}{{end}}' | sort)
```

The pod side has to be a `go-template`. `PodSpec.HostNetwork` is `omitempty`,
so the key is **absent** on every pod that is not host-network, and a jsonpath
filter skips any item whose left operand is missing: the plausible-looking
`items[?(@.spec.hostNetwork!=true)]` selects nothing, `comm` finds no unmanaged
pods, and the join reports full coverage on a cluster that has none.

**There is no Prometheus alert for this, and none can be written from
cilium-agent metrics alone.** The agent exports counts of the endpoints it
manages (`cilium_endpoint*`); it cannot export a count of pods it never learned
about, because those pods are outside the world it can see. A real alert needs
the *difference* between a kube-state-metrics pod count and a Cilium endpoint
count, and only the first of those exists here. kube-state-metrics is enabled
and scraped — `kube_pod_info` and `kube_pod_status_phase` are both live — but
the Cilium values file sets no `prometheus`/`serviceMonitor` block, so not one
`cilium_*` series reaches Prometheus. Wiring up the Cilium half is a separate
change with its own resource and cardinality cost; until then the command above
is the check.

### 9.2 Remediation: recreate, do not reconfigure

Two mechanisms enroll pods. Prefer the first.

**Rolling node drain.** `kubectl drain <node> --ignore-daemonsets
--delete-emptydir-data`, then `kubectl uncordon <node>`, one node at a time.
This is the only mechanism that reaches Longhorn's `instance-manager` and
`engine-image` pods, which must never be deleted directly, and it is the same
procedure a Talos rolling upgrade already performs — so an upgrade closes the
gap on the nodes it touches for free. Verify with
`platformctl cluster netpol coverage --by node` between nodes. Before draining
the node that runs the Minecraft server, see its row in the table below.

**Per-namespace workload restart**, for closing a specific namespace ahead of a
node cycle. `kubectl -n <ns> rollout restart deployment,daemonset,statefulset`
covers the ordinary case. It does **not** cover these, which each need their
own mechanism:

| Workload | Why a plain restart is wrong |
|---|---|
| `longhorn-system` `instance-manager-*`, `engine-image-*` | Not owned by a controller that recreates them on delete; deleting an instance-manager detaches every replica on that node. Drain the node instead |
| `database`, `ai-sre` CNPG clusters (`platform-postgresql-cluster-*`, `platform-litellm-db-cluster-*`) | Deleting the primary is an unplanned failover. Switch the primary away first — `kubectl -n <ns> cnpg promote <cluster> <replica-pod>` (§3, needs the `cnpg` kubectl plugin) — then recreate the demoted pod, one instance at a time |
| `vault` (`platform-vault-*`) | The StatefulSet is deliberately `OnDelete` (ADR 0007) and a restarted pod comes back sealed. Follow §2, one replica at a time, unsealing before moving on |
| `monitoring` `prometheus-*`, `platform-loki-*`, `alertmanager-*` | Each carries a PVC and a Longhorn attach/detach cycle. Restart these when the observability gap they cause is acceptable, and confirm the volume reattached before the next step |
| `jdwillmsen-prd` Minecraft server | A restart disconnects players, and a drain also detaches and remounts the world volume, where a disk repair can drop files. Leave its StatefulSet out of the namespace restart, and do not drain its node without the owner. If its volume is read-only, copy the world off first: [Volume read-only](https://github.com/jdwillmsen/jdw-deployments/blob/main/docs/minecraft-fwb-joinability-runbook.md#volume-read-only) |
| `nginx-gateway` | Restarting the DaemonSet drops in-flight ingress. Same blast radius as any gateway restart |

### 9.3 Sequence and abort criteria

Namespaces go in ascending blast-radius order, one per step. Between **every**
step, all four gates must hold before continuing — these are the same gates the
agent reconciliation used:

1. DNS resolves from inside a pod-network pod
2. Every CoreDNS pod is `Ready`
3. No pod anywhere moved to `CrashLoopBackOff`, `Error`, or a new restart count
4. `platformctl cluster status` is no worse than it was before the step

Any gate failing **aborts the sequence**. Nothing is rolled back — a restarted
pod cannot be un-restarted — so the recovery is to stop, diagnose, and leave
the remaining namespaces alone. That asymmetry is why the order below puts the
namespaces with no in-cluster dependents first.

| Step | Namespaces | Note |
|---|---|---|
| 1 | `headlamp`, `porkbun-webhook`, `kubelet-serving-cert-approver`, `metrics-server`, `vault-config-operator`, `cnpg-system` | Stateless, nothing else reads them synchronously |
| 2 | `dotablaze-tech-non`, `dotablaze-tech-prd`, `jdwillmsen-prd` | Tenant workloads; `jdwlabs-non`/`jdwlabs-prd` are already fully managed. In `jdwillmsen-prd`, restart workloads by name and leave out the Minecraft server (§9.2) |
| 3 | `external-secrets`, `cert-manager` | Only with no certificate renewal in flight — check §4 first |
| 4 | `ai-sre`, `monitoring` | Accepts an observability blind spot for the duration; do this one when someone is watching |
| 5 | `nginx-gateway` | Ingress interruption |
| 6 | `database` | CNPG mechanism above, one instance at a time, primary last |
| 7 | `vault` | §2 unseal procedure per replica |
| 8 | `longhorn-system`, `kube-system` | Drain-only. `kube-system` is a `platform`-tier namespace that renders `allow-all` unconditionally, so it is never isolated by policy — it is here for coverage completeness, not for enforcement |

`argocd` is deliberately absent: it is already fully managed, and it is the
controller that would have to repair anything the other steps break.

**Do not start this sequence to satisfy a coverage number.** Coverage matters
only for a namespace that is, or is about to be, isolated by `enforce: true`.
Enroll a namespace before you enforce it, not on a schedule.

## Self-hosted CI runners (ARC) — dormant

All CI runs exclusively on GitHub-hosted runners (`ubuntu-latest`). The ARC
stack (controller + per-tenant runner scale sets) is retained in-repo but
**disabled by default**: the service entries are commented out in
`tenants/platform/tenant.yaml` (controller) and
`tenants/{jdwlabs,dotablaze-tech}/tenant.yaml` (runner sets). Values,
postInstall manifests, runner namespaces, ARC RBAC, and the
`kv/<tenant>-github-app` Vault secrets are all kept intact so nothing needs
rebuilding to come back.

**Steady state while dormant:**

- `arc-systems`, `jdwlabs-runners`, `dotablaze-tech-runners` namespaces exist
  but run zero pods
- No workflow may target `ubuntu-jdwlabs` / `ubuntu-dotablaze-tech` on an
  automatic trigger — such jobs would queue forever (the deployments-repo E2E
  workflow is manual-dispatch only for this reason)

**Re-enable procedure:**

1. Check free space on `/var` for every worker node a runner could land on
   (`talosctl -n <node> df`). Runner `_work` comes from `local-path`, which
   provisions a plain hostPath directory and enforces no capacity — the `4Gi`
   request in the runner-set values is a scheduling hint, so a build is
   bounded only by node disk, on the same partition as kubelet and
   containerd. A runaway job fills the node, not just its own volume.
   `NodeFilesystemAlmostOutOfSpace` does cover this
   (`nodeExporterAlerting: true` in `kube-prometheus-stack/values.yaml`), but
   it fires at 5% / 3% free — late enough that a fast CI fill reaches
   DiskPressure and evicts co-tenants first, so this pre-flight is not
   redundant with the alert.
2. Uncomment the `arc-systems` service in `tenants/platform/tenant.yaml`
3. Uncomment the `arc-runner-set-<tenant>` service(s) in the tenant file(s)
4. Verify `kv/<tenant>-github-app` still resolves:
   `platformctl tenants verify-secrets`
5. Merge; ArgoCD deploys controller (wave 3) then runner sets (wave 5)
6. Smoke-test with the apps repo `ARC Test kubernetes Workflow`
   (workflow_dispatch, input `arc_name`), and confirm runners appear in the
   GitHub org under Settings > Actions > Runners

**Post-incident: orphaned `local-path` PVs after node loss**

Run this after any incident that took a worker node `NotReady`, replaced it, or
removed it from the cluster — node loss is exactly the scenario runner `_work`
was moved onto `local-path` to survive, and it is also the one case
`local-path` cannot clean up after itself.

`local-path` reclaims a `Delete` volume by scheduling a helper pod onto the
node that holds the directory. The helper tolerates every taint, so a cordon or
a drain is fine, but an unreachable or deleted node leaves nothing to schedule
onto: the PV sits `Released` indefinitely and the checked-out source stays on
that node's disk.

1. List volumes the provisioner could not reclaim:

   ```bash
   kubectl get pv | grep Released
   ```

   Cross-check `STORAGECLASS` — `Released` on `longhorn`/`longhorn-single` is
   the expected steady state for `Retain` classes and is handled separately
   (see "Detached Longhorn volumes accumulate…" above). Only `local-path` rows
   are orphans.

2. For each, read `spec.nodeAffinity` to find the node that holds the data:

   ```bash
   kubectl get pv <name> -o jsonpath='{.spec.nodeAffinity}{"\n"}'
   ```

3. If the node is back and healthy, delete the PV and let the provisioner run
   its helper pod. If the node is gone for good, delete the PV directly — the
   directory went with the node:

   ```bash
   kubectl delete pv <name>
   ```

4. If the node came back with its disk intact, the directories the provisioner
   never got to reclaim are still there. Confirm and clear them on the node:

   ```bash
   talosctl -n <node> ls /var/local-path-provisioner
   ```

   Anything under that path with no matching PV is dead CI scratch. Reclaiming
   it matters beyond tidiness: it is what the re-enable pre-flight in step 1
   above measures free space against.

## PR-Agent advisory reviewer

`pr-agent` (namespace `pr-review`) is a GitHub App that reviews every PR in
`apps`, `deployments`, `infrastructure` and `platform`. It runs `/review` and
`/improve` when a PR is opened, reopened or marked ready (drafts included)
and posts comments only. It never approves: Pull requests write would let
it, and an App approval counts toward the Baseline ruleset's required
approvals, so auto-approval is pinned off and the `.pr_agent.toml` files
that could re-enable it are not read. It has no permission to push and
registers no check, so CODEOWNERS and the rulesets still gate every merge.
Its model is LiteLLM's `pr-reviewer` route: NVIDIA NIM's Nemotron-3.5-Super-VL
first, then the local vLLM (small diffs only: its window is 32k), then NIM's
Nemotron-3.5-Lightning. None of it touches OpenRouter, whose free quota Holmes needs;
it does share NIM's Nemotron with Holmes's last cloud fallback, capped by the
`pr-reviewer` key's 10 requests a minute.
PR-Agent budgets each prompt to 90000 tokens and also retries on
`pr-reviewer-fb2` when a call fails or it cannot parse Nemotron's reply.
Both NIM entries cap thinking at 8000 of their 16384 output tokens: unbounded,
a review could spend all of it and return `finish_reason: length` with no
content. LiteLLM counts that reply as a success, so only PR-Agent's own
fallback runs, never the router's.

**Model choice.** Picked on 2026-10-19 by running PR-Agent itself against a
copy of infrastructure#208 (50k tokens) with two planted bugs, two runs per
model. Nemotron-3-Super caught 4/4 with no false findings in 96-159s; Step-5
also caught 4/4 but took 305-496s; Gemma-4-31B caught 2/4 in 24-41s; the
local Qwen3-Coder caught 1/4 with three false findings. Re-run the comparison
before swapping a model. On 2026-11-30 NIM had retired Nemotron-3-Super
(2026-10-03) and Gemma-4-31B (2026-11-24), answering HTTP 410; they were
replaced by Nemotron-3.5-Super-VL and Nemotron-3-Ultra after a smoke test of
both through LiteLLM, without the full planted-bug comparison. By 2026-12-24
Nemotron-3-Ultra answered HTTP 404 on NIM and OpenRouter while both still listed
it; Nemotron-3.5-Lightning replaced it on 2026-12-26 after a smoke test on a
synthetic 42k-token diff (3/4 planted bugs over two runs, no false findings,
42-56s), again without the full comparison.

**Incomplete or failed reviews alert.** `rules-pr-agent.yaml` (Loki ruler)
raises `PRAgentReviewIncomplete` per PR when a diff outgrew the 90000-token
budget (the PR comment lists the files left out), and `PRAgentReviewFailed`
when no model produced a review. Both match the parsed log message, because
PR-Agent logs every diff at DEBUG. Both are `info` and reach Discord only.

**Exposure.** GitHub delivers App webhooks only to a public URL, so
`pr-agent.jdwlabs.com` is reachable from the internet through the existing
wildcard DNS and WAN 443 forward. The HTTPRoute admits only
`POST /api/v1/github_webhooks`; everything else gets a 404 from the gateway.
PR-Agent answers 403 to a missing or wrong `X-Hub-Signature-256`, and also
403 to every webhook while no secret is configured, so it fails closed. The
namespace enforces the default network-policy tier: ingress only from the
gateway and monitoring, egress only to DNS, internet 443 and LiteLLM on 4000.

**Comment commands are off by design.** The App subscribes to the
`Pull request` event only. On public repos anyone can comment, and PR-Agent
runs any `/command` a comment carries, so subscribing to `Issue comment`
would let strangers spend the GPU and run commands such as `/describe`,
which rewrites the PR title and body.

### Setup (human terminal only; credentials never pass through an agent)

1. Generate the webhook secret into a file:
   `umask 077; openssl rand -hex 32 > /dev/shm/pr-agent-webhook-secret`
2. In the jdwlabs org settings, create a GitHub App:
   - Webhook URL `https://pr-agent.jdwlabs.com/api/v1/github_webhooks`,
     webhook secret from the file above
   - Repository permissions: Contents read, Pull requests read and write,
     Metadata read. Nothing else: Pull requests write already covers PR
     conversation comments, so Issues access would only widen what a leaked
     key can do.
   - Subscribe to events: **Pull request** only
   - Installable only on this account
3. Generate a private key (the `.pem` downloads), note the App ID, and
   install the App on the four repos only.
4. Store all three, then destroy the local copies:

   ```bash
   vault kv put kv/pr-agent app-id=<APP_ID> \
     private-key=@<downloaded>.pem \
     webhook-secret=@/dev/shm/pr-agent-webhook-secret
   shred -u <downloaded>.pem /dev/shm/pr-agent-webhook-secret
   ```

5. The LiteLLM key comes from `kv/litellm` `pr_reviewer_key` (registered
   with LiteLLM when the `pr-reviewer` route was added). ESO syncs within an
   hour; Reloader restarts the pod when the Secret changes.

### Verify

```bash
kubectl -n pr-review get externalsecret pr-agent   # SecretSynced
kubectl -n pr-review get pods -l app=pr-agent      # Ready
# From off-LAN (the router cannot hairpin a LAN client to the WAN IP):
curl -s -o /dev/null -w '%{http_code}\n' https://pr-agent.jdwlabs.com/                 # 404
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://pr-agent.jdwlabs.com/api/v1/github_webhooks \
  -H 'X-GitHub-Event: ping' -H 'Content-Type: application/json' -d '{}'               # 403
```

Then open a test PR and expect a review comment from the App within a few
minutes. The App's **Advanced → Recent Deliveries** page shows each webhook
and PR-Agent's response code.

### Disable

- **Immediately:** suspend the App's installation in the org settings.
  GitHub stops delivering; nothing in the cluster changes.
- **Permanently:** remove the `pr-agent` service and `pr-review` namespace
  entries from `tenants/platform/tenant.yaml` via PR, declaring both in
  `tenants/removals.txt` ([format](TENANT-MODEL.md#removing-a-service-namespace-or-tenant)),
  then delete the App.

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Deliveries show 403 `Webhook secret not configured` | `GITHUB__WEBHOOK_SECRET` is empty: `kv/pr-agent` `webhook-secret` is missing or ESO has not synced |
| Deliveries show 403 `signatures didn't match` | The secret in Vault differs from the one in the App settings; regenerate both from one file |
| Delivery 200 but no comment | Check pod logs. `ContextWindowExceededError` / `maximum context length` means the prompt outgrew NIM's 128k window; lower `CONFIG__MAX_MODEL_TOKENS`. `Empty content in model response, finish_reason: length` means Nemotron's reasoning used the whole `max_tokens` on `pr-reviewer`; raise it in the LiteLLM values. A 401 means `kv/litellm` `pr_reviewer_key` is not registered with LiteLLM |
| Deliveries time out | Pod not Ready, or the route did not attach: `kubectl -n pr-review get httproute pr-agent -o yaml` and check `status.parents` |
