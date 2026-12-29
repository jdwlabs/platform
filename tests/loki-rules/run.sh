#!/usr/bin/env bash
# Evaluates the Loki alert rules in a throwaway Loki: LiteLLM against gateway
# log lines, Vault against synthetic histories, truenas-csi against driver lines. Each LiteLLM fixture is one failure shape, so it checks which notices a
# single failed request raises. All but the hand-written near misses were
# captured from the deployed LiteLLM version against a mock provider.
set -euo pipefail

IMAGE="grafana/loki:3.6.12@sha256:2483b71b28b15dee230f85512cae2b20c4b5f6e98a6eabe686cbccfa5ea3ba4a"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# One tenant to a fixture keeps the cases apart in one Loki.
container="$(docker run -d --rm --memory 512m -p 127.0.0.1::3100 "$IMAGE" \
  -config.file=/etc/loki/local-config.yaml -auth.enabled=true)"
trap 'docker rm -f "$container" >/dev/null' EXIT

base="http://$(docker port "$container" 3100/tcp)"
python3 "$HERE/check.py" "$base"
python3 "$HERE/check_vault.py" "$base"
python3 "$HERE/check_truenas_csi.py" "$base"
