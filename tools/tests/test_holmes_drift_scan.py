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


def job_outcome(exit_code: int) -> str:
    """What the Job controller does with a scan pod that ended with exit_code."""
    if exit_code == 0:
        return "complete"
    job = yaml.safe_load(MANIFEST.read_text())["spec"]["jobTemplate"]["spec"]
    for rule in job["podFailurePolicy"]["rules"]:
        listed = exit_code in rule["onExitCodes"]["values"]
        if listed == (rule["onExitCodes"]["operator"] == "In"):
            return rule["action"]
    return "retry" if job["backoffLimit"] > 0 else "FailJob"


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


class DriftScanRetry(unittest.TestCase):
    def test_only_an_unreached_holmes_is_retried(self):
        # curl: 6 name lookup, 7 connect, 28 timeout, 52 empty reply, 56 reset
        for curl_exit, outcome in ((6, "retry"), (7, "retry"), (28, "FailJob"), (52, "FailJob"), (56, "FailJob")):
            with self.subTest(curl_exit=curl_exit):
                result = run_scan("000", "", curl_exit=curl_exit)
                self.assertEqual(job_outcome(result.returncode), outcome)

    def test_a_bad_answer_is_not_retried(self):
        for status, body in (("500", "{}"), ("401", "{}"), ("200", "{}"), ("200", "not json")):
            with self.subTest(status=status, body=body):
                result = run_scan(status, body)
                self.assertEqual(job_outcome(result.returncode), "FailJob")

    def test_an_undelivered_finding_is_not_retried(self):
        for relay_exit in (6, 7, 22, 28):
            with self.subTest(relay_exit=relay_exit):
                result = run_escalation("restarts", series("one"), relay_exit=relay_exit)[0]
                self.assertEqual(job_outcome(result.returncode), "FailJob")
                self.assertIn(f"curl exit {relay_exit}", result.stdout)

    def test_the_policy_is_one_kubernetes_accepts(self):
        job = yaml.safe_load(MANIFEST.read_text())["spec"]["jobTemplate"]["spec"]
        pod = job["template"]["spec"]
        self.assertEqual(pod["restartPolicy"], "Never")
        containers = {c["name"] for c in pod["containers"]}
        for rule in job["podFailurePolicy"]["rules"]:
            self.assertIn(rule["onExitCodes"]["containerName"], containers)


# Answers as Holmes, Prometheus and the relay, told apart by the URL.
ESCALATION_STUB = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys

    args = sys.argv[1:]
    value = lambda flag: args[args.index(flag) + 1]
    url = next(a for a in args if a.startswith("http"))
    if url.endswith("/api/chat"):
        with open(value("-o"), "w") as out:
            json.dump({"analysis": os.environ["STUB_ANALYSIS"]}, out)
        print("200", end="")
    elif url.endswith("/api/v1/query"):
        query = value("--data-urlencode").removeprefix("query=")
        series = []
        if "restarts_total" in query:
            series = json.loads(os.environ["STUB_RESTARTING"])
        if query.startswith("count("):
            result = [{"value": [0, str(len(series))]}]
        elif os.environ.get("STUB_LISTING_DOWN"):
            sys.exit(22)
        else:
            result = [{"metric": m} for m in series]
        print(json.dumps({"status": "success", "data": {"result": result}}))
    else:
        if os.environ["STUB_RELAY_EXIT"] != "0":
            sys.exit(int(os.environ["STUB_RELAY_EXIT"]))
        with open(os.environ["STUB_RELAY_OUT"], "w") as out:
            out.write(value("-d"))
    """
)


def series(*pods: str) -> list:
    return [{"namespace": "apps", "pod": pod, "container": "main"} for pod in pods]


def run_escalation(
    wording: str,
    restarting: list,
    listing_down: bool = False,
    day: str = "20260102",
    relay_exit: int = 0,
) -> tuple:
    """Return the finished scan and the alert the relay received, if any."""
    shell, flags, script = scan_command()
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "curl"
        stub.write_text(ESCALATION_STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        clock = Path(tmp) / "date"
        clock.write_text(f"#!/bin/sh\necho {day}\n")
        clock.chmod(clock.stat().st_mode | stat.S_IXUSR)
        sent = Path(tmp) / "relay.json"
        env = {
            "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
            "STUB_ANALYSIS": f"VERDICT: ISSUE: restart-spike: {wording}",
            "STUB_RESTARTING": json.dumps(restarting),
            "STUB_RELAY_OUT": str(sent),
            "STUB_RELAY_EXIT": str(relay_exit),
            "RELAY_WEBHOOK_TOKEN": "unused",
        }
        if listing_down:
            env["STUB_LISTING_DOWN"] = "1"
        result = subprocess.run(
            [shell, flags, script.replace("/tmp/", f"{tmp}/")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        alert = json.loads(sent.read_text())["alerts"][0] if sent.exists() else None
        return result, alert


def escalate(*args, **kwargs) -> dict:
    result, alert = run_escalation(*args, **kwargs)
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return alert


class DriftScanIdentity(unittest.TestCase):
    """The relay treats an alert with the same fingerprint and start as a repeat."""

    def test_same_finding_keeps_its_identity_between_runs(self):
        first = escalate("pod one keeps restarting", series("one", "two"))
        later = escalate("two pods are crash looping", series("two", "one"))
        self.assertEqual(first["fingerprint"], later["fingerprint"])
        self.assertNotIn("startsAt", first)

    def test_same_finding_is_new_again_the_next_day(self):
        first = escalate("restarts", series("one"))
        later = escalate("restarts", series("one"), day="20260103")
        self.assertNotEqual(first["fingerprint"], later["fingerprint"])

    def test_long_finding_is_cut_but_still_identified_in_full(self):
        pods = [f"pod-{n:04}" for n in range(1500)]
        full = escalate("restarts", series(*pods))
        shorter = escalate("restarts", series(*pods[:-1]))
        description = full["annotations"]["description"]
        self.assertIn("... and 1450 more", description)
        self.assertLess(len(description), 5000)
        self.assertNotEqual(full["fingerprint"], shorter["fingerprint"])

    def test_changed_finding_gets_a_new_identity(self):
        before = escalate("restarts", series("one"))
        added = escalate("restarts", series("one", "two"))
        replaced = escalate("restarts", series("two"))
        fingerprints = {a["fingerprint"] for a in (before, added, replaced)}
        self.assertEqual(len(fingerprints), 3)
        self.assertIn("restart-spike apps two main", added["annotations"]["description"])

    def test_unreadable_finding_is_still_escalated(self):
        alert = escalate("restarts", series("one"), listing_down=True)
        readable = escalate("restarts", series("one"))
        self.assertNotEqual(alert["fingerprint"], readable["fingerprint"])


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
