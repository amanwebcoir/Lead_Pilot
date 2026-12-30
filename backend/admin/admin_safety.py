"""Network checks for sensitive unauthenticated administrative endpoints."""

from __future__ import annotations

import ipaddress
import os
import threading
from contextlib import contextmanager

from fastapi import Request
from fastapi.responses import JSONResponse

_maintenance_lock = threading.Lock()


def admin_access_error(request: Request) -> JSONResponse | None:
    """Allow loopback by default and explicitly configured trusted IPs/CIDRs."""
    client = request.client
    try:
        remote = ipaddress.ip_address(client.host) if client else None
    except ValueError:
        remote = None
    if remote is not None and remote.is_loopback:
        return None

    configured = (os.getenv("LEADPILOT_ADMIN_ALLOWLIST") or "").strip()
    for entry in configured.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
            if remote is not None and remote in network:
                return None
        except ValueError:
            continue
    return JSONResponse({"error": "Administrative operations are restricted to localhost or the trusted IP allowlist."}, status_code=403)


@contextmanager
def maintenance_operation():
    """Serialize in-process administrative operations that can change data."""
    if not _maintenance_lock.acquire(blocking=False):
        raise RuntimeError("Another maintenance operation is already in progress.")
    try:
        yield
    finally:
        _maintenance_lock.release()
