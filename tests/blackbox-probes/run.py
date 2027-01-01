#!/usr/bin/env python3
"""Runs the public-page probe modules on the real blackbox_exporter.

A module is configuration the exporter only interprets at probe time: a body
pattern that matches nothing, or a status list that admits an error page, looks
fine in review and in helm lint. Each target here is probed against a local
server answering as the healthy service does, which must pass, and as a broken
one would, which must fail.
"""
import http.server
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import yaml

VALUES = pathlib.Path(__file__).resolve().parents[2] / "tenants/platform/services/blackbox-exporter/values.yaml"



def preflight(methods):
    return {"Access-Control-Allow-Methods": methods}


def page(title, bundle=""):
    return f"<!doctype html><html><head><title>{title}</title></head><body>{bundle}</body></html>"


def frontend(title):
    bundle = '<script src="main.0123456789abcdef.js" type="module"></script>'
    return {
        "good": (200, {}, page(title, bundle)),
        "bad": {
            "another page": (200, {}, page("Welcome to nginx!", bundle)),
            "no production bundle": (200, {}, page(title)),
            "server error": (503, {}, page(title, bundle)),
        },
    }


def titled(title):
    return {
        "good": (200, {}, page(title)),
        "bad": {
            "another page": (200, {}, page("404 Not Found")),
            "server error": (502, {}, page(title)),
        },
    }


# (status, headers, body) per target.
CASES = {
    "container-prd-ingress": frontend("Container"),
    "authui-prd-ingress": frontend("Auth UI"),
    "usersui-prd-ingress": frontend("Users UI"),
    "rolesui-prd-ingress": frontend("Roles UI"),
    "usersrole-prd-ingress": {
        "good": (200, {}, '{"groups":["liveness","readiness"],"status":"UP"}'),
        "bad": {
            "reports down": (200, {}, '{"status":"DOWN"}'),
            "unavailable": (503, {}, '{"status":"UP"}'),
        },
    },
    "profile-service-prd-ingress": {
        "good": (200, preflight("GET, POST, PUT, DELETE, HEAD, PATCH, OPTIONS"), ""),
        "bad": {
            "usersrole answering instead": (200, preflight("GET,POST,PUT,DELETE,HEAD,PATCH,OPTIONS"), ""),
            "backend down": (503, {}, ""),
            "origin refused": (403, {}, "Invalid CORS request"),
        },
    },
    "identity-service-prd-ingress": {
        "good": (200, preflight("GET, POST, PUT, DELETE, HEAD, PATCH, OPTIONS"), ""),
        "bad": {
            "usersrole answering instead": (200, preflight("GET,POST,PUT,DELETE,HEAD,PATCH,OPTIONS"), ""),
            "backend down": (503, {}, ""),
            "origin refused": (403, {}, "Invalid CORS request"),
        },
    },
    "servicediscovery-prd-ingress": {
        "good": (200, {}, "Service is healthy"),
        "bad": {
            "another answer": (200, {}, page("Container")),
            "unavailable": (503, {}, "Service is healthy"),
        },
    },
    "fwb-map-prd-page": titled("World map"),
    "crew-console-prd-page": titled("Crew control"),
}
# A redirect to a page that would pass must not pass.
for case in CASES.values():
    case["bad"]["redirect"] = (302, {"Location": "/good"}, "")


class Handler(http.server.BaseHTTPRequestHandler):
    def answer(self):
        url = urllib.parse.urlsplit(self.path)
        target, case = urllib.parse.unquote(url.path).strip("/").split("/", 1) if url.path != "/good" else (self.server.redirected, "good")
        entry = CASES[target]
        status, headers, body = entry["good"] if case == "good" else entry["bad"][case]
        self.server.redirected = target
        data = body.encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_OPTIONS = answer

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def fetch(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.read().decode()


def main():
    exporter = shutil.which("blackbox_exporter")
    if not exporter:
        sys.exit("blackbox_exporter not found: https://github.com/prometheus/blackbox_exporter/releases")
    values = yaml.safe_load(VALUES.read_text())
    modules = values["config"]["modules"]
    targets = {t["name"]: t for t in values["serviceMonitor"]["targets"]}
    public = {n for n, t in targets.items() if t.get("additionalMetricsRelabels", {}).get("env") == "prd"}
    if public != set(CASES):
        sys.exit(f"targets without a case, or cases without a target: {sorted(public ^ set(CASES))}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        config = pathlib.Path(tmp) / "blackbox.yaml"
        config.write_text(yaml.safe_dump({"modules": modules}))
        listen = f"127.0.0.1:{free_port()}"
        process = subprocess.Popen(
            [exporter, f"--config.file={config}", f"--web.listen-address={listen}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(50):
                try:
                    fetch(f"http://{listen}/-/healthy")
                    break
                except OSError:
                    if process.poll() is not None:
                        sys.exit("blackbox_exporter rejected the module config")
                    time.sleep(0.1)
            for name, entry in sorted(CASES.items()):
                for case in ["good", *entry["bad"]]:
                    query = urllib.parse.urlencode({
                        "module": targets[name]["module"],
                        "target": f"http://127.0.0.1:{server.server_port}/{name}/{urllib.parse.quote(case)}",
                    })
                    passed = "\nprobe_success 1\n" in fetch(f"http://{listen}/probe?{query}")
                    if passed != (case == "good"):
                        failures.append(f"{name}: {case!r} {'passed' if passed else 'failed'}")
                    print(f"{'ok  ' if passed == (case == 'good') else 'FAIL'} {name}: {case} -> {'pass' if passed else 'fail'}")
        finally:
            process.terminate()
            process.wait()
            server.shutdown()
    if failures:
        sys.exit("\n".join(failures))


if __name__ == "__main__":
    main()
