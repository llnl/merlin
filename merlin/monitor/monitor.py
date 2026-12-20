##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################

"""
This module provides the `Monitor` class, which is responsible for monitoring the progress of
Merlin workflows. It ensures that workers are running, tasks are being processed, and workflows
are restarted if needed to prevent hanging. The `Monitor` class uses worker and task monitors
to manage the health and progress of workflows.

The module interacts with the Merlin database to retrieve study and run information and
uses the `monitor_factory` to create monitors for task and worker systems (e.g., Celery).

Exceptions such as Redis timeouts, Kombu operational errors, and other runtime issues are
handled gracefully to ensure that monitoring continues without interruption.
"""

import logging
import math
import os
import subprocess
import time
import traceback
from typing import Dict, Optional, Set

from kombu.exceptions import OperationalError
from redis.exceptions import TimeoutError as RedisTimeoutError

from merlin.db_scripts.entities.run_entity import RunEntity
from merlin.db_scripts.garbage_collector import DatabaseGarbageCollector
from merlin.db_scripts.merlin_db import MerlinDatabase
from merlin.exceptions import RestartException, RunNotFoundError
from merlin.monitor.monitor_factory import monitor_factory
from merlin.monitor.task_server_monitor import TaskServerMonitor
from merlin.monitor.walltime import WalltimeGuard, WalltimeShutdownRequired
from merlin.spec.specification import MerlinSpec
from merlin.utils import verify_dirpath


LOG = logging.getLogger(__name__)

# Final states of a walltime shutdown (issue #581).
SHUTDOWN_COMPLETED = "completed"  # every acknowledging worker confirmed a finished warm shutdown
SHUTDOWN_INCOMPLETE = "incomplete"  # some acknowledging workers did not confirm before the deadline
SHUTDOWN_UNKNOWN = "unknown"  # nothing acknowledged, or confirmations cannot be read
SHUTDOWN_UNSUPPORTED = "unsupported"  # the task server cannot do allocation-scoped shutdown


