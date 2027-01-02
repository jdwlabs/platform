#!/usr/bin/env bash
# Runs the off-site sync script exactly as shipped (extracted from its
# ConfigMap) in the pinned rclone image, with local directories standing in for
# Drive, B2 and the primary dump folder. rclone's own `crypt` and `alias`
# backends make the stand-ins behave like the real remotes for everything the
# script depends on: listing, sizes, exit code 3 for a missing directory,
# copyto, deletefile and `about`.
#
# Run as `bash tests/offsite-sync/run.sh`. Needs docker and yq. Not wired into CI: the workflow files are a gated path.
set -euo pipefail

ROOT="$(git rev-parse --show-toplevel)"
IMG="$(yq 'select(.kind=="CronJob") | .spec.jobTemplate.spec.template.spec.initContainers[0].image' \
  "$ROOT/tenants/platform/services/offsite-backup/postInstall/cronjob.yaml")"
WORK="$(mktemp -d)"
cleanup() {
  docker run --rm -v "$WORK:/w" --entrypoint rm "$IMG" -rf /w/data >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

yq -r '.data."offsite-sync.sh"' \
  "$ROOT/tenants/platform/services/offsite-backup/postInstall/script-configmap.yaml" > "$WORK/offsite-sync.sh"
chmod +x "$WORK/offsite-sync.sh"

rc() { docker run --rm -u "$(id -u)" -e HOME=/tmp -e RCLONE_CONFIG=/w/rclone.conf -v "$WORK:/w" --entrypoint rclone "$IMG" "$@"; }
OB="$(docker run --rm --entrypoint rclone "$IMG" obscure testpass)"
cat > "$WORK/rclone.conf" <<CONF
[offsite-drive]
type = alias
remote = /w/data/drive
[offsite-drive-crypt]
type = crypt
remote = offsite-drive:jdwlabs-offsite
password = $OB
password2 = $OB
filename_encryption = standard
directory_name_encryption = true
[offsite-b2]
type = alias
remote = /w/data/b2
[offsite-b2-bucket]
type = alias
remote = offsite-b2:bucket
[offsite-b2-crypt]
type = crypt
remote = offsite-b2-bucket:
password = $OB
password2 = $OB
filename_encryption = standard
directory_name_encryption = false
CONF

SRC="$WORK/data/src/postgres-backups"
mkdir -p "$SRC/litellm" "$WORK/data/drive" "$WORK/data/b2" "$WORK/data/result"
dump() { head -c "$2" /dev/zero | tr '\0' 'x' > "$1"; }
for d in 20261128T000001Z 20261128T060001Z 20261129T120001Z 20261129T180001Z 20261130T000001Z; do
  dump "$SRC/prd-$d.sql.gz" 2000000
done
for d in 20261129T183001Z 20261130T003001Z; do dump "$SRC/litellm/litellm-$d.sql.gz" 300000; done

run() {
  docker run --rm -u "$(id -u)" -e HOME=/tmp -v "$WORK:/w" -w /w --entrypoint sh \
    -e RCLONE_CONFIG=/w/rclone.conf -e RESULT_DIR=/w/data/result \
    -e SRC_PRD=/w/data/src/postgres-backups -e SRC_LITELLM=/w/data/src/postgres-backups/litellm \
    -e DRIVE_CRYPT=offsite-drive-crypt: -e DRIVE_RAW=offsite-drive:jdwlabs-offsite -e DRIVE_ROOT=offsite-drive: \
    -e B2_CRYPT=offsite-b2-crypt: -e B2_RAW=offsite-b2-bucket: \
    -e DRIVE_DB_KEEP=3 -e DRIVE_BUDGET_BYTES="${DRIVE_BUDGET:-100000000}" \
    -e DRIVE_MIN_FREE_BYTES="${MIN_FREE:-1000}" -e B2_BUDGET_BYTES="${B2_BUDGET:-100000000}" \
    -e B2_WEEKLY_DAYS="${WEEKLY:-6}" -e B2_MONTHLY_DAYS=30 \
    -e MIN_BYTES_PRD=1000000 -e MIN_BYTES_LITELLM=100000 \
    -e DRIVE_MAX_AGE_SECONDS=129600 -e B2_MAX_AGE_SECONDS=777600 \
    "$IMG" /w/offsite-sync.sh > "$WORK/last.log" 2>&1
}
count() { find "$WORK/data/$1" -type f | wc -l | tr -d ' '; }
failed() { wc -l < "$WORK/data/result/failed" | tr -d ' '; }
check() { if [ "$2" != "$3" ]; then echo "FAIL: $1: expected '$3', got '$2'"; cat "$WORK/last.log"; exit 1; fi; echo "ok: $1"; }

run
check "first run records no failure" "$(failed)" 0
check "drive holds 3 prd + 2 litellm" "$(count drive)" 5
check "b2 holds weekly and monthly for both databases" "$(count b2)" 4
check "all four artifacts publish" "$(cat "$WORK"/data/result/*.prom | grep -c '^backup_last_success_timestamp_seconds')" 4

run
check "a rerun copies nothing new" "$(count drive)/$(count b2)" "5/4"

dump "$SRC/prd-20261130T060001Z.sql.gz" 2100000
run
check "a newer dump expires exactly the oldest off-site copy" \
  "$(rc lsf offsite-drive-crypt:db/prd | tr '\n' ' ')" \
  "prd-20261129T180001Z.sql.gz prd-20261130T000001Z.sql.gz prd-20261130T060001Z.sql.gz "
check "b2 is not due again within the week" "$(count b2)" 4

dump "$SRC/prd-20261130T120001Z.sql.gz" 2200000
DRIVE_BUDGET=5000000 run
check "an over-budget Drive upload is refused" "$(grep -c 'exceeds the 5000000 byte budget' "$WORK/data/result/failed")" 1
check "the refusal changed nothing off-site" "$(rc lsf offsite-drive-crypt:db/prd | wc -l | tr -d ' ')" 3
MIN_FREE=999999999999 run
check "a low-free-space Drive upload is refused" "$(grep -c 'leaves less than' "$WORK/data/result/failed")" 1
WEEKLY=0 B2_BUDGET=100 run
check "an over-budget B2 upload is refused" "$(grep -c 'b2: .*exceeds the 100 byte budget' "$WORK/data/result/failed")" 1
check "b2 is untouched by the refusal" "$(count b2)" 4
# A source that shrank to one dump must not cost the off-site copies.
for f in "$SRC"/prd-*.sql.gz; do case "$f" in *20261130T120001Z*) ;; *) rm -f "$f" ;; esac; done
before="$(rc lsf offsite-drive-crypt:db/prd | wc -l | tr -d ' ')"
run
check "a shrunken source deletes nothing off-site" "$(rc lsf offsite-drive-crypt:db/prd | wc -l | tr -d ' ')" "$before"
echo "all offsite-sync checks passed"
