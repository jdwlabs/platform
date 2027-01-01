#!/usr/bin/env python3
"""Keep the color strip on every tenant dashboard equal to the tenant's brandColor.

Grafana folders have no color attribute, and Git Sync serves the dashboard JSON
as it stands in this repo, so nothing can look the color up when a dashboard is
opened. Each dashboard under observability/dashboards/<tenant>/ therefore
carries it in a text panel across its first row. This check is what makes
tenants/<tenant>/tenant.yaml the only place where the color is chosen.

A dashboard is stored in one of three forms. The files written here are plain
JSON. Grafana wraps one in a resource when it is saved from the UI, and since
version 13 it then splits the panels into elements and a layout.

The platform's own dashboards carry no strip: they show what all tenants share.

Usage:
    python3 tools/tenant-dashboard-color.py           # report
    python3 tools/tenant-dashboard-color.py --write   # add or recolor strips

Exit codes: 0 = every strip matches; 1 = a strip is missing or differs.
"""
import argparse
import json
import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SHARED = "platform"
# Git Sync keeps a folder's own metadata beside its dashboards.
FOLDER_METADATA = "_folder.json"
SYNCED = (".json", ".yaml", ".yml")
COLOR = re.compile(r"#[0-9a-fA-F]{6}")
# Grafana's sanitizer keeps class and style on a div and drops most other
# attributes, so the class is the one marker that survives an edit in the UI.
MARKER = 'class="tenant-color"'
GRID_COLUMNS = 24
GRID_POS = re.compile(r'("gridPos"\s*:\s*\{[^{}]*?"y"\s*:\s*)(\d+)')
PANELS = re.compile(r'^(  "panels"\s*:\s*\[)', re.MULTILINE)


def strip_content(color: str) -> str:
    return f'<div {MARKER} style="background-color: {color}; height: 8px"></div>'


def strip_panel(color: str, panel_id: int) -> dict:
    return {
        "id": panel_id,
        "type": "text",
        "title": "",
        "transparent": True,
        "gridPos": {"h": 1, "w": GRID_COLUMNS, "x": 0, "y": 0},
        "options": {"mode": "html", "content": strip_content(color)},
    }


def text_content(panel: dict) -> str:
    """Return what a text panel shows, or nothing for any other panel."""
    if "vizConfig" in panel.get("spec", {}):
        viz = panel["spec"]["vizConfig"]
        kind, options = viz.get("group"), viz["spec"].get("options")
    else:
        kind, options = panel.get("type"), panel.get("options")
    return (options or {}).get("content") or "" if kind == "text" else ""


def is_strip(panel: dict) -> bool:
    return MARKER in text_content(panel)


def spec_of(document: dict) -> dict:
    """Return the dashboard itself, out of the resource Grafana wraps it in."""
    return document["spec"] if "apiVersion" in document else document


def every_panel(dashboard: dict):
    if "elements" in dashboard:
        yield from dashboard["elements"].values()
        return
    for panel in dashboard["panels"]:
        yield panel
        yield from panel.get("panels", [])


def first_grid(layout: dict):
    """Return the items at the very top of a v2 layout, or None if it has no grid there."""
    spec = layout["spec"]
    if layout["kind"] == "GridLayout":
        return spec["items"]
    if layout["kind"] == "RowsLayout" and spec["rows"] and spec["rows"][0]["spec"].get("hideHeader"):
        return first_grid(spec["rows"][0]["spec"]["layout"])
    if layout["kind"] == "TabsLayout" and spec["tabs"]:
        return first_grid(spec["tabs"][0]["spec"]["layout"])
    return None


def top_panels(dashboard: dict) -> list:
    """Return (panel, x, y, width, height) for the grid that starts the dashboard."""
    if "elements" not in dashboard:
        return [(p, *(p["gridPos"][k] for k in ("x", "y", "w", "h"))) for p in dashboard["panels"]]
    return [
        (dashboard["elements"][i["spec"]["element"]["name"]], *(i["spec"][k] for k in ("x", "y", "width", "height")))
        for i in first_grid(dashboard["layout"]) or []
    ]


def options_of(strip: dict) -> dict:
    return strip["spec"]["vizConfig"]["spec"]["options"] if "spec" in strip else strip["options"]


def problem(dashboard: dict, color: str):
    """Say what is wrong with the dashboard's strip, or return None."""
    strips = [p for p in every_panel(dashboard) if is_strip(p)]
    if not strips:
        return "has no tenant color strip"
    if len(strips) > 1:
        return "has more than one tenant color strip"
    options = options_of(strips[0])
    if options.get("mode") != "html" or options["content"] != strip_content(color):
        return f"has a strip that is not the tenant's brandColor {color}"
    top = top_panels(dashboard)
    if not any(p is strips[0] and place == [0, 0, GRID_COLUMNS, 1] for p, *place in top):
        return "has a strip that does not fill the first row"
    if any(p is not strips[0] and y < 1 for p, _, y, *_ in top):
        return "has another panel on the strip's row"
    return None


def next_id(dashboard: dict) -> int:
    ids = [(p["spec"] if "spec" in p else p).get("id", 0) for p in every_panel(dashboard)]
    return int(max(ids, default=0)) + 1


