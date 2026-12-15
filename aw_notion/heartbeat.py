"""Dead-man signal: tell an external monitor that a sync completed.

health.py runs inside the sync, so it can't report that the sync itself stopped
running. A push monitor on another host (e.g. Uptime Kuma) can: it alerts when
the signal stays away. Judging liveness by the age of the last Time Log row
instead false-alarms whenever the user is simply away from the computer.
"""

import logging

import requests

log = logging.getLogger(__name__)

TIMEOUT_SEC = 10


def send_heartbeat(url: str) -> None:
    """GET `url`; "" = disabled. Never raises: the rows are already written,
    and a lost signal is reported by the monitor itself."""
    if not url:
        return
    try:
        requests.get(url, timeout=TIMEOUT_SEC).raise_for_status()
    except requests.RequestException as exc:
        # The URL embeds a secret token and requests puts it in the message,
        # so log only the kind of failure.
        status = exc.response.status_code if exc.response is not None else None
        log.warning(
            "heartbeat not delivered: %s", f"HTTP {status}" if status else type(exc).__name__
        )
