##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################
"""
Tests for the monitor's walltime shutdown (issue #581).

The scheduler here is simulated (a scripted query function and a fake monotonic
clock). These tests check the decision logic deterministically; they are not
validation against a real Slurm installation.
"""

import math
from types import SimpleNamespace
from typing import List

import pytest
from pytest_mock import MockerFixture

from merlin.common.allocation import AllocationIdentity, SchedulerQueryError
from merlin.monitor.celery_monitor import CeleryMonitor
from merlin.monitor.monitor import SHUTDOWN_COMPLETED, SHUTDOWN_INCOMPLETE, SHUTDOWN_UNKNOWN, SHUTDOWN_UNSUPPORTED, Monitor
from merlin.monitor.walltime import WalltimeGuard, WalltimeShutdownRequired
from merlin.workers.walltime_control import SHUTDOWN_COMMAND, acknowledged_key, allocation_marker_key, stopped_key


IDENTITY = AllocationIdentity("slurm", "ruby", "4242")
TOKEN = IDENTITY.token


class FakeClock:
    """Monotonic clock advanced only by the fake sleeper and the fake scheduler."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float):
        assert seconds >= 0
        self.now += seconds


class FakeScheduler:
    """Scripted scheduler: `deadline(t)` gives an absolute deadline (None = unlimited)."""

    def __init__(self, clock: FakeClock, deadline, fail=lambda t: False, latency=0.0):
        self.clock, self.deadline, self.fail, self.latency = clock, deadline, fail, latency
        self.calls: List[float] = []

    def __call__(self, identity, timeout):
        assert identity == IDENTITY and timeout == WalltimeGuard.QUERY_TIMEOUT
        self.calls.append(self.clock.now)
        self.clock.now += self.latency
        if self.fail(self.clock.now):
            raise SchedulerQueryError("simulated failure")
        deadline = self.deadline(self.clock.now)
        return math.inf if deadline is None else deadline - self.clock.now


def make_guard(clock, scheduler, buffer=300):
    return WalltimeGuard(buffer, IDENTITY, query=scheduler, clock=clock, sleeper=clock.sleep)


def run_until_trigger(guard, clock, limit=100000):
    """Drive guard.sleep until it raises; return the clock time of the trigger (or None)."""
    while clock.now < limit:
        try:
            guard.sleep(60)
        except WalltimeShutdownRequired:
            return clock.now
    return None


# ---------------------------------------------------------------- WalltimeGuard


def test_triggers_at_buffer_not_early():
    """Shutdown starts once remaining <= buffer and not a full sleep interval early."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: 1000.0 + 7200)
    guard = make_guard(clock, sched)
    t = run_until_trigger(guard, clock)
    remaining_at_trigger = 1000.0 + 7200 - t
    assert 299 <= remaining_at_trigger <= 300
    assert guard.triggered and not guard.degraded


def test_queries_are_rate_limited():
    """Over two simulated hours, the scheduler is queried at most once per QUERY_INTERVAL (plus confirmations)."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: 1000.0 + 7200)
    run_until_trigger(make_guard(clock, sched), clock)
    gaps = [b - a for a, b in zip(sched.calls, sched.calls[1:])]
    assert all(gap >= WalltimeGuard.QUERY_INTERVAL for gap in gaps[:-1])
    assert len(sched.calls) <= 7200 / WalltimeGuard.QUERY_INTERVAL + 5


def test_extension_just_before_trigger_cancels_it():
    """An extension seen by the confirming query moves the trigger to the new deadline."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: 1000.0 + 7200 if t < 1000.0 + 6880 else 1000.0 + 7200 + 3600)
    t = run_until_trigger(make_guard(clock, sched), clock)
    assert 299 <= (1000.0 + 7200 + 3600) - t <= 300


def test_deadline_shortened_is_honored():
    """A deadline that moves earlier is picked up at the next query."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: 1000.0 + 7200 if t < 2000 else 1000.0 + 3000)
    t = run_until_trigger(make_guard(clock, sched), clock)
    assert 299 <= (1000.0 + 3000) - t <= 300


def test_outage_after_valid_deadline_uses_cached_deadline_degraded():
    """If the scheduler fails after a good answer, the cached deadline still triggers (degraded)."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: 1000.0 + 7200, fail=lambda t: t > 3000)
    guard = make_guard(clock, sched)
    t = run_until_trigger(guard, clock)
    assert 299 <= (1000.0 + 7200) - t <= 300
    assert guard.degraded


