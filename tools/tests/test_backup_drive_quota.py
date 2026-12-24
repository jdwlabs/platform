"""Runs the postgres-backup CronJob's upload and publish scripts against stub
rclone and kubectl binaries: reading the Drive quota must never change whether
the backup succeeds, and must publish nothing rather than something wrong."""

import os
import pathlib
import re
import subprocess
import tempfile
import time
import unittest

import yaml

CRONJOB = (
    pathlib.Path(__file__).resolve().parents[2]
    / "tenants/platform/services/postgres-backup/postInstall/cronjob.yaml"
)

RCLONE = """\
#!/bin/sh
case "$1" in
  copy) exit 0 ;;
  lsf) stat -c %s "$STUB_DUMP" ;;
  delete) exit 0 ;;
  about)
    echo "token=SECRET-TOKEN" >&2
    if [ -n "$STUB_ABOUT_HANG" ]; then trap '' TERM; sleep 10; fi
    printf '%s' "$STUB_ABOUT"
    exit "$STUB_ABOUT_EXIT" ;;
  *) exit 64 ;;
esac
"""

KUBECTL = """\
#!/bin/sh
case "$1" in
  create)
    for a in "$@"; do
      case "$a" in --from-file=metrics.txt=*) cp "${a#--from-file=metrics.txt=}" "$STUB_PUBLISHED" ;; esac
    done ;;
  apply) cat >/dev/null ;;
esac
"""

QUOTA = '{"total":16106127360,"used":13000000000,"free":3106127360}'


def scripts() -> tuple[str, str]:
    spec = yaml.safe_load(CRONJOB.read_text())["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    by_name = {c["name"]: c for c in spec["initContainers"] + spec["containers"]}
    return by_name["upload"]["command"][-1], by_name["publish"]["command"][-1]


class DriveQuotaTest(unittest.TestCase):
    def run_job(self, about: str, about_exit: int = 0, hang: bool = False):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name in ("bin", "backup", "result", "rclone-config", "tmp"):
                (root / name).mkdir()
            for name, body in (("rclone", RCLONE), ("kubectl", KUBECTL)):
                (root / "bin" / name).write_text(body)
                (root / "bin" / name).chmod(0o755)
            dump = root / "backup/prd-20000101T000000Z.sql.gz"
            dump.write_bytes(b"dump")
            (root / "rclone-config/rclone.conf").write_text("[gdrive]\n")

            env = dict(
                os.environ,
                PATH=f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                RCLONE_CONFIG=str(root / "tmp/rclone.conf"),
                STUB_DUMP=str(dump),
                STUB_ABOUT=about,
                STUB_ABOUT_EXIT=str(about_exit),
                STUB_ABOUT_HANG="1" if hang else "",
                STUB_PUBLISHED=str(root / "published.txt"),
                BACKUP_JOB="postgres-backup",
                METRICS_CM="postgres-backup-metrics",
                MAX_AGE_SECONDS="28800",
                MIN_BYTES="1",
            )
            output = ""
            # bash for both: the upload image's sh has pipefail, the runner's
            # dash may not.
            for script in scripts():
                for path in ("/rclone-config", "/backup", "/result"):
                    script = script.replace(path, f"{root}{path}")
                # Shortened so a hung read is exercised in seconds.
                script = re.sub(r"timeout (-k )?\d+( \d+)?", lambda m: f"timeout {m[1]}1 1" if m[1] else "timeout 1", script)
                script = script.replace("/tmp/metrics.txt", f"{root}/tmp/metrics.txt")
                done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                output += done.stdout + done.stderr
                self.assertEqual(done.returncode, 0, output)
            return (root / "published.txt").read_text(), output

    def assert_backup_published(self, metrics: str) -> None:
        self.assertIn('backup_last_artifact_bytes{backup_job="postgres-backup",artifact="dump"} 4', metrics)

    def test_quota_is_published(self):
        metrics, output = self.run_job(QUOTA)
        self.assert_backup_published(metrics)
        self.assertIn('backup_drive_free_bytes{backup_job="postgres-backup"} 3106127360', metrics)
        self.assertIn('backup_drive_total_bytes{backup_job="postgres-backup"} 16106127360', metrics)
        self.assertRegex(metrics, r'backup_drive_quota_read_timestamp_seconds\{backup_job="postgres-backup"\} \d+')
        self.assertNotIn("SECRET-TOKEN", output)

    def test_over_quota_reports_negative_free(self):
        metrics, _ = self.run_job('{"total":100,"used":150,"free":-50}')
        self.assertIn('backup_drive_free_bytes{backup_job="postgres-backup"} -50', metrics)

    def test_unusable_about_leaves_the_backup_successful(self):
        cases = {
            "command fails": (QUOTA, 1),
            "command missing": ("", 127),
            "no quota reported": ('{"used":13000000000}', 0),
            "not json": ("<html>error</html>", 0),
            "empty": ("", 0),
            "non-numeric": ('{"total":"lots","free":"some"}', 0),
        }
        for name, (about, code) in cases.items():
            with self.subTest(name):
                metrics, output = self.run_job(about, code)
                self.assert_backup_published(metrics)
                self.assertNotIn("backup_drive_", metrics)
                self.assertNotIn("SECRET-TOKEN", output)

    def test_hung_about_that_ignores_term_is_killed(self):
        started = time.monotonic()
        metrics, output = self.run_job(QUOTA, hang=True)
        self.assertLess(time.monotonic() - started, 8, "the stub was waited out, not killed")
        self.assert_backup_published(metrics)
        self.assertNotIn("backup_drive_", metrics)
        self.assertIn("could not read the Drive quota", output)


if __name__ == "__main__":
    unittest.main()
