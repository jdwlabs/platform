#!/usr/bin/env python3
"""Push each fixture to its own Loki tenant and compare the notices raised."""
import json
import pathlib
import sys
import time
import urllib.parse
import urllib.request

import yaml

HERE = pathlib.Path(__file__).resolve().parent
RULES = HERE.parents[1] / "tenants/platform/services/loki/postInstall/rules-litellm.yaml"

RETIRED = ("LiteLLMModelRetired", "vendor/old-model")


def not_found(group):
    return ("LiteLLMModelNotFound", group)


def primary(group):
    return ("LiteLLMPrimaryModelGone", group)


EXPECTED = {
    "dead_primary_404": {primary("a404")},
    "dead_primary_410": {primary("a410")},
    "dead_primary_404_other_provider": {primary("o404")},
    "dead_first_fallback_404": {not_found("b404-fb1")},
    "dead_first_fallback_410": {RETIRED},
    "dead_last_fallback_404": {not_found("d404-fb1")},
    "dead_last_fallback_410": {RETIRED},
    # Three dead models, three names; none of them twice.
    "all_dead_404": {not_found("c404"), not_found("c404-fb1"), not_found("c404-fb2")},
    "all_dead_410": {RETIRED},
    "all_dead_410_stream": {RETIRED},
    "all_dead_404_other_provider": {primary("x404")},
    "all_dead_410_other_provider": {primary("x410")},
    "broken_primary_500": set(),
    "rate_limited_primary": set(),
    "unknown_model": set(),
    "lines_that_must_not_match": set(),
}


def call(base, path, tenant, data=None):
    request = urllib.request.Request(
        base + path, data, {"X-Scope-OrgID": tenant, "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def wait_ready(base):
    for _ in range(90):
        try:
            call(base, "/ready", "ready")
            return
        except OSError:
            time.sleep(1)
    sys.exit("Loki did not become ready")


def main(base):
    groups = yaml.safe_load(yaml.safe_load(RULES.read_text())["data"]["litellm.yaml"])["groups"]
    rules = [rule for group in groups for rule in group["rules"]]
    fixtures = {path.stem: path for path in (HERE / "fixtures").glob("*.txt")}
    if set(fixtures) != set(EXPECTED):
        sys.exit(f"fixtures and expectations differ: {set(fixtures) ^ set(EXPECTED)}")
    wait_ready(base)

    failed = False
    for name, expected in sorted(EXPECTED.items()):
        start = time.time_ns() - 10**9
        values = [[str(start + i), line] for i, line in enumerate(fixtures[name].read_text().splitlines())]
        stream = {"namespace": "ai-sre", "container": "litellm"}
        body = json.dumps({"streams": [{"stream": stream, "values": values}]}).encode()
        call(base, "/loki/api/v1/push", name, body)

        raised = set()
        for rule in rules:
            query = urllib.parse.urlencode({"query": rule["expr"]})
            result = json.loads(call(base, "/loki/api/v1/query?" + query, name))["data"]["result"]
            for series in result:
                labels = series["metric"]
                raised.add((rule["alert"], labels.get("model_group") or labels.get("model")))

        ok = raised == expected
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {sorted(raised) or 'no notice'}")
        if not ok:
            print(f"     expected {sorted(expected) or 'no notice'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main(sys.argv[1])
