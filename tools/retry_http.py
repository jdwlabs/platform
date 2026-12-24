"""HTTP downloads with bounded retries for transient upstream outages."""
import time
import argparse
import urllib.error
import urllib.request
from pathlib import Path

MAX_DURATION = 115
MAX_ATTEMPTS = 7
INITIAL_DELAY = 1


class DownloadOutage(RuntimeError):
    """A transient HTTP or connection failure persisted through the retry window."""


def fetch(url: str, timeout: float = 30, headers: dict | None = None) -> bytes:
    """Read an HTTP resource, retrying only transient server failures and timeouts."""
    started = time.monotonic()
    delay = INITIAL_DELAY
    last_error = None

    for attempt in range(MAX_ATTEMPTS):
        remaining = MAX_DURATION - (time.monotonic() - started)
        if remaining <= 0:
            break
        request = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=min(timeout, remaining)) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and not 500 <= exc.code <= 599:
                raise
            last_error = exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            last_error = exc

        if attempt + 1 == MAX_ATTEMPTS:
            break
        remaining = MAX_DURATION - (time.monotonic() - started)
        if remaining <= 0:
            break
        time.sleep(min(delay, remaining))
        delay *= 2

    raise DownloadOutage(
        f"upstream outage fetching {url}; transient failure persisted for "
        f"up to {MAX_DURATION}s: {last_error}"
    ) from last_error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        content = fetch(args.url, timeout=30)
    except (urllib.error.HTTPError, DownloadOutage) as exc:
        raise SystemExit(f"download failed: {exc}") from exc
    args.destination.write_bytes(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
