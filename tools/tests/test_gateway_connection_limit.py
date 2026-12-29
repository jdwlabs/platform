"""The public gateway's limit on connections that outlive a reload.

Removing the policy, or retargeting it, breaks nothing visibly: the gateway
simply goes back to holding old connections without limit.
"""

import pathlib
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
POLICY = ROOT / (
    "tenants/platform/services/nginx-gateway-fabric/postInstall/"
    "snippetspolicy-connection-limit.yaml"
)


class GatewayConnectionLimit(unittest.TestCase):
    def setUp(self):
        self.spec = yaml.safe_load(POLICY.read_text(encoding="utf-8"))["spec"]

    def test_targets_the_public_gateway(self):
        self.assertEqual(
            [(t["kind"], t["name"]) for t in self.spec["targetRefs"]],
            [("Gateway", "platform-gateway")],
        )

    def test_limit_matches_the_runbook(self):
        self.assertEqual(
            self.spec["snippets"],
            [{"context": "main", "value": "worker_shutdown_timeout 5m;"}],
        )
        runbook = (ROOT / "docs/OPERATIONS.md").read_text(encoding="utf-8")
        self.assertIn("at most 5 more minutes", runbook)


if __name__ == "__main__":
    unittest.main()
