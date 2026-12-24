"""Regression tests for transient HTTP download failures."""
import importlib.util
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("retry_http", TOOLS_DIR / "retry_http.py")
retry_http = importlib.util.module_from_spec(spec)
sys.modules["retry_http"] = retry_http
spec.loader.exec_module(retry_http)


class Server(ThreadingHTTPServer):
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.requests = 0
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests += 1
        status = self.server.statuses.pop(0) if self.server.statuses else 503
        body = b"ok" if status == 200 else b"upstream unavailable"
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class RetryHttpTests(unittest.TestCase):
    def setUp(self):
        self.server = None
        self.addCleanup(self.stop_server)

    def stop_server(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()

    def start_server(self, statuses):
        self.server = Server(statuses)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}/artifact"

    def test_retries_two_503_responses_then_succeeds(self):
        url = self.start_server([503, 503, 200])
        with patch.object(retry_http, "INITIAL_DELAY", 0.001):
            self.assertEqual(retry_http.fetch(url), b"ok")
        self.assertEqual(self.server.requests, 3)

    def test_404_fails_without_retry(self):
        url = self.start_server([404])
        with self.assertRaises(retry_http.urllib.error.HTTPError):
            retry_http.fetch(url)
        self.assertEqual(self.server.requests, 1)

    def test_permanent_503_fails_after_attempt_limit_as_outage(self):
        url = self.start_server([503] * retry_http.MAX_ATTEMPTS)
        with patch.object(retry_http, "INITIAL_DELAY", 0.001):
            with self.assertRaisesRegex(retry_http.DownloadOutage, "upstream outage"):
                retry_http.fetch(url)
        self.assertEqual(self.server.requests, retry_http.MAX_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
