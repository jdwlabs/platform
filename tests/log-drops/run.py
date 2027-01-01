#!/usr/bin/env python3
"""Run the collector's Loki drop stages in a throwaway Alloy over sample lines."""
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml

IMAGE = "grafana/alloy:v1.23.0@sha256:b209f37fad4426ba7ce4bc9911a5b4db3d369502543558845c7d3699fd48fb74"
VALUES = pathlib.Path(__file__).resolve().parents[2] / "tenants/platform/services/monitoring/values.yaml"

REFUSED = "deletion is not available for this tenant"
TS = "ts=2000-01-01T00:00:00.000000001Z"
WARN = (f"level=warn {TS} caller=grpc_logging.go:76 method=/grpc.Compactor/GetCacheGenNumbers "
        f'duration=31.959µs msg=gRPC err="{REFUSED}"')
ERROR = (f'level=error {TS} caller=gennumber_loader.go:136 msg="error loading cache generation numbers" '
         f'err="rpc error: code = Unknown desc = {REFUSED}"')
DROPPED = [WARN, ERROR]

SEARCH = '{container="loki"} |= ' + json.dumps(ERROR)

KEPT = [
    WARN.replace(REFUSED, "context deadline exceeded"),
    WARN.replace("GetCacheGenNumbers", "GetDeleteRequests"),
    WARN.replace("level=warn", "level=error"),
    ERROR.replace(REFUSED, "open delete_requests.db: input/output error"),
    ERROR.replace("code = Unknown desc = " + REFUSED, "code = Unavailable desc = connection refused"),
    ERROR.replace("error loading", "error reloading"),
    f'level=error {TS} caller=compactor.go:1 msg="failed to apply retention" err="{REFUSED}"',
    # Loki logs every search with its text, escaped, so a search for the noise must survive.
    f"level=info {TS} caller=metrics.go:1 query={json.dumps(SEARCH)}",
]

# Only the Loki container in its own namespace is covered.
SOURCES = {
    "loki": ("monitoring", "loki", DROPPED + KEPT, KEPT),
    "other_container": ("monitoring", "loki-sc-rules", DROPPED, DROPPED),
    "other_namespace": ("jdwlabs-prd", "loki", DROPPED, DROPPED),
}

RECEIVED = re.compile(r'entry=("(?:[^"\\]|\\.)*")')


def config():
    stages = yaml.safe_load(VALUES.read_text())["podLogsViaLoki"]["extraLogProcessingStages"]
    targets = ",\n".join(
        f'{{__path__ = "/fx/{name}.log", namespace = "{namespace}", container = "{container}", source = "{name}"}}'
        for name, (namespace, container, _, _) in SOURCES.items()
    )
    return f"""
loki.source.file "fx" {{
  targets    = [{targets},]
  forward_to = [loki.process.drops.receiver]
}}

loki.process "drops" {{
{stages}
  forward_to = [loki.echo.out.receiver]
}}

loki.echo "out" {{ }}
"""


def received(log):
    entries = {name: [] for name in SOURCES}
    for line in log.splitlines():
        entry = RECEIVED.search(line)
        source = re.search(r'source=\\?"(\w+)', line)
        if entry and source:
            entries[source[1]].append(json.loads(entry[1]))
    return entries


def main():
    with tempfile.TemporaryDirectory() as tmp:
        fixtures = pathlib.Path(tmp)
        fixtures.chmod(0o755)
        (fixtures / "config.alloy").write_text(config())
        for name, (_, _, lines, _) in SOURCES.items():
            (fixtures / f"{name}.log").write_text("".join(line + "\n" for line in lines))
        for path in fixtures.iterdir():
            path.chmod(0o644)
        container = subprocess.check_output(
            ["docker", "run", "-d", "--memory", "256m", "-v", f"{tmp}:/fx:ro", IMAGE,
             "run", "--storage.path=/tmp/alloy", "/fx/config.alloy"], text=True).strip()
        try:
            expected = {name: kept for name, (_, _, _, kept) in SOURCES.items()}
            deadline, settled = time.time() + 60, 0
            # The expected lines alone are not enough: a line that should have gone may arrive last.
            while time.time() < deadline and settled < 6:
                time.sleep(0.5)
                result = subprocess.run(["docker", "logs", container], capture_output=True, text=True, check=True)
                got = received(result.stdout + result.stderr)
                settled = settled + 1 if all(len(got[n]) >= len(expected[n]) for n in expected) else 0
        finally:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    failed = False
    for name, kept in expected.items():
        ok = got[name] == kept
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: kept {len(got[name])} of {len(SOURCES[name][2])}, expected {len(kept)}")
        if not ok:
            print("  missing:", [line for line in kept if line not in got[name]])
            print("  extra:", [line for line in got[name] if line not in kept])
    if failed:
        print(result.stderr[-3000:])
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
