#!/usr/bin/env python3
"""Tests for tools/tenant-dashboard-color.py.

    python3 -m unittest discover -s tools/tests -t tools/tests
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("tenant_dashboard_color", TOOLS_DIR / "tenant-dashboard-color.py")
color = importlib.util.module_from_spec(_spec)
sys.modules["tenant_dashboard_color"] = color
_spec.loader.exec_module(color)

RED, BLUE = "#dc2626", "#2563eb"
DASHBOARD = """{
  "title": "acme",
  "tags": ["a", "b"],
  "panels": [
    { "id": 4, "type": "row", "gridPos": { "h": 1, "w": 24, "x": 0, "y": 0 }, "collapsed": true,
      "panels": [{ "id": 9, "type": "stat", "gridPos": { "h": 4, "w": 6, "x": 0, "y": 1 } }] },
    { "id": 5, "type": "stat", "gridPos": { "x": 0, "y": 10, "w": 6, "h": 4 }, "options": { "y": 3 } }
  ]
}
"""


class TenantDashboardColor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        saved = color.REPO_ROOT
        self.addCleanup(setattr, color, "REPO_ROOT", saved)
        color.REPO_ROOT = self.root
        self.tenant("acme", f'brandColor: "{RED}"')
        self.path = self.dashboard("acme/overview.json", DASHBOARD)

    def tenant(self, name, body):
        path = self.root / "tenants" / name / "tenant.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"name: {name}\n{body}\n")

    def dashboard(self, name, text):
        path = self.root / "observability/dashboards" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_tool(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = color.main(list(args))
        return code, out.getvalue()

    def edit(self, change):
        dashboard = json.loads(self.path.read_text())
        change(dashboard)
        self.path.write_text(json.dumps(dashboard))

    def assert_problem(self, text):
        code, out = self.run_tool()
        self.assertEqual(code, 1, out)
        self.assertIn(text, out)

    def test_a_dashboard_without_a_strip_fails(self):
        self.assert_problem("overview.json: has no tenant color strip")

    def test_write_adds_the_strip_and_keeps_every_other_line(self):
        self.assertEqual(self.run_tool("--write")[0], 0)
        self.assertEqual(self.run_tool()[0], 0)
        text = self.path.read_text()
        panels = json.loads(text)["panels"]
        self.assertEqual(panels[0]["id"], 10)
        self.assertIn(RED, panels[0]["options"]["content"])
        self.assertEqual([p["gridPos"]["y"] for p in panels], [0, 1, 11])
        self.assertEqual(panels[1]["panels"][0]["gridPos"]["y"], 2)
        self.assertEqual(panels[2]["options"], {"y": 3})
        self.assertIn('  "tags": ["a", "b"],\n', text)

    def test_write_twice_changes_nothing(self):
        self.run_tool("--write")
        before = self.path.read_text()
        self.run_tool("--write")
        self.assertEqual(self.path.read_text(), before)

    def test_a_new_brand_color_fails_until_it_is_written(self):
        self.run_tool("--write")
        before = self.path.read_text()
        self.tenant("acme", f'brandColor: "{BLUE}"')
        self.assert_problem(f"not the tenant's brandColor {BLUE}")
        self.assertEqual(self.run_tool("--write")[0], 0)
        self.assertEqual(self.path.read_text(), before.replace(RED, BLUE))

    def test_a_dashboard_rewritten_by_grafana_still_passes(self):
        self.run_tool("--write")

        def grafana(dashboard):
            dashboard["panels"][0]["options"]["code"] = {"language": "plaintext"}
            dashboard["panels"][0]["pluginVersion"] = "13.2.0"
            dashboard["panels"].reverse()

        self.edit(grafana)
        self.assertEqual(self.run_tool()[0], 0)

    def test_a_strip_that_moved_or_shares_its_row_fails(self):
        self.run_tool("--write")
        kept = self.path.read_text()
        self.edit(lambda d: d["panels"][0]["gridPos"].update(y=30))
        self.assert_problem("does not fill the first row")
        self.path.write_text(kept)
        self.edit(lambda d: d["panels"][1]["gridPos"].update(y=0))
        self.assert_problem("another panel on the strip's row")

    def test_two_strips_fail(self):
        self.run_tool("--write")
        self.edit(lambda d: d["panels"].append(d["panels"][0]))
        self.assert_problem("more than one")

    def test_a_layout_without_a_panels_list_fails_and_is_left_alone(self):
        self.path.write_text('{"spec": {"elements": {}}}')
        code, out = self.run_tool("--write")
        self.assertEqual(code, 1)
        self.assertIn("no top-level panels list", out)
        self.assertEqual(self.path.read_text(), '{"spec": {"elements": {}}}')

    def test_a_folder_whose_tenant_has_no_color_fails(self):
        self.dashboard("ghost/overview.json", DASHBOARD)
        self.run_tool("--write")
        self.assert_problem("ghost: tenants/ghost/tenant.yaml sets no brandColor")

    def test_platform_dashboards_and_folder_metadata_are_skipped(self):
        self.run_tool("--write")
        self.dashboard("platform/nodes.json", DASHBOARD)
        self.dashboard("acme/_folder.json", "{}")
        self.assertEqual(self.run_tool()[0], 0)


if __name__ == "__main__":
    unittest.main()
