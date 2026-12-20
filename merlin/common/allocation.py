##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################

"""
Scheduler allocation identity and remaining-walltime queries.

Used by the monitor's walltime shutdown (issue #581) and by the matching worker-side
control command. Only Slurm is supported. Its identity (`SLURM_CLUSTER_NAME` plus
`SLURM_JOB_ID`) and its remaining-time query (`squeue --format=%L`) come from the
documented Slurm interfaces. Every other context is reported as unsupported; no
identity is guessed from hostnames, queues, worker names, or PIDs.
"""

import hashlib
import math
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Callable, Mapping, Optional, Union


SLURM_JOB_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")
SLURM_CLUSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
OTHER_SCHEDULER_VARS = ("LSB_JOBID", "PBS_JOBID")

# [days-][hours:]minutes:seconds, the format Slurm uses for time limits and %L.
_DURATION_RE = re.compile(r"^(?:(?:(?P<days>\d+)-)?(?P<hours>\d+):)?(?P<minutes>\d+):(?P<seconds>\d+)$")


def _duration_seconds(text: str) -> Optional[int]:
    """Return the seconds in a `[[D-]HH:]MM:SS` string, or None if it is malformed."""
    match = _DURATION_RE.match(text)
    if match is None:
        return None
    parts = {key: int(val) if val is not None else 0 for key, val in match.groupdict().items()}
    if parts["seconds"] > 59 or (match.group("hours") is not None and parts["minutes"] > 59):
        return None
    return parts["days"] * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"]


class AllocationIdentityError(ValueError):
    """The current process has no valid, unambiguous, supported allocation identity."""


class SchedulerQueryError(RuntimeError):
    """The scheduler could not be queried or returned an unusable answer."""


@dataclass(frozen=True)
class AllocationIdentity:
    """
    A scheduler allocation that the current process belongs to.

    Attributes:
        scheduler: The scheduler type (currently always "slurm").
        cluster: The cluster name, so identical job IDs on different clusters differ.
        job_id: The scheduler's job (allocation) ID.
    """

    scheduler: str
    cluster: str
    job_id: str

    @property
    def token(self) -> str:
        """An opaque SHA-256 token for this allocation, safe to send to workers."""
        material = f"merlin-allocation\0{self.scheduler}\0{self.cluster}\0{self.job_id}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def __str__(self) -> str:
        return f"{self.scheduler} job {self.job_id} on cluster {self.cluster}"


def detect_allocation(environ: Optional[Mapping[str, str]] = None) -> AllocationIdentity:
    """
    Determine the allocation of the current process from scheduler-set variables.

    Args:
        environ: The environment to inspect. Defaults to `os.environ`.

    Returns:
        The validated allocation identity.

    Raises:
        AllocationIdentityError: If the identity is missing, malformed, ambiguous,
            or belongs to an unsupported scheduler.
    """
    env = os.environ if environ is None else environ
    job_id = env.get("SLURM_JOB_ID")
    legacy_job_id = env.get("SLURM_JOBID")
    if job_id is None and legacy_job_id is None:
        raise AllocationIdentityError("no Slurm allocation found (SLURM_JOB_ID is not set)")
    if job_id is not None and legacy_job_id is not None and job_id != legacy_job_id:
        raise AllocationIdentityError("ambiguous Slurm allocation: SLURM_JOB_ID and SLURM_JOBID differ")
    job_id = job_id if job_id is not None else legacy_job_id
    present_others = [var for var in OTHER_SCHEDULER_VARS if var in env]
    if present_others:
        raise AllocationIdentityError(f"ambiguous allocation: Slurm and {', '.join(present_others)} are both set")
    if not SLURM_JOB_ID_RE.match(job_id):
        raise AllocationIdentityError("malformed SLURM_JOB_ID")
    cluster = env.get("SLURM_CLUSTER_NAME")
    if cluster is None:
        raise AllocationIdentityError("SLURM_CLUSTER_NAME is not set; the job ID alone is not a unique identity")
    if not SLURM_CLUSTER_RE.match(cluster):
        raise AllocationIdentityError("malformed SLURM_CLUSTER_NAME")
    return AllocationIdentity(scheduler="slurm", cluster=cluster, job_id=job_id)


def parse_duration(value: Union[int, str]) -> int:
    """
    Parse a positive duration given as integer seconds or `[[D-]HH:]MM:SS`.

    Args:
        value: The duration to parse.

    Returns:
        The duration in seconds.

    Raises:
        ValueError: If the value is a boolean, not positive, or malformed.
    """
    if isinstance(value, bool):
        raise ValueError("duration must be a number of seconds or a time string, not a boolean")
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        seconds = _duration_seconds(value)
        if seconds is None:
            raise ValueError(f"malformed duration '{value}'; use seconds or [[D-]HH:]MM:SS")
    else:
        raise ValueError(f"duration must be an integer or a string, not {type(value).__name__}")
    if seconds <= 0:
        raise ValueError("duration must be greater than zero")
    return seconds


def parse_slurm_time_left(text: str) -> float:
    """
    Parse one value of squeue's `%L` (time left) field.

    Args:
        text: The raw field value.

    Returns:
        Remaining seconds, or `math.inf` for `UNLIMITED`.

    Raises:
        SchedulerQueryError: For `NOT_SET`, `INVALID`, or anything unparseable.
            Malformed output is never treated as an expired allocation.
    """
    value = text.strip()
    if value == "UNLIMITED":
        return math.inf
    seconds = _duration_seconds(value)
    if seconds is None:
        raise SchedulerQueryError("unusable squeue time-left value")
    return float(seconds)


def query_slurm_time_left(
    identity: AllocationIdentity, timeout: float, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> float:
    """
    Ask Slurm how much walltime the allocation has left.

    Args:
        identity: The Slurm allocation to query.
        timeout: Maximum seconds to wait for `squeue`.
        runner: Injected for testing; defaults to `subprocess.run`.

    Returns:
        Remaining seconds (`math.inf` if the job has no limit).

    Raises:
        SchedulerQueryError: If squeue is missing, times out, fails, or returns
            anything other than exactly one parseable value.
    """
    if identity.scheduler != "slurm":
        raise SchedulerQueryError(f"unsupported scheduler '{identity.scheduler}'")
    cmd = ["squeue", "--noheader", f"--jobs={identity.job_id}", "--format=%L"]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise SchedulerQueryError("squeue was not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise SchedulerQueryError(f"squeue did not answer within {timeout:g}s") from exc
    except OSError as exc:
        raise SchedulerQueryError(f"squeue could not be run: {exc}") from exc
    if proc.returncode != 0:
        raise SchedulerQueryError(f"squeue exited with status {proc.returncode}")
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    if len(lines) != 1:
        raise SchedulerQueryError(f"squeue returned {len(lines)} lines for the job; expected 1")
    return parse_slurm_time_left(lines[0])