def test_never_a_deadline_never_triggers():
    """With no successful query ever, the guard never triggers."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 0.0, fail=lambda t: True))
    assert run_until_trigger(guard, clock, limit=20000) is None
    assert guard.remaining() is None


def test_unlimited_never_triggers_but_keeps_querying():
    """UNLIMITED never triggers; a limit set later is picked up."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: None if t < 5000 else 5000 + 1000)
    t = run_until_trigger(make_guard(clock, sched), clock)
    assert 299 <= 6000 - t <= 300


def test_slow_scheduler_latency_is_accounted_for():
    """Deadlines are anchored at query start, so query latency cannot make the trigger late."""
    clock = FakeClock()
    sched = FakeScheduler(clock, lambda t: 1000.0 + 7200, latency=9.0)
    t = run_until_trigger(make_guard(clock, sched), clock)
    assert (1000.0 + 7200) - t >= 300 - 1e-9


def test_already_expired_at_startup_triggers_immediately():
    """An allocation already inside its buffer triggers on the first check."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 100))
    assert guard.should_shutdown()


def test_restart_allowed_rechecks_walltime():
    """Restarts are refused when the buffer falls within the next check horizon."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 350))
    assert not guard.restart_allowed(horizon=60)
    clock2 = FakeClock()
    guard2 = make_guard(clock2, FakeScheduler(clock2, lambda t: 1000.0 + 7200))
    assert guard2.restart_allowed(horizon=60)


def test_from_spec_disabled_and_unsupported(mocker: MockerFixture, caplog):
    """No key -> None; key without a supported allocation -> None with a warning; else a guard."""
    spec = SimpleNamespace(merlin={"resources": {"workers": {}}})
    assert WalltimeGuard.from_spec(spec) is None
    spec.merlin["resources"]["walltime_shutdown_buffer"] = "00:05:00"
    mocker.patch.dict("os.environ", {}, clear=True)
    assert WalltimeGuard.from_spec(spec) is None
    assert "walltime shutdown is disabled" in caplog.text
    mocker.patch.dict("os.environ", {"SLURM_JOB_ID": "4242", "SLURM_CLUSTER_NAME": "ruby"}, clear=True)
    guard = WalltimeGuard.from_spec(spec)
    assert guard.buffer == 300 and guard.identity == IDENTITY


# ---------------------------------------------------------------- Monitor integration


@pytest.fixture
def tsm(mocker: MockerFixture):
    """Mock task server monitor."""
    return mocker.Mock()


def make_monitor(mocker: MockerFixture, tsm, guard=None, no_restart=False) -> Monitor:
    mocker.patch("merlin.monitor.monitor.MerlinDatabase")
    mocker.patch("merlin.monitor.monitor.monitor_factory.create", return_value=tsm)
    extra = {} if guard is None else {"walltime_guard": guard}
    return Monitor(mocker.Mock(), 60, "celery", no_restart=no_restart, auto_cleanup=False, **extra)


def stalled_run(mocker: MockerFixture):
    run = mocker.Mock()
    run.is_finished.return_value = False
    run.get_workspace.return_value = "/ws"
    run.get_workers.return_value = []
    run.get_queues.return_value = ["q"]
    return run


def test_feature_disabled_path_is_unchanged(mocker: MockerFixture, tsm):
    """Without a guard the monitor makes no new calls and still restarts stalled runs."""
    monitor = make_monitor(mocker, tsm)
    mocker.patch.object(monitor, "restart_workflow")
    tsm.check_tasks.return_value = False
    tsm.check_workers_processing.return_value = False
    monitor.check_run_health(stalled_run(mocker))
    monitor.restart_workflow.assert_called_once()
    monitor.wait_for_workers(stalled_run(mocker))
    tsm.wait_for_workers.assert_called_once_with([], 60)
    for name in ("mark_allocation_shutdown", "allocation_shutdown_marked", "request_allocation_shutdown"):
        getattr(tsm, name).assert_not_called()