class Monitor:
    """
    The `Monitor` class is responsible for monitoring the progress of Merlin workflows. It ensures
    that workers are running, tasks are being processed, and workflows are restarted if necessary
    to prevent hanging. As a side-effect of the monitor, the users allocation will remain alive for
    however long the monitor lives. The class interacts with the Merlin database to retrieve study
    and run information and uses a task server monitor to help manage workflow health.

    The monitor supports tracking multiple concurrent runs of the same study, making it suitable for
    iterative workflows and scenarios where multiple runs share the same worker pool. It continuously
    polls the database for active runs and performs health checks on each one during every monitoring
    cycle.

    Attributes:
        spec (MerlinSpec): The Merlin specification that defines the workflow.
        sleep (int): The interval (in seconds) between monitoring checks.
        no_restart (bool): If True, the monitor will not try to restart workflows automatically.
        walltime_guard (WalltimeGuard): Tracks the allocation deadline when
            `merlin.resources.walltime_shutdown_buffer` is set; None otherwise.
        walltime_shutdown_result (str): Final state of the walltime shutdown, if one ran.
        task_server_monitor (TaskServerMonitor): A monitor for interacting with whichever task server
            that the user is utilizing (e.g., Celery).
        merlin_db (MerlinDatabase): Interface for accessing and querying the Merlin database.

    Methods:
        monitor_all_runs: Monitors all runs of the current study until they are complete.
        monitor_single_run: Monitors a single run of a study until it completes.
        wait_for_workers: Wait for workers to start before proceeding with health checks.
        check_task_activity: Determine if there is active task activity for a run.
        check_run_health: Perform health checks and restart stalled workflows.
        restart_workflow: Restart a run of a workflow.
        run_walltime_shutdown: Stop this allocation's workers before its walltime ends.
    """

    SHUTDOWN_REPLY_TIMEOUT = 5.0  # seconds to collect replies to each shutdown broadcast
    DRAIN_POLL = 10.0  # maximum seconds between checks while workers drain

    def __init__(
        self,
        spec: MerlinSpec,
        sleep: int,
        task_server: str,
        no_restart: bool,
        auto_cleanup: bool = True,
        walltime_guard: Optional[WalltimeGuard] = None,
    ):
        """
        Initializes the `Monitor` instance with the given Merlin specification, sleep interval,
        and task server type. The task server monitor is created using the
        [`monitor_factory`][monitor.monitor_factory.MonitorFactory].

        Args:
            spec (MerlinSpec): The Merlin specification that defines the workflow.
            sleep (int): The interval (in seconds) between monitoring checks.
            task_server (str): The type of task server being used (e.g., "celery").
            no_restart (bool): If True, the monitor will not try to restart the workflow.
            auto_cleanup (bool): If True, run garbage collection before monitoring.
            walltime_guard (WalltimeGuard): Enables walltime shutdown when provided.
        """
        self.spec: MerlinSpec = spec
        self.walltime_guard: Optional[WalltimeGuard] = walltime_guard
        self.walltime_shutdown_result: Optional[str] = None
        self.sleep: int = sleep
        self.no_restart: bool = no_restart
        self.merlin_db = MerlinDatabase()
        self.task_server_monitor: TaskServerMonitor = monitor_factory.create(task_server, {"merlin_db": self.merlin_db})

        # Run garbage collection if enabled
        if auto_cleanup:
            self._run_cleanup()
        else:
            LOG.info("Monitor: Automatic database cleanup is disabled.")

    def _run_cleanup(self):
        """
        Run automatic garbage collection of the database before monitoring.

        This is often needed so that the monitor doesn't try to watch runs that
        no longer exist in the file system.
        """
        try:
            LOG.info("Monitor: Running automatic database cleanup before monitoring...")
            collector = DatabaseGarbageCollector(self.merlin_db)
            # Set both check workers args to False since workers can be started prior to runs being launched
            collector.scan_and_clean(force=True, check_logical_workers=False, check_physical_workers=False)
        # pylint complains about broad exception but we don't want the monitor to shut off
        # for just running garbage collection
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOG.warning(f"Monitor: Automatic cleanup failed: {e}. Continuing with monitoring.")

    def _validate_run_workspace(self, run: RunEntity) -> bool:
        """
        Check if a run's workspace exists on the filesystem.

        Args:
            run: The run entity to validate.

        Returns:
            True if the workspace exists, False otherwise.
        """
        workspace = run.get_workspace()
        if not os.path.exists(workspace):
            LOG.error(
                f"Run {run.get_id()} has an invalid or inaccessible workspace '{workspace}'. "
                "This run will be skipped. Consider running garbage collection "
                "to clean up stale entries."
            )
            return False
        return True

    def wait_for_workers(self, run: RunEntity):
        """
        Wait for all workers to be ready before proceeding with the health check of the run.

        This method retrieves the logical worker names for the given run from the database and
        delegates to the task server monitor to wait for them to become available. This ensures
        that health checks and task activity monitoring don't begin until the workers are fully
        initialized.

        Args:
            run: A RunEntity instance representing the run to monitor.
        """
        worker_names = [self.merlin_db.get("logical_worker", worker_id=wid).get_name() for wid in run.get_workers()]
        LOG.info(f"Monitor: Waiting for the following workers to start: {worker_names}...")
        if self.walltime_guard is None:
            self.task_server_monitor.wait_for_workers(worker_names, self.sleep)
        else:
            self.task_server_monitor.wait_for_workers(worker_names, self.sleep, sleep_fn=self._sleep)
        LOG.info("Monitor: Workers have started.")

    def check_task_activity(self, run: RunEntity) -> bool:
        """
        Checks whether there is active task activity for the given run.

        This method first checks if there are any tasks in the task server's queues. If not,
        it then checks whether any workers are currently processing tasks. If either of these
        conditions is true, the method considers the workflow to be active and returns True.

        Args:
            run (RunEntity): The run entity representing the workflow run to check for activity.

        Returns:
            True if tasks are in the queues or being processed by workers, False otherwise.
        """
        # Check if any tasks are currently in the queues
        if self.task_server_monitor.check_tasks(run):
            LOG.info("Monitor: Found tasks in queues, keeping allocation alive.")
            return True

        # If no tasks are in the queues, check if workers are processing tasks
        if self.task_server_monitor.check_workers_processing(run.get_queues()):
            LOG.info("Monitor: Found workers processing tasks, keeping allocation alive.")
            return True

        return False

    def restart_workflow(self, run: RunEntity):
        """
        Restart a run of a workflow.

        Args:
            run: A [`RunEntity`][db_scripts.entities.run_entity.RunEntity] instance representing
                the run that's going to be restarted.

        Raises:
            RestartException: If the workflow restart process fails.
        """
        try:
            run_workspace = verify_dirpath(run.get_workspace())
            LOG.info(f"Monitor: Restarting workflow for run with workspace '{run_workspace}'...")
            restart_proc = subprocess.run(f"merlin restart {run_workspace}", shell=True, capture_output=True, text=True)
            if restart_proc.returncode != 0:
                LOG.error(f"Monitor: Failed to restart workflow: {restart_proc.stderr}")
                raise RestartException(f"Restart process failed with error: {restart_proc.stderr}")
            LOG.info(f"Monitor: Workflow restarted successfully: {restart_proc.stdout}")
        except ValueError:
            LOG.warning(
                f"Monitor: Run with workspace '{run.get_workspace()}' was not found. Ignoring the restart of this workspace."
            )

    def check_run_health(self, run: RunEntity):
        """
        Check the health of a single run and restart if necessary.

        This method performs worker health checks to detect and restart dead workers,
        monitors task activity to determine if the workflow is making progress, and
        automatically restarts stalled workflows (unless auto-restart is disabled).

        The health check considers a workflow stalled if there are no tasks in the queues,
        no workers processing tasks, and the run is not marked as complete. This typically
        indicates a workflow that has hung and needs to be restarted.

        Transient exceptions such as Redis timeouts are caught and handled gracefully
        to avoid terminating the monitoring process.

        Args:
            run: A RunEntity instance representing the run to monitor.
        """
        try:
            # Run worker health check (checks for dead workers and restarts them if necessary)
            self.task_server_monitor.run_worker_health_check(run.get_workers())

            # Check if any tasks are currently in the queues or if workers are processing tasks
            active_tasks = self.check_task_activity(run)

            # If no tasks are in the queues or being processed by workers and the run is not finished, we have a hanging
            # workflow so restart it
            if not active_tasks and not run.is_finished():
                if self.no_restart:
                    LOG.warning(
                        f"Monitor: Determined restart was required for '{run.get_workspace()}' but auto-restart is disabled."
                    )
                elif self.walltime_guard is not None and not self._restart_allowed():
                    LOG.warning(
                        f"Monitor: Determined restart was required for '{run.get_workspace()}' but the allocation is "
                        "about to reach its walltime shutdown buffer; not restarting."
                    )
                else:
                    self.restart_workflow(run)
        except (RedisTimeoutError, OperationalError, TimeoutError) as exc:
            LOG.warning(f"{exc.__class__.__name__} occurred:\n{exc}")
            LOG.warning(f"Full traceback:\n{traceback.format_exc()}")
            self._sleep(self.sleep)

    def monitor_all_runs(self):
        """
        Monitors all runs of the current study until they are complete.

        This method continuously polls the database for all runs associated with the study,
        filters out completed runs, and performs health checks on all active runs during each
        monitoring cycle. This approach allows the monitor to track multiple concurrent runs
        of the same study, which is essential for iterative workflows and scenarios where
        multiple runs share a common worker pool.

        The method will continue monitoring until all runs have completed. It logs the status
        of completed and active runs during each cycle for visibility into the monitoring process.
        """
        study_entity = self.merlin_db.get("study", self.spec.name)

        while True:
            all_runs = []
            for run_id in study_entity.get_runs():
                try:
                    all_runs.append(self.merlin_db.get("run", run_id))
                except RunNotFoundError:
                    LOG.warning(f"Monitor: Run with ID '{run_id}' no longer exists in database. Skipping this run")
                    continue

            # Filter to complete and incomplete runs
            active_runs = []
            completed_runs = []
            for run in all_runs:
                if not self._validate_run_workspace(run):
                    LOG.warning(f"Monitor: Skipping run '{run.get_workspace()}' with invalid or inaccessible workspace.")
                    continue

                if run.is_finished():
                    completed_runs.append(run)
                else:
                    active_runs.append(run)

            # Log completed runs
            if completed_runs:
                completed_workspaces = [run.get_workspace() for run in completed_runs]
                LOG.info(
                    f"Monitor: The following runs will not be monitored because they're either finished or cancelled: {completed_workspaces}"
                )

            # Log active runs
            if active_runs:
                active_workspaces = [run.get_workspace() for run in active_runs]
                LOG.info(f"Monitor: Currently monitoring {len(active_runs)} active run(s): {active_workspaces}")
            else:
                LOG.info("Monitor: No active runs remaining.")
                break

            if self._walltime_reached():
                self.run_walltime_shutdown()
                break

            try:
                # Check each active run
                for run in active_runs:
                    self.wait_for_workers(run)
                    self.check_run_health(run)

                self._sleep(self.sleep)
            except WalltimeShutdownRequired:
                self.run_walltime_shutdown()
                break

    def monitor_single_run(self, run: RunEntity):
        """
        Monitors a single run of a study until it completes.

        This method focuses on monitoring a specific run, continuously performing health
        checks until the run is marked as complete. It ensures that the allocation stays
        alive, workers remain healthy, and stalled workflows are restarted if necessary.

        Unlike [`monitor_all_runs`][monitor.monitor.Monitor.monitor_all_runs], this method
        is designed for scenarios where only a single run needs to be monitored. It follows
        a simpler execution model that doesn't poll for additional runs.

        Args:
            run: A [`RunEntity`][db_scripts.entities.run_entity.RunEntity] instance representing
                the run that's going to be monitored.

        Raises:
            RunNotFoundError: If the run's workspace is invalid or inaccessible.
        """
        run_workspace = run.get_workspace()

        # Validate workspace exists before monitoring
        if not self._validate_run_workspace(run):
            raise RunNotFoundError(f"Cannot monitor run with invalid or inaccessible workspace '{run_workspace}'")

        LOG.info(f"Monitor: Monitoring run with workspace '{run_workspace}'...")

        try:
            # Wait for workers to spin up before checking on tasks
            self.wait_for_workers(run)

            while not run.is_finished():
                if self._walltime_reached():
                    self.run_walltime_shutdown()
                    return
                self.check_run_health(run)
                if not run.is_finished():
                    self._sleep(self.sleep)
        except WalltimeShutdownRequired:
            self.run_walltime_shutdown()
            return

        LOG.info(f"Monitor: Run with workspace '{run_workspace}' has completed.")

    def _sleep(self, seconds: float):
        """Sleep, waking early (and raising) if the walltime shutdown buffer is reached."""
        if self.walltime_guard is None:
            time.sleep(seconds)
        else:
            self.walltime_guard.sleep(seconds)

    def _walltime_reached(self) -> bool:
        """Return True if this allocation's walltime shutdown is due or already started by another monitor."""
        guard = self.walltime_guard
        if guard is None:
            return False
        if guard.should_shutdown():
            return True
        try:
            marked = self.task_server_monitor.allocation_shutdown_marked(guard.identity.token)
        except NotImplementedError:
            return False
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning(f"Monitor: could not read the walltime shutdown record: {exc}")
            return False
        if marked:
            LOG.warning("Monitor: another monitor already started the walltime shutdown for this allocation; joining it.")
            guard.triggered = True
        return marked

    def _restart_allowed(self) -> bool:
        """Re-check walltime (and other monitors' shutdown records) right before a restart."""
        if not self.walltime_guard.restart_allowed(horizon=self.sleep):
            return False
        return not self._walltime_reached()

    def run_walltime_shutdown(self) -> str:
        """
        Stop this allocation's workers before the allocation's walltime ends.

        The allocation-scoped command is broadcast repeatedly (it is idempotent and
        reaches workers that start late). A worker counts as stopped only once it has
        recorded a completed warm shutdown; silence is never treated as success. The
        monitor keeps the allocation alive until every acknowledging worker confirms,
        or until the deadline, and never restarts the workflow afterwards.

        Returns:
            One of `completed`, `incomplete`, `unknown`, or `unsupported`.
        """
        guard = self.walltime_guard
        token = guard.identity.token
        remaining = guard.remaining()
        # A peer may have triggered before an extension to unlimited walltime.
        budget = guard.buffer if remaining is None or not math.isfinite(remaining) else max(0.0, remaining)
        stop_at = time.monotonic() + budget
        acked: Dict[str, str] = {}  # worker instance id -> worker name
        old_workers: Set[str] = set()
        confirmed: Optional[Set[str]] = set()

        try:
            self._mark_shutdown(token)
            while True:
                self._request_shutdown(token, acked, old_workers)
                confirmed = self._read_shutdown_records(token, acked)
                if confirmed is not None and acked and set(acked) <= confirmed:
                    break
                now = time.monotonic()
                if now >= stop_at:
                    break
                time.sleep(min(self.DRAIN_POLL, self.sleep, stop_at - now))
        except NotImplementedError:
            LOG.error("Monitor: this task server does not support walltime shutdown; workers were not stopped.")
            # Keep the allocation (and its workers) alive until the deadline rather than ending it early.
            while time.monotonic() < stop_at:
                time.sleep(min(self.DRAIN_POLL, stop_at - time.monotonic()))
            self.walltime_shutdown_result = SHUTDOWN_UNSUPPORTED
            return SHUTDOWN_UNSUPPORTED

        if old_workers:
            LOG.warning(
                f"Monitor: {len(old_workers)} worker(s) do not support walltime shutdown, so their allocation could "
                f"not be verified and they were left running: {sorted(old_workers)}"
            )
        self.walltime_shutdown_result = self._shutdown_result(acked, confirmed, bool(old_workers))
        return self.walltime_shutdown_result

    def _mark_shutdown(self, token: str):
        """Record the shutdown so other monitors in the allocation join it instead of restarting."""
        try:
            if not self.task_server_monitor.mark_allocation_shutdown(token):
                LOG.warning(
                    "Monitor: the results backend cannot store walltime shutdown records; other monitors in this "
                    "allocation will not see this shutdown and worker confirmations are unavailable."
                )
        except NotImplementedError:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning(f"Monitor: could not record the walltime shutdown: {exc}")

    def _request_shutdown(self, token: str, acked: Dict[str, str], old_workers: Set[str]):
        """Broadcast the shutdown request once and record acknowledgements and unsupported workers."""
        try:
            replies = self.task_server_monitor.request_allocation_shutdown(token, self.SHUTDOWN_REPLY_TIMEOUT)
        except (RedisTimeoutError, OperationalError, TimeoutError) as exc:
            LOG.warning(f"Monitor: shutdown request failed ({exc.__class__.__name__}); retrying.")
            return
        for name, reply in replies:
            if not isinstance(reply, dict):
                continue
            if reply.get("status") in ("accepted", "already-shutting-down") and reply.get("instance"):
                if reply["instance"] not in acked:
                    LOG.info(f"Monitor: worker '{name}' acknowledged the walltime shutdown.")
                acked[reply["instance"]] = name
            elif "error" in reply:
                old_workers.add(name)

    def _read_shutdown_records(self, token: str, acked: Dict[str, str]) -> Optional[Set[str]]:
        """
        Merge recorded acknowledgements into `acked` and return the confirmed (stopped) instances.

        Returns:
            The confirmed instance IDs, or None if the records cannot be read at all.
        """
        try:
            records = self.task_server_monitor.shutdown_records(token)
        except NotImplementedError:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning(f"Monitor: could not read shutdown records: {exc}")
            return set()
        if records is None:
            return None
        # Workers acknowledged through another monitor's request are tracked too.
        for inst in records[0]:
            acked.setdefault(inst, "(acknowledged earlier)")
        return records[1]

    @staticmethod
    def _shutdown_result(acked: Dict[str, str], confirmed: Optional[Set[str]], unsupported_replies: bool = False) -> str:
        """Classify the outcome of a walltime shutdown; silence is never treated as success."""
        if not acked:
            LOG.warning("Monitor: no worker in this allocation acknowledged the walltime shutdown; status unknown.")
            return SHUTDOWN_UNKNOWN
        if confirmed is None:
            LOG.warning(f"Monitor: shutdown acknowledged by {sorted(acked.values())} but cannot be confirmed.")
            return SHUTDOWN_UNKNOWN
        unconfirmed = sorted(name for inst, name in acked.items() if inst not in confirmed)
        if unconfirmed:
            LOG.warning(f"Monitor: walltime shutdown incomplete; no confirmation from: {unconfirmed}")
            return SHUTDOWN_INCOMPLETE
        if unsupported_replies:
            LOG.warning("Monitor: cannot establish allocation coverage from unsupported replies; status unknown.")
            return SHUTDOWN_UNKNOWN
        LOG.info(f"Monitor: walltime shutdown completed for {len(acked)} worker(s).")
        return SHUTDOWN_COMPLETED
