"""Persistent group tasks and their change history."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import time

import aiosqlite

_TASK_COLUMNS = (
    "id, scope, creator_id, creator_name, assignee_id, assignee_name, "
    "content, deadline, remind_from, status, version, reminder_revision"
)
_SQLITE_MAX_INTEGER = (1 << 63) - 1
# Valid deadlines are future Unix timestamps. Zero fits the existing schema.
NO_DEADLINE = 0
_MAX_DEADLINE = 253_402_271_999  # 9999-12-31 23:59:59 UTC+08:00


@dataclass(frozen=True)
class Task:
    """Current task state, including its independently versioned reminder schedule."""

    id: int
    scope: str
    creator_id: str
    creator_name: str
    assignee_id: str
    assignee_name: str
    content: str
    deadline: int
    remind_from: int
    status: str
    version: int
    reminder_revision: int = 1


@dataclass(frozen=True)
class TaskChange:
    """One field or lifecycle change made by a member."""

    actor_id: str
    actor_name: str
    action: str
    timestamp: int
    old_value: str | None
    new_value: str | None


class TaskError(Exception):
    """A task operation failed a business rule."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TaskStore:
    """Store tasks separately from the AstrBot core database."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        """Yield a SQLite connection with named rows and foreign key checks."""
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys = ON")
            yield db

    async def initialize(self) -> None:
        """Create the task and history tables if they do not exist."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as db:
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    scope TEXT NOT NULL,
                    creator_id TEXT NOT NULL,
                    creator_name TEXT NOT NULL,
                    assignee_id TEXT NOT NULL,
                    assignee_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    deadline INTEGER NOT NULL,
                    remind_from INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open', 'completed', 'cancelled')),
                    version INTEGER NOT NULL DEFAULT 1,
                    reminder_revision INTEGER NOT NULL DEFAULT 1,
                    request_id TEXT NOT NULL,
                    UNIQUE (scope, creator_id, request_id)
                );
                CREATE INDEX IF NOT EXISTS tasks_group_list
                    ON tasks (scope, status, deadline, id);
                CREATE TABLE IF NOT EXISTS task_changes (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL REFERENCES tasks (id),
                    actor_id TEXT NOT NULL,
                    actor_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    timestamp INTEGER NOT NULL,
                    old_value TEXT,
                    new_value TEXT
                );
                CREATE INDEX IF NOT EXISTS task_change_history
                    ON task_changes (task_id, id DESC);
                """
            )

    async def create(
        self,
        scope: str,
        creator_id: str,
        creator_name: str,
        assignee_id: str,
        assignee_name: str,
        content: str,
        deadline: int | None = None,
        *,
        request_id: str,
    ) -> Task:
        """Create a task and its first audit entry together.

        Args:
            scope: Unified origin of the QQ group.
            creator_id: OpenID of the member confirming the task.
            creator_name: Display name of that member.
            assignee_id: OpenID of the assigned member.
            assignee_name: Display name of the assigned member.
            content: Task description.
            deadline: Deadline as Unix seconds, if the task has one.
            request_id: Stable draft identifier reused for every confirmation.

        Returns:
            The newly created task or the existing task for a repeated request.

        Raises:
            TaskError: A required field is missing or the deadline has passed.
        """
        if not all(
            isinstance(value, str) and value.strip()
            for value in (scope, creator_id, assignee_id, content, request_id)
        ):
            raise TaskError("invalid")
        if not isinstance(creator_name, str) or not isinstance(assignee_name, str):
            raise TaskError("invalid")

        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                f"""
                SELECT {_TASK_COLUMNS} FROM tasks
                WHERE scope = ? AND creator_id = ? AND request_id = ?
                """,
                (scope, creator_id, request_id),
            ) as cursor:
                previous = await cursor.fetchone()
            if previous is not None:
                return Task(**dict(previous))

            now = int(time())
            if deadline is not None and (
                type(deadline) is not int or not now < deadline <= _MAX_DEADLINE
            ):
                raise TaskError("invalid")
            async with db.execute(
                """
                INSERT INTO tasks (
                    scope, creator_id, creator_name, assignee_id, assignee_name,
                    content, deadline, remind_from, request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope,
                    creator_id,
                    creator_name,
                    assignee_id,
                    assignee_name,
                    content.strip(),
                    NO_DEADLINE if deadline is None else deadline,
                    now,
                    request_id,
                ),
            ) as cursor:
                task_id = cursor.lastrowid
            assert task_id is not None
            await db.execute(
                """
                INSERT INTO task_changes (task_id, actor_id, actor_name, action, timestamp)
                VALUES (?, ?, ?, 'created', ?)
                """,
                (task_id, creator_id, creator_name, now),
            )
            task = await self._get_task(db, scope, task_id)
            await db.commit()
            return task

    async def _get_task(
        self, db: aiosqlite.Connection, scope: str, task_id: int
    ) -> Task:
        """Read a group-scoped task on the caller's connection.

        Args:
            db: Current connection, which may hold a write transaction.
            scope: Unified origin of the QQ group.
            task_id: Task number.

        Returns:
            The task in that group.

        Raises:
            TaskError: The ID is invalid or the task is absent in this group.
        """
        if type(task_id) is not int or not 0 < task_id <= _SQLITE_MAX_INTEGER:
            raise TaskError("invalid")
        async with db.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE scope = ? AND id = ?",
            (scope, task_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise TaskError("missing")
        return Task(**dict(row))

    async def get(self, scope: str, task_id: int) -> Task:
        """Find a task in its group.

        Args:
            scope: Unified origin of the QQ group.
            task_id: Task number.

        Returns:
            The stored task.

        Raises:
            TaskError: The ID is invalid or the task is absent in this group.
        """
        async with self._connect() as db:
            return await self._get_task(db, scope, task_id)

    async def list_tasks(
        self,
        scope: str,
        *,
        assignee_id: str | None = None,
        creator_id: str | None = None,
        history: bool = False,
        offset: int = 0,
        limit: int = 10,
    ) -> list[Task]:
        """List a group's open or historical tasks with optional identity filters.

        Args:
            scope: Unified origin of the QQ group.
            assignee_id: Filter by the current assignee's OpenID if provided.
            creator_id: Filter by the creator's OpenID if provided.
            history: Select completed and cancelled tasks when true.
            offset: Number of results to skip.
            limit: Maximum number of results to return.

        Returns:
            Open tasks by deadline or historical tasks by descending task number.

        Raises:
            TaskError: The page bounds are invalid.
        """
        if (
            type(offset) is not int
            or not 0 <= offset <= _SQLITE_MAX_INTEGER
            or type(limit) is not int
            or not 0 < limit <= _SQLITE_MAX_INTEGER
        ):
            raise TaskError("invalid")
        conditions = ["scope = ?", "status != 'open'" if history else "status = 'open'"]
        params: list[str | int] = [scope]
        if assignee_id is not None:
            conditions.append("assignee_id = ?")
            params.append(assignee_id)
        if creator_id is not None:
            conditions.append("creator_id = ?")
            params.append(creator_id)
        params.extend((limit, offset))

        order = "id DESC" if history else f"deadline = {NO_DEADLINE}, deadline, id"
        async with (
            self._connect() as db,
            db.execute(
                f"""
                SELECT {_TASK_COLUMNS} FROM tasks WHERE {" AND ".join(conditions)}
                ORDER BY {order} LIMIT ? OFFSET ?
                """,
                params,
            ) as cursor,
        ):
            return [Task(**dict(row)) for row in await cursor.fetchall()]

    async def list_open_tasks(self) -> list[Task]:
        """List open tasks across groups for reminder scheduling."""
        async with (
            self._connect() as db,
            db.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE status = 'open'",
            ) as cursor,
        ):
            return [Task(**dict(row)) for row in await cursor.fetchall()]

    async def update(
        self,
        scope: str,
        task_id: int,
        actor_id: str,
        actor_name: str,
        version: int,
        *,
        content: str | None = None,
        deadline: int | None = None,
        assignee_id: str | None = None,
        assignee_name: str | None = None,
        status: str | None = None,
    ) -> Task:
        """Apply changes to an open task using the version from its card.

        Args:
            scope: Unified origin of the QQ group.
            task_id: Task number.
            actor_id: OpenID of the member submitting the change.
            actor_name: Display name of that member.
            version: Task version shown on the member's card.
            content: Replacement task description if provided.
            deadline: Replacement Unix deadline or NO_DEADLINE to clear it.
            assignee_id: Replacement assignee OpenID if provided.
            assignee_name: Name associated with the replacement assignee.
            status: A terminal status if the task is being closed.

        Returns:
            The current task after applying the requested changes.

        Raises:
            TaskError: The task cannot be changed by this member or the input is invalid.
        """
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            task = await self._get_task(db, scope, task_id)
            if actor_id not in (task.creator_id, task.assignee_id):
                raise TaskError("forbidden")
            if type(version) is not int or version != task.version:
                raise TaskError("stale")
            if task.status != "open":
                raise TaskError("closed")
            if status not in (None, "completed", "cancelled"):
                raise TaskError("invalid")
            if content is not None and (
                not isinstance(content, str) or not content.strip()
            ):
                raise TaskError("invalid")
            if assignee_id is not None and (
                not isinstance(assignee_id, str) or not assignee_id.strip()
            ):
                raise TaskError("invalid")
            if assignee_name is not None and (
                assignee_id is None or not isinstance(assignee_name, str)
            ):
                raise TaskError("invalid")
            if not isinstance(actor_name, str):
                raise TaskError("invalid")

            now = int(time())
            deadline_changed = deadline is not None and deadline != task.deadline
            if deadline is not None and (
                type(deadline) is not int
                or (
                    deadline_changed
                    and deadline != NO_DEADLINE
                    and not now < deadline <= _MAX_DEADLINE
                )
            ):
                raise TaskError("invalid")
            new_name = task.assignee_name
            if assignee_name is not None:
                new_name = assignee_name
            elif assignee_id is not None and assignee_id != task.assignee_id:
                new_name = ""
            updated = replace(
                task,
                content=task.content if content is None else content.strip(),
                deadline=task.deadline if deadline is None else deadline,
                remind_from=now if deadline_changed else task.remind_from,
                assignee_id=task.assignee_id if assignee_id is None else assignee_id,
                assignee_name=new_name,
                status=task.status if status is None else status,
                reminder_revision=task.reminder_revision + int(deadline_changed),
            )
            if updated == task:
                return task

            changes: list[tuple[str, str, str]] = []
            if updated.content != task.content:
                changes.append(("content", task.content, updated.content))
            if deadline_changed:
                changes.append(("deadline", str(task.deadline), str(updated.deadline)))
            if (updated.assignee_id, updated.assignee_name) != (
                task.assignee_id,
                task.assignee_name,
            ):
                old_assignee = task.assignee_name or task.assignee_id
                new_assignee = updated.assignee_name or updated.assignee_id
                if old_assignee == new_assignee:
                    old_assignee = f"{old_assignee} ({task.assignee_id})"
                    new_assignee = f"{new_assignee} ({updated.assignee_id})"
                changes.append(("assignee", old_assignee, new_assignee))
            if status is not None:
                changes.append((status, task.status, status))

            updated = replace(updated, version=task.version + 1)
            await db.execute(
                """
                UPDATE tasks SET content = ?, deadline = ?, remind_from = ?,
                    assignee_id = ?, assignee_name = ?, status = ?,
                    version = ?, reminder_revision = ?
                WHERE scope = ? AND id = ?
                """,
                (
                    updated.content,
                    updated.deadline,
                    updated.remind_from,
                    updated.assignee_id,
                    updated.assignee_name,
                    updated.status,
                    updated.version,
                    updated.reminder_revision,
                    scope,
                    task_id,
                ),
            )
            await db.executemany(
                """
                INSERT INTO task_changes (
                    task_id, actor_id, actor_name, action, timestamp, old_value, new_value
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (task_id, actor_id, actor_name, action, now, old, new)
                    for action, old, new in changes
                ),
            )
            await db.commit()
            return updated

    async def history(
        self, scope: str, task_id: int, *, offset: int = 0, limit: int = 10
    ) -> list[TaskChange]:
        """Read a group's task changes in reverse write order.

        Args:
            scope: Unified origin of the QQ group.
            task_id: Task number.
            offset: Number of results to skip.
            limit: Maximum number of entries to return.

        Returns:
            History entries from newest to oldest.

        Raises:
            TaskError: The task is absent in this group or the input is invalid.
        """
        if (
            type(offset) is not int
            or not 0 <= offset <= _SQLITE_MAX_INTEGER
            or type(limit) is not int
            or not 0 < limit <= _SQLITE_MAX_INTEGER
        ):
            raise TaskError("invalid")
        async with self._connect() as db:
            await self._get_task(db, scope, task_id)
            async with db.execute(
                """
                SELECT actor_id, actor_name, action, timestamp, old_value, new_value
                FROM task_changes WHERE task_id = ? ORDER BY id DESC LIMIT ? OFFSET ?
                """,
                (task_id, limit, offset),
            ) as cursor:
                return [TaskChange(**dict(row)) for row in await cursor.fetchall()]
