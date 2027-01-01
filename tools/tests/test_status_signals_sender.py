#!/usr/bin/env python3
"""Run the status-signals CronJob's script against a fake Prometheus and a fake
ping service.

The script lives inside a manifest, so nothing else executes it before it is
deployed. sh, curl and jq are real; one local server plays both ends and records
every request exactly as it arrived.
"""
import json
import os
import re
import subprocess
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "tenants/platform/services/status-signals/postInstall"
RULES = ROOT / "tenants/platform/services/kube-prometheus-stack/postInstall/rules-status-signals.yaml"

SLUGS = ["world-data", "backups", "crew-lab", "databases", "platform"]
KEY = "test-ping-key"


def metric(slug: str) -> str:
    return f"status:{slug.replace('-', '_')}:ok"


def container() -> dict:
    cronjob = yaml.safe_load((SERVICE / "cronjob.yaml").read_text())
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]


def vector(value: str) -> str:
    result = [{"metric": {}, "value": [time.time(), value]}]
    return json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}})


def good() -> tuple:
    return 200, vector(str(time.time() - 30))


NO_DATA = (200, '{"status":"success","data":{"resultType":"vector","result":[]}}')


class Fake(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.answers = {metric(s): good() for s in SLUGS}
        self.ping_status = {}
        self.ping_headers = {}
        self.pings = []
        self.queries = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/api/v1/query":
            query = urllib.parse.parse_qs(url.query)["query"][0]
            self.server.queries.append(query)
            name = re.search(r"status:\w+:ok", query).group(0)
            status, body = self.server.answers[name]
        else:
            self.server.pings.append(
                {"line": self.requestline, "headers": dict(self.headers), "path": self.path}
            )
            status, body = self.server.ping_status.get(url.path.rsplit("/", 1)[-1], 200), "OK"
        self.send_response(status)
        if url.path != "/api/v1/query":
            for name, value in self.server.ping_headers.items():
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        self.server.pings.append({"line": self.requestline, "headers": dict(self.headers), "path": self.path})
        self.send_response(405)
        self.end_headers()

    def log_message(self, *args):
        pass


class SenderTest(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        self.base = f"http://127.0.0.1:{self.fake.server_address[1]}"

    def run_sender(self, key: str = KEY, prometheus: str = "") -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ["PATH"],
            "PROMETHEUS_URL": prometheus or self.base,
            "PING_BASE": self.base + "/ping",
            "PING_KEY": key,
            "NO_PROXY": "127.0.0.1",
        }
        return subprocess.run(
            container()["command"], env=env, capture_output=True, text=True, timeout=120
        )

    def pinged(self) -> list:
        return [p["path"].rsplit("/", 1)[-1] for p in self.fake.pings]

    def test_all_good_sends_one_empty_request_per_check(self):
        run = self.run_sender()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.pinged(), SLUGS)
        host = "127.0.0.1:%d" % self.fake.server_address[1]
        for slug, ping in zip(SLUGS, self.fake.pings):
            self.assertEqual(ping["line"], f"GET /ping/{KEY}/{slug} HTTP/1.1")
            # No body, no query string and no header beyond the address itself.
            self.assertEqual(ping["headers"], {"Host": host})
        self.assertNotIn(KEY, run.stdout + run.stderr)

    def test_the_query_asks_for_the_time_of_a_good_sample(self):
        self.run_sender()
        self.assertEqual(
            self.fake.queries,
            [f"timestamp({metric(s)}) * ({metric(s)} == bool 1)" for s in SLUGS],
        )

    def assert_only_crew_lab_is_silent(self, answer: tuple, word: str, code: int):
        self.fake.answers[metric("crew-lab")] = answer
        run = self.run_sender()
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        self.assertEqual(self.pinged(), [s for s in SLUGS if s != "crew-lab"])
        self.assertIn(f"crew-lab: {word}", run.stdout)

    def test_bad_verdict_sends_nothing(self):
        self.assert_only_crew_lab_is_silent((200, vector("0")), "bad", 0)

    def test_missing_verdict_sends_nothing(self):
        self.assert_only_crew_lab_is_silent(NO_DATA, "no data", 0)

    def test_stale_sample_sends_nothing(self):
        self.assert_only_crew_lab_is_silent((200, vector(str(time.time() - 600))), "stale", 0)

    def test_sample_from_the_future_sends_nothing(self):
        self.assert_only_crew_lab_is_silent((200, vector(str(time.time() + 600))), "stale", 0)

    def test_nonsense_value_sends_nothing(self):
        self.assert_only_crew_lab_is_silent((200, vector("NaN")), "bad", 0)

    def test_two_series_send_nothing(self):
        two = json.loads(good()[1])
        two["data"]["result"] *= 2
        self.assert_only_crew_lab_is_silent((200, json.dumps(two)), "no data", 0)

    def test_query_error_sends_nothing_and_fails_the_run(self):
        self.assert_only_crew_lab_is_silent((500, "boom"), "query failed", 1)

    def test_error_body_sends_nothing_and_fails_the_run(self):
        self.assert_only_crew_lab_is_silent((200, '{"status":"error"}'), "error", 1)

    def test_unparsable_body_sends_nothing_and_fails_the_run(self):
        self.assert_only_crew_lab_is_silent((200, "<html>"), "error", 1)

    def test_empty_body_sends_nothing_and_fails_the_run(self):
        self.assert_only_crew_lab_is_silent((200, ""), "error", 1)

    def test_unreachable_prometheus_sends_nothing(self):
        run = self.run_sender(prometheus="http://127.0.0.1:1")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(self.fake.pings, [])

    def test_a_refused_ping_fails_the_run_and_the_others_still_go(self):
        self.fake.ping_status["backups"] = 404
        run = self.run_sender()
        self.assertEqual(run.returncode, 1)
        self.assertEqual(self.pinged(), SLUGS)
        self.assertNotIn(KEY, run.stdout + run.stderr)

    def test_a_long_wait_asked_for_by_the_service_does_not_hold_up_the_others(self):
        self.fake.ping_status["world-data"] = 429
        self.fake.ping_headers["Retry-After"] = "600"
        started = time.monotonic()
        run = self.run_sender()
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(run.returncode, 1)
        self.assertIn("world-data: good, but the ping failed", run.stdout)
        self.assertEqual(self.pinged()[-4:], SLUGS[1:])

    def test_a_redirect_is_neither_followed_nor_counted_as_sent(self):
        self.fake.ping_status["backups"] = 301
        self.fake.ping_headers["Location"] = self.base + "/elsewhere"
        run = self.run_sender()
        self.assertEqual(run.returncode, 1)
        self.assertIn("backups: good, but the ping failed", run.stdout)
        self.assertEqual(self.pinged(), SLUGS)

    def test_without_a_key_nothing_is_sent(self):
        run = self.run_sender(key="")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(self.fake.pings, [])


