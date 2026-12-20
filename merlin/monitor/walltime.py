##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################

"""
Walltime awareness for `merlin monitor` (issue #581).

`WalltimeGuard` tracks the deadline of the allocation the monitor runs in and
decides when the configured `merlin.resources.walltime_shutdown_buffer` has been
reached. Deadlines are kept on the monotonic clock, queries are bounded by a
timeout and rate-limited, and a guard is bound to exactly one allocation identity,
so cached deadlines are never shared across allocations.

Scheduler outage policy:

- No deadline was ever obtained: never trigger.
- A query fails after a deadline was obtained: keep using the cached deadline,
  aged on the monotonic clock. Triggering from it is logged as "degraded".
- A successful query always replaces the cached deadline (handles extensions).
- `UNLIMITED`: never trigger, but keep re-querying in case a limit is set.
- Malformed output counts as a failed query, never as expiry.
"""

import logging
import math
import time
from typing import Callable, Optional

from merlin.common.allocation import (
    AllocationIdentity,
    AllocationIdentityError,
    SchedulerQueryError,
    detect_allocation,
    parse_duration,
    query_slurm_time_left,
)


LOG = logging.getLogger(__name__)

SPEC_KEY = "walltime_shutdown_buffer"


class WalltimeShutdownRequired(Exception):
    """Raised from a guarded wait when the allocation has reached its shutdown buffer."""


class WalltimeGuard:
    """
    Tracks one allocation's remaining walltime against a shutdown buffer.

    Attributes:
        buffer: Seconds before the allocation deadline at which shutdown starts.
        identity: The allocation this guard is bound to.
        triggered: True once the shutdown threshold has been reached (never reset).
        degraded: True if the trigger relied on a cached deadline because the
            confirming scheduler query failed.
    """

    QUERY_INTERVAL = 30.0  # normal minimum seconds between scheduler queries
    EXTENSION_LOG_THRESHOLD = 5.0
    QUERY_TIMEOUT = 10.0  # maximum seconds a single scheduler query may take
    MIN_WAIT = 0.5  # smallest slice slept by `sleep`, to avoid busy-waiting

    def __init__(
        self,
        buffer: int,
        identity: AllocationIdentity,
        query: Callable[[AllocationIdentity, float], float] = query_slurm_time_left,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        """
        Args:
            buffer: Seconds of walltime to leave when shutdown starts.
            identity: The allocation to track.
            query: Returns remaining seconds for an identity; raises SchedulerQueryError.
            clock: Monotonic clock (injected for testing).
            sleeper: Sleep function (injected for testing).
        """
        self.buffer = buffer
        self.identity = identity
        self._query = query
        self._clock = clock
        self._sleeper = sleeper
        self._deadline: Optional[float] = None  # monotonic time, or math.inf
        self._last_attempt: Optional[float] = None
        self._last_attempt_ok = False
        self.triggered = False
        self.degraded = False

    @classmethod
    def from_spec(cls, spec) -> Optional["WalltimeGuard"]:
        """
        Build a guard from a study spec, or return None when the feature is off or unusable.

        Args:
            spec: The MerlinSpec being monitored.

        Returns:
            A guard, or None if no buffer is configured or the process is not in
            a supported allocation (a warning explains why).
        """
        merlin_block = getattr(spec, "merlin", None)
        resources = merlin_block.get("resources") if isinstance(merlin_block, dict) else None
        value = resources.get(SPEC_KEY) if isinstance(resources, dict) else None
        if value is None:
            return None
        buffer = parse_duration(value)  # validated at spec load; raises if not
        try:
            identity = detect_allocation()
        except AllocationIdentityError as exc:
            LOG.warning(f"Monitor: '{SPEC_KEY}' is set but walltime shutdown is disabled: {exc}.")
            return None
        LOG.info(f"Monitor: walltime shutdown enabled for {identity} with a {buffer}s buffer.")
        return cls(buffer, identity)

    def _refresh(self, min_interval: float):
        now = self._clock()
        if self._last_attempt is not None and now - self._last_attempt < min_interval:
            return
        self._last_attempt = now
        try:
            remaining = self._query(self.identity, self.QUERY_TIMEOUT)
        except SchedulerQueryError as exc:
            self._last_attempt_ok = False
            cached = "no deadline cached" if self._deadline is None else "keeping the cached deadline"
            LOG.warning(f"Monitor: walltime query failed ({exc}); {cached}.")
            return
        if (
            self._deadline is not None
            and remaining != math.inf
            and remaining > self.remaining() + self.EXTENSION_LOG_THRESHOLD
        ):
            LOG.info(f"Monitor: allocation deadline was extended; {remaining:.0f}s now remain.")
        self._deadline = now + remaining  # query start time: never later than the truth
        self._last_attempt_ok = True

    def remaining(self) -> Optional[float]:
        """Remaining seconds from the cached deadline, `math.inf` if unlimited, None if unknown."""
        if self._deadline is None:
            return None
        return self._deadline - self._clock()

    def should_shutdown(self) -> bool:
        """
        Decide whether the shutdown buffer has been reached, querying the scheduler as allowed.

        A trigger is confirmed with a fresh query so a just-granted
        extension cancels it. If that query fails, the cached deadline decides and
        the trigger is marked degraded.

        Returns:
            True once the threshold is reached. Stays True afterwards.
        """
        if self.triggered:
            return True
        previous_attempt = self._last_attempt
        self._refresh(self.QUERY_INTERVAL)
        remaining = self.remaining()
        if remaining is None or remaining > self.buffer:
            return False
        # A cached sample may predate an extension even by just one second.
        # Avoid a duplicate request if this call already queried Slurm.
        if self._last_attempt == previous_attempt:
            self._refresh(0.0)
        remaining = self.remaining()
        if remaining > self.buffer:
            return False
        self.triggered = True
        self.degraded = not self._last_attempt_ok
        mode = "degraded: scheduler unavailable, using the cached deadline" if self.degraded else "confirmed"
        LOG.warning(
            f"Monitor: {max(remaining, 0):.0f}s of walltime remain (buffer {self.buffer}s, {mode}); "
            "starting walltime shutdown."
        )
        return True

    def restart_allowed(self, horizon: float) -> bool:
        """
        Re-check walltime right before a workflow restart.

        Args:
            horizon: Seconds until the monitor's next check; a restart is refused if
                the buffer would be reached before then.

        Returns:
            False if shutdown has started or the buffer is within `horizon` seconds.
        """
        if self.should_shutdown():
            return False
        remaining = self.remaining()
        return remaining is None or remaining > self.buffer + horizon

    def sleep(self, seconds: float):
        """
        Sleep up to `seconds`, waking early to re-check walltime.

        Raises:
            WalltimeShutdownRequired: As soon as the shutdown threshold is reached.
        """
        end = self._clock() + seconds
        while True:
            if self.should_shutdown():
                raise WalltimeShutdownRequired()
            now = self._clock()
            if now >= end:
                return
            wait = end - now
            remaining = self.remaining()
            if remaining is not None and remaining != math.inf:
                wait = min(wait, remaining - self.buffer)
            if self._last_attempt is not None:
                wait = min(wait, self._last_attempt + self.QUERY_INTERVAL - now)
            self._sleeper(min(max(wait, self.MIN_WAIT), end - now))
