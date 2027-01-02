#!/usr/bin/env bash
# Opens every alert runbook_url and fails when a dead or missing link is not
# already listed. The unit tests use a local fake server so this gate can be
# proved without the public web; the live open is the check that actually
# sees a retired upstream page.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 -m unittest discover -s "$HERE" -p 'test_*.py'
python3 "$HERE/check.py"