class ManifestTest(unittest.TestCase):
    def test_every_check_has_a_recorded_verdict(self):
        groups = yaml.safe_load(RULES.read_text())["spec"]["groups"]
        recorded = {r["record"] for g in groups for r in g["rules"] if "record" in r}
        self.assertEqual(recorded, {metric(s) for s in SLUGS})

    def test_nothing_needs_the_key_until_switched_on(self):
        cronjob = yaml.safe_load((SERVICE / "cronjob.yaml").read_text())
        applied = [yaml.safe_load(p.read_text())["kind"] for p in SERVICE.glob("*.yaml")]
        # The two halves of switching on have to land together.
        self.assertEqual(cronjob["spec"]["suspend"], "ExternalSecret" not in applied)

    def test_the_held_external_secret_feeds_the_variable_the_script_reads(self):
        held = [p for p in SERVICE.glob("externalsecret.yaml*")]
        self.assertEqual(len(held), 1)
        secret = yaml.safe_load(held[0].read_text())
        ref = next(e for e in container()["env"] if e["name"] == "PING_KEY")["valueFrom"]["secretKeyRef"]
        self.assertEqual(secret["spec"]["target"]["name"], ref["name"])
        entry = secret["spec"]["data"][0]
        self.assertEqual(entry["secretKey"], ref["key"])
        self.assertEqual(
            (entry["remoteRef"]["key"], entry["remoteRef"]["property"]),
            ("status-signals", "healthchecks_ping_key"),
        )


if __name__ == "__main__":
    unittest.main()
