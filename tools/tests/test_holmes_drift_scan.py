#!/usr/bin/env python3
"""Run the holmes-drift-scan CronJob's script against a stubbed Holmes.

The script lives inside a manifest, so nothing else executes it before it is
deployed. The stub stands in for curl; sh and jq are real.
"""
import json
import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

MANIFEST = (
    Path(__file__).resolve().parents[2]
    / "tenants/platform/services/holmes/postInstall/drift-scan-cronjob.yaml"
)

CURL_STUB = textwrap.dedent(
    """\
    #!/bin/sh
    out=/dev/null
    while [ $# -gt 0 ]; do
      [ "$1" = "-o" ] && { out="$2"; shift; }
      shift
    done
    printf '%s' "$STUB_BODY" > "$out"
    printf '%s' "$STUB_STATUS"
    exit "$STUB_EXIT"
    """
)


def run_scan(status: str, body: str, curl_exit: int = 0) -> subprocess.CompletedProcess:
    cronjob = yaml.safe_load(MANIFEST.read_text())
    container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    shell, flags, script = container["command"]
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "curl"
        stub.write_text(CURL_STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        # The scratch volume is /tmp in the pod; keep test runs out of the real one.
        return subprocess.run(
            [shell, flags, script.replace("/tmp/", f"{tmp}/")],
            env={
                "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                "STUB_STATUS": status,
                "STUB_BODY": body,
                "STUB_EXIT": str(curl_exit),
                "RELAY_WEBHOOK_TOKEN": "unused",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )


class DriftScanExitCode(unittest.TestCase):
    def test_http_errors_fail_the_job(self):
        for status in ("401", "403", "404", "500", "503"):
            with self.subTest(status=status):
                result = run_scan(status, '{"detail":"nope"}')
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"HTTP {status}", result.stdout)
                self.assertIn('{"detail":"nope"}', result.stdout)

    def test_unreachable_holmes_fails_the_job(self):
        result = run_scan("000", "", curl_exit=7)
        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_clean_verdict_succeeds(self):
        result = run_scan("200", json.dumps({"analysis": "VERDICT: CLEAN"}))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean, nothing to escalate", result.stdout)


if __name__ == "__main__":
    unittest.main()
