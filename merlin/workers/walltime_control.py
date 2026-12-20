##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################

"""
Worker-side half of the monitor's allocation-scoped walltime shutdown (issue #581).

The monitor broadcasts `merlin_walltime_shutdown` with an opaque allocation token.
Each worker computes its *own* token from the scheduler variables it inherited and
acts only on an exact match, so targeting never depends on worker names, hosts,
queues, PIDs, or database records. Replies never contain environment values.

A matching worker starts Celery's native warm shutdown by setting
`celery.worker.state.should_stop`, which is exactly what Celery's own SIGTERM handler
does. The reply is sent before the consumer loop next checks the flag.

Each accepting worker adds its random instance ID to the allocation's "acknowledged"
set in the Redis results backend, and, when its warm shutdown has finished
(`worker_shutdown`), to the "stopped" set. Any monitor in the allocation, including
one started after the request, can read both sets; only membership in "stopped" counts
as a confirmed shutdown.

Workers that predate this module answer the broadcast with a pidbox error and are
left running.
"""

import hmac
import logging
import os
import threading
import uuid
from typing import Any, Dict, Optional

from celery.platforms import EX_OK
from celery.signals import worker_shutdown
from celery.worker import state as worker_state
from celery.worker.control import control_command

from merlin.common.allocation import TOKEN_RE, AllocationIdentityError, detect_allocation


LOG = logging.getLogger(__name__)

SHUTDOWN_COMMAND = "merlin_walltime_shutdown"
KEY_PREFIX = "merlin:walltime-shutdown"
KEY_TTL = 7 * 24 * 3600  # seconds the shutdown records are kept

# Random per worker process; lets the monitor track acknowledgements without names.
INSTANCE_ID = uuid.uuid4().hex

_lock = threading.Lock()
_accepted: Dict[str, Any] = {}


def allocation_marker_key(token: str) -> str:
    """Key recording that a walltime shutdown was started for an allocation."""
    return f"{KEY_PREFIX}:{token}:started"


def acknowledged_key(token: str) -> str:
    """Set of worker instance IDs that accepted the allocation's shutdown."""
    return f"{KEY_PREFIX}:{token}:acknowledged"


def stopped_key(token: str) -> str:
    """Set of worker instance IDs whose warm shutdown completed."""
    return f"{KEY_PREFIX}:{token}:stopped"


def redis_client(app) -> Optional[Any]:
    """Return the Redis client of the app's results backend, or None if it is not Redis."""
    client = getattr(app.backend, "client", None)
    return client if callable(getattr(client, "sadd", None)) else None


def _record(app, key: str):
    client = redis_client(app)
    if client is None:
        LOG.warning("The results backend is not Redis; the walltime shutdown cannot be recorded for the monitor.")
        return
    client.sadd(key, INSTANCE_ID)
    client.expire(key, KEY_TTL)


def _own_token() -> Optional[str]:
    try:
        return detect_allocation(os.environ).token
    except AllocationIdentityError:
        return None


@control_command(args=[("allocation", str)], signature="<allocation>")
def merlin_walltime_shutdown(state, allocation: str = None, **kwargs) -> Dict[str, str]:  # pylint: disable=unused-argument
    """
    Start a warm shutdown if this worker belongs to the requested allocation.

    Args:
        state: Celery's control state (provides the consumer and its app).
        allocation: The 64-character allocation token sent by the monitor.

    Returns:
        A reply with a `status` of `accepted`, `already-shutting-down`, `ignored`,
        or `rejected`, plus this process's random instance ID when it matched.
    """
    if not isinstance(allocation, str) or not TOKEN_RE.match(allocation):
        return {"status": "rejected", "reason": "malformed-request"}
    own = _own_token()
    if own is None:
        return {"status": "ignored", "reason": "no-allocation-identity"}
    if not hmac.compare_digest(own, allocation):
        return {"status": "ignored", "reason": "allocation-mismatch"}
    with _lock:
        if _accepted:
            return {"status": "already-shutting-down", "instance": INSTANCE_ID}
        _accepted.update(token=own, app=state.consumer.app)
        already_stopping = worker_state.should_stop not in (None, False)
        if not already_stopping:
            worker_state.should_stop = EX_OK
    LOG.warning("Merlin walltime shutdown requested for this worker's allocation; starting warm shutdown.")
    try:
        _record(_accepted["app"], acknowledged_key(own))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.warning(f"Could not record walltime shutdown acknowledgement: {exc}")
    return {"status": "already-shutting-down" if already_stopping else "accepted", "instance": INSTANCE_ID}


@worker_shutdown.connect
def confirm_walltime_shutdown(sender=None, **kwargs):  # pylint: disable=unused-argument
    """Record a completed warm shutdown for a worker that accepted a walltime request."""
    if not _accepted:
        return
    try:
        _record(_accepted["app"], stopped_key(_accepted["token"]))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.warning(f"Could not record walltime shutdown confirmation: {exc}")
