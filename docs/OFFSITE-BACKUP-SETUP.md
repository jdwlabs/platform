# Off-site backups: owner setup

One-time steps that only the owner can do: two provider accounts, one Google
OAuth client, four encryption passwords and the Vault entry that holds them.
Every step has a **Check** and an **Undo**. Nothing here is committed to git,
and nothing in it should ever be pasted into a chat or an agent session.

What this builds (design and day-2 behaviour: [OPERATIONS.md, Off-site
backups](OPERATIONS.md#off-site-backups)):

| | Google Drive | Backblaze B2 |
|---|---|---|
| Holds | newest 3 dumps per database, newest 2 FWB world archives | one dump per database weekly, one monthly |
| Cost | $0 (free 15 GiB personal Drive) | $0 (10 GB free tier, spending cap $0) |
| Protection | rclone `crypt`, own folder `jdwlabs-offsite`, `drive.file` scope | rclone `crypt` + Object Lock 35 days, key that cannot delete |
| Goes in Vault as | `kv/rclone-offsite` field `drive_conf` | `kv/rclone-offsite` field `b2_conf` |

**Order matters:** B2 (section 1), Google (2), passwords (3), build and test
the two config files (4), seed Vault (5). Only then does the enabling change
make sense. Allow about an hour.

**Rules for the whole procedure**

- Run every command below in a terminal of your own, not in an agent session
  and not with Claude Code's `!` prefix; each prints or reads a credential.
- Work in a throwaway directory on a memory-backed filesystem so nothing
  lands on disk: `umask 077; d="$(mktemp -d /dev/shm/offsite.XXXXXX)" && cd "$d"` (check
  that `pwd` now shows `/dev/shm/offsite.`). All
  files named below are created there. Section 6 removes it.
- Required locally: `rclone` (1.74 or newer), `openssl`, and `platformctl`
  logged in to Vault.

## What was checked against Backblaze's own documentation

Read on 2026-11-30. Anything the pages did not state is listed as such, with
the step that tests it for real.

| Claim | What the docs say | Source |
|---|---|---|
| Free storage | "First 10GB storage is always free." No minimum file size or storage-duration fee. | backblaze.com/cloud-storage/pricing |
| Free transactions | Class A, B and C "Cost: Free"; Class D first 2,500 calls per day free, then $0.004 per 10,000. | backblaze.com/cloud-storage/transaction-pricing |
| Egress | "Free 3x monthly egress" (up to 3x average monthly storage). | pricing page |
| Caps | A cap is "a limit that you can place on the amount of money that is spent per day"; settable for storage and Class A, B, C; **not** for Class D. Without caps usage "is unlimited, and unlimited charges can accrue". Alerts at 75% and 100%. | docs/cloud-storage-data-caps-and-alerts (updated 2026-05-22) |
| Cap UI | Caps & Alerts, Edit Caps, clear **No Cap**, enter a dollar amount per day, Update Caps; changes "may take up to 10 minutes". | docs/cloud-storage-create-and-manage-caps-and-alerts |
| Object Lock | Default retention is 1 to 3,000 days. "You must enable Object Lock when you create a bucket to configure default bucket retention settings." Cannot be disabled afterwards. Governance can be overridden by keys with the right capability; compliance cannot be removed by anyone. No extra cost. | docs/cloud-storage-object-lock (updated 2023-11-22) |
| Lifecycle vs lock | A lifecycle deletion "does not occur" while a file version is locked. | docs/cloud-storage-lifecycle-rules |
| Keys | Restrictable to one bucket and a file-name prefix; "Allow List All Bucket Names" is a separate checkbox. Capabilities include `deleteFiles`, `bypassGovernance`, `writeFileRetentions`. | docs/cloud-storage-application-keys, ...-application-key-capabilities |

**Not stated by Backblaze, so tested by you below:** whether `$0.00` is
accepted as a cap and what a request does at the cap (step 1.2 check); which
capabilities the UI's *Write Only* preset grants (step 1.5 check); whether
the free tier needs a card on file; what happens to an inactive free account.
Treat "the cap works" as unproven until the 1.2 check passes, and re-read the
account's Caps & Alerts page after any change to the account.

## 1. Backblaze B2

### 1.1 Create the account

1. backblaze.com, **Sign Up**, choose **B2 Cloud Storage**. Use an address you
   read, because cap alerts go there. Turn on two-factor authentication under
   **My Settings**.
2. Do not enable pay-as-you-go billing or add a card unless the sign-up forces
   it. If it does, step 1.2 is what keeps it from ever charging.

**Check:** the **Buckets** page loads and shows no buckets.
**Undo:** My Settings, close or delete the account (Backblaze's "delete or
cancel a B2 account" page lists the steps).

### 1.2 Set every cap to $0

1. **Caps & Alerts**, **Edit Caps**. For each of *Daily Storage Cap*,
   *Daily Download Bandwidth*, *Daily Class B Transactions* and *Daily Class C
   Transactions*, clear **No Cap** and enter `0.00`. (Class A is free; cap it
   too if the page offers it.) **Update Caps**.
2. Add your email under alerts. Wait 10 minutes.

**Check:** reload; every field reads `$0.00` and **No Cap** is cleared. If a
field refuses `0.00`, enter the smallest value it accepts (for example
`0.01`) and tell the agent, because the plan's "can never bill" claim is then
a cent per day, not zero. Class D transactions cannot be capped; they are
free up to 2,500 a day, and rclone's listing pattern uses far fewer.
**Undo:** tick **No Cap** again on each field. Do not leave it that way.

### 1.3 Create the bucket

**Buckets**, **Create a Bucket**:

- name: `jdwlabs-offsite-<random suffix>` (bucket names are global); write it
  down, section 4 needs it
- **Files in Bucket are:** Private
- **Default Encryption:** off (the data is already encrypted client-side)
- **Object Lock:** **Enable**, at creation; it cannot be added later and
  cannot be turned off
- **Default retention:** mode **Governance**, **35 days**

Why governance and 35 days: the key in the cluster has no `bypassGovernance`,
`deleteFiles` or `writeFileRetentions`, so it cannot delete or unlock a copy
inside those 35 days, while *you* keep an override if a mistake locks the wrong
data. Compliance would make a mistake permanent and unremovable inside a 10 GB
free tier. **35 days is the only guarantee.** A key that can write can also hide
a file or upload over its name, and the lifecycle rules below then remove the
hidden versions once their lock ends, so a stolen key could cut the monthly
copies' life from six months to about 35 days. That is accepted: it needs a
stolen key, and the weekly/monthly copies written before the theft survive that
long, which is longer than a compromise or silent data fault is normally found.

**Check:** the bucket row shows Object Lock enabled and the retention.
**Undo:** delete the bucket once it is empty. Locked files must reach the end
of their 35 days first, so do this step only once.

### 1.4 Lifecycle rules (expiry)

Nothing in the cluster can delete from B2, so B2 itself expires copies.
Bucket, **Lifecycle Settings**, **Use custom lifecycle rules**, two rules:

| File name prefix | Days from upload to hide | Days from hide to delete |
|---|---|---|
| `weekly/` | 36 | 1 |
| `monthly/` | 190 | 1 |

36 is one day past the 35-day lock, because a lifecycle deletion is skipped
while a version is locked. 190 days keeps six monthly copies.

**Size budget, 10 GB free tier:** a dump pair (prd + LiteLLM) is about 0.42 GB
today. Five weekly + six monthly copies = 11 pairs = **4.6 GB**; the sync's
guard refuses to upload past **8 GB** (hidden versions counted), so the dumps
can roughly double before anything is refused. Twelve monthly copies, which
the plan first named, would be 17 pairs = 7.1 GB today and fits only until the
dumps grow about 12%. If you want twelve, change `190` to `370` and expect the
guard to start refusing within months; the plan's recommendation is six.
**Update Bucket.**

Also look at the bucket's settings for anything about **unfinished large
files** and set it to cancel them after 1 day if offered: a killed upload
leaves billed parts that the sync's size guard cannot see. Backblaze's pages
read for this runbook do not say what the default is, so treat it as unchecked.

**Check:** the bucket shows the two rules.
**Undo:** set the bucket back to **Keep all versions** (data then never
expires and the 8 GB guard will eventually refuse uploads).

### 1.5 Create the write-only application key

**Application Keys**, **Add a New Application Key**:

- name `jdwlabs-offsite-writer`
- **Allow access to bucket:** the bucket from 1.3 only
- **Type of access:** **Write Only**
- leave **Allow List All Bucket Names** ticked if the form offers it for a
  single-bucket key; leave the file-name prefix empty
- **Create New Key**. Copy **keyID** and **applicationKey** into the password
  manager *now*; the secret is shown once.

**Check (required, not optional):** the key's row lists its capabilities.
It must include `writeFiles` and `listFiles` (the sync lists the bucket to
prove a copy landed) and must **not** include `deleteFiles`, `bypassGovernance`,
`writeFileRetentions` or any `write...Buckets`/`delete...` capability. Backblaze
does not document what the *Write Only* preset contains. If `listFiles` is
missing, create the key with the B2 command line instead (this prints the
secret to your own terminal):

```bash
b2 key create --bucket <bucket> jdwlabs-offsite-writer listBuckets,listFiles,writeFiles
```

**Undo:** **Application Keys**, delete the key; the sync then fails closed.

## 2. Google OAuth client and Drive token

The existing Drive remote's client, from
[OPERATIONS.md section 3.1](OPERATIONS.md#31-moving-the-backup-drive-remote-off-rclones-shared-client_id),
can be reused. If section 3.1 is not done yet, do its steps 1 to 5 now; they
are the same OAuth client this needs.

1. **Google Cloud Console**, your backup project, **Google Auth platform,
   Audience**: **Publishing status must read "In production"**. In *Testing*,
   refresh tokens die after 7 days and the off-site copy stops silently.
2. **Data Access**, **Add or remove scopes**: add
   `https://www.googleapis.com/auth/drive.file`. This scope lets the app see
   only files it created itself, so the token in the cluster cannot read or
   delete the rest of your Drive. It is a non-sensitive scope, so no Google
   review is needed. **Update**.
3. In your terminal, authorize against the client with that scope. A browser
   opens; sign in as the Google account whose personal Drive should hold the
   copy, and accept the "unverified app" warning for your own project:

   ```bash
   rclone authorize "drive" "<client-id>" "<client-secret>" --drive-scope drive.file
   ```

   The client secret is visible in `ps` on this machine while the command
   runs; do it on a machine only you use, and run `history -d` on that line
   afterwards. Copy the `{"access_token":...}` JSON it prints into a file
   `token.json`. It is a secret.

**Check:** after step 4 below, `rclone lsd offsite-drive:` shows only the
`jdwlabs-offsite` folder and nothing else from your Drive. If it lists your
other folders the token has full scope: redo the authorization with
`--drive-scope drive.file`. **Undo:**
myaccount.google.com, **Security**, **Third-party apps with account access**,
remove the app; the sync then fails closed.

## 3. Encryption passwords

Four values: a password and a salt for each store. Distinct per store, so
losing one does not expose the other.

```bash
for n in drive-pass drive-salt b2-pass b2-salt; do
  openssl rand -base64 48 | tr -d '\n' > "$n"
done
```

Now store **all four** (label them exactly: `drive-pass`, `drive-salt`,
`b2-pass`, `b2-salt`):

1. In the password manager, one entry named `jdwlabs offsite backup crypt`.
   Print each with `cat drive-pass; echo` and paste it in.
2. On paper, in your own handwriting, with the date: the same four values, the
   B2 bucket name, the B2 keyID, the Google account used, and the store
   settings a restore needs: Drive crypt `filename_encryption = standard`,
   `directory_name_encryption = true`; B2 crypt `filename_encryption =
   standard`, `directory_name_encryption = false` (rclone's default is `true`,
   so a config built from defaults cannot read `weekly/` or `monthly/`). Keep it
   off-site from the devbox (a safe, a relative's, a deposit box).

**This is the only copy of the keys.** Without them every off-site byte is
unreadable, by design, including for you. Do not continue until both copies
exist.

**Check:** read the paper copy of `drive-pass` back against
`cat drive-pass`. **Undo:** there is none to run; deleting every copy
destroys the off-site data's readability.

## 4. Build and test the two config files

Replace the `<...>` values. The heredocs read the secret files, so nothing
sensitive is typed on a command line.

```bash
D_PASS="$(rclone obscure - < drive-pass)"; D_SALT="$(rclone obscure - < drive-salt)"
B_PASS="$(rclone obscure - < b2-pass)";   B_SALT="$(rclone obscure - < b2-salt)"
TOKEN="$(cat token.json)"

cat > drive.conf <<CONF
[offsite-drive]
type = drive
scope = drive.file
client_id = <client-id>
client_secret = <client-secret>
token = $TOKEN

[offsite-drive-crypt]
type = crypt
remote = offsite-drive:jdwlabs-offsite
password = $D_PASS
password2 = $D_SALT
filename_encryption = standard
directory_name_encryption = true
CONF

cat > b2.conf <<CONF
[offsite-b2]
type = b2
account = <keyID>
key = <applicationKey>

[offsite-b2-bucket]
type = alias
remote = offsite-b2:<bucket name>

[offsite-b2-crypt]
type = crypt
remote = offsite-b2-bucket:
password = $B_PASS
password2 = $B_SALT
filename_encryption = standard
directory_name_encryption = false
CONF
unset D_PASS D_SALT B_PASS B_SALT TOKEN
```

`directory_name_encryption = false` on B2 is deliberate: the lifecycle rules
in 1.4 match the plaintext `weekly/` and `monthly/` prefixes. File names are
still encrypted.

### 4.1 Test Drive

```bash
export RCLONE_CONFIG="$PWD/drive.conf"
echo "offsite check $(date -u +%FT%TZ)" | rclone rcat offsite-drive-crypt:check/hello.txt
rclone cat offsite-drive-crypt:check/hello.txt        # prints the line back
rclone lsf -R offsite-drive:jdwlabs-offsite           # names are unreadable
rclone about offsite-drive:                           # shows a Free figure
rclone purge offsite-drive-crypt:check --drive-use-trash=false
```

**Check:** the line comes back, the raw listing is gibberish, and `about`
prints `Free`. The sync refuses to run without that figure. **Undo:** the
`purge` above removes the test; nothing else was written.

### 4.2 Test B2

```bash
export RCLONE_CONFIG="$PWD/b2.conf"
echo "offsite check $(date -u +%FT%TZ)" | rclone rcat offsite-b2-crypt:weekly/check/hello.txt
rclone lsf -R offsite-b2-crypt:weekly                 # lists hello.txt
rclone deletefile offsite-b2-crypt:weekly/check/hello.txt --b2-hard-delete
```

**Check:** the upload succeeds and the listing shows `hello.txt`. The
deletion must **not** succeed, but its failure here proves little: the 35-day
lock refuses a hard delete even for a key that may delete. The proof that the
key cannot delete is the capability list you checked in 1.5, so if you skipped
it, go back. The test object stays locked for 35 days and is removed by the
lifecycle rule (about 40 bytes). **Undo:** none needed.

Last, in the B2 web UI, **Caps & Alerts**: confirm usage reads effectively
zero and the caps still read `$0.00`.

## 5. Load the secrets into the cluster

The platform keeps credentials in Vault and syncs them with ExternalSecrets;
the off-site job reads `kv/rclone-offsite`. In your own terminal, in the same
directory:

```bash
platformctl bootstrap seed rclone-offsite --field drive_conf --from-file drive.conf
platformctl bootstrap seed rclone-offsite --field b2_conf --from-file b2.conf
```

`seed` validates each block before it reaches Vault (your own OAuth client,
both crypt passwords, B2 directory-name encryption off) and merges, so the
other field is untouched. `--from-file` is deliberate: argv and the
environment leak through `/proc` and shell history.

**Check:** from a checkout that contains the off-site change,
`platformctl tenants verify-secrets` reports no unresolved `rclone-offsite`
reference. Once that change is synced,
`kubectl -n database get externalsecret rclone-offsite` reads `SecretSynced`.
**Undo:** `vault kv delete kv/rclone-offsite` (the sync then fails closed;
`vault kv undelete` brings it back); Drive and B2 data already written stays, and stays unreadable
without the passwords from section 3.

## 6. Keep the configs, then clean up

Attach `drive.conf` and `b2.conf` to the password manager entry from section 3
as secure attachments. They hold the OAuth client, token and B2 key a restore
needs; the Drive copies are visible only to that same OAuth client (or to a
token with full `drive` scope), so the paper alone is a last resort, not the
plan. Verify the attachments open, then:

```bash
cd ~ && rm -rf /dev/shm/offsite.*
```

`shred` has no effect on tmpfs; removing it is enough because `/dev/shm`
never reached disk. Close the terminal. The password manager entry and the
paper are now the only copies.

## 7. Hand back

Tell the agent only: "secrets seeded". It will not need, and must not be
given, any value. The next step is a reviewed change that enables the job
(OPERATIONS.md, Off-site backups) followed by one manual run and its checks.

## Restore test (do this once, then yearly)

The point of the paper copy is a restore with nothing else. On any machine
with `rclone`, use the attached `drive.conf` and `b2.conf`. From paper alone,
write a config from the paper values (`rclone obscure` each of the four, set
the store settings noted there) with `scope = drive` for Drive, then for Drive:

```bash
rclone lsf offsite-drive-crypt:db/prd
rclone copyto offsite-drive-crypt:db/prd/<name> ./prd.sql.gz
gzip -t prd.sql.gz && echo intact
```

Then continue with [RESTORE.md](RESTORE.md) from the dump. B2 reads need your
own B2 login (the cluster key cannot read).
