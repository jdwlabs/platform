#!/usr/bin/env python3
"""Open every alert runbook_url and fail on a dead or unlisted missing link.

A firing alert whose next step 404s leaves the operator with nowhere to go.
promtool never follows those URLs, so a renamed heading or a retired upstream
page stays green until someone is already in an incident.
"""
from __future__ import annotations

import argparse
import ipaddress
import re
import socket
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
OWN_REPO = "jdwlabs/platform"
OWN_DOC_RE = re.compile(
    r"^https://github\.com/"
    + re.escape(OWN_REPO)
    + r"/blob/[^/]+/(docs/[^?#]+\.md)(?:#([^#]*))?$"
)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE_RE = re.compile(r"^(```|~~~)")
KUBE_VERSION = "v1.36.3"
RENDER_TIMEOUT = 300
FETCH_TIMEOUT = 10
FETCH_WORKERS = 4
FETCH_RETRIES = 2
MAX_REDIRECTS = 5
USER_AGENT = "runbook-link-check"

# Hosts the current rules actually use. A new host is a reviewable change,
# not something the checker should start contacting on its own.
ALLOWED_HOSTS = frozenset(
    {
        "github.com",
        "runbooks.prometheus-operator.dev",
    }
)
BLOCKED_HOST_SUFFIXES = (
    "linkedin.com",
    "reddit.com",
    "redd.it",
    "spokeo.com",
    "whitepages.com",
    "beenverified.com",
    "intelius.com",
    "peoplefinder.com",
    "fastpeoplesearch.com",
    "truepeoplesearch.com",
)


@dataclass(frozen=True)
class Alert:
    name: str
    url: str | None
    source: str
    origin: str  # "repo" or "chart"


@dataclass
class FetchPolicy:
    allowed_hosts: frozenset[str]
    allow_http: bool = False
    allow_private: bool = False
    timeout: float = FETCH_TIMEOUT
    retries: int = FETCH_RETRIES


@dataclass
class FetchResult:
    url: str
    status: str  # ok, dead, undecided, refused
    detail: str
    code: int | None = None


@dataclass
class Report:
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def fail(self, message: str) -> None:
        self.failures.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)


def repo_root() -> Path:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=HERE,
            text=True,
        ).strip()
        return Path(out)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return HERE.parents[1]


def github_slug(text: str) -> str:
    # Matches GitHub's heading anchors: lowercase, drop punctuation other than
    # connector marks and hyphens, then spaces become hyphens. The doubled
    # hyphen in symptom--fix is the arrow being removed from "symptom → fix".
    text = text.lower()
    kept: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if char in "- " or category[0] in "LMN" or category == "Pc":
            kept.append(char)
    return "".join(kept).replace(" ", "-")


def markdown_anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    in_fence = False
    fence = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        fence_match = FENCE_RE.match(line)
        if fence_match:
            mark = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence = mark
            elif mark == fence:
                in_fence = False
            continue
        if in_fence:
            continue
        heading = HEADING_RE.match(line)
        if not heading:
            continue
        slug = github_slug(heading.group(2))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def own_doc_target(url: str) -> tuple[str, str] | None:
    match = OWN_DOC_RE.match(url)
    if not match:
        return None
    fragment = urllib.parse.unquote(match.group(2) or "")
    return match.group(1), fragment


def check_own_doc(root: Path, url: str) -> str | None:
    target = own_doc_target(url)
    if target is None:
        return None
    relative, fragment = target
    path = root / relative
    if not path.is_file():
        return f"{relative} is not in the checked-out tree"
    if fragment and fragment not in markdown_anchors(path):
        return f"{relative} has no heading anchor #{fragment}"
    return None


def _rule_list(value) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(rule, dict) and ("alert" in rule or "record" in rule) for rule in value)
    )


def _alerts_from_groups(groups, source: str, origin: str) -> list[Alert]:
    found: list[Alert] = []
    if not isinstance(groups, list):
        return found
    for group in groups:
        if not isinstance(group, dict):
            continue
        for rule in group.get("rules") or []:
            if isinstance(rule, dict) and "alert" in rule:
                url = (rule.get("annotations") or {}).get("runbook_url")
                found.append(
                    Alert(
                        name=str(rule["alert"]),
                        url=str(url).strip() if url else None,
                        source=source,
                        origin=origin,
                    )
                )
    return found


