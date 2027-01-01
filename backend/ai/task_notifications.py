"""Notification wiring for persisted occurrence outcomes."""
from __future__ import annotations

import logging
from typing import Any

from backend.ai.database.task_repository import OccurrenceRecord, TaskRepository
from backend.ai.notifications import TaskNotification, TaskNotificationService

logger = logging.getLogger(__name__)


class TaskOutcomeNotifier:
    """Notify only after the repository confirms the requested outcome AND
    the task definition explicitly opted into outcome notifications.

    Scheduled execution is silent by default: internal diagnostics and the
    durable occurrence record carry the outcome. A Telegram notification is
    sent only when the task's ``notification_destination.notify_on_outcome``
    is ``true`` (set at creation time when the user asked to be notified),
    so Saved Messages can never become an execution-log sink.
    """

    def __init__(self, repository: TaskRepository, notifications: TaskNotificationService, owner_id: int) -> None:
        self.repository = repository
        self.notifications = notifications
        self.owner_id = owner_id

    @staticmethod
    def _enabled(task: Any) -> bool:
        """True when this task definition explicitly opted into notifications.

        A deleted task's lifecycle is over; its occurrences never notify.
        """
        if str(getattr(task, "status", "") or "") == "deleted":
            return False
        destination = getattr(task, "notification_destination", None) or {}
        return destination.get("notify_on_outcome") is True

    async def notify_persisted(
        self,
        task_id: int,
        occurrence_key: str,
        expected_status: str,
        *,
        task: Any = None,
    ) -> bool:
        """Notify about ONE persisted outcome, reading only what is needed.

        ``task`` may be the authoritative row the caller already holds (the
        scheduler's due-task read, the event dispatcher's matched row). When
        that row proves the task does not want outcome notifications, neither
        database read below can change the answer, so neither is performed.
        The eligibility proof is never skipped: a caller without a row (the
        retry path) keeps the original read-then-check sequence, and a row is
        trusted only when it is THIS task's and THIS owner's.
        """
        trusted = (
            task is not None
            and getattr(task, "id", None) == task_id
            and getattr(task, "owner_id", None) == self.owner_id
        )
        if trusted and not self._enabled(task):
            logger.debug(
                "TASK_OUTCOME_SILENT task_id=%s occurrence_key=%s status=%s",
                task_id, occurrence_key, expected_status,
            )
            return False
        if not trusted:
            # Prove the task opt-in BEFORE reading the occurrence: a task that
            # never opted into outcome notifications cannot change that answer
            # by the occurrence's status, and the retry path holds no task row.
            task = await self.repository.get_task(self.owner_id, task_id)
            if task is None:
                return False
            if not self._enabled(task):
                logger.debug(
                    "TASK_OUTCOME_SILENT task_id=%s occurrence_key=%s status=%s",
                    task_id, occurrence_key, expected_status,
                )
                return False
        occurrence = await self.repository.get_occurrence(self.owner_id, task_id, occurrence_key)
        if occurrence is None or occurrence.status != expected_status:
            return False
        message = self._message(occurrence)
        return await self.notifications.send(TaskNotification(
            owner_id=self.owner_id,
            task_id=task_id,
            occurrence_key=occurrence_key,
            kind=expected_status,
            message=message,
        ))

    @staticmethod
    def _message(occurrence: OccurrenceRecord) -> str:
        if occurrence.status == "succeeded":
            return f"Task occurrence {occurrence.occurrence_key} succeeded."
        if occurrence.status == "retry_pending":
            return f"Task occurrence {occurrence.occurrence_key} will retry at {occurrence.retry_at.isoformat() if occurrence.retry_at else 'a later time'}."
        if occurrence.status == "cancelled":
            return f"Task occurrence {occurrence.occurrence_key} was cancelled."
        error = str((occurrence.error_metadata or {}).get("error_class", "execution failed"))[:200]
        return f"Task occurrence {occurrence.occurrence_key} failed: {error}."
