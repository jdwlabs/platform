#!/usr/bin/env python3
"""Check the Vault audit silence rule against synthetic log histories."""
import json
import pathlib
import sys
import time
import urllib.parse

import yaml

from check import HERE, call, wait_ready

RULES = HERE.parents[1] / "tenants/platform/services/loki/postInstall/rules-vault.yaml"

AUDIT = '{"time":"2000-01-01T00:00:00Z","type":"response","request":{"path":"sys/mounts"}}'
REQUEST = '{"time":"2000-01-01T00:00:00Z","type":"request","request":{"path":"sys/mounts"}}'
SERVER = "2000-01-01T00:00:00.000Z [INFO]  core: successful mount: type=kv"

# Each history is (minutes ago, line); the flag says whether the rule should fire.
CASES = {
    "no_audit_lines": ([(60, SERVER), (1, SERVER)], False),
    "audit_current": ([(60, AUDIT), (1, AUDIT)], False),
    "only_requests_recently": ([(60, AUDIT), (1, REQUEST)], False),
    "last_line_9_minutes_ago": ([(60, AUDIT), (9, AUDIT)], False),
    "last_line_12_minutes_ago": ([(60, AUDIT), (12, REQUEST), (1, SERVER)], True),
    "only_line_23_hours_ago": ([(23 * 60, AUDIT)], True),
    "only_line_25_hours_ago": ([(25 * 60, AUDIT)], False),
}


def query(base, tenant, expr):
    params = urllib.parse.urlencode({"query": expr})
    return json.loads(call(base, "/loki/api/v1/query?" + params, tenant))["data"]["result"]


def wait_visible(base, tenant, lines):
    # Loki does not search memory for lines this old, so a case that expects
    # silence would pass before its lines can be found at all.
    for _ in range(60):
        result = query(base, tenant, 'sum(count_over_time({namespace="vault"}[3d]))')
        if result and int(result[0]["value"][1]) == lines:
            return
        time.sleep(0.5)
    sys.exit(f"{tenant}: the pushed lines never became searchable")


def main(base):
    groups = yaml.safe_load(yaml.safe_load(RULES.read_text())["data"]["vault.yaml"])["groups"]
    (rule,) = [rule for group in groups for rule in group["rules"]]
    wait_ready(base)

    # Only critical reaches a person directly, and without the wait one late batch of lines pages.
    settings = (rule["labels"]["severity"], rule.get("for"))
    failed = settings != ("critical", "5m")
    print(f"{'FAIL' if failed else 'ok  '} severity and wait: {settings}")
    for name, (history, _) in CASES.items():
        tenant = "vault-" + name
        now = time.time_ns()
        values = [[str(now - minutes * 60 * 10**9), line] for minutes, line in history]
        stream = {"namespace": "vault", "container": "vault"}
        body = json.dumps({"streams": [{"stream": stream, "values": values}]}).encode()
        call(base, "/loki/api/v1/push", tenant, body)

    call(base, "/flush", "vault", b"")
    for name, (history, expected) in CASES.items():
        tenant = "vault-" + name
        wait_visible(base, tenant, len(history))
        fired = bool(query(base, tenant, rule["expr"]))
        failed |= fired != expected
        print(f"{'ok  ' if fired == expected else 'FAIL'} {name}: {'fires' if fired else 'silent'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main(sys.argv[1])
