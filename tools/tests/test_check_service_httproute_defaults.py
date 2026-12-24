#!/usr/bin/env python3
"""Regression tests for tools/check-service-httproute-defaults.py.

Run with:

    python3 -m unittest discover -s tools/tests -t tools/tests
"""
import importlib.util
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_service_httproute_defaults", TOOLS_DIR / "check-service-httproute-defaults.py"
)
checker = importlib.util.module_from_spec(_spec)
sys.modules["check_service_httproute_defaults"] = checker
_spec.loader.exec_module(checker)

EXPLICIT = """
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: app
  namespace: app
spec:
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: platform-gateway
      namespace: nginx-gateway
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
          headers:
            - type: Exact
              name: x-env
              value: prd
      backendRefs:
        - group: ""
          kind: Service
          name: app
          port: 80
          weight: 1
"""

# Every field below is defaulted by the Gateway API CRD, at rule level and
# again under the backendRef, so dropping any one line must fail the check.
EXPLICIT_FILTERS = """
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: app
  namespace: app
spec:
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: gw
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      retry:
        attempts: 3
      sessionPersistence:
        type: Cookie
        cookie:
          lifetimeType: Session
          path: /
      filters:
        - type: RequestRedirect
          requestRedirect:
            scheme: https
            statusCode: 301
        - type: RequestMirror
          requestMirror:
            backendRef:
              group: ""
              kind: Service
              name: mirror
              port: 80
            fraction:
              numerator: 10
              denominator: 100
        - type: ExternalAuth
          externalAuth:
            backendRef:
              group: ""
              kind: Service
              name: auth
              port: 80
        - type: CORS
          cors:
            allowMethods:
              - GET
            maxAge: 5
      backendRefs:
        - group: ""
          kind: Service
          name: app
          port: 80
          weight: 1
          filters:
            - type: RequestRedirect
              requestRedirect:
                scheme: https
                statusCode: 301
            - type: RequestMirror
              requestMirror:
                backendRef:
                  group: ""
                  kind: Service
                  name: mirror
                  port: 80
                fraction:
                  numerator: 10
                  denominator: 100
            - type: ExternalAuth
              externalAuth:
                backendRef:
                  group: ""
                  kind: Service
                  name: auth
                  port: 80
            - type: CORS
              cors:
                allowMethods:
                  - GET
                maxAge: 5
"""


