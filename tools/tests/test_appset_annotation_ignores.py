"""Argo CD keeps the live value of an ignored path when it applies, so an
ignore that covers a checksum annotation stops config changes from ever
restarting the workload, while the app still reads Synced."""

import pathlib
import re
import unittest

TEMPLATES = pathlib.Path(__file__).resolve().parents[2] / "helm-charts/tenant-envelope/templates"
APPSETS = ("services-appset.yaml", "deployments-appset.yaml")

# Matches an ignore of the pod template, its metadata or the annotation map,
# but not one that goes on to name a single key.
WHOLE_MAP = re.compile(
    r"""^\s*-\s+['"]?(\.spec(\.template(\.metadata(\.annotations(\[\])?\??)?)?)?"""
    r"""|/spec(/template(/metadata(/annotations)?)?)?)['"]?\s*$"""
)


def offending(text):
    # CustomResourceDefinition entries legitimately ignore their whole spec.
    offenders, kind = [], None
    for line in text.splitlines():
        match = re.match(r"\s*kind:\s*(\S+)", line)
        if match:
            kind = match.group(1)
        if kind in ("StatefulSet", "Deployment", "DaemonSet") and WHOLE_MAP.match(line):
            offenders.append(line.strip())
    return offenders


class AnnotationIgnoreTest(unittest.TestCase):
    def test_appsets_name_each_ignored_annotation(self):
        for name in APPSETS:
            with self.subTest(appset=name):
                self.assertEqual(offending((TEMPLATES / name).read_text()), [])

    def test_detects_whole_map_and_parents(self):
        for path in (
            ".spec.template.metadata.annotations",
            ".spec.template.metadata",
            ".spec.template",
            "/spec/template/metadata/annotations",
        ):
            with self.subTest(path=path):
                self.assertTrue(offending(f"kind: StatefulSet\n  - {path}\n"))

    def test_allows_a_named_key(self):
        text = 'kind: Deployment\n  - .spec.template.metadata.annotations."checksum/secret"\n'
        self.assertEqual(offending(text), [])


if __name__ == "__main__":
    unittest.main()
