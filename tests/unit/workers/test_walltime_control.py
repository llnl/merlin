##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################
"""Tests for the worker-side walltime shutdown control command (issue #581)."""

import json
from types import SimpleNamespace

import pytest
from celery.platforms import EX_OK
from celery.worker import state as worker_state
from celery.worker.control import Panel
from pytest_mock import MockerFixture

from merlin.common.allocation import detect_allocation
from merlin.workers import walltime_control
from merlin.workers.walltime_control import (
    INSTANCE_ID,
    SHUTDOWN_COMMAND,
    acknowledged_key,
    confirm_walltime_shutdown,
    merlin_walltime_shutdown,
    stopped_key,
)


MY_ENV = {"SLURM_JOB_ID": "4242", "SLURM_CLUSTER_NAME": "ruby"}
MY_TOKEN = detect_allocation(MY_ENV).token


@pytest.fixture(autouse=True)
def clean_worker_state(mocker: MockerFixture):
    """Reset module and Celery worker state around every test."""
    mocker.patch.object(worker_state, "should_stop", None)
    walltime_control._accepted.clear()  # pylint: disable=protected-access
    yield
    walltime_control._accepted.clear()  # pylint: disable=protected-access


@pytest.fixture
def control_state(mocker: MockerFixture) -> SimpleNamespace:
    """A minimal stand-in for Celery's control state."""
    return SimpleNamespace(consumer=SimpleNamespace(app=mocker.Mock()))


def _run(control_state, allocation, env, mocker: MockerFixture):
    mocker.patch.dict("os.environ", env, clear=True)
    return merlin_walltime_shutdown(control_state, allocation=allocation)


def test_command_is_registered_with_celery():
    """Importing the module registers the remote-control command."""
    assert SHUTDOWN_COMMAND in Panel.data


def test_matching_worker_accepts_and_sets_native_warm_shutdown_flag(control_state, mocker: MockerFixture):
    """A worker in the requested allocation accepts and sets Celery's warm-shutdown flag."""
    reply = _run(control_state, MY_TOKEN, MY_ENV, mocker)
    assert reply == {"status": "accepted", "instance": INSTANCE_ID}
    assert worker_state.should_stop == EX_OK


@pytest.mark.parametrize(
    "env, reason",
    [
        ({"SLURM_JOB_ID": "4243", "SLURM_CLUSTER_NAME": "ruby"}, "allocation-mismatch"),
        ({"SLURM_JOB_ID": "4242", "SLURM_CLUSTER_NAME": "dane"}, "allocation-mismatch"),  # same id, other cluster
        ({}, "no-allocation-identity"),
        ({"SLURM_JOB_ID": "4242"}, "no-allocation-identity"),
        ({**MY_ENV, "LSB_JOBID": "1"}, "no-allocation-identity"),  # ambiguous
    ],
)
def test_non_matching_workers_ignore_and_keep_running(control_state, env, reason, mocker: MockerFixture):
    """Other allocations, other clusters, and missing or ambiguous identities are left alone."""
    reply = _run(control_state, MY_TOKEN, env, mocker)
    assert reply == {"status": "ignored", "reason": reason}
    assert worker_state.should_stop is None


@pytest.mark.parametrize("allocation", [None, "", "4242", "ruby", MY_TOKEN.upper(), MY_TOKEN[:-1], 42])
def test_malformed_requests_are_rejected(control_state, allocation, mocker: MockerFixture):
    """Only a 64-character lowercase hex token is accepted as a request."""
    reply = _run(control_state, allocation, MY_ENV, mocker)
    assert reply == {"status": "rejected", "reason": "malformed-request"}
    assert worker_state.should_stop is None


def test_replies_never_disclose_environment_values(control_state, mocker: MockerFixture):
    """No reply contains the worker's job id or cluster name."""
    other_env = {"SLURM_JOB_ID": "987654", "SLURM_CLUSTER_NAME": "secretcluster"}
    replies = [_run(control_state, MY_TOKEN, other_env, mocker), _run(control_state, "x", other_env, mocker)]
    text = json.dumps(replies)
    assert "987654" not in text and "secretcluster" not in text


def test_duplicate_requests_are_idempotent(control_state, mocker: MockerFixture):
    """A second request does not re-trigger anything and reports the same instance."""
    first = _run(control_state, MY_TOKEN, MY_ENV, mocker)
    worker_state.should_stop = "sentinel"  # a re-trigger would overwrite this
    second = _run(control_state, MY_TOKEN, MY_ENV, mocker)
    assert first["status"] == "accepted"
    assert second == {"status": "already-shutting-down", "instance": INSTANCE_ID}
    assert worker_state.should_stop == "sentinel"


def test_worker_already_stopping_is_not_reset(control_state, mocker: MockerFixture):
    """If the worker is already stopping (e.g. SIGTERM), the flag is left untouched."""
    worker_state.should_stop = 3
    reply = _run(control_state, MY_TOKEN, MY_ENV, mocker)
    assert reply == {"status": "already-shutting-down", "instance": INSTANCE_ID}
    assert worker_state.should_stop == 3


def test_acknowledgement_and_confirmation_are_recorded(control_state, mocker: MockerFixture):
    """Acceptance adds the instance to 'acknowledged'; worker_shutdown adds it to 'stopped' (only if accepted)."""
    client = control_state.consumer.app.backend.client
    confirm_walltime_shutdown(sender=None)
    client.sadd.assert_not_called()
    _run(control_state, MY_TOKEN, MY_ENV, mocker)
    client.sadd.assert_called_once_with(acknowledged_key(MY_TOKEN), INSTANCE_ID)
    confirm_walltime_shutdown(sender=None)
    client.sadd.assert_called_with(stopped_key(MY_TOKEN), INSTANCE_ID)
    assert client.sadd.call_count == 2


def test_record_failures_are_logged_not_raised(control_state, mocker: MockerFixture, caplog):
    """Backend errors while recording are logged and do not block the shutdown itself."""
    control_state.consumer.app.backend.client.sadd.side_effect = RuntimeError("backend down")
    reply = _run(control_state, MY_TOKEN, MY_ENV, mocker)
    assert reply["status"] == "accepted" and worker_state.should_stop == EX_OK
    confirm_walltime_shutdown(sender=None)
    assert "Could not record walltime shutdown acknowledgement" in caplog.text
    assert "Could not record walltime shutdown confirmation" in caplog.text
