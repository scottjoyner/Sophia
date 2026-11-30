"""Pure status mapping for Tommy relay sessions.

``RelayBroker.session_status`` needs to turn a lease row and a caller-supplied
clock into a few client-visible facts. This module performs that mapping using
plain in-memory mappings only: it never reads the clock, the store, a socket,
the environment or any credential.
"""

from __future__ import annotations

from typing import Any


def map_session_status(lease: dict[str, Any] | None, now_ms: int) -> dict[str, Any]:
    """Map a relay lease row to session status facts.

    Returns a fresh dict with:

    * ``revoked`` -- the lease carries a revocation timestamp.
    * ``expired`` -- an active lease whose deadline is at or before ``now_ms``.
    * ``ttl_ms_remaining`` -- remaining lifetime for an active lease, clamped
      to zero, or ``None`` when there is no active lease.

    A revoked lease never reports a positive TTL and is never classified as
    expired by deadline, so the caller can preserve the revocation reason.
    """
    if not lease:
        return {"revoked": False, "expired": False, "ttl_ms_remaining": None}
    revoked = lease.get("revoked_at_ms") is not None
    raw_deadline = lease.get("lease_expires_at_ms")
    if revoked or raw_deadline is None:
        return {"revoked": revoked, "expired": False, "ttl_ms_remaining": None}
    deadline = int(raw_deadline)
    return {
        "revoked": False,
        "expired": deadline <= now_ms,
        "ttl_ms_remaining": max(0, deadline - now_ms),
    }
