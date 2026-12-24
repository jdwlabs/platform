"""Tests for the kubeconform wrapper, against a stand-in kubeconform."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "kubeconform-retry.sh"

# Fails with the message in $FAKE_MESSAGE for the first $FAKE_FAILURES runs. Like
# the real one, it refuses a cache folder that does not exist.
FAKE = """#!/usr/bin/env bash
[ -d "$2" ] || { echo "failed opening cache folder"; exit 1; }
cat >> "$FAKE_DIR/stdin"
echo run >> "$FAKE_DIR/runs"
if [ "$(wc -l < "$FAKE_DIR/runs")" -le "$FAKE_FAILURES" ]; then
  echo "$FAKE_MESSAGE"
  exit 1
fi
"""


class KubeconformRetryTests(unittest.TestCase):
    def run_script(self, failures, message, args=(), stdin=""):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        fake = self.dir / "kubeconform"
        fake.write_text(FAKE)
        fake.chmod(0o755)
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{self.dir}:{os.environ['PATH']}",
                "KUBECONFORM_CACHE": str(self.dir / "new" / "cache"),
                "KUBECONFORM_RETRY_DELAYS": "0 0",
                "FAKE_DIR": str(self.dir),
                "FAKE_FAILURES": str(failures),
                "FAKE_MESSAGE": message,
            },
        )

    def runs(self):
        return len((self.dir / "runs").read_text().splitlines())

    def test_failed_download_is_retried_with_the_same_input(self):
        result = self.run_script(2, "failed downloading schema at x", ["--stdin"], "manifest\n")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.dir / "stdin").read_text(), "manifest\n" * 3)

    def test_invalid_manifest_fails_at_once(self):
        result = self.run_script(9, "Invalid: 1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.runs(), 1)

    def test_long_outage_still_fails(self):
        result = self.run_script(9, "failed downloading schema at x")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.runs(), 3)
        self.assertIn("upstream outage", result.stdout)


if __name__ == "__main__":
    unittest.main()
