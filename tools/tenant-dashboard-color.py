#!/usr/bin/env python3
"""Keep the color strip on every tenant dashboard equal to the tenant's brandColor.

Grafana folders have no color attribute, and Git Sync serves the dashboard JSON
as it stands in this repo, so nothing can look the color up when a dashboard is
opened. Each dashboard under observability/dashboards/<tenant>/ therefore
carries it in a text panel across its first row. This check is what makes
tenants/<tenant>/tenant.yaml the only place where the color is chosen.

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


def is_strip(panel: dict) -> bool:
    return panel.get("type") == "text" and MARKER in panel.get("options", {}).get("content", "")


def every_panel(dashboard: dict):
    for panel in dashboard["panels"]:
        yield panel
        yield from panel.get("panels", [])


def problem(dashboard: dict, color: str):
    """Say what is wrong with the dashboard's strip, or return None."""
    if not isinstance(dashboard.get("panels"), list):
        return "has no top-level panels list, so its strip cannot be checked"
    strips = [p for p in every_panel(dashboard) if is_strip(p)]
    if not strips:
        return "has no tenant color strip"
    if len(strips) > 1:
        return "has more than one tenant color strip"
    strip = strips[0]
    if strip["options"] != {**strip["options"], "mode": "html", "content": strip_content(color)}:
        return f"has a strip that is not the tenant's brandColor {color}"
    if strip["gridPos"] != {"h": 1, "w": GRID_COLUMNS, "x": 0, "y": 0}:
        return "has a strip that does not fill the first row"
    if any(p is not strip and p["gridPos"]["y"] < 1 for p in dashboard["panels"]):
        return "has another panel on the strip's row"
    return None


def add_strip(text: str, color: str) -> str:
    """Insert the strip and move every other panel down by one row.

    Edits the text, because these files are laid out by hand and re-serializing
    one would bury a small change in a diff of the whole dashboard.
    """
    dashboard = json.loads(text)
    strip = strip_panel(color, max((p.get("id", 0) for p in every_panel(dashboard)), default=0) + 1)
    shifted = GRID_POS.sub(lambda m: f"{m.group(1)}{int(m.group(2)) + 1}", text)
    separator = "," if dashboard["panels"] else ""
    block = "\n".join("    " + line for line in json.dumps(strip, indent=2).splitlines())
    result = PANELS.sub(lambda m: f"{m.group(1)}\n{block}{separator}", shifted, count=1)

    for panel in every_panel(dashboard):
        panel["gridPos"]["y"] += 1
    dashboard["panels"].insert(0, strip)
    if json.loads(result) != dashboard:
        raise ValueError("the strip cannot be added to this layout; add it by hand")
    return result


def recolor(text: str, color: str) -> str:
    strip = next(p for p in every_panel(json.loads(text)) if is_strip(p))
    return text.replace(json.dumps(strip["options"]["content"]), json.dumps(strip_content(color)))


def repair(text: str, color: str) -> str:
    dashboard = json.loads(text)
    if not isinstance(dashboard.get("panels"), list):
        return text
    if not any(is_strip(p) for p in every_panel(dashboard)):
        return add_strip(text, color)
    return recolor(text, color)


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
        if not color:
            problems.append(f"{folder.name}: tenants/{folder.name}/tenant.yaml sets no brandColor")
            continue
        for path in sorted(folder.rglob("*.json")):
            if path.name == FOLDER_METADATA:
                continue
            checked += 1
            text = path.read_text(encoding="utf-8")
            found = problem(json.loads(text), color)
            if found and args.write:
                text = repair(text, color)
                path.write_text(text, encoding="utf-8")
                found = problem(json.loads(text), color)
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
