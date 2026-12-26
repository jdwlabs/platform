# ADR: truenas-prometheus-exporter renews its own session

Status: accepted. Replaces one rule of the addendum in
[ADR-0025](0025-truenas-metrics-what-the-graphite-push-can-and-cannot-carry.md):
"dials once, authenticates once, and never retries for the life of the
process". Everything else in that record stands.

## Problem

TrueNAS stops honouring a session 30 days after its login. It leaves the
WebSocket open and answers every call with `ENOTAUTHENTICATED`. An exporter
that logs in once per process therefore loses every metric 30 days after it
starts, and only a restart brings them back. The only alerts were the
per-collector warnings, which do not reach Discord, so it went unnoticed for
weeks. A socket lost to a NAS reboot was never reopened either.

## Decision

The exporter keeps one session and replaces it when:

| Reason | When |
|---|---|
| planned renewal | the session is 14 days old |
| session expired | a call returns `ENOTAUTHENTICATED` |
| connection lost | 5 minutes after the socket fails |
| no session | the start-up login did not succeed |

Limits, which carry ADR-0025's finding that an authentication attempt is a
mutation:

- **A rejected API key is never tried again** by that process.
- At most one attempt per 2 hours, whatever the reason, including failures to
  reach the NAS that spend no credential. So at most 13 attempts in the first
  24 hours of a process.
- The old session keeps serving until the new one is logged in.
- The 5 minute wait after a lost socket is for a rebooting NAS: any error
  answered to a login call is treated as a rejection, and a middleware that is
  still starting must not be asked.

A scrape never causes a login; a timer does.

The NAS closes a WebSocket that carries nothing for 60 seconds, and scrapes are
5 minutes apart, so the exporter calls `core.ping` every 20 seconds. Without it
the session is gone before the next scrape and stays gone until a login is
allowed again. The probes used to hide this, because they read `/metrics` every
few seconds.

A process restart is still an attempt, with no 2 hour gap, and forgets an
earlier rejection. The exporter does not exit over a failed login, and does not
read a failed socket again (the WebSocket library panics if it is read often
enough). The pod's probes check that the port accepts connections and do not
read `/metrics`, because that calls the NAS and a slow NAS would restart the
pod into another login.

## Signals

- `truenas_exporter_dial_ok` is 0 when no login has ever succeeded or the key
  has been rejected since. A renewal that cannot reach the NAS leaves it at 1.
- `truenas_exporter_last_login_success` is the outcome of the latest attempt.
- `truenas_exporter_session_start_time_seconds` is when the current session
  logged in.
- `TrueNASExporterLoginFailing` warns when attempts have failed for 5 hours and
  the key has not been rejected.
- `TrueNASExporterAllCollectorsFailing` pages when nothing can be read for 15
  minutes while the exporter is up.

## Consequences

- A NAS that is down when an attempt is made delays recovery by up to 2 hours.
- A key rejected at a planned renewal pages at once, while the old session
  still has up to 16 days of metrics left in it.
- A login whose connection drops before the answer counts as a connection
  failure, not a rejection, and is tried again 2 hours later.

## Not chosen

- **Restarting the pod on a schedule**: every restart is an attempt that no
  in-process limit can see.
- **Reconnecting from the scrape path**: ties the number of attempts to the
  number of scrapes and probes.
