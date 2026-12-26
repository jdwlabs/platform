# etcd backup and restore

A systemd user timer on the devbox (`etcd-daily.timer`, daily at about 02:30
UTC) takes an etcd snapshot, encrypts it with
[age](https://age-encryption.org) to the workstation and offline recovery keys,
stores it in the `etcd` folder of the NAS backup storage, reads the stored copy
back, decrypts it with the workstation key and restores it into a throwaway
etcd.

**A decrypted snapshot is everything in the cluster, Secrets included.** Treat
it as fully sensitive and keep it in memory-backed storage.

The newest copy of each of the last 14 days is kept, as
`etcd-daily-<UTC time>.db.age` with a `.sha256` file beside it. Only names the
job recorded on the devbox are ever removed, and only after the new copy and the
one before it have been read back.

## When an alert fires

On the devbox: `systemctl --user status etcd-daily.service` and
`journalctl --user -u etcd-daily.service`.

| Alert | Meaning |
|---|---|
| `BackupArtifactStale` (`backup_job="etcd-devbox"`) | No proven copy for 27h: devbox off, timer gone or runs failing |
| `EtcdBackupNeverProven` | Nothing reports a copy at all, or pve1, which holds the report, is down |
| `EtcdBackupBadCopy` | The previous good copy changed or vanished on the NAS. Older copies are not checked again. After looking into it, remove its line from the job's ledger, then run the job: the alert ends with the next good run |
| `EtcdBackupMemberUnhealthy` | The last run found an etcd member down |

A run by hand. The reset is needed because three failed starts in 12 hours block
the next one:

```bash
systemctl --user reset-failed etcd-daily.service
systemctl --user start etcd-daily.service
```

The job's ledger on the devbox lists each copy as `ok`, `bad` or `unproven`
(stored, but it never passed the restore check). Only `ok` copies are ever
expired.

## Restore

**This has never been done on the live cluster.** Each run proves that a copy
opens and starts in a throwaway etcd, not the steps below. They follow the Talos
disaster recovery guide.

**Do not use `talops up`, `deploy`, `bootstrap` or `reconcile` until the last
step is done**, except for the one command in step 6. While the Kubernetes API
is down they can start a new, empty cluster.

1. **Key.** The workstation key or the offline recovery key; the offline one if
   the devbox is gone too.
2. **Work folder and access**, on a trusted machine with the infrastructure repo.
   Its Talos files are also encrypted to these two keys. From that repo's root:

   ```bash
   work=$(mktemp -d /dev/shm/etcd.XXXXXX)   # memory-backed
   export SOPS_AGE_KEY_FILE=<key file>
   sops decrypt --output-type binary clusters/core/vault/talosconfig.enc.yaml > "$work/talosconfig"
   sops decrypt --output-type binary clusters/core/vault/secrets.enc.yaml > "$work/secrets.yaml"
   t() { talosctl --talosconfig "$work/talosconfig" -e "$1" -n "$1" "${@:2}"; }   # t <ip> <command>
   ```

3. **Decide. A restore is the last resort.** Compare `t <ip> etcd members` and
   `t <ip> service etcd` on every control server.
   - **First, start every control server that can still be started.** Its own
     data is newer than any copy. Then count again.
   - **Two or three etcd members run:** do not restore. If one server is lost
     for good, remove its member and let a rebuilt server join.
   - **Fewer than two run, and the others cannot be brought back:** restore, as
     follows.
4. **Save what is left, before wiping anything.** On every control server that
   still boots:

   ```bash
   t <ip> etcd snapshot "$work/live-<ip>.db"
   t <ip> cp /var/lib/etcd/member/snap/db "$work/raw-<ip>"   # only if the line above fails
   ```

   This data can be up to a day newer than the NAS copy, so prefer it. If neither
   command works, do not wipe that server until the NAS copy is open (step 5) and
   losing the newer data is accepted.
5. **The NAS copy**, also as the fallback for step 4. Take the newest
   `etcd-daily-*.db.age`; the cluster is not needed. If the devbox's ledger still
   exists, take one marked `ok` there and compare its checksum with that line:
   the `.sha256` beside a copy shows damage, not replacement.

   ```bash
   sha256sum -c etcd-daily-<time>.db.age.sha256
   age -d -i <key file> -o "$work/snap.db" etcd-daily-<time>.db.age
   ```

6. **Servers.** They need their original addresses and Talos secrets; with new
   secrets the copy is of no use.
   - Lost server: first write the configs from the infrastructure repo's root,
     with `talops` built from it. This also decrypts `terraform.tfvars`, which
     Terraform needs below:

     ```bash
     mkdir -p clusters/core/secrets
     install -m 600 "$work/secrets.yaml" clusters/core/secrets/secrets.yaml
     TALOPS_NO_AUTOSEAL=1 talops reconcile --generate-only
     cmp "$work/secrets.yaml" clusters/core/secrets/secrets.yaml && echo same
     ```

     **Never leave out `--generate-only`**: with it, no server is contacted. If
     the last line does not print `same`, stop: the configs were made with other
     secrets.

     Then create the machine again with that repo's Terraform. It also needs the
     state credentials: see "Terraform remote state backend credentials" in its
     `docs/secrets.md`, then run `terraform init` in `terraform/`. Before
     `terraform apply`, check that the plan creates only the lost servers and
     replaces or destroys nothing. If it shows anything else, limit it to each
     lost server:
     `-target='proxmox_virtual_environment_vm.controlplane["<vm name>"]'`.

     Last, send each new server the file that `talops` named for it:
     `talosctl apply-config --insecure -n <current ip> -f <file>`.
   - Server that boots but has no working etcd, or runs it without quorum,
     **only after step 4 saved its data**:
     `t <ip> reset --graceful=false --reboot --system-labels-to-wipe=EPHEMERAL`.
7. Wait until `t <ip> service etcd` shows `Preparing` on each. **Do not run a
   plain `bootstrap`**: it starts an empty cluster.
8. On one server only: `t <ip> bootstrap --recover-from=<file>`. With several
   files from step 4, take the one with the highest revision, as printed by
   `etcd snapshot`; with none, `$work/snap.db`. A raw file is
   `$work/raw-<ip>/db` and also needs `--recover-skip-hash-check`.
9. The others join on their own. Check `t <ip> etcd status`, then the nodes. One
   or two members serve until the rest are back.

   ```bash
   t <ip> kubeconfig "$work/kubeconfig" --merge=false
   kubectl --kubeconfig "$work/kubeconfig" get nodes
   ```

10. `rm -rf "${work:?}"`. On a borrowed machine also delete the plain copies in
    the infrastructure repo: `clusters/core/secrets`, `clusters/core/nodes`,
    `clusters/core/state` and `terraform/terraform.tfvars`.

Anything created after the copy was taken is gone from the API. ArgoCD restores
what is in git; check Longhorn volumes and Vault's seal state by hand.
