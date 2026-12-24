#!/usr/bin/env python3
"""Unit tests for tools/check-alerting-heartbeat.py.

Each test pins one way dead alerting could read as alive, or a short gap could
read as dead. Run with:

    python3 -m unittest discover -s tools/tests -t tools/tests
"""

import contextlib
import importlib.util
import io
import json
import unittest
import unittest.mock
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parent.parent / "check-alerting-heartbeat.py"
_spec = importlib.util.spec_from_file_location("check_alerting_heartbeat", MODULE_PATH)
hb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hb)

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
AUTH = ("user", "secret-value")


def alert(name="Watchdog", ends="2026-12-24T12:03:00.000Z"):
    return {"labels": {"alertname": name}, "endsAt": ends, "updatedAt": "2026-12-24T11:59:00.000Z"}


def answers(body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()

    def opener(request, timeout):
        opener.request = request
        return contextlib.closing(io.BytesIO(raw))

    return opener


def fails(exc):
    def opener(request, timeout):
        raise exc

    return opener


def http_error(code):
    return urllib.error.HTTPError("https://am.example", code, "err", {}, io.BytesIO(b""))


class CheckTest(unittest.TestCase):
    def run_check(self, opener):
        return hb.check("https://am.example/", AUTH, opener=opener, now=lambda: NOW)

    def test_live_watchdog_passes(self):
        opener = answers([alert()])
        self.assertIn("live", self.run_check(opener))
        self.assertTrue(opener.request.full_url.startswith("https://am.example/api/v2/alerts?"))
        self.assertIn("alertname%3D%22Watchdog%22", opener.request.full_url)
        self.assertTrue(opener.request.get_header("Authorization").startswith("Basic "))

    def test_no_live_watchdog_fails(self):
        cases = {
            "prometheus stopped sending": [],
            "expired": [alert(ends="2026-12-24T11:59:59Z")],
            "filter ignored by the server": [alert(name="SomethingElse")],
            "no expiry": [{"labels": {"alertname": "Watchdog"}}],
        }
        for name, body in cases.items():
            with self.subTest(name), self.assertRaisesRegex(hb.HeartbeatError, "Prometheus"):
                self.run_check(answers(body))

    def test_a_login_page_or_error_object_is_not_a_heartbeat(self):
        for body in (b"<html>sign in</html>", {"status": "ok"}):
            with self.subTest(body=body), self.assertRaisesRegex(hb.HeartbeatError, "is not"):
                self.run_check(answers(body))

    def test_failures_say_what_failed(self):
        cases = [
            (http_error(401), "refused this check's login"),
            (http_error(503), "HTTP 503"),
            (urllib.error.URLError("no route to host"), "no route to host"),
            (TimeoutError(), "TimeoutError"),
        ]
        for exc, expected in cases:
            with self.subTest(expected), self.assertRaisesRegex(hb.HeartbeatError, expected):
                self.run_check(fails(exc))


class RetryTest(unittest.TestCase):
    def attempt(self, results, attempts):
        sleeps, queue = [], iter(results)

        def run():
            result = next(queue)
            if isinstance(result, Exception):
                raise result
            return result

        with contextlib.redirect_stderr(io.StringIO()):
            try:
                return hb.check_with_retries(attempts, 60, run, sleeps.append), sleeps
            except hb.HeartbeatError as exc:
                return exc, sleeps

    def test_a_rollout_gap_is_not_reported(self):
        down = hb.HeartbeatError("down")
        self.assertEqual(self.attempt([down, down, "live"], 5), ("live", [60, 60]))

    def test_a_lasting_outage_is_reported_without_a_trailing_wait(self):
        result, sleeps = self.attempt([hb.HeartbeatError(str(n)) for n in range(3)], 3)
        self.assertEqual((str(result), sleeps), ("2", [60, 60]))


class MainTest(unittest.TestCase):
    def main(self, env, check=None):
        out = io.StringIO()
        with unittest.mock.patch.dict(hb.os.environ, env, clear=True), \
                unittest.mock.patch.object(hb, "check", check or unittest.mock.Mock(return_value="fine")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            return hb.main(["--attempts", "1"]), out.getvalue()

    def test_missing_login_is_a_failure_not_a_skip(self):
        for env in ({}, {"ALERTMANAGER_USER": "u", "ALERTMANAGER_PASSWORD": ""}):
            with self.subTest(env=env):
                code, out = self.main(env)
                self.assertEqual(code, 1)
                self.assertIn("no Alertmanager login", out)

    def test_verdict_sets_the_exit_code(self):
        env = {"ALERTMANAGER_USER": "u", "ALERTMANAGER_PASSWORD": "p"}
        self.assertEqual(self.main(env), (0, "fine\n"))
        down = unittest.mock.Mock(side_effect=hb.HeartbeatError("it is down"))
        self.assertEqual(self.main(env, down), (1, "it is down\n"))


if __name__ == "__main__":
    unittest.main()