def _alerts_from_rule_list(rules, source: str, origin: str) -> list[Alert]:
    found: list[Alert] = []
    if not isinstance(rules, list):
        return found
    for rule in rules:
        if isinstance(rule, dict) and "alert" in rule:
            url = (rule.get("annotations") or {}).get("runbook_url")
            found.append(
                Alert(
                    name=str(rule["alert"]),
                    url=str(url).strip() if url else None,
                    source=source,
                    origin=origin,
                )
            )
    return found


def _find_chart_rules(node, source: str, origin: str) -> list[Alert]:
    found: list[Alert] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_find_chart_rules(item, source, origin))
        return found
    if not isinstance(node, dict):
        return found
    block = node.get("prometheusRule")
    if isinstance(block, dict):
        if _rule_list(block.get("rules")):
            found.extend(_alerts_from_rule_list(block["rules"], source, origin))
        elif isinstance(block.get("groups"), list) and block["groups"]:
            found.extend(_alerts_from_groups(block["groups"], source, origin))
        elif block.get("rules") or block.get("groups"):
            raise SystemExit(
                f"{source}: prometheusRule has rules/groups in an unrecognised shape"
            )
    for key, value in node.items():
        if key != "prometheusRule":
            found.extend(_find_chart_rules(value, source, origin))
    return found


def _parse_yaml_docs(path: Path) -> list:
    try:
        return list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except (yaml.YAMLError, UnicodeDecodeError) as err:
        text = path.read_text(encoding="utf-8", errors="replace")
        if "kind: PrometheusRule" in text or "runbook_url" in text:
            raise SystemExit(f"{path}: looks like it carries rules but does not parse: {err}")
        return []


def collect_tree_alerts(root: Path) -> list[Alert]:
    found: list[Alert] = []
    for scan in (root / "tenants", root / "helm-charts"):
        if not scan.is_dir():
            continue
        for path in sorted(scan.rglob("*.yaml")):
            if "templates" in path.relative_to(root).parts:
                continue
            source = str(path.relative_to(root))
            for doc in _parse_yaml_docs(path):
                if not isinstance(doc, dict):
                    continue
                if doc.get("kind") == "PrometheusRule":
                    groups = (doc.get("spec") or {}).get("groups")
                    if not groups:
                        raise SystemExit(f"{source}: PrometheusRule has no spec.groups")
                    found.extend(_alerts_from_groups(groups, source, "repo"))
                    continue
                if doc.get("kind") == "ConfigMap":
                    for key, value in (doc.get("data") or {}).items():
                        if not isinstance(value, str) or "alert:" not in value:
                            continue
                        try:
                            inner = yaml.safe_load(value)
                        except yaml.YAMLError as err:
                            raise SystemExit(f"{source} ({key}): Loki rules do not parse: {err}")
                        if isinstance(inner, dict):
                            found.extend(
                                _alerts_from_groups(
                                    inner.get("groups"), f"{source}:{key}", "repo"
                                )
                            )
                    continue
                found.extend(_find_chart_rules(doc, source, "repo"))
    if not found:
        raise SystemExit("no alert rules found under tenants/ or helm-charts/")
    return found


def kube_prometheus_stack_pin(root: Path) -> dict[str, str]:
    tenant = yaml.safe_load((root / "tenants/platform/tenant.yaml").read_text(encoding="utf-8"))
    for service in tenant.get("services") or []:
        if service.get("name") == "kube-prometheus-stack":
            chart = service.get("chart")
            repo = service.get("repo")
            revision = service.get("revision")
            if not (chart and repo and revision):
                raise SystemExit("kube-prometheus-stack pin is missing chart, repo or revision")
            return {
                "chart": str(chart),
                "repo": str(repo).rstrip("/"),
                "revision": str(revision),
                "namespace": str(service.get("namespace") or "monitoring"),
            }
    raise SystemExit("tenants/platform/tenant.yaml has no kube-prometheus-stack service")


