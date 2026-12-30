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

def gone(*groups):
    return {("LiteLLMModelGone", group) for group in groups}


SRE_FALLBACKS = ["sre-investigator-fb1", "sre-investigator-fb2", "sre-investigator-local"]
PR_FALLBACKS = ["pr-reviewer-fb1", "pr-reviewer-fb2"]

# One notice for each dead model, and none for any other failure.
EXPECTED = {
    "dead_primary_404": gone("sre-investigator"),
    "dead_primary_410": gone("pr-reviewer"),
    "dead_primary_twice": gone("pr-reviewer"),
    "dead_first_fallback_404": gone("pr-reviewer-fb1"),
    "dead_first_fallback_410": gone("sre-investigator-fb1"),
    "dead_two_fallbacks": gone(*SRE_FALLBACKS[:2]),
    "dead_two_fallbacks_none_left": gone(*PR_FALLBACKS),
    "all_dead_404": gone("sre-investigator", *SRE_FALLBACKS),
    "all_dead_410": gone("pr-reviewer", *PR_FALLBACKS),
    "dead_fallback_messages": gone("pr-reviewer-fb1"),
    "limited_key_dead": gone("sre-investigator", "sre-investigator-fb1"),
    "limited_key_denied": set(),
    "rate_limited_primary": set(),
    "rate_limited_fallback": set(),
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
                raised.add((rule["alert"], labels.get("model_group")))

        ok = raised == expected
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {sorted(raised) or 'no notice'}")
        if not ok:
            print(f"     expected {sorted(expected) or 'no notice'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main(sys.argv[1])
