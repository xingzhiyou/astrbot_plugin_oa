"""Schedule and record QQ OA reminders against persisted task deadlines."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time

import aiosqlite

from astrbot import logger

from .store import NO_DEADLINE, Task, TaskError, TaskStore

BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
_DAY_SECONDS = 24 * 60 * 60
_REMINDER_HOUR_SECONDS = 9 * 60 * 60
_POLL_SECONDS = 15
_MAX_ATTEMPTS = 4


class ReminderUnavailable(Exception):
    """Indicate a temporary failure known to precede the QQ send."""


class ReminderService:
    """Send calendar-day reminders with a durable claim for each delivery."""

    def __init__(
        self,
        path: Path,
        store: TaskStore,
        send: Callable[[Task, str], Awaitable[None]],
    ) -> None:
        """Configure delivery for persisted group tasks.

        Args:
            path: SQLite database shared with the task store.
            store: Store used to discover and recheck open tasks.
            send: Delivery callback receiving the current task and the slot
                (``day_before`` or ``due_day``). Raise ``ReminderUnavailable``
                only if retrying cannot repeat a send.
        """
        self._path = path
        self._store = store
        self._send = send

    async def initialize(self) -> None:
        """Initialize delivery records in the task database."""
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS reminder_deliveries (
                    task_id INTEGER NOT NULL,
                    reminder_revision INTEGER NOT NULL,
                    slot TEXT NOT NULL,
                    scheduled_at INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    retry_at INTEGER,
                    error_type TEXT,
                    PRIMARY KEY (task_id, reminder_revision, slot)
                )
                """
            )
            await db.commit()

    async def run(self) -> None:
        """Check reminders until the plugin cancels the worker."""
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("OA reminder polling failed")
            await asyncio.sleep(_POLL_SECONDS)

    async def run_once(self) -> None:
        """Deliver eligible reminders that still fall on their Beijing date."""
        for task in await self._store.list_open_tasks():
            if task.deadline == NO_DEADLINE:
                continue
            deadline = datetime.fromtimestamp(task.deadline, BEIJING)
            midnight = int(deadline.replace(hour=0, minute=0, second=0).timestamp())
            day_before = midnight - _DAY_SECONDS + _REMINDER_HOUR_SECONDS
            due_day = min(task.deadline, midnight + _REMINDER_HOUR_SECONDS)
            for slot, scheduled_at, expires_at in (
                ("day_before", day_before, midnight),
                ("due_day", due_day, midnight + _DAY_SECONDS),
            ):
                if task.remind_from <= scheduled_at <= int(time()) < expires_at:
                    await self._deliver(task, slot, scheduled_at, expires_at)

    async def _deliver(
        self, task: Task, slot: str, scheduled_at: int, expires_at: int
    ) -> None:
        """Claim a reminder and record its delivery outcome.

        Args:
            task: Task snapshot read by the polling pass.
            slot: Calendar reminder identifier within the deadline revision.
            scheduled_at: Unix time when this reminder becomes eligible.
            expires_at: Unix time of the next Beijing midnight.
        """
        key = (task.id, task.reminder_revision, slot)
        now = int(time())
        async with aiosqlite.connect(self._path) as db:
            # Claim before sending so concurrent or restarted workers cannot
            # repeat a delivery whose outcome could be unknown.
            async with db.execute(
                """
                INSERT INTO reminder_deliveries (
                    task_id, reminder_revision, slot, scheduled_at, status,
                    attempts, updated_at
                ) VALUES (?, ?, ?, ?, 'sending', 1, ?)
                ON CONFLICT (task_id, reminder_revision, slot) DO UPDATE SET
                    status = 'sending', attempts = attempts + 1,
                    updated_at = excluded.updated_at, retry_at = NULL
                WHERE status = 'retry' AND retry_at <= excluded.updated_at
                """,
                (*key, scheduled_at, now),
            ) as claim:
                if claim.rowcount == 0:
                    return
            async with db.execute(
                """
                SELECT attempts FROM reminder_deliveries
                WHERE task_id = ? AND reminder_revision = ? AND slot = ?
                """,
                key,
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                attempts = row[0]
            await db.commit()

        status = "skipped"
        retry_at = None
        error_type = None
        sending = False
        try:
            current = await self._store.get(task.scope, task.id)
            if (
                current.status == "open"
                and current.reminder_revision == task.reminder_revision
                and current.deadline == task.deadline
                and int(time()) < expires_at
            ):
                sending = True
                await self._send(current, slot)
                status = "sent"
        except Exception as error:
            if sending or not (
                isinstance(error, TaskError) and error.code == "missing"
            ):
                status = "failed"
                error_type = type(error).__name__
                if not sending or isinstance(error, ReminderUnavailable):
                    candidate = int(time()) + 60 * (2 ** (attempts - 1))
                    if attempts < _MAX_ATTEMPTS and candidate < expires_at:
                        status = "retry"
                        retry_at = candidate
                logger.warning(
                    "OA reminder delivery for task %s (%s, attempt %s) ended with %s: %s",
                    task.id,
                    slot,
                    attempts,
                    status,
                    error_type,
                )

        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                """
                UPDATE reminder_deliveries
                SET status = ?, retry_at = ?, error_type = ?, updated_at = ?
                WHERE task_id = ? AND reminder_revision = ? AND slot = ?
                """,
                (status, retry_at, error_type, int(time()), *key),
            )
            await db.commit()
