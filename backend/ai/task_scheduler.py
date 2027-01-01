"""Durable task scheduling coordination and execution handoff."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from backend.ai.database.task_repository import OccurrenceRecord, TaskRepository
from backend.ai.retry import can_retry, retry_delay
from backend.ai.scheduling import ScheduleError, catch_up_occurrence, parse_schedule
from backend.ai.task_trace import occurrence_scope, occurrence_trace

logger = logging.getLogger(__name__)

MAX_TASKS_PER_WAKE = 10
MAX_RECOVERY_PER_START = 100
MAX_RETRIES_PER_WAKE = 10
# The wake interval is the UPPER bound of one sleep, not the scheduling
# granularity: ``run()`` sleeps until the nearest known boundary (bounded by
# this value) so a boundary that lands just after a wake is served at that
# boundary instead of up to a full interval late. It stays the poll ceiling
# that also covers due retries.
WAKE_INTERVAL_SECONDS = 60.0
# Floor for the computed sleep — keeps a skewed/equal boundary from spinning.
MIN_WAKE_SECONDS = 1.0
# Bounded sweep width: more due tasks than one batch can never wait a whole
# poll interval (10 tasks per batch x 20 sweeps = 200 due tasks per wake).
MAX_SWEEPS_PER_WAKE = 20
# One slow occurrence (AI preparation, provider timeout, large upload) must
# not serialize the whole sweep behind it; executions are independent and
# already durably claimed, so they run side by side up to this bound.
MAX_CONCURRENT_EXECUTIONS = 4
# Prepare-ahead: AI-assisted occurrences whose boundary is within this
# horizon are prepared (content generated + validated, NO side effects)
# during the interval BEFORE the boundary. The wake loop does not wait for
# preparation; each preparation is one tracked, bounded task per occurrence
# key, cancelled on stop. Static tasks never enter this path.
PREPARE_AHEAD_HORIZON_SECONDS = 120.0
# Worst case: bounded preparation rounds x per-round provider timeout.
PREPARE_AHEAD_TIMEOUT_SECONDS = 150.0


def occurrence_key(task_id: int, scheduled_for: datetime) -> str:
    if scheduled_for.tzinfo is None:
        raise ScheduleError("scheduled occurrence must be timezone-aware")
    return f"{task_id}:{scheduled_for.astimezone(timezone.utc).isoformat()}"


class TaskScheduler:
    """One process-local coordinator backed by durable repository state."""

    def __init__(
        self,
        repository: TaskRepository,
        owner_id: int,
        execution_coordinator=None,
        outcome_notifier=None,
        maintenance=None,
    ) -> None:
        self.repository = repository
        self.owner_id = owner_id
        self.execution_coordinator = execution_coordinator
        self.outcome_notifier = outcome_notifier
        # Optional Model Maintenance service. It has no loop of its own: this
        # scheduler drives its due work on the same wake loop and tracks the
        # single background execution so shutdown cancels it cleanly.
        self.maintenance = maintenance
        self._maintenance_tasks: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._recovery_lock = asyncio.Lock()
        self._preparations: dict[str, asyncio.Task] = {}
        # The boundary this wake proved to be in the future. It is consumed by
        # the sleep that follows the same wake, never by a later one.
        self._wake_hint: datetime | None = None
        # True when ``_wake_hint`` is this wake's own reading — including a
        # proven ``None`` (no active task), which the sleep must not re-read.
        self._wake_hint_known = False

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        await self.recover()
        self._task = asyncio.create_task(self.run(), name="lifeos-task-scheduler")

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        pending = list(self._preparations.values())
        self._preparations.clear()
        for preparation in pending:
            preparation.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        maintenance_tasks = list(self._maintenance_tasks)
        self._maintenance_tasks.clear()
        for task in maintenance_tasks:
            task.cancel()
        if maintenance_tasks:
            await asyncio.gather(*maintenance_tasks, return_exceptions=True)

    async def recover(self) -> int:
        """Resolve occurrences left unfinished by a previous process.

        Serialized and single-pass: a concurrent recovery returns 0 instead
        of re-resolving the same occurrences, so attempt counts can never
        multiply across restarts or racing recoveries. A ValueError from a
        transition means another writer moved the occurrence first — the
        persisted state already decides the outcome, so it is skipped.
        """
        if self._recovery_lock.locked():
            return 0
        async with self._recovery_lock:
            recovered = 0
            now = datetime.now(timezone.utc)
            pending = await self.repository.list_recoverable_occurrences(
                self.owner_id, MAX_RECOVERY_PER_START
            )
            logger.debug(
                "TASK_SCHEDULER_TRACE stage=recovery_scan candidates=%s", len(pending)
            )
            for occurrence in pending:
                with occurrence_scope(
                    occurrence.occurrence_key,
                    task_id=occurrence.task_id,
                    attempt=occurrence.attempt,
                ):
                    occurrence_trace(
                        "recovery_evaluated", status=occurrence.status,
                        scheduled_for_future=bool(
                            occurrence.scheduled_for is not None
                            and occurrence.scheduled_for > now
                        ),
                    )
                    try:
                        # A pre-created occurrence whose boundary is still in the
                        # future was never started — it must stay untouched so the
                        # wake loop executes it exactly once AT its boundary (with
                        # its durably prepared action if one was persisted).
                        # Recovery must not arm a backoff on it or execute early.
                        if (
                            occurrence.status == "claimed"
                            and occurrence.scheduled_for is not None
                            and occurrence.scheduled_for > now
                        ):
                            occurrence_trace("recovery_result", outcome="deferred_future")
                            continue
                        if occurrence.status == "running":
                            # A running row is past the durable claim boundary: an
                            # external tool may already have produced a side
                            # effect. Recovery cannot prove whether the process
                            # died before or after that effect, so retrying it
                            # would trade an honest uncertain failure for a
                            # possible duplicate Telegram mutation.
                            resolved = await self.repository.transition_occurrence(
                                self.owner_id,
                                occurrence.task_id,
                                occurrence.occurrence_key,
                                "failed",
                                retry_at=None,
                                error_metadata={
                                    "error_class": "restart_side_effect_uncertain",
                                    "attempt": occurrence.attempt,
                                },
                            )
                            recovered += resolved is not None
                            occurrence_trace(
                                "recovery_result",
                                outcome=(
                                    "side_effect_uncertain_failed"
                                    if resolved is not None else "stale"
                                ),
                                failure_category="restart_side_effect_uncertain",
                            )
                            continue
                        if occurrence.status == "claimed":
                            occurrence_trace("recovery_transition", outcome="interrupted")
                            occurrence = await self.repository.transition_occurrence(
                                self.owner_id, occurrence.task_id, occurrence.occurrence_key, "interrupted"
                            )
                            if occurrence is None:
                                occurrence_trace("recovery_result", outcome="stale")
                                continue
                        if occurrence.status == "interrupted":
                            resolved = await self._resolve_interrupted(occurrence)
                            recovered += resolved is not None
                    except ValueError:
                        occurrence_trace("recovery_result", outcome="stale")
                        continue
            return recovered

    async def _resolve_interrupted(self, occurrence: OccurrenceRecord) -> OccurrenceRecord | None:
        metadata = {"error_class": "restart_interrupted", "attempt": occurrence.attempt}
        if can_retry(occurrence.attempt):
            resolved = await self.repository.transition_occurrence(
                self.owner_id, occurrence.task_id, occurrence.occurrence_key,
                "retry_pending",
                retry_at=occurrence.updated_at + retry_delay(occurrence.attempt),
                attempt=occurrence.attempt + 1,
                finished_at=None,
                error_metadata=metadata,
            )
            occurrence_trace(
                "recovery_result",
                outcome="retry_pending" if resolved is not None else "stale",
                failure_category="restart_interrupted",
                next_attempt=occurrence.attempt + 1,
            )
            return resolved
        resolved = await self.repository.transition_occurrence(
            self.owner_id, occurrence.task_id, occurrence.occurrence_key,
            "failed",
            retry_at=None,
            error_metadata=metadata,
        )
        occurrence_trace(
            "recovery_result",
            outcome="failed_retry_exhausted" if resolved is not None else "stale",
            failure_category="restart_interrupted",
        )
        return resolved

    async def _notify_outcome(
        self, task_id: int, occurrence_key: str, status: str, task=None
    ) -> None:
        notifier = self.outcome_notifier
        if notifier is None:
            occurrence_trace("outcome_notification", outcome="skipped", status=status)
            return
        if status not in ("succeeded", "failed", "retry_pending", "cancelled"):
            occurrence_trace("outcome_notification", outcome="not_applicable", status=status)
            return
        occurrence_trace("outcome_notification_started", status=status)
        try:
            # The due-task path already holds the authoritative row: passing it
            # lets the notifier prove opt-out without two extra reads. The
            # retry path has no row and keeps the notifier's own read.
            await notifier.notify_persisted(task_id, occurrence_key, status, task=task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            occurrence_trace(
                "outcome_notification", outcome="failed", status=status,
                exception=type(exc).__name__,
            )
            logger.exception("Task notification failed for %s", occurrence_key)
            return
        occurrence_trace("outcome_notification", outcome="completed", status=status)

    async def _execute_claimed(
        self, occurrence: OccurrenceRecord, reference: datetime, task=None
    ) -> bool:
        coordinator = self.execution_coordinator
        if coordinator is None:
            occurrence_trace("execution_handoff", outcome="skipped", reason="no_coordinator")
            return False
        with occurrence_scope(
            occurrence.occurrence_key,
            task_id=occurrence.task_id,
            attempt=occurrence.attempt,
        ):
            occurrence_trace("claim_attempt", prior_status=occurrence.status)
            claimed = await self.repository.claim_occurrence(
                self.owner_id, occurrence.task_id, occurrence.occurrence_key,
                occurrence=occurrence,
            )
            if claimed is None:
                occurrence_trace("claim_result", outcome="conflict")
                return False
            if claimed.status != "running":
                occurrence_trace(
                    "claim_result", outcome="not_claimed", status=claimed.status
                )
                return False
            occurrence_trace("claim_result", outcome="claimed", status=claimed.status)
            # The wake loop's reference is the execution's clock too: one coherent
            # instant per wake decides a durable wait boundary, so a woken
            # boundary is judged against the same "now" that selected it.
            occurrence_trace("execution_handoff", outcome="started")
            result = await coordinator.execute(claimed, now=reference)
            occurrence_trace(
                "execution_result",
                success=bool(getattr(result, "success", False)),
                status=getattr(result, "status", "unknown"),
                action_count=getattr(result, "action_count", 0),
                successful_actions=getattr(result, "successful_actions", 0),
            )
            await self._notify_outcome(
                occurrence.task_id, occurrence.occurrence_key,
                getattr(result, "status", "unknown"), task=task,
            )
            return True

    async def _execute_claimed_batch(
        self, occurrences: list[OccurrenceRecord], reference: datetime
    ) -> int:
        """Execute already-claimed occurrences with BOUNDED concurrency.

        Each occurrence is independent and durably claimed before it gets
        here, and the claim CAS remains the duplicate guard, so one slow
        occurrence (AI preparation, provider timeout, large transfer) can no
        longer delay every other due task in the same sweep.
        """
        if not occurrences:
            return 0
        semaphore = asyncio.Semaphore(max(1, min(MAX_CONCURRENT_EXECUTIONS, len(occurrences))))

        async def _one(occurrence: OccurrenceRecord) -> bool:
            async with semaphore:
                try:
                    return await self._execute_claimed(occurrence, reference)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Task execution failed for occurrence %s", occurrence.occurrence_key
                    )
                    return False

        results = await asyncio.gather(*(_one(item) for item in occurrences))
        return sum(1 for item in results if item)

    async def _retry_hint_state(self) -> tuple[datetime | None, bool]:
        """``(earliest_retry_at, known)`` for the due-retry discovery query.

        ``known=False`` keeps the due-retry query intact; ``known=True`` with
        ``None`` proves no retry_pending occurrence exists, and a future hint
        proves none is due yet. A due hint (or an unreadable one) still runs
        the authoritative query and the existing claim CAS.
        """
        try:
            getter = getattr(self.repository, "retry_hint_state", None)
            if callable(getter):
                hint, known = await getter(self.owner_id)
                return hint, bool(known)
            return None, False
        except asyncio.CancelledError:
            raise
        except Exception:
            return None, False

    async def _run_due_retries(self, reference: datetime) -> int:
        retry_hint, retry_known = await self._retry_hint_state()
        if retry_known:
            try:
                if retry_hint is None or retry_hint > reference:
                    return 0
            except TypeError:
                pass
        due = await self.repository.list_due_retry_occurrences(
            self.owner_id, reference, MAX_RETRIES_PER_WAKE
        )
        logger.debug("TASK_SCHEDULER_TRACE stage=retry_discovery due=%s", len(due or []))
        return await self._execute_claimed_batch(list(due or []), reference)

    async def _process_due_task(self, task, reference: datetime) -> tuple[int, bool]:
        """Create the task's due occurrence, execute it, advance its boundary.

        The order is deliberate and unchanged: the boundary is advanced from
        the SCHEDULED boundary (``catch_up_occurrence``) — never from the
        execution finish time — so a delayed wake cannot shift the recurring
        cadence forward. The advance happens after the execution of THIS
        task (and before the next occurrence is prepared ahead), which is what
        keeps a durably prepared action valid at its own boundary: advancing
        bumps the task's CAS version, and the prepared record is stamped with
        the version that must still be current when the boundary executes.

        Returns ``(counted, advanced)``.
        """
        try:
            schedule = parse_schedule(task.schedule_type, task.schedule)
            scheduled, following = catch_up_occurrence(schedule, task.next_run_at, reference)
            key = occurrence_key(task.id, scheduled)
        except (ScheduleError, ValueError) as exc:
            logger.warning("Task %s was not scheduled: %s", task.id, exc)
            return 0, False

        with occurrence_scope(key, task_id=task.id, attempt=1):
            occurrence_trace(
                "due_task_discovered",
                schedule_type=getattr(task, "schedule_type", "unknown"),
                scheduled_for=scheduled.isoformat(),
            )
            try:
                occurrence_trace("occurrence_create_started")
                occurrence = await self.repository.create_occurrence(self.owner_id, {
                    "task_id": task.id, "occurrence_key": key, "definition_version": task.version,
                    "action_snapshot": task.actions, "scheduled_for": scheduled,
                }, task=task)
                occurrence_trace(
                    "occurrence_create_result",
                    outcome="returned" if occurrence is not None else "none",
                    status=getattr(occurrence, "status", "-") if occurrence else "-",
                )
                counted = 0
                if occurrence is not None and occurrence.status == "claimed":
                    if self.execution_coordinator is not None:
                        # Only an occurrence whose persisted state proves it was
                        # never started may be executed here. retry_pending is
                        # owned by the bounded retry path (which honors retry_at —
                        # critical after a restart, where recovery has just armed
                        # the backoff), and running/interrupted/terminal states
                        # belong to recovery or are already finished. The claim CAS
                        # in _execute_claimed is the final duplicate guard.
                        counted = 1 if await self._execute_claimed(occurrence, reference, task) else 0
                    else:
                        # No execution authority: park the occurrence for
                        # deterministic recovery (same contract as the event
                        # dispatcher) instead of leaving it silently claimed.
                        try:
                            await self.repository.transition_occurrence(
                                self.owner_id, task.id, key, "interrupted"
                            )
                            occurrence_trace("execution_handoff", outcome="parked", reason="no_coordinator")
                        except ValueError:
                            occurrence_trace("execution_handoff", outcome="stale", reason="no_coordinator")
                        counted = 1
                elif occurrence is not None:
                    occurrence_trace(
                        "execution_handoff", outcome="skipped",
                        reason="occurrence_not_claimed", status=occurrence.status,
                    )
                next_run = None if (following is None or task.schedule_type == "once") else following
                advanced = await self.repository.advance_next_run(
                    self.owner_id, task.id, task.version, next_run
                )
                occurrence_trace(
                    "occurrence_boundary_advanced",
                    outcome="advanced" if advanced is not None else "stale",
                    next_run=(next_run.isoformat() if isinstance(next_run, datetime) else "none"),
                )
                if following is not None and task.schedule_type != "once":
                    await self._prepare_next_ahead(task, following, reference)
                return counted, advanced is not None
            except (ScheduleError, ValueError) as exc:
                occurrence_trace(
                    "scheduler_rejected", exception=type(exc).__name__,
                    category="schedule_or_state_invalid",
                )
                logger.warning("Task %s was not scheduled: %s", task.id, exc)
                return 0, False

    async def _run_due_sweeps(self, reference: datetime) -> tuple[int, bool]:
        """Serve EVERY due task in this wake, bounded but not serialized.

        Each sweep takes up to ``MAX_TASKS_PER_WAKE`` due tasks and runs them
        with bounded concurrency, so one slow task (AI preparation, provider
        timeout, large transfer) no longer delays the others, and a due task
        that lands just after a wake is not deferred a whole poll interval.
        Sweeps repeat until no task is due or nothing advanced (a stale
        version), bounded by ``MAX_SWEEPS_PER_WAKE``: more due tasks than one
        batch no longer have to wait for the next wake (starvation).

        Returns ``(processed, progressed)``; ``progressed`` is False only when
        no boundary moved, so the wake's earlier hint still stands.
        """
        processed = 0
        progressed_any = False
        for _sweep in range(MAX_SWEEPS_PER_WAKE):
            due = await self.repository.list_due_tasks(self.owner_id, reference, MAX_TASKS_PER_WAKE)
            logger.debug(
                "TASK_SCHEDULER_TRACE stage=due_sweep due=%s sweep=%s",
                len(due or []), _sweep + 1,
            )
            if not due:
                break
            semaphore = asyncio.Semaphore(max(1, min(MAX_CONCURRENT_EXECUTIONS, len(due))))

            async def _one(task):
                async with semaphore:
                    try:
                        return await self._process_due_task(task, reference)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Task %s scheduling failed", task.id)
                        return 0, False

            outcomes = await asyncio.gather(*(_one(task) for task in due))
            progressed = False
            for counted, advanced in outcomes:
                processed += counted
                progressed = progressed or advanced
            progressed_any = progressed_any or progressed
            if not progressed:
                break
        return processed, progressed_any

    async def _start_maintenance(self, reference: datetime) -> None:
        """Ask Model Maintenance for due work on THIS scheduler wake.

        No second loop: due work is claimed and launched as one tracked task
        (single-flight inside the service) while the task scheduler continues
        serving Taskloom boundaries.
        """
        if self.maintenance is None:
            return
        try:
            actions = await self.maintenance.take_due(reference)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Model maintenance scheduling failed")
            return
        if not actions:
            return
        task = asyncio.create_task(
            self.maintenance.execute_actions(actions),
            name="lifeos-model-maintenance",
        )
        self._maintenance_tasks.add(task)
        task.add_done_callback(self._maintenance_tasks.discard)

    async def _task_hint_state(self) -> tuple[datetime | None, bool]:
        """``(hint, known)`` for the Taskloom boundary.

        ``known=False`` means the advisory read failed; the caller must still
        query due tasks. ``known=True`` with ``hint=None`` proves no active
        scheduled task exists.
        """
        try:
            getter = getattr(self.repository, "next_run_hint_state", None)
            if callable(getter):
                hint, known = await getter(self.owner_id)
                return hint, bool(known)
            hint = await self.repository.next_run_hint(self.owner_id)
            return hint, hint is not None
        except asyncio.CancelledError:
            raise
        except Exception:
            return None, False

    async def _next_hint_from_task(self, task_hint: datetime | None) -> datetime | None:
        """Combine the task hint with the maintenance hint for the sleep."""
        hint = task_hint
        if self.maintenance is not None:
            try:
                maintenance_hint = self.maintenance.next_due()
            except Exception:
                maintenance_hint = None
            if maintenance_hint is not None and (hint is None or maintenance_hint < hint):
                hint = maintenance_hint
        return hint

    async def _next_hint(self) -> datetime | None:
        """Nearest advisory boundary (Taskloom or Model Maintenance)."""
        task_hint, _known = await self._task_hint_state()
        return await self._next_hint_from_task(task_hint)

    async def run_once(self, now: datetime | None = None) -> int:
        reference = now or datetime.now(timezone.utc)
        # A hint belongs to the wake that read it; never let an earlier one
        # survive into this wake's sleep.
        self._wake_hint = None
        self._wake_hint_known = False
        await self._start_maintenance(reference)
        processed = await self._run_due_retries(reference)
        task_hint, task_known = await self._task_hint_state()
        hint = await self._next_hint_from_task(task_hint)
        try:
            boundary_ahead = task_known and (
                task_hint is None or task_hint > reference
            )
        except TypeError:
            boundary_ahead = False
        if boundary_ahead:
            # No task boundary has arrived (or no active scheduled task
            # exists), so the due-task query cannot match a row. The hint was
            # read at this wake, so the following sleep is unchanged — it just
            # no longer costs a second read.
            self._wake_hint = hint
            self._wake_hint_known = True
            return processed
        due_processed, progressed = await self._run_due_sweeps(reference)
        processed += due_processed
        # Only an advanced boundary makes the pre-sweep hint stale. When the
        # sweep advanced nothing (no due row, a stale version, or a schedule
        # the loop cannot advance) the nearest boundary cannot have moved
        # closer than the hint already says, and the sleep is bounded by the
        # poll interval anyway — so the sleep reuses this reading instead of
        # asking the same question twice in one wake.
        if progressed:
            # The sweep moved the boundary this hint described, so the sleep
            # must read the new nearest one. This is the only path that pays a
            # second hint read, and it pays it because the value changed.
            self._wake_hint = None
            self._wake_hint_known = False
        else:
            self._wake_hint = hint
            self._wake_hint_known = True
        return processed

    async def _sleep_seconds(self) -> float:
        """Seconds until the nearest boundary, bounded by the poll interval.

        The repository hint is advisory: any failure (or no active task)
        falls back to the plain poll interval, so this can never make the
        loop sleep longer than ``WAKE_INTERVAL_SECONDS`` nor starve due
        retries.
        """
        hint, self._wake_hint = self._wake_hint, None
        known, self._wake_hint_known = self._wake_hint_known, False
        if not known:
            hint = await self._next_hint()
        if hint is None:
            return WAKE_INTERVAL_SECONDS
        try:
            delta = (hint - datetime.now(timezone.utc)).total_seconds()
        except TypeError:
            return WAKE_INTERVAL_SECONDS
        if delta <= 0:
            # A due task that could not advance must not turn the loop into a
            # one-second poll. The next wake still re-reads it; invalid state
            # is retried at the normal poll ceiling, not continuously.
            return WAKE_INTERVAL_SECONDS
        return max(MIN_WAKE_SECONDS, min(WAKE_INTERVAL_SECONDS, delta))

    async def run(self) -> None:
        try:
            while not self._stop.is_set():
                await self.run_once()
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=await self._sleep_seconds()
                    )
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise

    async def _prepare_next_ahead(self, task, boundary: datetime, reference: datetime) -> None:
        """Ensure the NEXT occurrence of a recurring AI task is prepared before
        its boundary (content only — never a Telegram side effect).

        The occurrence is created idempotently (deterministic key). Only an
        unstarted (``claimed``) occurrence without durable preparation is
        prepared, and at most one bounded tracked task per occurrence key
        runs at a time; the wake loop never waits for it. If preparation
        misses the boundary, execution still happens through the existing
        occurrence-time preparation path — honestly, never as a guessed run.
        """
        coordinator = self.execution_coordinator
        if coordinator is None or not hasattr(coordinator, "prepare_ahead"):
            return
        instruction = getattr(task, "ai_instruction", None)
        if not isinstance(instruction, str) or not instruction.strip():
            return
        if (boundary - reference).total_seconds() > PREPARE_AHEAD_HORIZON_SECONDS:
            return
        # The durable preparation column holds exactly ONE PreparedAction, so a
        # multi-action AI task can never consume an ahead-of-time provider round:
        # it would be paid for and thrown away, then paid again at the boundary.
        # Those tasks keep their existing occurrence-time preparation only.
        if len(getattr(task, "actions", None) or []) != 1:
            return
        try:
            occurrence = await self.repository.create_occurrence(self.owner_id, {
                "task_id": task.id,
                "occurrence_key": occurrence_key(task.id, boundary),
                "definition_version": task.version,
                "action_snapshot": task.actions,
                "scheduled_for": boundary,
            }, task=task)
        except (ValueError, TypeError):
            return
        if occurrence is None or occurrence.status != "claimed":
            return
        if occurrence.preparation_metadata:
            return
        key = occurrence.occurrence_key
        existing = self._preparations.get(key)
        if existing is not None and not existing.done():
            return
        self._preparations[key] = asyncio.create_task(
            self._run_preparation(occurrence), name=f"lifeos-task-prepare:{key}"
        )

    async def _run_preparation(self, occurrence) -> None:
        try:
            await asyncio.wait_for(
                self.execution_coordinator.prepare_ahead(occurrence),
                timeout=PREPARE_AHEAD_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Prepare-ahead failed for occurrence %s", occurrence.occurrence_key)
        finally:
            self._preparations.pop(occurrence.occurrence_key, None)