def test_restart_suppressed_near_deadline(mocker: MockerFixture, tsm):
    """A stalled run is not restarted when the buffer is about to be reached."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 330))
    tsm.allocation_shutdown_marked.return_value = False
    monitor = make_monitor(mocker, tsm, guard)
    mocker.patch.object(monitor, "restart_workflow")
    tsm.check_tasks.return_value = False
    tsm.check_workers_processing.return_value = False
    monitor.check_run_health(stalled_run(mocker))
    monitor.restart_workflow.assert_not_called()


def test_restart_suppressed_when_other_monitor_started_shutdown(mocker: MockerFixture, tsm):
    """Another monitor's shutdown record blocks restarts even with plenty of walltime left."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 7200))
    tsm.allocation_shutdown_marked.return_value = True
    monitor = make_monitor(mocker, tsm, guard)
    mocker.patch.object(monitor, "restart_workflow")
    tsm.check_tasks.return_value = False
    tsm.check_workers_processing.return_value = False
    monitor.check_run_health(stalled_run(mocker))
    monitor.restart_workflow.assert_not_called()
    assert guard.triggered


def test_restart_allowed_far_from_deadline(mocker: MockerFixture, tsm):
    """Far from the deadline and with no shutdown record, restarts proceed as before."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 7200))
    tsm.allocation_shutdown_marked.return_value = False
    monitor = make_monitor(mocker, tsm, guard)
    mocker.patch.object(monitor, "restart_workflow")
    tsm.check_tasks.return_value = False
    tsm.check_workers_processing.return_value = False
    monitor.check_run_health(stalled_run(mocker))
    monitor.restart_workflow.assert_called_once()


def test_wait_for_workers_uses_guarded_sleep(mocker: MockerFixture, tsm):
    """With a guard, worker discovery waits through the walltime-aware sleep."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 7200))
    monitor = make_monitor(mocker, tsm, guard)
    monitor.wait_for_workers(stalled_run(mocker))
    assert tsm.wait_for_workers.call_args.kwargs["sleep_fn"] == monitor._sleep  # pylint: disable=protected-access


def _shutdown_monitor(mocker: MockerFixture, tsm, deadline_in=200):
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + deadline_in))
    guard.should_shutdown()
    monitor = make_monitor(mocker, tsm, guard)
    fake_time = mocker.patch("merlin.monitor.monitor.time")
    real = {"t": 0.0}
    fake_time.monotonic.side_effect = lambda: real["t"]
    fake_time.sleep.side_effect = lambda s: real.__setitem__("t", real["t"] + s)
    return monitor, real


def test_shutdown_completed_requires_positive_confirmation(mocker: MockerFixture, tsm):
    """Completed only after every acknowledging worker wrote its confirmation."""
    monitor, _ = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = True
    tsm.request_allocation_shutdown.return_value = [
        ("celery@w.%h", {"status": "accepted", "instance": "i1"}),
        ("celery@w.%h", {"status": "accepted", "instance": "i2"}),  # duplicate worker name
        ("celery@other.%h", {"status": "ignored", "reason": "allocation-mismatch"}),
    ]
    tsm.shutdown_records.side_effect = [(set(), set()), ({"i1", "i2"}, {"i1"}), ({"i1", "i2"}, {"i1", "i2"})]
    assert monitor.run_walltime_shutdown() == SHUTDOWN_COMPLETED
    assert tsm.shutdown_records.call_count == 3


def test_acknowledgements_made_through_another_monitor_are_tracked(mocker: MockerFixture, tsm):
    """A monitor that gets no replies (workers already draining) still waits for the recorded instances."""
    monitor, _ = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = True
    tsm.request_allocation_shutdown.return_value = []
    tsm.shutdown_records.side_effect = [({"i1", "i2"}, {"i1"}), ({"i1", "i2"}, {"i1", "i2"})]
    assert monitor.run_walltime_shutdown() == SHUTDOWN_COMPLETED


def test_silence_is_never_success(mocker: MockerFixture, tsm):
    """Acknowledged workers that stop replying but never confirm leave the shutdown incomplete."""
    monitor, clock = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = True
    tsm.request_allocation_shutdown.side_effect = [[("w", {"status": "accepted", "instance": "i1"})]] + [[]] * 100
    tsm.shutdown_records.return_value = ({"i1"}, set())
    assert monitor.run_walltime_shutdown() == SHUTDOWN_INCOMPLETE
    assert clock["t"] >= 199  # stayed until the deadline, keeping the allocation alive


def test_no_acknowledgement_is_unknown(mocker: MockerFixture, tsm):
    """No acknowledgement at all is reported as unknown, never as completed."""
    monitor, _ = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = True
    tsm.request_allocation_shutdown.return_value = []
    tsm.shutdown_records.return_value = (set(), set())
    assert monitor.run_walltime_shutdown() == SHUTDOWN_UNKNOWN