class CheckerHarness(unittest.TestCase):
    """Runs the checker against a synthetic tenants/ tree instead of this repo."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def write(self, relpath: str, text: str) -> None:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")

    def violations(self) -> list[str]:
        return checker.find_violations(self.root)

    def route_without(self, needle: str) -> str:
        lines = EXPLICIT.splitlines()
        return "\n".join(line for line in lines if needle not in line) + "\n"

    def route_dropping(self, needle: str, occurrence: int = 0) -> str:
        """Drops the nth line that equals `needle`, indentation included, so a
        field two blocks share can be removed from one of them only."""
        lines = EXPLICIT_FILTERS.splitlines()
        seen = 0
        for i, line in enumerate(lines):
            if line == needle:
                if seen == occurrence:
                    del lines[i]
                    return "\n".join(lines) + "\n"
                seen += 1
        raise AssertionError(f"no line {needle!r} in the filter fixture")

    def assert_fails(self, text: str, expected: str) -> None:
        self.write("tenants/platform/services/app/postInstall/httproute.yaml", text)
        violations = self.violations()
        self.assertTrue(
            any(expected in v for v in violations),
            f"expected a violation containing {expected!r}, got {violations}",
        )

    def assert_dropping_fails(self, needle: str, expected: str, occurrence: int = 0) -> None:
        self.assert_fails(self.route_dropping(needle, occurrence), expected)

    def route_replacing(self, old: str, new: str) -> str:
        """Swaps one block of the filter fixture for a sparser one, keeping the
        rest explicit: dropping the last key of a block would leave it null, and
        a null block is pruned rather than defaulted."""
        text = EXPLICIT_FILTERS.replace(old, new, 1)
        if text == EXPLICIT_FILTERS:
            raise AssertionError(f"fixture has no block {old!r}")
        return text

    def test_fully_explicit_route_passes(self):
        self.write("tenants/platform/services/app/postInstall/httproute.yaml", EXPLICIT)
        self.assertEqual(self.violations(), [])

    def test_missing_parent_ref_group_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without("group: gateway.networking.k8s.io"),
        )
        self.assertTrue(any("parentRefs[0].group" in v for v in self.violations()))

    def test_missing_parent_ref_kind_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without("kind: Gateway"),
        )
        self.assertTrue(any("parentRefs[0].kind" in v for v in self.violations()))

    def test_rule_without_matches_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            """
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata: {name: app, namespace: app}
            spec:
              parentRefs:
                - {group: gateway.networking.k8s.io, kind: Gateway, name: gw}
              rules:
                - backendRefs:
                    - {group: "", kind: Service, name: app, port: 80, weight: 1}
            """,
        )
        self.assertTrue(any("rules[0].matches" in v for v in self.violations()))

    def test_match_without_path_fails(self):
        # The apiserver defaults a missing match path to PathPrefix "/", so a
        # method-only match is just as sparse as no match at all.
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            """
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata: {name: app, namespace: app}
            spec:
              parentRefs:
                - {group: gateway.networking.k8s.io, kind: Gateway, name: gw}
              rules:
                - matches:
                    - method: POST
                  backendRefs:
                    - {group: "", kind: Service, name: app, port: 80, weight: 1}
            """,
        )
        self.assertTrue(any("matches[0].path" in v for v in self.violations()))

    def test_path_without_type_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without("type: PathPrefix"),
        )
        self.assertTrue(any("path.type" in v for v in self.violations()))

    def test_header_match_without_type_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without("type: Exact"),
        )
        self.assertTrue(any("headers[0].type" in v for v in self.violations()))

    def test_backend_ref_without_weight_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without("weight: 1"),
        )
        self.assertTrue(any("backendRefs[0].weight" in v for v in self.violations()))

    def test_backend_ref_without_core_group_fails(self):
        # An empty-string group is the defaulted value and must be written out;
        # an absent key is what the apiserver fills in.
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without('group: ""'),
        )
        self.assertTrue(any("backendRefs[0].group" in v for v in self.violations()))

    def test_backend_ref_without_kind_fails(self):
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            self.route_without("kind: Service"),
        )
        self.assertTrue(any("backendRefs[0].kind" in v for v in self.violations()))

    def test_route_in_multi_document_file_is_checked(self):
        self.write(
            "tenants/acme/services/app/postInstall/all.yaml",
            "apiVersion: v1\nkind: Service\nmetadata: {name: app}\n---\n"
            + self.route_without("weight: 1"),
        )
        self.assertTrue(any("backendRefs[0].weight" in v for v in self.violations()))

    def test_other_kinds_are_ignored(self):
        self.write(
            "tenants/platform/services/app/postInstall/gateway.yaml",
            """
            apiVersion: gateway.networking.k8s.io/v1
            kind: Gateway
            metadata: {name: gw}
            spec:
              listeners: []
            """,
        )
        self.assertEqual(self.violations(), [])

    def test_route_outside_services_is_ignored(self):
        # Deployment-repo routes are diffed server-side, so they may stay sparse.
        self.write("helm-charts/example/templates/httproute.yaml", self.route_without("weight: 1"))
        self.assertEqual(self.violations(), [])

    def test_route_without_rules_fails(self):
        # The apiserver defaults a missing rules key to a catch-all rule, so the
        # stored object would not match what this repo renders.
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            """
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata: {name: app, namespace: app}
            spec:
              parentRefs:
                - {group: gateway.networking.k8s.io, kind: Gateway, name: gw}
            """,
        )
        self.assertTrue(any(v.endswith("spec.rules") for v in self.violations()))

    def test_explicit_empty_matches_pass(self):
        # Only an absent key is defaulted: matches: [] is stored as written.
        self.write(
            "tenants/platform/services/app/postInstall/httproute.yaml",
            """
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata: {name: app, namespace: app}
            spec:
              parentRefs:
                - {group: gateway.networking.k8s.io, kind: Gateway, name: gw}
              rules:
                - matches: []
                  backendRefs:
                    - {group: "", kind: Service, name: app, port: 80, weight: 1}
            """,
        )
        self.assertEqual(self.violations(), [])

    def test_explicit_filters_pass(self):
        self.write("tenants/platform/services/app/postInstall/httproute.yaml", EXPLICIT_FILTERS)
        self.assertEqual(self.violations(), [])

    def test_redirect_without_status_code_fails(self):
        self.assert_dropping_fails(
            "            statusCode: 301", "rules[0].filters[0].requestRedirect.statusCode"
        )

    def test_redirect_without_status_code_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            "                statusCode: 301",
            "rules[0].backendRefs[0].filters[0].requestRedirect.statusCode",
        )

    def test_mirror_backend_ref_without_group_fails(self):
        self.assert_dropping_fails(
            '              group: ""', "rules[0].filters[1].requestMirror.backendRef.group"
        )

    def test_mirror_backend_ref_without_kind_fails(self):
        self.assert_dropping_fails(
            "              kind: Service", "rules[0].filters[1].requestMirror.backendRef.kind"
        )

    def test_mirror_backend_ref_without_group_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            '                  group: ""',
            "rules[0].backendRefs[0].filters[1].requestMirror.backendRef.group",
        )

    def test_mirror_backend_ref_without_kind_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            "                  kind: Service",
            "rules[0].backendRefs[0].filters[1].requestMirror.backendRef.kind",
        )

    def test_mirror_fraction_without_denominator_fails(self):
        self.assert_dropping_fails(
            "              denominator: 100", "rules[0].filters[1].requestMirror.fraction.denominator"
        )

    def test_mirror_fraction_without_denominator_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            "                  denominator: 100",
            "rules[0].backendRefs[0].filters[1].requestMirror.fraction.denominator",
        )

    def test_external_auth_backend_ref_without_group_fails(self):
        # The second group line belongs to the ExternalAuth filter.
        self.assert_dropping_fails(
            '              group: ""',
            "rules[0].filters[2].externalAuth.backendRef.group",
            occurrence=1,
        )

    def test_external_auth_backend_ref_without_kind_fails(self):
        self.assert_dropping_fails(
            "              kind: Service",
            "rules[0].filters[2].externalAuth.backendRef.kind",
            occurrence=1,
        )

    def test_external_auth_backend_ref_without_group_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            '                  group: ""',
            "rules[0].backendRefs[0].filters[2].externalAuth.backendRef.group",
            occurrence=1,
        )

    def test_external_auth_backend_ref_without_kind_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            "                  kind: Service",
            "rules[0].backendRefs[0].filters[2].externalAuth.backendRef.kind",
            occurrence=1,
        )

    def test_cors_without_max_age_fails(self):
        self.assert_dropping_fails("            maxAge: 5", "rules[0].filters[3].cors.maxAge")

    def test_cors_without_max_age_fails_in_backend_ref(self):
        self.assert_dropping_fails(
            "                maxAge: 5", "rules[0].backendRefs[0].filters[3].cors.maxAge"
        )

    def test_retry_without_attempts_fails(self):
        # `retry:` with nothing under it parses as null and is pruned, so the
        # sparse form has to be an empty mapping for the apiserver to fill in.
        self.assert_fails(
            self.route_replacing("      retry:\n        attempts: 3\n", "      retry: {}\n"),
            "rules[0].retry.attempts",
        )

    def test_session_persistence_without_type_fails(self):
        self.assert_dropping_fails("        type: Cookie", "rules[0].sessionPersistence.type")

    def test_session_persistence_cookie_without_lifetime_type_fails(self):
        self.assert_dropping_fails(
            "          lifetimeType: Session", "rules[0].sessionPersistence.cookie.lifetimeType"
        )

    def test_session_persistence_cookie_without_path_fails(self):
        self.assert_dropping_fails("          path: /", "rules[0].sessionPersistence.cookie.path")

    def test_this_repo_passes(self):
        self.assertEqual(checker.find_violations(checker.REPO_ROOT), [])


if __name__ == "__main__":
    unittest.main()
