"""Every critical or warning alert of ours says what is wrong, what to do and where to read more.

A critical one also says what is fine again, and the chart rules whose texts we
replace must do all three. The message in Discord is built from these
annotations, so a rule without them reaches the reader as "Open the runbook" or
as nothing at all. The allow-lists in exceptions.yaml only shrink: an entry of
ours that no longer applies fails here.
"""

import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
EXCEPTIONS = pathlib.Path(__file__).with_name("exceptions.yaml")
CHART_VALUES = ROOT / "tenants/platform/services/kube-prometheus-stack/values.yaml"


def groups_in(node):
    """Rule groups from a manifest, a Loki ruler ConfigMap or a chart's values."""
    if isinstance(node, list):
        for item in node:
            yield from groups_in(item)
        return
    if not isinstance(node, dict):
        return
    if node.get("kind") == "PrometheusRule" and "spec" in node:
        yield from node["spec"]["groups"]
        return
    if node.get("kind") == "ConfigMap":
        for text in (node.get("data") or {}).values():
            if "alert:" in text:
                loaded = yaml.safe_load(text)
                if isinstance(loaded, dict):
                    yield from loaded.get("groups", [])
        return
    for key, value in node.items():
        if key == "prometheusRule" and isinstance(value, dict):
            if value.get("rules"):
                yield {"rules": value["rules"]}
            yield from value.get("groups") or []
        else:
            yield from groups_in(value)


def our_rules():
    for scan in (ROOT / "tenants", ROOT / "helm-charts"):
        for path in sorted(scan.rglob("*.y*ml")):
            if "templates" in path.relative_to(scan).parts:
                continue
            try:
                docs = list(yaml.safe_load_all(path.read_text()))
            except (yaml.YAMLError, UnicodeDecodeError):
                if "alert:" in path.read_text(errors="replace"):
                    raise
                continue
            for group in groups_in(docs):
                for rule in group.get("rules", []):
                    if "alert" in rule:
                        yield path.relative_to(ROOT), rule


def upstream_sources():
    values = yaml.safe_load(CHART_VALUES.read_text())
    for name, enabled in values["defaultRules"]["rules"].items():
        if enabled:
            yield f"kube-prometheus-stack:{name}"
    for path in sorted((ROOT / "helm-charts").rglob("*rule*.yaml")):
        if "templates" in path.parts and "PrometheusRule" in path.read_text():
            yield str(path.relative_to(ROOT))


CRITICAL_KEYS = ("summary", "action", "resolved_summary")
# Longer text is cut, by the message template or, for a first step, by the alert
# relay, and a first step ends in its warning.
LIMITS = {"summary": 180, "action": 220, "resolved_summary": 180}


def chart_overrides():
    values = yaml.safe_load(CHART_VALUES.read_text())
    return values["defaultRules"].get("additionalRuleAnnotations") or {}


def text_problems(where, annotations):
    found = []
    for key, limit in LIMITS.items():
        text = str(annotations.get(key, "")).strip()
        if not text:
            found.append(f"{where} has no {key}")
        # A templated text only has its length once it is evaluated.
        elif "{{" not in text and len(text) > limit:
            found.append(f"{where}: {key} is longer than {limit} characters")
    return found


def problems(rules, upstream, exceptions, overrides):
    found = []
    upstream = set(upstream)
    listed = set(exceptions["upstream"])
    for source in sorted(upstream - listed):
        found.append(f"upstream rule source not listed under `upstream`: {source}")
    for source in sorted(listed - upstream):
        found.append(f"listed under `upstream` but gone: {source}")

    without_action = set(exceptions["no_action"])
    without_texts = set(exceptions["critical_without_texts"])
    used_action, used_texts = set(), set()
    for path, rule in rules:
        severity = (rule.get("labels") or {}).get("severity")
        if severity not in ("critical", "warning"):
            continue
        name = rule["alert"]
        annotations = rule.get("annotations") or {}
        if not str(annotations.get("runbook_url", "")).strip():
            found.append(f"{path}: {name} has no runbook_url")
        if severity == "critical":
            missing = text_problems(f"{path}: {name}", annotations)
            if missing and name in without_texts:
                used_texts.add(name)
                missing = [m for m in missing if m.endswith("has no summary")]
            found += missing
            continue
        if not str(annotations.get("summary", "")).strip():
            found.append(f"{path}: {name} has no summary")
        if str(annotations.get("action", "")).strip():
            continue
        if name in without_action:
            used_action.add(name)
        else:
            found.append(f"{path}: {name} has no action")
    for name in sorted(without_action - used_action):
        found.append(f"{name} is listed under `no_action` but has one or is gone: remove it")
    for name in sorted(without_texts - used_texts):
        found.append(f"{name} is listed under `critical_without_texts` but has them or is gone: remove it")

    for name, annotations in overrides.items():
        found += text_problems(f"additionalRuleAnnotations: {name}", annotations)
    for entry in exceptions["chart_critical_without_texts"]:
        if entry.split(" (")[0] in overrides:
            found.append(f"{entry} is listed under `chart_critical_without_texts` but has them: remove it")
    return found


def main():
    rules = list(our_rules())
    if not rules:
        sys.exit("no alert rules found")
    exceptions = yaml.safe_load(EXCEPTIONS.read_text())
    found = problems(rules, upstream_sources(), exceptions, chart_overrides())

    # A check that cannot fail would pass forever.
    told = {"summary": "s", "action": "a", "runbook_url": "r"}
    probe = [
        ("probe", {"alert": "Probe", "labels": {"severity": "warning"}}),
        ("probe", {"alert": "Untold", "labels": {"severity": "critical"}, "annotations": told}),
    ]
    empty = {"upstream": [], "no_action": [], "critical_without_texts": [], "chart_critical_without_texts": []}
    if len(problems(probe, [], empty, {"Chart": told})) != 5:
        sys.exit("self-test failed: a rule without its texts was accepted")

    print(f"{len(rules)} rules of ours; {len(exceptions['no_action'])} still have no action")
    print("upstream rules, not checked:", ", ".join(exceptions["upstream"]))
    print("critical without own texts:", ", ".join(exceptions["critical_without_texts"] + exceptions["chart_critical_without_texts"]))
    if found:
        sys.exit("\n".join(found))


if __name__ == "__main__":
    main()