def insert_panel(dashboard: dict, color: str) -> None:
    strip = strip_panel(color, next_id(dashboard))
    for panel in every_panel(dashboard):
        panel["gridPos"]["y"] += 1
    dashboard["panels"].insert(0, strip)


def insert_element(dashboard: dict, color: str) -> None:
    """Add the strip to the layout Grafana 13 saves, where position and panel are apart."""
    panel_id = next_id(dashboard)
    name, layout = f"panel-{panel_id}", dashboard["layout"]
    if layout["kind"] == "RowsLayout" and first_grid(layout) is None:
        grid = {"kind": "GridLayout", "spec": {"items": []}}
        spec = {"title": "", "collapse": False, "hideHeader": True, "layout": grid}
        layout["spec"]["rows"].insert(0, {"kind": "RowsLayoutRow", "spec": spec})
    items = first_grid(layout)
    if items is None:
        raise ValueError("the strip cannot be added to this layout; add it by hand")
    for item in items:
        item["spec"]["y"] += 1
    place = {"x": 0, "y": 0, "width": GRID_COLUMNS, "height": 1, "element": {"kind": "ElementReference", "name": name}}
    items.insert(0, {"kind": "GridLayoutItem", "spec": place})
    options = {"mode": "html", "content": strip_content(color)}
    viz = {"options": options, "fieldConfig": {"defaults": {}, "overrides": []}}
    query = {"queries": [], "transformations": [], "queryOptions": {}}
    dashboard["elements"][name] = {
        "kind": "Panel",
        "spec": {
            "id": panel_id,
            "title": "",
            "links": [],
            "transparent": True,
            "data": {"kind": "QueryGroup", "spec": query},
            "vizConfig": {"kind": "VizConfig", "group": "text", "version": "", "spec": viz},
        },
    }


def add_strip(text: str, color: str) -> str:
    """Insert the strip into a plain dashboard file and move every other panel down by one row.

    Edits the text, because these files are laid out by hand and re-serializing
    one would bury a small change in a diff of the whole dashboard.
    """
    dashboard = json.loads(text)
    strip = strip_panel(color, next_id(dashboard))
    shifted = GRID_POS.sub(lambda m: f"{m.group(1)}{int(m.group(2)) + 1}", text)
    separator = "," if dashboard["panels"] else ""
    block = "\n".join("    " + line for line in json.dumps(strip, indent=2).splitlines())
    result = PANELS.sub(lambda m: f"{m.group(1)}\n{block}{separator}", shifted, count=1)

    insert_panel(dashboard, color)
    if json.loads(result) != dashboard:
        raise ValueError("the strip cannot be added to this layout; add it by hand")
    return result


def go_escaped(text: str) -> str:
    """Spell <, > and & as Grafana's JSON writer does."""
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def repair(path: Path, text: str, color: str) -> str:
    document = load(path, text)
    dashboard = spec_of(document)
    strip = next((p for p in every_panel(dashboard) if is_strip(p)), None)
    if document is dashboard:
        if strip is None:
            return add_strip(text, color)
        old, new = json.dumps(options_of(strip)["content"]), json.dumps(strip_content(color))
        return text.replace(old, new).replace(go_escaped(old), go_escaped(new))

    # Grafana writes a wrapped file as a whole on every save, so no layout is lost.
    if strip is not None:
        options_of(strip)["content"] = strip_content(color)
    elif "elements" in dashboard:
        insert_element(dashboard, color)
    else:
        insert_panel(dashboard, color)
    if path.suffix == ".json":
        return go_escaped(json.dumps(document, indent=2, ensure_ascii=False))
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True)


def load(path: Path, text: str):
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def inspect(path: Path, color: str, write: bool):
    """Check one file, after repairing it when asked to."""
    text = path.read_text(encoding="utf-8")
    try:
        found = problem(spec_of(load(path, text)), color)
        if found and write:
            text = repair(path, text, color)
            found = problem(spec_of(load(path, text)), color)
            path.write_text(text, encoding="utf-8")
        return found
    except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        return f"cannot be read as a dashboard: {type(exc).__name__}: {exc}"


def tenant_color(root: Path, tenant: str):
    path = root / "tenants" / tenant / "tenant.yaml"
    if not path.is_file():
        return None
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("brandColor")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="add or recolor the strips")
    args = parser.parse_args(argv)

    problems, checked = [], 0
    dashboards = REPO_ROOT / "observability" / "dashboards"
    for folder in sorted(p for p in dashboards.iterdir() if p.is_dir() and p.name != SHARED):
        color = tenant_color(REPO_ROOT, folder.name)
        if not COLOR.fullmatch(str(color)):
            problems.append(f"{folder.name}: tenants/{folder.name}/tenant.yaml has no brandColor in the form #rrggbb")
            continue
        for path in sorted(p for p in folder.rglob("*") if p.suffix in SYNCED and p.name != FOLDER_METADATA):
            checked += 1
            found = inspect(path, color, args.write)
            if found:
                problems.append(f"{path.relative_to(REPO_ROOT)}: {found}")

    if problems:
        print("TENANT DASHBOARD COLOR MISMATCH:")
        for line in problems:
            print(f"  {line}")
        if not args.write:
            print("\nRun: python3 tools/tenant-dashboard-color.py --write")
        return 1
    print(f"tenant-dashboard-color: {checked} tenant dashboard(s) carry their tenant's color")
    return 0


if __name__ == "__main__":
    sys.exit(main())
