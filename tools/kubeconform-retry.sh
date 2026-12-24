#!/usr/bin/env bash
# Runs kubeconform with the arguments given, and again when a schema download
# failed. kubeconform gives up after three quick tries, so a short upstream
# outage fails the job. The cache folder keeps the schemas already fetched, so
# each run only asks for what is still missing.
#
# An invalid manifest fails at once: only a failed download is repeated.
set -uo pipefail

: "${KUBECONFORM_CACHE:?set it to the schema cache folder}"
# kubeconform refuses to start when its cache folder does not exist.
mkdir -p "$KUBECONFORM_CACHE"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Standard input can only be read once, so it is kept for the next run.
stdin=/dev/null
if [ "${1:-}" = "--stdin" ]; then
  shift
  stdin="$work/stdin"
  cat > "$stdin"
fi

for delay in ${KUBECONFORM_RETRY_DELAYS-5 10 20 40} last; do
  kubeconform -cache "$KUBECONFORM_CACHE" "$@" < "$stdin" > "$work/output" 2>&1
  status=$?
  cat "$work/output"
  if [ "$status" -eq 0 ] || ! grep -q 'failed downloading schema' "$work/output"; then
    exit "$status"
  fi
  [ "$delay" = last ] && break
  echo "A schema download failed; trying again in ${delay}s."
  sleep "$delay"
done

echo "::error::Schema downloads kept failing. This is an upstream outage, not a fault in the manifests; re-run the job."
exit "$status"
