#!/usr/bin/env python3
"""Ask, from outside the cluster, whether alerting is alive.

Prometheus and Alertmanager run one replica each and can share a node with the
workloads they watch. When that node goes, the outage and the thing that would
have reported it go together, and the silence looks the same as a healthy
night. No rule inside the cluster can cover that.

The chart ships an alert called `Watchdog` that always fires. The route tree
drops it at `null` because it is noise to a person, but it is the one alert
whose absence means something: an active Watchdog in Alertmanager proves that
Prometheus is evaluating rules, that it can reach Alertmanager, and that
Alertmanager is up. Prometheus keeps re-sending it with a short expiry, so it
drops out within minutes of any of those stopping.

What it does not prove: that Alertmanager can reach Discord, or that anyone
read the message.

Exit status is the verdict:

  0  Watchdog is active
  1  alerting is down, or this check cannot tell. Both mean nobody would be
     told about an outage, so both are reported; the message says which
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DEFAULT_ENDPOINT = "https://alertmanager.jdwlabs.com"
ALERTNAME = "Watchdog"
DEFAULT_TIMEOUT_SECONDS = 15

# Five tries a minute apart. A rollout of either single replica leaves a gap of
# a minute or two, and a check that reports every rollout is one people learn
# to ignore.
DEFAULT_ATTEMPTS = 5
DEFAULT_INTERVAL_SECONDS = 60


class HeartbeatError(RuntimeError):
    """No live Watchdog was seen. The message says why, for a person to read."""


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fetch(endpoint: str, auth: tuple[str, str], timeout: float, opener) -> list:
    query = urllib.parse.urlencode({"active": "true", "filter": f'alertname="{ALERTNAME}"'})
    request = urllib.request.Request(f"{endpoint.rstrip('/')}/api/v2/alerts?{query}")
    creds = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    request.add_header("Authorization", f"Basic {creds}")
    try:
        with opener(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise HeartbeatError(
                f"Alertmanager refused this check's login (HTTP {exc.code}). Alerting may be fine, but nothing is checking it."
            ) from exc
        raise HeartbeatError(f"Alertmanager answered HTTP {exc.code}.") from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", None) or type(exc).__name__
        raise HeartbeatError(f"Alertmanager could not be reached: {reason}.") from exc
    try:
        alerts = json.loads(body)
    except ValueError as exc:
        raise HeartbeatError("Alertmanager's address answered with something that is not JSON.") from exc
    if not isinstance(alerts, list):
        raise HeartbeatError("Alertmanager's address answered with something that is not a list of alerts.")
    return alerts


def check(endpoint: str, auth: tuple[str, str], timeout: float = DEFAULT_TIMEOUT_SECONDS,
          opener=urllib.request.urlopen, now=lambda: datetime.now(timezone.utc)) -> str:
    """Return a description of the live Watchdog, or raise HeartbeatError."""
    # The name is matched again here so that a server ignoring `filter` cannot
    # pass some other alert off as the heartbeat.
    live = [
        a for a in fetch(endpoint, auth, timeout, opener)
        if isinstance(a, dict)
        and (a.get("labels") or {}).get("alertname") == ALERTNAME
        and a.get("endsAt")
        and parse_time(a["endsAt"]) > now()
    ]
    if not live:
        raise HeartbeatError(
            f"Alertmanager is up but has no live {ALERTNAME} alert, so Prometheus is not evaluating rules or cannot reach it."
        )
    return f"{ALERTNAME} is live, last refreshed {max(a.get('updatedAt', 'unknown') for a in live)}."


def check_with_retries(attempts: int, interval: float, run, sleep=time.sleep) -> str:
    for attempt in range(1, attempts + 1):
        try:
            return run()
        except HeartbeatError as exc:
            print(f"attempt {attempt}/{attempts}: {exc}", file=sys.stderr)
            if attempt == attempts:
                raise
            sleep(interval)
    raise ValueError("attempts must be at least 1")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check from outside the cluster that alerting is alive.")
    parser.add_argument("--endpoint", default=os.environ.get("ALERTMANAGER_URL") or DEFAULT_ENDPOINT)
    parser.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args(argv)
    if args.attempts < 1:
        parser.error("--attempts must be at least 1")

    user = os.environ.get("ALERTMANAGER_USER")
    password = os.environ.get("ALERTMANAGER_PASSWORD")
    if not user or not password:
        print("This check has no Alertmanager login, so nothing is watching alerting.")
        return 1
    try:
        print(check_with_retries(
            args.attempts, args.interval,
            lambda: check(args.endpoint, (user, password), args.timeout),
        ))
    except HeartbeatError as exc:
        # stdout carries the verdict alone: the workflow puts it in an issue.
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