def test_confirmations_unavailable_is_unknown_and_waits(mocker: MockerFixture, tsm):
    """If confirmations cannot be read, the result is unknown and the monitor holds until the deadline."""
    monitor, clock = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = False
    tsm.request_allocation_shutdown.return_value = [("w", {"status": "accepted", "instance": "i1"})]
    tsm.shutdown_records.return_value = None
    assert monitor.run_walltime_shutdown() == SHUTDOWN_UNKNOWN
    assert clock["t"] >= 199


def test_old_workers_are_left_running_and_reported(mocker: MockerFixture, tsm, caplog):
    """Workers without the command reply with an error; they are not counted and are reported."""
    monitor, _ = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = True
    tsm.request_allocation_shutdown.return_value = [
        ("old@h", {"error": "KeyError('merlin_walltime_shutdown')"}),
        ("new@h", {"status": "accepted", "instance": "i1"}),
    ]
    tsm.shutdown_records.return_value = ({"i1"}, {"i1"})
    assert monitor.run_walltime_shutdown() == SHUTDOWN_UNKNOWN
    assert "do not support walltime shutdown" in caplog.text and "old@h" in caplog.text


def test_unsupported_task_server_holds_allocation(mocker: MockerFixture, tsm):
    """A task server without allocation shutdown is reported and the allocation is not ended early."""
    monitor, clock = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.side_effect = NotImplementedError
    assert monitor.run_walltime_shutdown() == SHUTDOWN_UNSUPPORTED
    tsm.request_allocation_shutdown.assert_not_called()
    assert clock["t"] >= 199


def test_marker_write_failure_does_not_abort_shutdown(mocker: MockerFixture, tsm):
    """A broker/backend error while writing the shutdown record is logged and the shutdown continues."""
    monitor, _ = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.side_effect = ConnectionError("backend down")
    tsm.request_allocation_shutdown.return_value = [("w", {"status": "accepted", "instance": "i"})]
    tsm.shutdown_records.return_value = ({"i"}, {"i"})
    assert monitor.run_walltime_shutdown() == SHUTDOWN_COMPLETED


def test_broker_timeout_during_dispatch_is_retried(mocker: MockerFixture, tsm):
    """A broker timeout while broadcasting is retried rather than aborting the shutdown."""
    monitor, _ = _shutdown_monitor(mocker, tsm)
    tsm.mark_allocation_shutdown.return_value = True
    tsm.request_allocation_shutdown.side_effect = [TimeoutError("broker"), [("w", {"status": "accepted", "instance": "i"})]]
    tsm.shutdown_records.side_effect = [(set(), set()), ({"i"}, {"i"})]
    assert monitor.run_walltime_shutdown() == SHUTDOWN_COMPLETED


def test_monitor_all_runs_stops_monitoring_after_shutdown(mocker: MockerFixture, tsm):
    """When the buffer is reached the loop shuts down, never restarts, and returns."""
    clock = FakeClock()
    guard = make_guard(clock, FakeScheduler(clock, lambda t: 1000.0 + 100))
    monitor = make_monitor(mocker, tsm, guard)
    run = stalled_run(mocker)
    monitor.merlin_db.get.side_effect = lambda kind, *a, **k: run if kind == "run" else SimpleNamespace(get_runs=lambda: ["r"])
    mocker.patch.object(monitor, "_validate_run_workspace", return_value=True)
    mocker.patch.object(monitor, "restart_workflow")
    mocker.patch.object(monitor, "run_walltime_shutdown", return_value=SHUTDOWN_COMPLETED)
    monitor.monitor_all_runs()
    monitor.run_walltime_shutdown.assert_called_once()
    monitor.restart_workflow.assert_not_called()


# ---------------------------------------------------------------- CeleryMonitor


def test_celery_request_allocation_shutdown_flattens_duplicate_names(mocker: MockerFixture):
    """Replies from workers sharing a name are all kept."""
    app = mocker.patch("merlin.celery.app")
    app.control.broadcast.return_value = [
        {"celery@w.%h": {"status": "accepted", "instance": "a"}},
        {"celery@w.%h": {"status": "accepted", "instance": "b"}},
    ]
    replies = CeleryMonitor(merlin_db=mocker.Mock(), app=app).request_allocation_shutdown(TOKEN, 5.0)
    assert [r[1]["instance"] for r in replies] == ["a", "b"]
    app.control.broadcast.assert_called_once_with(SHUTDOWN_COMMAND, arguments={"allocation": TOKEN}, reply=True, timeout=5.0)


