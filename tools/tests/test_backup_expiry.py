"""Runs both backup CronJobs' upload scripts against a stub rclone backed by a
directory: expiry must drop old dumps and never the last good ones."""

import os
import pathlib
import subprocess
import tempfile
import time
import unittest

import yaml

SERVICES = pathlib.Path(__file__).resolve().parents[2] / "tenants/platform/services"
JOBS = {
    "prd": ("postgres-backup", "gdrive:postgres-backups"),
    "litellm": ("litellm-db-backup", "gdrive:postgres-backups/litellm"),
}
HOUR = 3600

# Only the flags the scripts use. Anything else fails, so a new call has to be
# modelled here before it can pass.
RCLONE = """\
#!/usr/bin/env python3
import fnmatch, os, pathlib, shutil, sys

root = pathlib.Path(os.environ["STUB_REMOTE"])
cmd, args = sys.argv[1], sys.argv[2:]
paths, flags = [], {}
while args:
    a = args.pop(0)
    if a in ("--files-only", "--json"):
        flags[a] = True
    elif a in ("--max-depth", "--include", "--format", "--separator"):
        flags[a] = args.pop(0)
    elif a.startswith("--drive-use-trash="):
        flags["trash"] = a.split("=")[1]
    elif a.startswith("-"):
        sys.exit(f"stub: unknown flag {a}")
    else:
        paths.append(a)
local = lambda p: root / p.removeprefix("gdrive:")

if cmd == "copy":
    for f in pathlib.Path(paths[0]).iterdir():
        shutil.copy2(f, local(paths[1]) / f.name)
elif cmd == "lsf":
    if flags.get("--format") == "sp" and os.environ.get("STUB_FAIL") == "listing":
        sys.exit(1)
    assert flags["--files-only"] and flags["--max-depth"] == "1"
    for f in local(paths[0]).iterdir():
        if not f.is_file() or not fnmatch.fnmatch(f.name, flags["--include"]):
            continue
        if flags.get("--format") == "sp" and f.name in os.environ["STUB_UNLISTED"].split():
            continue
        col = {"s": str(f.stat().st_size), "p": f.name}
        print(flags.get("--separator", ";").join(col[c] for c in flags.get("--format", "p")))
elif cmd == "deletefile":
    assert flags["trash"] == "false"
    if os.environ.get("STUB_FAIL") == local(paths[0]).name:
        sys.exit(1)
    local(paths[0]).unlink()
elif cmd == "about":
    print("{}")
else:
    sys.exit(f"stub: unknown command {cmd}")
"""


