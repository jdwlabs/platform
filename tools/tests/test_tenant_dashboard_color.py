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

import yaml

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


def grafana_json(document):
    """Write JSON as Grafana's own writer does."""
    text = json.dumps(document, indent=2)
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def resource(spec, version):
    return {
        "apiVersion": f"dashboard.grafana.app/{version}",
        "kind": "Dashboard",
        "metadata": {"name": "acme"},
        "spec": spec,
    }


def element(panel_id, plugin, options):
    viz = {"kind": "VizConfig", "group": plugin, "version": "13.2.0", "spec": {"options": options}}
    return {"kind": "Panel", "spec": {"id": panel_id, "title": "", "vizConfig": viz}}


def item(name, y, width=6, height=4):
    place = {"x": 0, "y": y, "width": width, "height": height, "element": {"kind": "ElementReference", "name": name}}
    return {"kind": "GridLayoutItem", "spec": place}


def row(items, **spec):
    return {"kind": "RowsLayoutRow", "spec": {**spec, "layout": {"kind": "GridLayout", "spec": {"items": items}}}}


def split_dashboard(content):
    """The form Grafana 13 saves: panels in elements, their places in a layout."""
    strip = element(10, "text", {"mode": "html", "content": content, "code": {"language": "plaintext"}})
    rows = [
        row([item("panel-10", 0, 24, 1)], title="", hideHeader=True),
        row([item("panel-5", 0)], title="CPU"),
    ]
    spec = {
        "title": "acme",
        "elements": {"panel-5": element(5, "stat", {}), "panel-10": strip},
        "layout": {"kind": "RowsLayout", "spec": {"rows": rows}},
    }
    return resource(spec, "v2")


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

    def test_a_dashboard_saved_from_the_grafana_ui_passes(self):
        self.run_tool("--write")
        wrapped = resource(json.loads(self.path.read_text()), "v1")
        for document in (wrapped, split_dashboard(color.strip_content(RED))):
            with self.subTest(document["apiVersion"]):
                self.path.write_text(grafana_json(document))
                code, out = self.run_tool()
                self.assertEqual(code, 0, out)

    def test_a_dashboard_saved_from_the_grafana_ui_is_recolored(self):
        self.run_tool("--write")
        wrapped = resource(json.loads(self.path.read_text()), "v1")
        self.tenant("acme", f'brandColor: "{BLUE}"')
        for document in (wrapped, split_dashboard(color.strip_content(RED))):
            with self.subTest(document["apiVersion"]):
                saved = grafana_json(document)
                self.path.write_text(saved)
                self.assert_problem(f"not the tenant's brandColor {BLUE}")
                self.assertEqual(self.run_tool("--write")[0], 0)
                self.assertEqual(self.path.read_text(), saved.replace(RED, BLUE))

    def test_a_plain_file_with_escaped_html_is_recolored(self):
        self.run_tool("--write")
        escaped = self.path.read_text().replace("<", "\\u003c").replace(">", "\\u003e")
        self.path.write_text(escaped)
        self.tenant("acme", f'brandColor: "{BLUE}"')
        self.assertEqual(self.run_tool("--write")[0], 0)
        self.assertEqual(self.path.read_text(), escaped.replace(RED, BLUE))

    def test_write_adds_a_strip_to_a_dashboard_made_in_the_grafana_ui(self):
        grid = {"kind": "GridLayout", "spec": {"items": [item("panel-5", 0)]}}
        rows = {"kind": "RowsLayout", "spec": {"rows": [row([item("panel-5", 0)], title="CPU")]}}
        tabs = {"kind": "TabsLayout", "spec": {"tabs": [{"kind": "TabsLayoutTab", "spec": {"layout": grid}}]}}
        for layout in (grid, rows, tabs):
            with self.subTest(layout["kind"]):
                spec = {"elements": {"panel-5": element(5, "stat", {})}, "layout": layout}
                self.path.write_text(grafana_json(resource(spec, "v2")))
                self.assert_problem("has no tenant color strip")
                code, out = self.run_tool("--write")
                self.assertEqual(code, 0, out)
                self.assertEqual(self.run_tool()[0], 0)
                spec = json.loads(self.path.read_text())["spec"]
                self.assertEqual(spec["elements"]["panel-5"], element(5, "stat", {}))
                self.assertIn(RED, spec["elements"]["panel-6"]["spec"]["vizConfig"]["spec"]["options"]["content"])

    def test_a_split_strip_below_the_first_row_or_sharing_it_fails(self):
        def change(edit):
            document = split_dashboard(color.strip_content(RED))
            edit(document["spec"]["layout"]["spec"]["rows"])
            self.path.write_text(grafana_json(document))

        change(lambda rows: rows.reverse())
        self.assert_problem("does not fill the first row")
        change(lambda rows: rows[0]["spec"]["layout"]["spec"]["items"].append(item("panel-5", 0)))
        self.assert_problem("another panel on the strip's row")

    def test_a_plain_file_laid_out_differently_is_left_alone(self):
        self.path.write_text(text := json.dumps(json.loads(DASHBOARD)))
        code, out = self.run_tool("--write")
        self.assertEqual(code, 1)
        self.assertIn("add it by hand", out)
        self.assertEqual(self.path.read_text(), text)

    def test_an_automatic_layout_is_left_alone(self):
        spec = {"elements": {}, "layout": {"kind": "AutoGridLayout", "spec": {"items": []}}}
        self.path.write_text(saved := grafana_json(resource(spec, "v2")))
        code, out = self.run_tool("--write")
        self.assertEqual(code, 1)
        self.assertIn("add it by hand", out)
        self.assertEqual(self.path.read_text(), saved)

    def test_yaml_dashboards_are_checked_and_written(self):
        self.run_tool("--write")
        path = self.dashboard("acme/more.yaml", yaml.safe_dump(resource(json.loads(DASHBOARD), "v1")))
        self.assert_problem("more.yaml: has no tenant color strip")
        self.assertEqual(self.run_tool("--write")[0], 0)
        self.assertIn(RED, path.read_text())
        self.assertEqual(self.run_tool()[0], 0)

    def test_only_a_hex_color_is_written_into_a_dashboard(self):
        for value in ('"cyan"', "'#dc2626\"><b>x</b>'", '"#dc2626ff"', "1"):
            with self.subTest(value):
                self.tenant("acme", f"brandColor: {value}")
                code, out = self.run_tool("--write")
                self.assertEqual(code, 1)
                self.assertIn("no brandColor in the form #rrggbb", out)
                self.assertEqual(self.path.read_text(), DASHBOARD)

    def test_a_strip_shown_as_plain_text_fails(self):
        self.run_tool("--write")
        self.edit(lambda d: d["panels"][0]["options"].update(mode="markdown"))
        self.assert_problem("not the tenant's brandColor")

    def test_dashboards_in_subfolders_are_checked(self):
        self.run_tool("--write")
        self.dashboard("acme/team/more.json", DASHBOARD)
        self.assert_problem("acme/team/more.json: has no tenant color strip")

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

    def test_a_file_that_is_no_dashboard_fails_and_is_left_alone(self):
        for text in ('{"title": "acme"}', '{"panels": [{"id": 1}]}', "{", "[]"):
            with self.subTest(text):
                self.path.write_text(text)
                code, out = self.run_tool("--write")
                self.assertEqual(code, 1)
                self.assertIn("overview.json: cannot be read as a dashboard", out)
                self.assertEqual(self.path.read_text(), text)

    def test_a_folder_whose_tenant_has_no_color_fails(self):
        self.dashboard("ghost/overview.json", DASHBOARD)
        self.run_tool("--write")
        self.assert_problem("ghost: tenants/ghost/tenant.yaml has no brandColor in the form #rrggbb")

    def test_platform_dashboards_and_folder_metadata_are_skipped(self):
        self.run_tool("--write")
        self.dashboard("platform/nodes.json", DASHBOARD)
        self.dashboard("acme/_folder.json", "{}")
        self.assertEqual(self.run_tool()[0], 0)


if __name__ == "__main__":
    unittest.main()
