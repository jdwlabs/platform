"""Asserts what each tenant's AppProjects admit, rendered as governance renders them."""

import pathlib
import subprocess
import sys

import yaml

root = pathlib.Path(sys.argv[1])
CHART = root / "helm-charts/tenant-envelope"
PLATFORM = "https://github.com/jdwlabs/platform.git"
BASE_KINDS = {("", "ConfigMap"), ("batch", "Job"), ("monitoring.coreos.com", "PrometheusRule")}

failures: list[str] = []


def check(label: str, got, want) -> None:
    if got != want:
        failures.append(label)
        print(f"  [FAIL] {label}\n         got  {got}\n         want {want}")


def render(tenant: dict) -> dict:
    done = subprocess.run(
        ["helm", "template", "t", str(CHART), "-f", "-"],
        input=yaml.safe_dump(tenant), capture_output=True, text=True, check=True,
    )
    return {
        (d["kind"], d["metadata"]["name"]): d["spec"]
        for d in yaml.safe_load_all(done.stdout)
        if d and d.get("kind") in ("AppProject", "ApplicationSet")
    }


def destinations(project: dict) -> set[str]:
    return {d["namespace"] for d in project["destinations"]}


def kinds(entries: list) -> set[tuple[str, str]]:
    return {(e["group"], e["kind"]) for e in entries}


def manifest_kinds(tenant: str, service: str) -> set[tuple[str, str]]:
    found = set()
    for path in sorted((root / f"tenants/{tenant}/services/{service}/postInstall").glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if doc:
                group = doc["apiVersion"].rpartition("/")[0]
                found.add((group, doc["kind"]))
    return found


def check_services_project(name: str, tenant: dict, rendered: dict) -> None:
    services = tenant.get("services") or []
    project = rendered[("AppProject", f"tenant-{name}-services")]
    check(f"{name}: services sources", set(project["sourceRepos"]),
          {PLATFORM} | {s["repo"] for s in services if s.get("repo")})
    check(f"{name}: services destinations", destinations(project), {s["namespace"] for s in services})
    check(f"{name}: services cluster kinds", project["clusterResourceWhitelist"], [])
    allowed = kinds(project["namespaceResourceWhitelist"])
    for service in services:
        check(f"{name}: {service['name']} manifest kinds not admitted",
              manifest_kinds(name, service["name"]) - allowed, set())


tenants = sorted((root / "tenants").glob("*/tenant.yaml"))
for path in tenants:
    tenant = yaml.safe_load(path.read_text(encoding="utf-8"))
    name = tenant["name"]
    rendered = render(tenant)
    elevated = (tenant.get("project") or {}).get("elevated")
    split = bool(tenant.get("services")) and not elevated
    print(f"{name}: projects")
    check(f"{name}: services project rendered", ("AppProject", f"tenant-{name}-services") in rendered, split)
    if tenant.get("services"):
        check(f"{name}: services set project",
              rendered[("ApplicationSet", f"{name}-services")]["template"]["spec"]["project"],
              f"tenant-{name}-services" if split else f"tenant-{name}")
    if tenant.get("deploymentRepo", {}).get("url"):
        check(f"{name}: deployments set project",
              rendered[("ApplicationSet", f"{name}-deployments")]["template"]["spec"]["project"],
              f"tenant-{name}")
    if split:
        check_services_project(name, tenant, rendered)
        check(f"{name}: services kinds",
              kinds(rendered[("AppProject", f"tenant-{name}-services")]["namespaceResourceWhitelist"]),
              BASE_KINDS)

if not tenants:
    failures.append("no tenants")
if failures:
    sys.exit(f"{len(failures)} project check(s) failed")
print("projects: ok")