def containers(service: str) -> dict:
    spec = yaml.safe_load((SERVICES / service / "postInstall/cronjob.yaml").read_text())
    spec = spec["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return {c["name"]: c for c in spec["initContainers"] + spec["containers"]}


def env_of(container: dict) -> dict:
    return {e["name"]: e["value"] for e in container["env"] if "value" in e}


class BackupExpiryTest(unittest.TestCase):
    def expire(self, prefix, existing, fail="", new_size=None, unlisted=(), copies=0, new_hours=0):
        """existing is {hours old: size}, None for a good dump; unlisted names
        the hours Drive leaves out of its listing. Returns (hours still there,
        output)."""
        service, remote = JOBS[prefix]
        upload = containers(service)["upload"]
        floor = int(env_of(upload)["MIN_BYTES"])
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name in ("bin", "backup", "result", "rclone-config", "tmp", "remote/postgres-backups/litellm"):
                (root / name).mkdir(parents=True)
            (root / "bin/rclone").write_text(RCLONE)
            (root / "bin/rclone").chmod(0o755)
            (root / "rclone-config/rclone.conf").write_text("[gdrive]\n")

            def dump(directory, name_prefix, hours, size):
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - hours * HOUR - 5))
                path = directory / f"{name_prefix}-{stamp}.sql.gz"
                with path.open("wb") as f:
                    f.truncate(size)
                os.utime(path, (now - hours * HOUR,) * 2)
                return path

            folder = root / "remote" / remote.removeprefix("gdrive:")
            paths = {h: dump(folder, prefix, h, floor if s is None else s) for h, s in existing.items()}
            # Files neither job owns: the other job's old dump and a stray file.
            other = "litellm" if prefix == "prd" else "prd"
            other_folder = root / "remote" / JOBS[other][1].removeprefix("gdrive:")
            strangers = [dump(other_folder, other, 1000, 1), folder / "notes.txt"]
            strangers[1].write_text("keep")
            os.utime(strangers[1], (0, 0))
            for n in range(copies):
                strangers.append(folder / f"{prefix}-manual-{n}.sql.gz")
                with strangers[-1].open("wb") as f:
                    f.truncate(floor)
            new = dump(root / "backup", prefix, new_hours, floor if new_size is None else new_size)

            env = dict(
                os.environ,
                **env_of(upload),
                PATH=f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                STUB_REMOTE=str(root / "remote"),
                STUB_FAIL=paths[fail].name if fail in paths else fail,
                STUB_UNLISTED=" ".join(new.name if h == new_hours else paths[h].name for h in unlisted),
            )
            env["RCLONE_CONFIG"] = str(root / "tmp/rclone.conf")
            script = upload["command"][-1]
            for path in ("/rclone-config", "/backup", "/result"):
                script = script.replace(f" {path}", f" {root}{path}")
            done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            output = done.stdout + done.stderr
            self.assertEqual(done.returncode, 0, output)
            self.assertTrue((folder / new.name).exists(), "this run's own dump is gone")
            self.assertTrue((root / "result/verified").exists())
            for path in strangers:
                self.assertTrue(path.exists(), f"{path.name} is not this job's to delete")
            return sorted(h for h, p in paths.items() if p.exists()), output

    def test_steady_running_keeps_three_days(self):
        for prefix in JOBS:
            kept, output = self.expire(prefix, {h: None for h in range(6, 174, 6)})
            self.assertEqual(kept, list(range(6, 72, 6)))
            self.assertNotIn("WARN", output)

    def test_nothing_old_is_not_a_failure(self):
        for prefix in JOBS:
            kept, output = self.expire(prefix, {6: None, 12: None})
            self.assertEqual(kept, [6, 12])
            self.assertNotIn("WARN", output)

    def test_first_run_after_an_outage_keeps_the_newest_good_dumps(self):
        for prefix in JOBS:
            kept, _ = self.expire(prefix, {h: None for h in range(240, 300, 6)})
            self.assertEqual(kept, [240, 246, 252])

    def test_undersized_dumps_do_not_displace_good_ones(self):
        for prefix in JOBS:
            tiny = {h: 10 for h in range(6, 120, 6)}
            kept, _ = self.expire(prefix, tiny | {h: None for h in range(120, 180, 6)}, new_size=10)
            self.assertEqual(kept, list(range(6, 72, 6)) + [120, 126, 132, 138])

    def test_no_good_dump_deletes_nothing(self):
        for prefix in JOBS:
            kept, output = self.expire(prefix, {100: 10, 200: 10}, new_size=10)
            self.assertEqual(kept, [100, 200])
            self.assertIn("WARN: backup expiry failed", output)

    def test_failed_listing_deletes_nothing(self):
        for prefix in JOBS:
            existing = {h: None for h in range(6, 174, 6)}
            kept, output = self.expire(prefix, existing, fail="listing")
            self.assertEqual(kept, list(existing))
            self.assertIn("WARN: backup expiry failed", output)

    def test_listing_without_this_runs_dump_deletes_nothing(self):
        for prefix in JOBS:
            existing = {h: None for h in range(6, 174, 6)}
            kept, output = self.expire(prefix, existing, unlisted=[0])
            self.assertEqual(kept, list(existing))
            self.assertIn("WARN: backup expiry failed", output)

    def test_dumps_missing_from_the_listing_are_never_deleted(self):
        for prefix in JOBS:
            kept, _ = self.expire(prefix, {h: None for h in range(240, 300, 6)}, unlisted=[240, 246, 252])
            self.assertEqual(kept, [240, 246, 252, 258, 264, 270])

    def test_hand_made_copies_are_left_alone_and_take_no_slot(self):
        for prefix in JOBS:
            kept, _ = self.expire(prefix, {h: None for h in range(240, 300, 6)}, copies=4)
            self.assertEqual(kept, [240, 246, 252])

    def test_this_runs_dump_survives_whatever_its_stamp(self):
        for prefix in JOBS:
            # Older than the cutoff and than four good dumps, so only its being
            # this run's own keeps it. Then the same, too small to be counted.
            for size in (None, 10):
                existing = {h: None for h in range(6, 174, 6)}
                kept, output = self.expire(prefix, existing, new_hours=500, new_size=size)
                self.assertEqual(kept, list(range(6, 72, 6)))
                self.assertNotIn("WARN", output)

    def test_future_dumps_take_no_slot_and_are_not_deleted(self):
        for prefix in JOBS:
            ahead = [-400, -300, -200, -2]
            kept, output = self.expire(prefix, {h: None for h in ahead + list(range(240, 300, 6))})
            self.assertEqual(kept, ahead + [240, 246, 252])
            self.assertEqual(output.count("is stamped in the future"), len(ahead))

    def test_only_future_good_dumps_deletes_nothing(self):
        for prefix in JOBS:
            existing = {-200: None, -100: None, 100: 10, 200: 10}
            kept, output = self.expire(prefix, existing, new_size=10)
            self.assertEqual(kept, list(existing))
            self.assertIn("WARN: backup expiry failed", output)

    def test_one_failed_delete_does_not_stop_the_rest(self):
        for prefix in JOBS:
            kept, output = self.expire(prefix, {h: None for h in range(6, 174, 6)}, fail=90)
            self.assertEqual(kept, list(range(6, 72, 6)) + [90])
            self.assertIn("WARN: backup expiry failed", output)

    def test_size_floor_matches_the_publish_step(self):
        for service, _ in JOBS.values():
            with self.subTest(service):
                steps = containers(service)
                self.assertEqual(
                    env_of(steps["upload"])["MIN_BYTES"], env_of(steps["publish"])["MIN_BYTES"]
                )


if __name__ == "__main__":
    unittest.main()
