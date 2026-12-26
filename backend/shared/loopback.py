"""Fast non-blocking loopback TCP listening-port discovery.

On Windows, connecting to a closed `127.0.0.1` port takes ~2 seconds due to the TCP stack
retransmission penalty (vs ~0.2 ms on Linux). Querying `psutil.net_connections(kind="tcp")`
once returns all listening loopback ports in ~1-3 ms so local engine probes skip closed ports.
"""

from __future__ import annotations

from urllib.parse import urlparse

import psutil


def listening_loopback_ports() -> set[int] | None:
    """Return the set of TCP ports currently listening on loopback or wildcard addresses.

    Returns `None` if the OS denies socket table enumeration, signaling callers to fall back
    to direct probing.
    """
    try:
        conns = psutil.net_connections(kind="tcp")
    except (psutil.Error, OSError):
        return None
    ports: set[int] = set()
    for c in conns:
        if c.status != psutil.CONN_LISTEN or not c.laddr:
            continue
        ip = c.laddr.ip
        if ip in ("127.0.0.1", "::1", "0.0.0.0", "::", ""):
            ports.add(int(c.laddr.port))
    return ports


def is_loopback_url_listening(url: str, open_ports: set[int] | None) -> bool:
    """Return False when `url` is loopback and its port is confirmed absent from `open_ports`."""
    if open_ports is None:
        return True
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return True
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return port in open_ports
