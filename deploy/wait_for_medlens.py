"""Check the Azure relay without starting a scrape or opening a browser."""

from datetime import datetime, time, timedelta
import json
import os
import socket
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
OPENING = time(7, 30)
LAST_START = time(22, 0)
# The vendor worker is capped at 25 minutes. Leave 90 minutes before the
# 00:30 IST nightly shutdown so a delayed evening dispatch still has time.
VENDOR_SALT_LAST_START = time(23, 0)
RETRY_MINUTES = (0, 30, 90)
ORIGINS = {"https://seller.mymedisaathi.com", "https://api.mymedisaathi.com"}
TASKS = {"hot", "daily", "discovery", "catalogue", "vendor-salt"}
AUDIENCE = "https://api.mymedisaathi.com/_ops/medlens"
GATEWAY_ERRORS = {502, 503, 504, 521, 522, 523, 524}


class RelayUnavailable(RuntimeError):
    """The scheduled worker can check the relay again later."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep the workflow identity token on its intended origin.
        return None


def read_response(opener, request):
    try:
        response = opener.open(request, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        payload = response.read(65536)
        try:
            body = json.loads(payload)
        except ValueError:
            body = None
        return response.code, body if isinstance(body, dict) else {}


def probe_relay(opener, endpoint, token_url, request_token):
    # Obtain a fresh, short-lived token after each wait.
    url = f"{token_url}&{urlencode({'audience': AUDIENCE})}"
    try:
        code, body = read_response(opener, Request(url, headers={"Authorization": f"Bearer {request_token}"}))
    except (URLError, TimeoutError, ConnectionError) as error:
        raise RuntimeError("GitHub identity request failed.") from error
    token = body.get("value")
    if code != 200 or not token:
        raise RuntimeError(f"GitHub identity request failed (HTTP {code}).")

    try:
        code, body = read_response(opener, Request(endpoint, headers={"Authorization": f"Bearer {token}"}))
    except URLError as error:
        if isinstance(error.reason, (TimeoutError, ConnectionError, socket.gaierror)):
            raise RelayUnavailable("Azure relay connection failed.") from error
        raise RuntimeError("Azure relay request failed.") from error
    except (TimeoutError, ConnectionError) as error:
        raise RelayUnavailable("Azure relay connection failed.") from error

    status = body.get("status")
    if code == 409 and status == "no matching trigger for this run":
        return
    if code == 200 and status in ("running", "success", "failure"):
        return
    if code in GATEWAY_ERRORS and status != "identity provider unavailable":
        raise RelayUnavailable(f"Azure relay unavailable (HTTP {code}).")
    raise RuntimeError(f"Azure relay rejected the readiness check (HTTP {code}).")


def wait_for_relay(probe, now, wait, *, task=None):
    started = now()
    opening = datetime.combine(started.date(), OPENING, tzinfo=IST)
    last_start = VENDOR_SALT_LAST_START if task == "vendor-salt" else LAST_START
    cutoff = datetime.combine(started.date(), last_start, tzinfo=IST)
    if started >= cutoff or opening > started + timedelta(minutes=RETRY_MINUTES[-1]):
        raise RuntimeError(
            f"Scheduled {task or 'MedLens'} job started at {started:%H:%M} IST "
            f"outside its same-day IST window ({OPENING:%H:%M}–{last_start:%H:%M}). "
            "No Azure relay probe or scrape was started."
        )
    planned = None
    for minutes in RETRY_MINUTES:
        run_at = max(started + timedelta(minutes=minutes), opening)
        if run_at > started + timedelta(minutes=RETRY_MINUTES[-1]) or run_at >= cutoff:
            break
        if run_at == planned:
            continue
        planned = run_at
        remaining = (run_at - now()).total_seconds()
        if remaining > 0:
            print(f"Next Azure readiness check at {run_at:%I:%M %p} IST.", flush=True)
            wait(remaining)
        if now() >= cutoff:
            break
        try:
            probe()
        except RelayUnavailable as error:
            print(error, file=sys.stderr, flush=True)
        else:
            ready_at = now()
            if ready_at >= cutoff:
                break
            print(f"Azure relay ready at {ready_at:%I:%M %p} IST.")
            return
    raise RuntimeError("No Azure relay readiness within this run's same-day IST window.")


def main():
    origin = os.environ["MEDLENS_RELAY_ORIGIN"]
    task = os.environ["TASK"]
    if origin not in ORIGINS or task not in TASKS:
        raise RuntimeError("Invalid scheduled MedLens relay origin or task.")

    opener = build_opener(NoRedirect())
    endpoint = f"{origin}/_ops/medlens/{task}"
    token_url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    request_token = os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]

    def probe():
        probe_relay(opener, endpoint, token_url, request_token)

    wait_for_relay(probe, lambda: datetime.now(IST), sleep, task=task)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, KeyError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
