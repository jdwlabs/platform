#!/usr/bin/env python3
"""Check the truenas-csi refused-login rule against driver log lines."""
import json
import sys
import time

import yaml

from check import HERE, call, wait_ready
from check_vault import query

RULES = HERE.parents[1] / "tenants/platform/services/loki/postInstall/rules-truenas-csi.yaml"

# Captured from the deployed driver version against a mock NAS.
REJECTED = r'''E1229 00:52:44.284075       1 client.go:406] "TrueNAS authentication rejected"'''
ERROR = r'''E1229 00:52:44.279166       1 client.go:399] "TrueNAS authentication error" error="truenas: rpc error -32001: Method call error (data: {\"error\": 13, \"errname\": \"EACCES\", \"reason\": \"rejected by fake\"})"'''
CONNECTED = r'''I1229 00:52:40.268282       1 client.go:420] "Connected to TrueNAS"'''
LOST = r'''I1229 00:52:43.279833       1 client.go:445] "TrueNAS read error - connection lost" error="failed to read JSON message: failed to get reader: failed to read frame header: EOF"'''
STARTUP = r'''E1229 00:52:40.239429       1 main.go:59] "Failed to create driver" err="failed to connect to TrueNAS: truenas: authentication failed"'''
# Hand-written from the driver source: transport failures, which spend no login.
DIAL = r'''E0101 00:00:00.000000       1 client.go:367] "Failed to connect to TrueNAS" err="failed to WebSocket dial"'''
AUTH_READ = r'''E0101 00:00:00.000000       1 client.go:393] "TrueNAS auth read error" err="failed to read JSON message"'''

# Each case is (container, lines); the flag says whether the rule should fire.
CASES = {
    "healthy": ("csi-controller", [CONNECTED], False),
    "nas_unreachable": ("csi-node", [LOST, DIAL, AUTH_READ], False),
    "refused_controller": ("csi-controller", [LOST, REJECTED], True),
    "refused_node_rpc_error": ("csi-node", [ERROR], True),
    "refused_at_startup": ("csi-node", [REJECTED, STARTUP], True),
    "quoted_by_a_sidecar": ("csi-provisioner", [REJECTED], False),
}


def main(base):
    groups = yaml.safe_load(yaml.safe_load(RULES.read_text())["data"]["truenas-csi.yaml"])["groups"]
    (rule,) = [rule for group in groups for rule in group["rules"]]
    wait_ready(base)

    # A wait would let the retries run on before anyone hears of them.
    settings = (rule["labels"]["severity"], rule.get("for"))
    failed = settings != ("critical", None)
    print(f"{'FAIL' if failed else 'ok  '} severity and wait: {settings}")
    for name, (container, lines, expected) in CASES.items():
        tenant = "csi-" + name
        now = time.time_ns() - 10**9
        values = [[str(now + i), line] for i, line in enumerate(lines)]
        stream = {"namespace": "truenas-csi", "container": container}
        body = json.dumps({"streams": [{"stream": stream, "values": values}]}).encode()
        call(base, "/loki/api/v1/push", tenant, body)

        fired = bool(query(base, tenant, rule["expr"]))
        failed |= fired != expected
        print(f"{'ok  ' if fired == expected else 'FAIL'} {name}: {'fires' if fired else 'silent'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main(sys.argv[1])
