#!/usr/bin/env python3
"""Unit tests for the runbook-link checker. The HTTP cases use a local fake
server; nothing here talks to the public web.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check  # noqa: E402


class FakeHandler(BaseHTTPRequestHandler):
    hits: dict[str, int] = {}

    def log_message(self, format, *args):  # noqa: A003
        return

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        FakeHandler.hits[path] = FakeHandler.hits.get(path, 0) + 1
        if path == "/ok":
            self._send(200, b"ok")
        elif path == "/gone":
            self._send(404, b"missing")
        elif path == "/retired":
            self._send(410, b"gone")
        elif path == "/slow":
            time.sleep(1.5)
            self._send(200, b"late")
        elif path == "/limit":
            self._send(429, b"slow down")
        elif path == "/boom":
            self._send(503, b"no")
        elif path == "/to-ok":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif path == "/to-http":
            self.send_response(302)
            self.send_header("Location", "http://example.com/ok")
            self.end_headers()
        elif path == "/to-other":
            self.send_response(302)
            self.send_header("Location", "https://example.com/ok")
            self.end_headers()
        else:
            self._send(404, b"missing")

    def _send(self, code: int, body: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError:
            return


class CheckerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FakeHandler.hits = {}
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        cls.policy = check.FetchPolicy(
            allowed_hosts=frozenset({"127.0.0.1"}),
            allow_http=True,
            allow_private=True,
            timeout=0.4,
            retries=2,
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeHandler.hits = {}

    def test_github_slug_matches_operations_headings(self):
        self.assertEqual(
            check.github_slug("5. Troubleshooting symptom → fix"),
            "5-troubleshooting-symptom--fix",
        )
        self.assertEqual(
            check.github_slug("Refused sign-ins in production (`JdwlabsSignInRefusalsHigh`)"),
            "refused-sign-ins-in-production-jdwlabssigninrefusalshigh",
        )

    def test_markdown_anchors_skip_fenced_hashes_and_number_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "doc.md"
            path.write_text(
                "# Real heading\n\n```\n# not a heading\n```\n\n# Real heading\n",
                encoding="utf-8",
            )
            anchors = check.markdown_anchors(path)
            self.assertIn("real-heading", anchors)
            self.assertIn("real-heading-1", anchors)
            self.assertNotIn("not-a-heading", anchors)

    def test_collects_prometheusrule_values_and_loki(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rule_dir = root / "tenants/platform/services/demo/postInstall"
            rule_dir.mkdir(parents=True)
            (rule_dir / "rules.yaml").write_text(
                "\n".join(
                    [
                        "apiVersion: monitoring.coreos.com/v1",
                        "kind: PrometheusRule",
                        "metadata:",
                        "  name: demo",
                        "spec:",
                        "  groups:",
                        "    - name: demo",
                        "      rules:",
                        "        - alert: DemoAlert",
                        "          expr: vector(1)",
                        "          annotations:",
                        "            runbook_url: https://example.invalid/demo",
                        "        - alert: DemoMissing",
                        "          expr: vector(1)",
                    ]
                ),
                encoding="utf-8",
            )
            values_dir = root / "tenants/platform/services/charted"
            values_dir.mkdir(parents=True)
            (values_dir / "values.yaml").write_text(
                "\n".join(
                    [
                        "prometheusRule:",
                        "  rules:",
                        "    - alert: ChartValueAlert",
                        "      expr: vector(1)",
                        "      annotations:",
                        "        runbook_url: https://example.invalid/chart",
                    ]
                ),
                encoding="utf-8",
            )
            loki_dir = root / "tenants/platform/services/loki/postInstall"
            loki_dir.mkdir(parents=True)
            (loki_dir / "rules.yaml").write_text(
                "\n".join(
                    [
                        "apiVersion: v1",
                        "kind: ConfigMap",
                        "metadata:",
                        "  name: loki-rules",
                        "data:",
                        "  rules.yaml: |",
                        "    groups:",
                        "      - name: loki",
                        "        rules:",
                        "          - alert: LokiAlert",
                        "            expr: vector(1)",
                        "            annotations:",
                        "              runbook_url: https://example.invalid/loki",
                    ]
                ),
                encoding="utf-8",
            )
            (root / "helm-charts").mkdir()
            alerts = check.collect_tree_alerts(root)
            names = {alert.name: alert.url for alert in alerts}
            self.assertEqual(names["DemoAlert"], "https://example.invalid/demo")
            self.assertIsNone(names["DemoMissing"])
            self.assertEqual(names["ChartValueAlert"], "https://example.invalid/chart")
            self.assertEqual(names["LokiAlert"], "https://example.invalid/loki")

    def test_own_doc_checks_file_and_heading_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            (docs / "OPERATIONS.md").write_text("# Backups\n", encoding="utf-8")
            good = "https://github.com/jdwlabs/platform/blob/main/docs/OPERATIONS.md#backups"
            bad = "https://github.com/jdwlabs/platform/blob/main/docs/OPERATIONS.md#no-such"
            missing = "https://github.com/jdwlabs/platform/blob/main/docs/MISSING.md#backups"
            self.assertIsNone(check.check_own_doc(root, good))
            self.assertIn("no heading anchor", check.check_own_doc(root, bad) or "")
            self.assertIn("not in the checked-out tree", check.check_own_doc(root, missing) or "")

    def test_fetch_ok_dead_undecided_and_redirects(self):
        ok = check.fetch_url(f"{self.base}/ok", self.policy)
        gone = check.fetch_url(f"{self.base}/gone", self.policy)
        retired = check.fetch_url(f"{self.base}/retired", self.policy)
        limited = check.fetch_url(f"{self.base}/limit", self.policy)
        boom = check.fetch_url(f"{self.base}/boom", self.policy)
        slow = check.fetch_url(f"{self.base}/slow", self.policy)
        redirected = check.fetch_url(f"{self.base}/to-ok", self.policy)
        http_hop = check.fetch_url(f"{self.base}/to-http", self.policy)
        other_host = check.fetch_url(f"{self.base}/to-other", self.policy)
        self.assertEqual(ok.status, "ok")
        self.assertEqual(gone.status, "dead")
        self.assertEqual(retired.status, "dead")
        self.assertEqual(limited.status, "undecided")
        self.assertEqual(boom.status, "undecided")
        self.assertEqual(slow.status, "undecided")
        self.assertEqual(redirected.status, "ok")
        self.assertEqual(http_hop.status, "refused")
        self.assertEqual(other_host.status, "refused")

    def test_opens_each_distinct_url_once(self):
        url = f"{self.base}/ok"
        results = check.fetch_distinct([url, url, url], self.policy)
        self.assertEqual(results[url].status, "ok")
        self.assertEqual(FakeHandler.hits.get("/ok"), 1)

    def test_evaluate_known_lists_and_new_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs/OPERATIONS.md").write_text("# Backups\n", encoding="utf-8")
            live = f"{self.base}/ok"
            dead = f"{self.base}/gone"
            own = "https://github.com/jdwlabs/platform/blob/main/docs/OPERATIONS.md#backups"
            alerts = [
                check.Alert("LiveRule", live, "t", "repo"),
                check.Alert("DeadListed", dead, "t", "repo"),
                check.Alert("OwnDoc", own, "t", "repo"),
                check.Alert("MissingListed", None, "t", "repo"),
            ]
            report = check.evaluate(
                alerts,
                root,
                [("DeadListed", dead)],
                ["MissingListed"],
                self.policy,
            )
            self.assertEqual(report.failures, [])

            alerts_new_dead = alerts + [check.Alert("DeadNew", dead, "t", "repo")]
            report = check.evaluate(
                alerts_new_dead,
                root,
                [("DeadListed", dead)],
                ["MissingListed"],
                self.policy,
            )
            self.assertTrue(any("DeadNew" in item for item in report.failures))

            report = check.evaluate(
                alerts,
                root,
                [("DeadListed", dead), ("LiveRule", live)],
                ["MissingListed"],
                self.policy,
            )
            self.assertTrue(any("opens again" in item for item in report.failures))

            report = check.evaluate(
                alerts,
                root,
                [("DeadListed", dead), ("GoneRule", dead)],
                ["MissingListed"],
                self.policy,
            )
            self.assertTrue(any("unused pair" in item for item in report.failures))

            bad_own = "https://github.com/jdwlabs/platform/blob/main/docs/OPERATIONS.md#no-such"
            report = check.evaluate(
                [check.Alert("OwnDoc", bad_own, "t", "repo")],
                root,
                [],
                [],
                self.policy,
            )
            self.assertTrue(any("no heading anchor" in item for item in report.failures))

            report = check.evaluate(
                [check.Alert("MissingNew", None, "t", "repo")],
                root,
                [],
                [],
                self.policy,
            )
            self.assertTrue(any("MissingNew" in item for item in report.failures))

            report = check.evaluate(
                [check.Alert("MissingListed", live, "t", "repo")],
                root,
                [],
                ["MissingListed"],
                self.policy,
            )
            self.assertTrue(any("known-missing.txt lists MissingListed" in item for item in report.failures))

    def test_undecided_does_not_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            url = f"{self.base}/limit"
            report = check.evaluate(
                [check.Alert("SlowSite", url, "t", "repo")],
                root,
                [],
                [],
                self.policy,
            )
            self.assertEqual(report.failures, [])
            self.assertTrue(report.warnings)


class OwnDocPathTest(unittest.TestCase):
    def test_a_link_cannot_leave_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "secret.md").write_text("# Secret\n", encoding="utf-8")
            url = f"https://github.com/{check.OWN_REPO}/blob/main/docs/../secret.md#secret"
            self.assertIn("outside docs/", check.check_own_doc(root, url) or "")


class TransientTest(unittest.TestCase):
    def test_only_not_found_and_gone_are_dead(self):
        for code in (404, 410):
            self.assertEqual(check.classify_code(code), "dead")
        for code in (401, 403, 408, 429, 500, 503):
            self.assertEqual(check.classify_code(code), "undecided")

    def test_a_failed_name_lookup_is_undecided(self):
        policy = check.FetchPolicy(allowed_hosts=frozenset({"gone.invalid"}), retries=0)
        with mock.patch.object(check.socket, "getaddrinfo", side_effect=check.socket.gaierror("no answer")):
            result = check.fetch_url("https://gone.invalid/page", policy)
        self.assertEqual(result.status, "undecided")


if __name__ == "__main__":
    unittest.main()
