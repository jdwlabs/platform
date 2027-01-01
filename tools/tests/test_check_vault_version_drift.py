import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "check-vault-version-drift.py"
spec = importlib.util.spec_from_file_location("check_vault_version_drift", SCRIPT)
drift = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drift)


def values(server="2.0.4", agent="2.0.4"):
    return {"server": {"image": {"tag": server}}, "injector": {"agentImage": {"tag": agent}}}


def cronjob(*tags):
    containers = [{"image": f"hashicorp/vault:{tag}@sha256:abc123"} for tag in tags]
    return {"spec": {"jobTemplate": {"spec": {"template": {"spec": {"containers": containers}}}}}}


class CheckTest(unittest.TestCase):
    def counts(self, vals, job):
        errors, warnings = drift.check(vals, job)
        return len(errors), len(warnings)

    def test_matching_versions_are_silent(self):
        self.assertEqual(self.counts(values(), cronjob("2.0.4")), (0, 0))

    def test_client_one_patch_behind_warns(self):
        self.assertEqual(self.counts(values(), cronjob("2.0.3")), (0, 1))

    def test_wider_drift_fails(self):
        for client in ("2.0.2", "2.0.5", "1.9.4", "3.0.4"):
            with self.subTest(client=client):
                self.assertEqual(self.counts(values(), cronjob(client)), (1, 0))

    def test_one_patch_apart_across_minor_versions_fails(self):
        self.assertEqual(self.counts(values("2.1.1", "2.1.1"), cronjob("2.0.0")), (1, 0))

    def test_one_stale_container_is_not_hidden(self):
        self.assertEqual(self.counts(values(), cronjob("2.0.4", "2.0.2")), (1, 0))

    def test_agent_differing_from_server_fails(self):
        self.assertEqual(self.counts(values(agent="2.0.3"), cronjob("2.0.4")), (1, 0))

    def test_unreadable_versions_raise(self):
        for job in (cronjob("latest"), cronjob()):
            with self.assertRaises(ValueError):
                drift.check(values(), job)

    def test_missing_files_fail(self):
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(drift.main(Path(root)), 1)


if __name__ == "__main__":
    unittest.main()
