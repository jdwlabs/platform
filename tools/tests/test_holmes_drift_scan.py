#!/usr/bin/env python3
"""Run the holmes-drift-scan CronJob's script against a stubbed Holmes.

The script lives inside a manifest, so nothing else executes it before it is
deployed. The stub stands in for curl; sh and jq are real.
"""
import json
import os
import re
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


def scan_command() -> list:
    cronjob = yaml.safe_load(MANIFEST.read_text())
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"]


def run_scan(status: str, body: str, curl_exit: int = 0) -> subprocess.CompletedProcess:
    shell, flags, script = scan_command()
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

    def test_answer_without_a_verdict_fails_the_job(self):
        for body in ('{"analysis":""}', "{}", '{"analysis":"I could not run the checks."}'):
            with self.subTest(body=body):
                result = run_scan("200", body)
                self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_clean_verdict_succeeds(self):
        result = run_scan("200", json.dumps({"analysis": "VERDICT: CLEAN"}))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean, nothing to escalate", result.stdout)


class DriftScanQueries(unittest.TestCase):
    def test_holmes_is_asked_what_prometheus_later_verifies(self):
        script = scan_command()[2]
        ask = re.search(r"ask='(.*?)'\n", script, re.S).group(1)
        asked = [line.strip() for line in ask.splitlines() if line.strip().startswith(("kube", "increase", "1 - ", "certmanager"))]
        verified = re.findall(r"^\s*q_\w+='(.*)'$", script, re.M)
        self.assertEqual(len(asked), 4)
        self.assertEqual(len(verified), 4)

        def bare(query: str) -> str:
            return re.sub(r"[()\s]", "", query)

        for query, check in zip(asked, verified):
            self.assertIn(bare(query), bare(check))


if __name__ == "__main__":
    unittest.main()
