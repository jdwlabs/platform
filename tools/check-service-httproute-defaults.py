#!/usr/bin/env python3
"""Require every service HTTPRoute to spell out the fields the apiserver defaults.

Service apps are diffed client-side, which does not apply the Gateway API
CRD defaults. A route that leaves out a parentRef group/kind, a backendRef
group/kind/weight, its rule matches, or a defaulted filter, retry or
sessionPersistence field is stored with those filled in, and the gap reads as
permanent drift. The fix used to be ignoring those paths in
services-appset.yaml, but under RespectIgnoreDifferences an ignored path is
also replaced with the live value before the apply: an existing route whose
matches or weights changed in git diffed clean, synced green, and kept
routing the old way. With the ignores gone, the render has to equal the
stored object, so the defaults have to be written out.

Scope is HTTPRoute documents under tenants/*/services/. Deployment-repo
routes are diffed server-side, which resolves the defaults itself, and
routes a remote chart renders are not visible without a render; one of
those left sparse shows up as OutOfSync, not as a silent no-op.

Usage:
    python3 tools/check-service-httproute-defaults.py

Exit codes: 0 = every service HTTPRoute is explicit; 1 = at least one
defaulted field is missing.
"""
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

YAML_SUFFIXES = (".yaml", ".yml")


def _missing(obj: dict, keys: tuple[str, ...], where: str) -> list[str]:
    return [f"{where}.{key}" for key in keys if key not in obj]


def filter_violations(filters, where: str) -> list[str]:
    """Defaults inside filters, checked at rule level and under each backendRef.

    A block that is absent or null is pruned rather than defaulted, so only a
    block that is really there gets checked.
    """
    found = []
    for i, flt in enumerate(filters or []):
        if not isinstance(flt, dict):
            continue
        fwhere = f"{where}[{i}]"
        redirect = flt.get("requestRedirect")
        if isinstance(redirect, dict):
            found += _missing(redirect, ("statusCode",), f"{fwhere}.requestRedirect")
        mirror = flt.get("requestMirror")
        if isinstance(mirror, dict):
            backend = mirror.get("backendRef")
            if isinstance(backend, dict):
                found += _missing(backend, ("group", "kind"), f"{fwhere}.requestMirror.backendRef")
            fraction = mirror.get("fraction")
            if isinstance(fraction, dict):
                found += _missing(fraction, ("denominator",), f"{fwhere}.requestMirror.fraction")
        external = flt.get("externalAuth")
        if isinstance(external, dict):
            backend = external.get("backendRef")
            if isinstance(backend, dict):
                found += _missing(backend, ("group", "kind"), f"{fwhere}.externalAuth.backendRef")
        cors = flt.get("cors")
        if isinstance(cors, dict):
            found += _missing(cors, ("maxAge",), f"{fwhere}.cors")
    return found


def route_violations(route: dict) -> list[str]:
    spec = route.get("spec") or {}
    found = []
    for i, ref in enumerate(spec.get("parentRefs") or []):
        found += _missing(ref, ("group", "kind"), f"parentRefs[{i}]")
    # An absent rules key is defaulted to a catch-all rule; an explicit empty
    # list is stored as written, so only a null or missing key counts.
    rules = spec.get("rules")
    if rules is None:
        found.append("rules")
    for r, rule in enumerate(rules or []):
        where = f"rules[{r}]"
        # Same distinction: matches: [] survives, an absent key does not.
        matches = rule.get("matches")
        if matches is None:
            found.append(f"{where}.matches")
        for m, match in enumerate(matches or []):
            mwhere = f"{where}.matches[{m}]"
            path = match.get("path")
            if path is None:
                found.append(f"{mwhere}.path")
            else:
                found += _missing(path, ("type", "value"), f"{mwhere}.path")
            for field in ("headers", "queryParams"):
                for h, item in enumerate(match.get(field) or []):
                    found += _missing(item, ("type",), f"{mwhere}.{field}[{h}]")
        found += filter_violations(rule.get("filters"), f"{where}.filters")
        retry = rule.get("retry")
        if isinstance(retry, dict):
            found += _missing(retry, ("attempts",), f"{where}.retry")
        session = rule.get("sessionPersistence")
        if isinstance(session, dict):
            found += _missing(session, ("type",), f"{where}.sessionPersistence")
            # cookie only exists for the Cookie type; a Header session has none.
            cookie = session.get("cookie")
            if isinstance(cookie, dict):
                found += _missing(cookie, ("lifetimeType", "path"), f"{where}.sessionPersistence.cookie")
        for b, backend in enumerate(rule.get("backendRefs") or []):
            found += _missing(backend, ("group", "kind", "weight"), f"{where}.backendRefs[{b}]")
            if isinstance(backend, dict):
                found += filter_violations(backend.get("filters"), f"{where}.backendRefs[{b}].filters")
    return found


def find_violations(root: Path) -> list[str]:
    violations = []
    for path in sorted((root / "tenants").glob("*/services/**/*")):
        if path.suffix not in YAML_SUFFIXES or not path.is_file():
            continue
        with path.open(encoding="utf-8") as fh:
            documents = list(yaml.safe_load_all(fh))
        for doc in documents:
            if not isinstance(doc, dict) or doc.get("kind") != "HTTPRoute":
                continue
            name = (doc.get("metadata") or {}).get("name", "?")
            rel = path.relative_to(root)
            violations += [f"{rel} ({name}): missing spec.{field}" for field in route_violations(doc)]
    return violations


def main() -> int:
    violations = find_violations(REPO_ROOT)
    if not violations:
        print("service-httproute-defaults: every service HTTPRoute is explicit")
        return 0
    print("SPARSE SERVICE HTTPROUTE — write out the value the apiserver would default:")
    for violation in violations:
        print(f"  {violation}")
    print(
        "\nDefaults: parentRefs group gateway.networking.k8s.io, kind Gateway;"
        ' backendRefs group "", kind Service, weight 1; a rule with no match'
        " gets matches: [{path: {type: PathPrefix, value: /}}]; a header or"
        " query param match gets type Exact; a filter gets requestRedirect"
        ' statusCode 302, requestMirror and externalAuth backendRef group ""'
        " kind Service, requestMirror fraction denominator 100 and cors"
        " maxAge 5; a rule gets retry attempts 1, sessionPersistence type"
        ' Cookie with cookie lifetimeType Session and cookie path "/".'
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
