"""Regression tests for the QQ OA reminder schedule and delivery ledger."""

import asyncio
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_oa import reminders
from astrbot_plugin_oa.reminders import (
    BEIJING,
    ReminderService,
    ReminderUnavailable,
)
from astrbot_plugin_oa.store import Task, TaskStore


def _beijing_time(day: int, hour: int, minute: int = 0) -> int:
    """Convert a sample local time to Unix seconds.

    Args:
        day: Day of December.
        hour: Hour in Beijing.
        minute: Minute of the hour.

    Returns:
        Unix time for the sample date.
    """
    return int(datetime(2030, 12, day, hour, minute, tzinfo=BEIJING).timestamp())


@pytest.fixture
def sample_task() -> Task:
    """Return an open task created before its reminder windows."""
    return Task(
        id=1,
        scope="qq:GroupMessage:group",
        creator_id="creator",
        creator_name="Creator",
        assignee_id="first",
        assignee_name="First",
        content="Submit the report",
        deadline=_beijing_time(8, 18),
        remind_from=_beijing_time(6, 12),
        status="open",
        version=1,
        reminder_revision=1,
    )


@pytest.mark.asyncio
async def test_workers_and_restart_share_one_claim_per_slot(
    tmp_path, monkeypatch, sample_task
):
    """Keep a single send per slot across competing workers and process restarts."""
    clock = _beijing_time(7, 8, 59)
    monkeypatch.setattr(reminders, "time", lambda: clock)
    store = AsyncMock(spec=TaskStore)
    store.list_open_tasks.return_value = [sample_task]
    store.get.return_value = sample_task
    db_path = tmp_path / "oa.sqlite3"
    send = AsyncMock()
    service = ReminderService(db_path, store, send)
    restarted = ReminderService(db_path, store, send)
    await service.initialize()
    await restarted.initialize()

    await service.run_once()
    send.assert_not_awaited()

    clock = _beijing_time(7, 10)
    await asyncio.gather(service.run_once(), restarted.run_once())
    send.assert_awaited_once_with(sample_task, "day_before")

    clock = _beijing_time(8, 9)
    latest = replace(
        sample_task, assignee_id="second", assignee_name="Second", version=2
    )
    store.get.return_value = latest
    await restarted.run_once()
    await restarted.run_once()
    assert send.await_count == 2
    send.assert_awaited_with(latest, "due_day")


@pytest.mark.asyncio
async def test_new_deadline_skips_past_points_and_reminds_at_early_deadline(
    tmp_path, monkeypatch, sample_task
):
    """Skip elapsed slots when rescheduling and respect a deadline before 09:00."""
    clock = _beijing_time(7, 11)
    monkeypatch.setattr(reminders, "time", lambda: clock)
    latest = replace(
        sample_task,
        deadline=_beijing_time(8, 8, 30),
        remind_from=_beijing_time(7, 10),
        version=2,
        reminder_revision=2,
    )
    store = AsyncMock(spec=TaskStore)
    store.list_open_tasks.return_value = [latest]
    store.get.return_value = latest
    send = AsyncMock()
    service = ReminderService(tmp_path / "oa.sqlite3", store, send)
    await service.initialize()

    await service.run_once()
    clock = _beijing_time(8, 8, 29)
    await service.run_once()
    send.assert_not_awaited()

    clock = latest.deadline
    await service.run_once()
    send.assert_awaited_once_with(latest, "due_day")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["completed", "cancelled", "deadline"])
async def test_delivery_rechecks_the_task_after_claim(
    tmp_path, monkeypatch, sample_task, change
):
    """Ignore the reminder if the task was closed or rescheduled after polling."""
    monkeypatch.setattr(reminders, "time", lambda: _beijing_time(7, 10))
    store = AsyncMock(spec=TaskStore)
    store.list_open_tasks.return_value = [sample_task]
    if change == "deadline":
        store.get.return_value = replace(
            sample_task, deadline=_beijing_time(10, 18), reminder_revision=2
        )
    else:
        store.get.return_value = replace(sample_task, status=change)
    send = AsyncMock()
    service = ReminderService(tmp_path / "oa.sqlite3", store, send)
    await service.initialize()

    await service.run_once()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_does_not_send_an_expired_day_before_slot(
    tmp_path, monkeypatch, sample_task
):
    """Send only the deadline-day card when the previous date has ended."""
    monkeypatch.setattr(reminders, "time", lambda: _beijing_time(8, 10))
    store = AsyncMock(spec=TaskStore)
    store.list_open_tasks.return_value = [sample_task]
    store.get.return_value = sample_task
    send = AsyncMock()
    service = ReminderService(tmp_path / "oa.sqlite3", store, send)
    await service.initialize()

    await service.run_once()
    send.assert_awaited_once_with(sample_task, "due_day")


@pytest.mark.asyncio
async def test_only_definitely_unsent_attempts_can_retry(
    tmp_path, monkeypatch, sample_task
):
    """Persist retry backoff and stop retrying after an ambiguous send failure."""
    clock = _beijing_time(7, 9)
    monkeypatch.setattr(reminders, "time", lambda: clock)
    store = AsyncMock(spec=TaskStore)
    store.list_open_tasks.return_value = [sample_task]
    store.get.return_value = sample_task
    db_path = tmp_path / "oa.sqlite3"
    send = AsyncMock(side_effect=[ReminderUnavailable(), TimeoutError()])
    service = ReminderService(db_path, store, send)
    await service.initialize()
    await service.run_once()
    send.assert_awaited_once_with(sample_task, "day_before")

    restarted = ReminderService(db_path, store, send)
    clock += 59
    await restarted.run_once()
    assert send.await_count == 1

    clock += 1
    await restarted.run_once()
    assert send.await_count == 2

    clock += 120
    await restarted.run_once()
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_cancelled_inflight_delivery_is_not_replayed(
    tmp_path, monkeypatch, sample_task
):
    """Keep a delivery's claim when shutdown interrupts a possible QQ send."""
    monkeypatch.setattr(reminders, "time", lambda: _beijing_time(7, 9))
    store = AsyncMock(spec=TaskStore)
    store.list_open_tasks.return_value = [sample_task]
    store.get.return_value = sample_task
    db_path = tmp_path / "oa.sqlite3"
    started = asyncio.Event()

    async def send(task: Task, slot: str) -> None:
        """Simulate a network send interrupted by plugin shutdown.

        Args:
            task: Current task.
            slot: Current reminder slot.
        """
        started.set()
        await asyncio.Future()

    original = ReminderService(db_path, store, send)
    await original.initialize()
    pending = asyncio.create_task(original.run_once())
    await asyncio.wait_for(started.wait(), timeout=5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    second_send = AsyncMock()
    restarted = ReminderService(db_path, store, second_send)
    await restarted.run_once()
    second_send.assert_not_awaited()
