"""Regression tests for the QQ OA task store."""

import asyncio

import pytest
import pytest_asyncio

from astrbot_plugin_oa import store
from astrbot_plugin_oa.store import Task, TaskError, TaskStore

GROUP = "qq:GroupMessage:group-a"
OTHER_GROUP = "qq:GroupMessage:group-b"
NOW = 1_800_000_000


@pytest_asyncio.fixture
async def task_store(tmp_path, monkeypatch):
    """Create a database with a fixed application clock."""
    monkeypatch.setattr(store, "time", lambda: NOW)
    task_store = TaskStore(tmp_path / "oa.sqlite3")
    await task_store.initialize()
    return task_store


@pytest.mark.asyncio
async def test_retried_confirmation_creates_one_durable_task(task_store, monkeypatch):
    another_connection = TaskStore(task_store.path)
    fields = (
        GROUP,
        "creator",
        "Creator",
        "assignee",
        "Assignee",
        "Submit the report",
        NOW + 100,
    )
    first, second = await asyncio.gather(
        task_store.create(*fields, request_id="draft"),
        another_connection.create(*fields, request_id="draft"),
    )
    assert first == second

    reloaded = TaskStore(task_store.path)
    await reloaded.initialize()
    monkeypatch.setattr(store, "time", lambda: NOW + 101)
    assert await reloaded.create(*fields, request_id="draft") == first
    assert await reloaded.list_tasks(GROUP) == [first]
    history = await reloaded.history(GROUP, first.id)
    assert [(change.action, change.actor_id) for change in history] == [
        ("created", "creator")
    ]

    monkeypatch.setattr(store, "time", lambda: NOW)
    other = await reloaded.create(OTHER_GROUP, *fields[1:], request_id="draft")
    assert first.id != other.id
    assert await reloaded.list_tasks(OTHER_GROUP) == [other]


@pytest.mark.asyncio
async def test_task_access_changes_with_assignee_and_scope(task_store):
    task = await task_store.create(
        GROUP,
        "creator",
        "Creator",
        "assignee-a",
        "Same name",
        "Submit the report",
        NOW + 100,
        request_id="draft",
    )
    assert await task_store.list_tasks(GROUP, assignee_id="assignee-a") == [task]
    assert not await task_store.list_tasks(GROUP, assignee_id="assignee-b")
    assert not await task_store.list_tasks(OTHER_GROUP, assignee_id="assignee-a")
    with pytest.raises(TaskError, match="missing"):
        await task_store.history(OTHER_GROUP, task.id)
    with pytest.raises(TaskError, match="missing"):
        await task_store.update(
            OTHER_GROUP, task.id, "creator", "Creator", task.version, content="New"
        )
    with pytest.raises(TaskError, match="forbidden"):
        await task_store.update(
            GROUP, task.id, "guest", "Guest", task.version, status="cancelled"
        )

    moved = await task_store.update(
        GROUP,
        task.id,
        "assignee-a",
        "Same name",
        task.version,
        assignee_id="assignee-b",
        assignee_name="Same name",
    )
    assert moved.version == task.version + 1
    assert moved.reminder_revision == task.reminder_revision
    assert await task_store.list_tasks(GROUP, assignee_id="assignee-b") == [moved]
    assert not await task_store.list_tasks(GROUP, assignee_id="assignee-a")
    with pytest.raises(TaskError, match="forbidden"):
        await task_store.update(
            GROUP,
            moved.id,
            "assignee-a",
            "Same name",
            moved.version,
            status="completed",
        )
    completed = await task_store.update(
        GROUP,
        moved.id,
        "assignee-b",
        "Same name",
        moved.version,
        status="completed",
    )
    assert not await task_store.list_open_tasks()
    assert await task_store.list_tasks(GROUP, creator_id="creator", history=True) == [
        completed
    ]
    changes = await task_store.history(GROUP, completed.id)
    assert [change.action for change in changes] == ["completed", "assignee", "created"]
    assert [change.actor_id for change in changes] == [
        "assignee-b",
        "assignee-a",
        "creator",
    ]
    assert changes[1].old_value == "Same name (assignee-a)"
    assert changes[1].new_value == "Same name (assignee-b)"
    with pytest.raises(TaskError, match="closed"):
        await task_store.update(
            GROUP,
            completed.id,
            "creator",
            "Creator",
            completed.version,
            status="cancelled",
        )


@pytest.mark.asyncio
async def test_simultaneous_writes_from_same_version_keep_one_change(task_store):
    task = await task_store.create(
        GROUP, "creator", "", "assignee", "", "Original", NOW + 100, request_id="draft"
    )
    results = await asyncio.gather(
        task_store.update(
            GROUP, task.id, "creator", "", task.version, content="Creator edit"
        ),
        TaskStore(task_store.path).update(
            GROUP, task.id, "assignee", "", task.version, content="Assignee edit"
        ),
        return_exceptions=True,
    )
    edits = [result for result in results if isinstance(result, Task)]
    assert len(edits) == 1
    assert [result.code for result in results if isinstance(result, TaskError)] == [
        "stale"
    ]
    assert edits[0] == await task_store.get(GROUP, task.id)
    changes = await task_store.history(GROUP, task.id)
    assert [change.action for change in changes] == ["content", "created"]
    assert changes[0].old_value == "Original"
    assert changes[0].new_value == edits[0].content


@pytest.mark.asyncio
async def test_reminder_revision_tracks_actual_deadline_changes(
    task_store, monkeypatch
):
    task = await task_store.create(
        GROUP, "creator", "", "assignee", "", "Original", NOW + 100, request_id="draft"
    )
    monkeypatch.setattr(store, "time", lambda: NOW + 1)
    edited = await task_store.update(
        GROUP, task.id, "creator", "", task.version, content="Edited"
    )
    assert edited.remind_from == task.remind_from == NOW
    assert edited.reminder_revision == task.reminder_revision == 1

    rescheduled = await task_store.update(
        GROUP, task.id, "creator", "", edited.version, deadline=NOW + 200
    )
    restored = await task_store.update(
        GROUP, task.id, "creator", "", rescheduled.version, deadline=task.deadline
    )
    unchanged = await task_store.update(
        GROUP, task.id, "creator", "", restored.version, deadline=restored.deadline
    )
    assert unchanged == restored
    assert rescheduled.remind_from == restored.remind_from == NOW + 1
    assert (rescheduled.reminder_revision, restored.reminder_revision) == (2, 3)
    assert [change.action for change in await task_store.history(GROUP, task.id)] == [
        "deadline",
        "deadline",
        "content",
        "created",
    ]


@pytest.mark.asyncio
async def test_unrenderable_deadline_does_not_persist(task_store):
    with pytest.raises(TaskError, match="invalid"):
        await task_store.create(
            GROUP, "creator", "", "assignee", "", "Task", 1 << 62, request_id="draft"
        )
    task = await task_store.create(
        GROUP, "creator", "", "assignee", "", "Task", NOW + 100, request_id="draft"
    )
    with pytest.raises(TaskError, match="invalid"):
        await task_store.update(
            GROUP, task.id, "creator", "", task.version, deadline=1 << 62
        )
    assert await task_store.get(GROUP, task.id) == task
