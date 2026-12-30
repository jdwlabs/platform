"""Asserts that values from a deployments repo reach templatePatch as single strings."""

import pathlib
import subprocess
import sys
import tempfile

import yaml

root = pathlib.Path(sys.argv[1])
CHART = root / "helm-charts/tenant-envelope"
# Argo CD runs templatePatch as a Go template with sprig; Helm's tpl does too.
HARNESS = '{{ tpl .Values.patch (merge (dict "Template" .Template) .Values.params) }}'
VALUES = [
    "charts/app",
    "values-non.yaml",
    "../shared/values.yaml",
    "$values/a.yaml",
    "",
    "true",
    "123",
    "null",
    "- item",
    "# comment",
    "key: value",
    "{a: b}",
    "[a]",
    "{{ .name }}",
    "it's",
    'say "hi"',
    "back\\slash",
    "first\nsecond: x",
    "x'\n    metadata:\n      name: other",
    "a\r\n---\nkind: Other",
    "<a&b>",
    "line\u2028separator",
]


def helm(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(["helm", "template", "t", *args], input=stdin,
                          capture_output=True, text=True, check=True).stdout


failures = 0
tenant = (root / "tenants/jdwlabs/tenant.yaml").read_text(encoding="utf-8")
appset = next(d for d in yaml.safe_load_all(helm(str(CHART), "-f", "-", stdin=tenant))
              if d and d["kind"] == "ApplicationSet" and d["metadata"]["name"].endswith("-deployments"))
if "missingkey=error" not in appset["spec"]["goTemplateOptions"]:
    print("  [FAIL] deployments set no longer fails on a missing key")
    failures += 1

with tempfile.TemporaryDirectory() as tmp:
    harness = pathlib.Path(tmp)
    (harness / "templates").mkdir()
    (harness / "Chart.yaml").write_text("apiVersion: v2\nname: harness\nversion: 0.0.0\n")
    (harness / "templates/patch.yaml").write_text(HARNESS)
    for value in VALUES:
        given = {"patch": appset["spec"]["templatePatch"],
                 "params": {"chartPath": value, "valueFiles": [value, "values.yaml"]}}
        try:
            out = helm(str(harness), "-f", "-", stdin=yaml.safe_dump(given))
            patch = yaml.safe_load(out)
            source = patch["spec"]["sources"][0]
            ok = (list(patch) == ["spec"] and list(patch["spec"]) == ["sources"]
                  and source["path"] == value
                  and source["helm"]["valueFiles"] == [value, "values.yaml"])
        except (subprocess.CalledProcessError, yaml.YAMLError, KeyError, TypeError):
            ok = False
        if not ok:
            print(f"  [FAIL] {value!r} did not stay one string")
            failures += 1

if failures:
    sys.exit(f"{failures} template patch check(s) failed")
print(f"template patch: ok ({len(VALUES)} values)")