def collect_chart_alerts(root: Path) -> list[Alert]:
    pin = kube_prometheus_stack_pin(root)
    values = root / "tenants/platform/services/kube-prometheus-stack/values.yaml"
    if not values.is_file():
        raise SystemExit(f"{values.relative_to(root)} is missing")
    if not shutil_which("helm"):
        raise SystemExit("helm is required to render the kube-prometheus-stack chart rules")
    command = [
        "helm",
        "template",
        "kube-prometheus-stack",
        pin["chart"],
        "--repo",
        pin["repo"],
        "--version",
        pin["revision"],
        "--namespace",
        pin["namespace"],
        "--kube-version",
        KUBE_VERSION,
        "-f",
        str(values),
    ]
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=RENDER_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as err:
        raise SystemExit(f"helm template timed out after {RENDER_TIMEOUT}s") from err
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"exit {done.returncode}"
        raise SystemExit(f"helm template of kube-prometheus-stack {pin['revision']} failed:\n{detail}")
    found: list[Alert] = []
    source = f"chart:{pin['chart']}@{pin['revision']}"
    for doc in yaml.safe_load_all(done.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "PrometheusRule":
            found.extend(
                _alerts_from_groups((doc.get("spec") or {}).get("groups"), source, "chart")
            )
    if not found:
        raise SystemExit(
            f"kube-prometheus-stack {pin['revision']} rendered no PrometheusRule alerts"
        )
    return found


def shutil_which(name: str) -> str | None:
    from shutil import which

    return which(name)


def load_known_dead(path: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    if not path.is_file():
        raise SystemExit(f"{path.name} is missing")
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise SystemExit(f"{path.name}:{lineno}: expected '<rule> <url>'")
        entries.append((parts[0], parts[1]))
    return entries


def load_known_missing(path: Path) -> list[str]:
    names: list[str] = []
    if not path.is_file():
        raise SystemExit(f"{path.name} is missing")
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if " " in line:
            raise SystemExit(f"{path.name}:{lineno}: expected a single rule name")
        names.append(line)
    return names


def host_blocked(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in BLOCKED_HOST_SUFFIXES)


def resolve_public(host: str, allow_private: bool) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as err:
        raise ValueError(f"could not resolve {host}: {err}") from err
    if allow_private:
        return
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
        ):
            raise ValueError(f"{host} resolves to a non-public address")


def validate_url(url: str, policy: FetchPolicy) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "http" and policy.allow_http:
        pass
    elif parsed.scheme != "https":
        raise ValueError(f"refusing non-https URL {url}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"URL has no host: {url}")
    if host_blocked(host):
        raise ValueError(f"refusing blocked host {host}")
    if host not in policy.allowed_hosts:
        raise ValueError(f"host {host} is not on the allow-list")
    resolve_public(host, policy.allow_private)
    return parsed


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_once(url: str, policy: FetchPolicy) -> tuple[int, str | None]:
    validate_url(url, policy)
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT})
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect]
    if urllib.parse.urlparse(url).scheme == "https":
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=policy.timeout) as response:
            response.read(64)
            return int(response.status), None
    except urllib.error.HTTPError as err:
        location = err.headers.get("Location") if err.headers else None
        return int(err.code), location


def classify_code(code: int) -> str:
    if 200 <= code < 400:
        return "ok"
    if code in (404, 410):
        return "dead"
    if code in (408, 429) or 500 <= code < 600:
        return "undecided"
    return "dead"


def fetch_url(url: str, policy: FetchPolicy) -> FetchResult:
    current = url
    last_detail = ""
    attempts = policy.retries + 1
    for attempt in range(attempts):
        try:
            hops = 0
            while True:
                code, location = _open_once(current, policy)
                if code in (301, 302, 303, 307, 308):
                    if not location:
                        return FetchResult(url, "dead", f"{code} without Location", code)
                    nxt = urllib.parse.urljoin(current, location)
                    hops += 1
                    if hops > MAX_REDIRECTS:
                        return FetchResult(url, "refused", "too many redirects", code)
                    try:
                        validate_url(nxt, policy)
                    except ValueError as err:
                        return FetchResult(url, "refused", str(err), code)
                    current = nxt
                    continue
                kind = classify_code(code)
                if kind == "ok":
                    return FetchResult(url, "ok", f"HTTP {code}", code)
                if kind == "dead":
                    return FetchResult(url, "dead", f"HTTP {code}", code)
                last_detail = f"HTTP {code}"
                break
        except ValueError as err:
            return FetchResult(url, "refused", str(err))
        except TimeoutError:
            last_detail = "timeout"
        except urllib.error.URLError as err:
            reason = err.reason
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                last_detail = "timeout"
            else:
                last_detail = str(reason)
        except (socket.timeout, ssl.SSLError, OSError) as err:
            last_detail = "timeout" if "timed out" in str(err).lower() else str(err)
        if attempt + 1 < attempts:
            time.sleep(0.2 * (attempt + 1))
    return FetchResult(url, "undecided", last_detail or "undecided")


def fetch_distinct(urls: list[str], policy: FetchPolicy) -> dict[str, FetchResult]:
    results: dict[str, FetchResult] = {}
    unique = list(dict.fromkeys(urls))
    if not unique:
        return results
    workers = min(FETCH_WORKERS, len(unique))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_url, url, policy): url for url in unique}
        for future in as_completed(futures):
            result = future.result()
            results[result.url] = result
    return results


