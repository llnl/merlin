##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################
"""Tests for the `merlin/common/allocation.py` module (issue #581)."""

import math
import subprocess

import pytest

from merlin.common.allocation import (
    AllocationIdentity,
    AllocationIdentityError,
    SchedulerQueryError,
    detect_allocation,
    parse_duration,
    parse_slurm_time_left,
    query_slurm_time_left,
)


SLURM_ENV = {"SLURM_JOB_ID": "1234", "SLURM_CLUSTER_NAME": "ruby"}


def test_detect_allocation_valid_slurm():
    """A complete Slurm environment yields a Slurm identity."""
    identity = detect_allocation(SLURM_ENV)
    assert identity == AllocationIdentity("slurm", "ruby", "1234")
    assert len(identity.token) == 64


def test_detect_allocation_accepts_matching_legacy_variable():
    """SLURM_JOBID alone, or equal to SLURM_JOB_ID, is accepted."""
    assert detect_allocation({"SLURM_JOBID": "7", "SLURM_CLUSTER_NAME": "c"}).job_id == "7"
    assert detect_allocation({**SLURM_ENV, "SLURM_JOBID": "1234"}).job_id == "1234"


def test_identical_job_ids_on_different_clusters_have_different_tokens():
    """The cluster name is part of the identity."""
    a = detect_allocation({"SLURM_JOB_ID": "1234", "SLURM_CLUSTER_NAME": "ruby"})
    b = detect_allocation({"SLURM_JOB_ID": "1234", "SLURM_CLUSTER_NAME": "dane"})
    assert a.token != b.token


def test_flux_inside_slurm_uses_the_slurm_identity():
    """Flux variables do not change (or block) the Slurm identity."""
    env = {**SLURM_ENV, "FLUX_URI": "local:///tmp/flux-x/local-0", "FLUX_JOB_ID": "f123"}
    assert detect_allocation(env) == detect_allocation(SLURM_ENV)


@pytest.mark.parametrize(
    "env, message",
    [
        ({}, "no Slurm allocation"),
        ({"FLUX_JOB_ID": "f1", "FLUX_URI": "local:///x"}, "no Slurm allocation"),
        ({"SLURM_JOB_ID": "1234"}, "SLURM_CLUSTER_NAME is not set"),
        ({**SLURM_ENV, "SLURM_JOBID": "999"}, "SLURM_JOB_ID and SLURM_JOBID differ"),
        ({**SLURM_ENV, "LSB_JOBID": "5"}, "ambiguous allocation"),
        ({**SLURM_ENV, "PBS_JOBID": "5.server"}, "ambiguous allocation"),
        ({"SLURM_JOB_ID": "12a4", "SLURM_CLUSTER_NAME": "ruby"}, "malformed SLURM_JOB_ID"),
        ({"SLURM_JOB_ID": "", "SLURM_CLUSTER_NAME": "ruby"}, "malformed SLURM_JOB_ID"),
        ({"SLURM_JOB_ID": "0", "SLURM_CLUSTER_NAME": "ruby"}, "malformed SLURM_JOB_ID"),
        ({"SLURM_JOB_ID": " 1234", "SLURM_CLUSTER_NAME": "ruby"}, "malformed SLURM_JOB_ID"),
        ({"SLURM_JOB_ID": "1234", "SLURM_CLUSTER_NAME": ""}, "malformed SLURM_CLUSTER_NAME"),
        ({"SLURM_JOB_ID": "1234", "SLURM_CLUSTER_NAME": "a b"}, "malformed SLURM_CLUSTER_NAME"),
    ],
)
def test_detect_allocation_rejects_missing_malformed_and_ambiguous(env, message):
    """Missing, malformed, ambiguous, and unsupported identities are rejected."""
    with pytest.raises(AllocationIdentityError, match=message):
        detect_allocation(env)


@pytest.mark.parametrize(
    "value, expected",
    [(1, 1), (600, 600), ("10:00", 600), ("1:00:00", 3600), ("1-00:00:00", 86400), ("00:00:30", 30)],
)
def test_parse_duration_valid(value, expected):
    """Integer seconds and [[D-]HH:]MM:SS strings are accepted."""
    assert parse_duration(value) == expected


@pytest.mark.parametrize("value", [True, False, 0, -5, "0:00", "", "abc", "10", "1:60", "1:61:00", 1.5, None, [600]])
def test_parse_duration_invalid(value):
    """Booleans, non-positive, malformed, and non-int/str values are rejected."""
    with pytest.raises(ValueError):
        parse_duration(value)


@pytest.mark.parametrize(
    "text, expected",
    [("5:00", 300.0), ("0:00", 0.0), ("1:02:03", 3723.0), ("2-00:00:01", 172801.0), (" 10:00\n", 600.0)],
)
def test_parse_slurm_time_left_valid(text, expected):
    """squeue %L values are parsed into seconds (including an expired 0:00)."""
    assert parse_slurm_time_left(text) == expected


def test_parse_slurm_time_left_unlimited():
    """UNLIMITED maps to infinity."""
    assert parse_slurm_time_left("UNLIMITED") == math.inf


@pytest.mark.parametrize("text", ["NOT_SET", "INVALID", "", "garbage", "-5:00", "1:99"])
def test_parse_slurm_time_left_malformed_is_an_error_not_expiry(text):
    """Unusable output raises instead of being read as 0 seconds left."""
    with pytest.raises(SchedulerQueryError):
        parse_slurm_time_left(text)


def _runner(stdout="", returncode=0, exc=None):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if exc is not None:
            raise exc
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    run.calls = calls
    return run


def test_query_slurm_time_left_success_uses_bounded_argv_call():
    """The query runs squeue without a shell, with a timeout, for exactly this job."""
    runner = _runner(stdout="12:00\n")
    identity = detect_allocation(SLURM_ENV)
    assert query_slurm_time_left(identity, timeout=7, runner=runner) == 720.0
    cmd, kwargs = runner.calls[0]
    assert cmd == ["squeue", "--noheader", "--jobs=1234", "--format=%L"]
    assert kwargs["timeout"] == 7 and "shell" not in kwargs


@pytest.mark.parametrize(
    "runner",
    [
        _runner(exc=FileNotFoundError()),
        _runner(exc=subprocess.TimeoutExpired("squeue", 7)),
        _runner(exc=PermissionError("denied")),
        _runner(returncode=1, stdout=""),
        _runner(stdout=""),
        _runner(stdout="10:00\n11:00\n"),
        _runner(stdout="NOT_SET\n"),
    ],
)
def test_query_slurm_time_left_failures(runner):
    """Every failure mode raises SchedulerQueryError."""
    with pytest.raises(SchedulerQueryError):
        query_slurm_time_left(detect_allocation(SLURM_ENV), timeout=7, runner=runner)


def test_query_rejects_unsupported_scheduler():
    """Only Slurm identities can be queried."""
    with pytest.raises(SchedulerQueryError):
        query_slurm_time_left(AllocationIdentity("flux", "c", "1"), timeout=1, runner=_runner(stdout="1:00"))