class FakeRedis:
    """Tiny in-memory stand-in for the Redis client of the results backend."""

    def __init__(self):
        self.data = {}

    def set(self, key, value, ex=None):  # pylint: disable=unused-argument
        self.data[key] = value

    def exists(self, key):
        return int(key in self.data)

    def sadd(self, key, member):
        self.data.setdefault(key, set()).add(member.encode())

    def smembers(self, key):
        return set(self.data.get(key, set()))

    def expire(self, key, ttl):  # pylint: disable=unused-argument
        return True


def test_celery_markers_and_records(mocker: MockerFixture):
    """Markers and acknowledgement/stop sets live in the Redis results backend."""
    app = mocker.patch("merlin.celery.app")
    app.backend.client = FakeRedis()
    monitor = CeleryMonitor(merlin_db=mocker.Mock(), app=app)
    assert not monitor.allocation_shutdown_marked(TOKEN)
    assert monitor.mark_allocation_shutdown(TOKEN)
    assert monitor.allocation_shutdown_marked(TOKEN) and allocation_marker_key(TOKEN) in app.backend.client.data
    app.backend.client.sadd(acknowledged_key(TOKEN), "i1")
    app.backend.client.sadd(acknowledged_key(TOKEN), "i2")
    app.backend.client.sadd(stopped_key(TOKEN), "i1")
    assert monitor.shutdown_records(TOKEN) == ({"i1", "i2"}, {"i1"})


def test_celery_non_redis_backend_reports_unavailable(mocker: MockerFixture):
    """A results backend without a Redis client cannot hold markers or records."""
    app = mocker.patch("merlin.celery.app")
    app.backend = object()
    monitor = CeleryMonitor(merlin_db=mocker.Mock(), app=app)
    assert monitor.mark_allocation_shutdown(TOKEN) is False
    assert monitor.allocation_shutdown_marked(TOKEN) is False
    assert monitor.shutdown_records(TOKEN) is None


def test_extension_two_seconds_after_poll():
    """An extension just before the threshold must supersede a recent sample."""
    clock = FakeClock()
    scheduler = FakeScheduler(clock, lambda t: 1302 if t < 1001 else 2302)
    guard = make_guard(clock, scheduler)
    assert not guard.should_shutdown()
    clock.sleep(2)
    assert not guard.should_shutdown()
    assert scheduler.calls == [1000, 1002]


def test_join_unlimited_has_finite_drain(mocker, tsm):
    """Joining an existing shutdown must not poll indefinitely."""
    monitor, elapsed = _shutdown_monitor(mocker, tsm, deadline_in=math.inf)
    tsm.allocation_shutdown_marked.return_value = True
    assert monitor._walltime_reached()
    tsm.shutdown_records.return_value = (set(), set())

    def respond(*args):
        assert elapsed["t"] <= monitor.walltime_guard.buffer
        return []

    tsm.request_allocation_shutdown.side_effect = respond
    assert monitor.run_walltime_shutdown() == SHUTDOWN_UNKNOWN
    assert elapsed["t"] == monitor.walltime_guard.buffer


def test_second_monitor_checks_marker_during_dispatch(mocker, tsm):
    """Exercise the real restart decision before and during another monitor's shutdown."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    marked, dispatching, release = Event(), Event(), Event()
    first, _ = _shutdown_monitor(mocker, tsm)
    clock = FakeClock()
    second = make_monitor(mocker, tsm, make_guard(clock, FakeScheduler(clock, lambda t: 9000)))
    restart = mocker.patch.object(second, "restart_workflow")
    tsm.check_tasks.return_value = tsm.check_workers_processing.return_value = False
    tsm.allocation_shutdown_marked.side_effect = lambda token: marked.is_set()

    def mark(token):
        assert token == TOKEN
        marked.set()
        return True

    def dispatch(*args):
        dispatching.set()
        assert release.wait(5)
        return []

    tsm.mark_allocation_shutdown.side_effect = mark
    tsm.request_allocation_shutdown.side_effect = dispatch
    tsm.shutdown_records.return_value = ({"w"}, {"w"})
    run = stalled_run(mocker)
    second.check_run_health(run)
    restart.assert_called_once_with(run)
    restart.reset_mock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first.run_walltime_shutdown)
        try:
            assert dispatching.wait(5)
            second.check_run_health(run)
            restart.assert_not_called()
            assert second.walltime_guard.triggered
        finally:
            release.set()
        assert future.result() == SHUTDOWN_COMPLETED