def evaluate(
    alerts: list[Alert],
    root: Path,
    known_dead: list[tuple[str, str]],
    known_missing: list[str],
    policy: FetchPolicy,
    fetch=fetch_distinct,
) -> Report:
    report = Report()
    used_pairs = {(alert.name, alert.url) for alert in alerts if alert.url}
    used_urls = {alert.url for alert in alerts if alert.url}
    missing_repo = sorted({alert.name for alert in alerts if alert.origin == "repo" and not alert.url})
    missing_chart = sorted({alert.name for alert in alerts if alert.origin == "chart" and not alert.url})

    known_missing_set = set(known_missing)
    for name in missing_repo:
        if name not in known_missing_set:
            report.fail(f"rule {name} has no runbook_url and is not in known-missing.txt")
    for name in known_missing:
        if name not in missing_repo:
            report.fail(
                f"known-missing.txt lists {name}, which now has a link or is no longer a repo rule"
            )
    for name in missing_chart:
        report.warn(f"chart rule {name} has no runbook_url")

    local_failures: dict[str, str] = {}
    remote_urls: list[str] = []
    for url in sorted(used_urls):
        own_error = check_own_doc(root, url)
        if own_doc_target(url) is not None:
            if own_error:
                local_failures[url] = own_error
            continue
        remote_urls.append(url)

    fetched = fetch(remote_urls, policy) if remote_urls else {}

    known_dead_set = set(known_dead)
    seen_dead: set[tuple[str, str]] = set()
    for alert in alerts:
        if not alert.url:
            continue
        if alert.url in local_failures:
            report.fail(f"{alert.name}: {alert.url}: {local_failures[alert.url]}")
            continue
        if own_doc_target(alert.url) is not None:
            continue
        result = fetched.get(alert.url)
        if result is None:
            report.fail(f"{alert.name}: {alert.url}: was not opened")
            continue
        if result.status == "ok":
            continue
        if result.status == "undecided":
            report.warn(f"{alert.name}: {alert.url}: not decided ({result.detail})")
            continue
        if result.status == "refused":
            report.fail(f"{alert.name}: {alert.url}: {result.detail}")
            continue
        seen_dead.add((alert.name, alert.url))
        if (alert.name, alert.url) not in known_dead_set:
            report.fail(
                f"{alert.name}: {alert.url}: {result.detail}; not listed in known-dead.txt"
            )

    for name, url in known_dead:
        if (name, url) not in used_pairs:
            report.fail(f"known-dead.txt lists unused pair: {name} {url}")
            continue
        if own_doc_target(url) is not None:
            if url not in local_failures:
                report.fail(f"known-dead.txt lists {name} {url}, which now resolves in the tree")
            continue
        result = fetched.get(url)
        if result is None:
            continue
        if result.status == "ok":
            report.fail(f"known-dead.txt lists {name} {url}, which opens again")
        elif result.status == "undecided":
            report.warn(
                f"known-dead.txt lists {name} {url}, but the open was not decided ({result.detail})"
            )
        elif result.status == "refused":
            report.fail(f"known-dead.txt lists {name} {url}, which the checker refused to open")
        elif (name, url) not in seen_dead and result.status != "dead":
            report.fail(f"known-dead.txt lists {name} {url}, which is no longer dead")

    report.failures = _dedupe(report.failures)
    report.warnings = _dedupe(report.warnings)
    return report


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def default_policy() -> FetchPolicy:
    return FetchPolicy(allowed_hosts=ALLOWED_HOSTS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--skip-chart", action="store_true")
    args = parser.parse_args(argv)

    root = args.root.resolve() if args.root else repo_root()
    alerts = collect_tree_alerts(root)
    if not args.skip_chart:
        alerts.extend(collect_chart_alerts(root))

    known_dead = load_known_dead(HERE / "known-dead.txt")
    known_missing = load_known_missing(HERE / "known-missing.txt")
    report = evaluate(alerts, root, known_dead, known_missing, default_policy())

    distinct = len({alert.url for alert in alerts if alert.url})
    print(
        f"checked {len(alerts)} alert(s), {distinct} distinct runbook link(s), "
        f"{sum(1 for alert in alerts if not alert.url)} without a link"
    )
    for warning in report.warnings:
        print(f"warning: {warning}")
    for failure in report.failures:
        print(f"FAIL: {failure}")
    if report.failures:
        print(f"{len(report.failures)} failure(s)")
        return 1
    print("all runbook links accounted for")
    return 0


if __name__ == "__main__":
    sys.exit(main())
