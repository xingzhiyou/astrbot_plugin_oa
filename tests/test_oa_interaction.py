"""Exercise QQ OA cards with actual callback tokens and task persistence."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, AtAll, ButtonInteraction, Plain
from astrbot.core.platform.button_interaction import decode_button_callback
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot_plugin_oa import interaction
from astrbot_plugin_oa.interaction import OAInteraction, task_card
from astrbot_plugin_oa.reminders import ReminderService
from astrbot_plugin_oa.store import NO_DEADLINE, TaskStore

GROUP = "qq:GroupMessage:group-a"
OTHER_GROUP = "qq:GroupMessage:group-b"


@pytest_asyncio.fixture
async def oa(tmp_path):
    store = TaskStore(tmp_path / "oa.sqlite3")
    await store.initialize()
    return OAInteraction(store), store


async def _click(ui, card, label, actor, scope=GROUP):
    """Encode the same keyboard as the QQ transport and dispatch one click."""
    keyboard = QQOfficialMessageEvent._parse_keyboard(card)
    button = next(
        button
        for row in keyboard["content"]["rows"]
        for button in row["buttons"]
        if button["render_data"]["label"] == label
    )
    action_id, data = decode_button_callback(button["action"]["data"])
    event = Mock(spec=AstrMessageEvent)
    event.get_sender_id.return_value = actor
    event.get_sender_name.return_value = ""
    event.get_button_interaction.return_value = ButtonInteraction(
        action_id=action_id, data=data, interaction_id="click"
    )
    return await ui.on_button(event, scope)


async def _reply(ui, actor, *parts, scope=GROUP, mentions=()):
    event = Mock(spec=AstrMessageEvent)
    event.get_sender_id.return_value = actor
    event.get_sender_name.return_value = actor.title()
    event.get_self_id.return_value = "bot"
    event.get_messages.return_value = [At(qq="bot"), *parts]
    event.message_obj = SimpleNamespace(raw_message=SimpleNamespace(mentions=mentions))
    return await ui.on_message(event, scope)


@pytest.mark.asyncio
async def test_task_without_time_stays_open_and_can_gain_or_clear_a_deadline(oa):
    ui, store = oa
    await _click(ui, ui.panel(), "布置任务", "alice")
    confirmation = await _reply(ui, "alice", At(qq="bob"), Plain(" 整理知识库"))
    assert "长期任务" in confirmation.get_plain_text()
    detail = await _click(ui, confirmation, "确认提交", "alice")
    first = (await store.list_open_tasks())[0]
    assert first.deadline == NO_DEADLINE
    assert "已逾期" not in detail.get_plain_text()

    send = AsyncMock()
    worker = ReminderService(store.path, store, send)
    await worker.initialize()
    await worker.run_once()
    send.assert_not_awaited()

    menu = await _click(ui, detail, "修改", "bob")
    await _click(ui, menu, "截止时间", "bob")
    confirmation = await _reply(ui, "bob", Plain("OA 明天18:00"))
    detail = await _click(ui, confirmation, "确认提交", "bob")
    assert (await store.get(GROUP, first.id)).deadline > 0

    menu = await _click(ui, detail, "修改", "alice")
    await _click(ui, menu, "截止时间", "alice")
    confirmation = await _reply(ui, "alice", Plain("OA 长期"))
    detail = await _click(ui, confirmation, "确认提交", "alice")
    assert (await store.get(GROUP, first.id)).deadline == NO_DEADLINE
    history = await _click(ui, detail, "操作记录", "alice")
    assert "长期任务" in history.get_plain_text()
    await worker.run_once()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_assignment_requires_native_mention_and_confirmation(oa):
    ui, store = oa
    await _click(ui, ui.panel(), "布置任务", "alice")
    await _click(ui, ui.panel(), "布置任务", "bob")
    for parts in (
        [Plain("OA @成员 明天18:00 周报")],
        [Plain("OA "), At(qq="member"), AtAll(), Plain(" 明天18:00 周报")],
        [Plain("OA "), At(qq="member"), At(qq="other"), Plain(" 明天18:00 周报")],
        [Plain("OA "), At(qq="member"), Plain(" <@all> 明天18:00 周报")],
    ):
        rejected = await _reply(ui, "alice", *parts)
        assert "请用 QQ 的 @ 功能" in rejected.get_plain_text()
    bot_target = await _reply(
        ui,
        "alice",
        Plain("OA "),
        At(qq="other-bot"),
        Plain(" 明天18:00 周报"),
        mentions=(SimpleNamespace(id="other-bot", bot=True),),
    )
    assert "请选择一位群成员" in bot_target.get_plain_text()
    assert await _reply(ui, "alice", Plain("普通聊天")) is None
    invalid_time = await _reply(
        ui, "alice", Plain("OA "), At(qq="member-1"), Plain(" 明天28:00 周报")
    )
    assert "有效的未来时间" in invalid_time.get_plain_text()

    confirm = await _reply(
        ui,
        "alice",
        Plain("OA "),
        At(qq="member-1", name="成员一"),
        Plain(
            ' 明天18:00 整理 <qqbot-at-user id="spoof" /> [周报](https://example.com)'
        ),
    )
    assert "＜qqbot\\-at\\-user" in confirm.get_plain_text()
    assert '<qqbot-at-user id="spoof" />' not in confirm.get_plain_text()
    assert "[周报](https://example.com)" not in confirm.get_plain_text()
    assert not any(isinstance(part, At) for part in confirm.chain)
    unauthorized = await _click(ui, confirm, "确认提交", "bob")
    assert "由其他成员发起" in unauthorized.get_plain_text()
    forwarded = await _click(ui, confirm, "确认提交", "alice", OTHER_GROUP)
    assert "发送这张卡片的群内" in forwarded.get_plain_text()
    assert await store.list_open_tasks() == []
    results = await asyncio.gather(
        _click(ui, confirm, "确认提交", "alice"),
        _click(ui, confirm, "确认提交", "alice"),
    )
    assert sum("任务已布置" in card.get_plain_text() for card in results) == 1
    assert sum("操作已失效" in card.get_plain_text() for card in results) == 1
    first = await store.list_open_tasks()
    assert len(first) == 1
    assert first[0].assignee_id == "member-1"
    assert first[0].creator_name == "Alice"
    reminder = task_card(first[0], heading="今天截止", mention=True)
    assert [part.qq for part in reminder.chain if isinstance(part, At)] == ["member-1"]
    assert QQOfficialMessageEvent._parse_keyboard(reminder)

    second_confirm = await _reply(
        ui, "bob", Plain("OA "), At(qq="member-2"), Plain(" 后天08:00 检查会议纪要")
    )
    await _click(ui, second_confirm, "确认提交", "bob")
    assert {task.creator_id for task in await store.list_open_tasks()} == {
        "alice",
        "bob",
    }


@pytest.mark.asyncio
async def test_third_member_can_query_same_named_members_and_follow_lifecycle(oa):
    ui, store = oa
    await _click(ui, ui.panel(), "布置任务", "alice")
    form = await _reply(
        ui, "alice", Plain("OA "), At(qq="old", name="小王"), Plain(" 明天18:00 交周报")
    )
    initial = await _click(ui, form, "确认提交", "alice")
    task = (await store.list_open_tasks())[0]
    await store.create(
        GROUP,
        "dave",
        "",
        "new",
        "小王",
        "另一位小王的任务",
        task.deadline,
        request_id="other",
    )
    await store.create(
        OTHER_GROUP,
        "dave",
        "",
        "old",
        "小王",
        "其他群任务",
        task.deadline,
        request_id="outside",
    )

    await _click(ui, ui.panel(), "按负责人查询", "guest")
    task_list = await _reply(ui, "guest", Plain("OA "), At(qq="old", name="小王"))
    assert "交周报" in task_list.get_plain_text()
    assert "另一位小王" not in task_list.get_plain_text()
    assert "其他群任务" not in task_list.get_plain_text()
    assert not any(isinstance(part, At) for part in task_list.chain)
    detail = await _click(ui, task_list, f"#{task.id}", "guest")
    denied = await _click(ui, detail, "修改", "guest")
    assert "只有布置人和当前负责人" in denied.get_plain_text()

    edit = await _click(ui, initial, "修改", "old")
    await _click(ui, edit, "负责人", "old")
    confirm = await _reply(ui, "old", Plain("OA "), At(qq="new", name="小王"))
    updated = await _click(ui, confirm, "确认提交", "old")
    denied = await _click(ui, updated, "完成", "old")
    assert "只有布置人和当前负责人" in denied.get_plain_text()
    outdated = await _click(ui, initial, "完成", "alice")
    assert "任务卡已过期" in outdated.get_plain_text()
    completed = await _click(ui, updated, "完成", "new")
    assert "任务已完成" in completed.get_plain_text()
    audit = await _click(ui, completed, "操作记录", "guest")
    assert "更换了负责人" in audit.get_plain_text()
    assert "完成了任务" in audit.get_plain_text()

    await _click(ui, ui.panel(), "按负责人查询", "guest")
    task_list = await _reply(ui, "guest", Plain("OA "), At(qq="new", name="小王"))
    assert "交周报" not in task_list.get_plain_text()
    history = await _click(ui, task_list, "查看历史", "guest")
    assert "交周报" in history.get_plain_text()
    assert "已完成" in history.get_plain_text()
    assert "另一位小王" not in history.get_plain_text()


@pytest.mark.asyncio
async def test_expired_or_discarded_delete_requires_new_confirmation(oa, monkeypatch):
    ui, store = oa
    clock = [0.0]
    monkeypatch.setattr(interaction, "monotonic", lambda: clock[0])
    await _click(ui, ui.panel(), "布置任务", "alice")
    confirmation = await _reply(
        ui, "alice", Plain("OA "), At(qq="bob"), Plain(" 明天18:00 交周报")
    )
    detail = await _click(ui, confirmation, "确认提交", "alice")
    task = (await store.list_open_tasks())[0]

    pending = await _click(ui, detail, "删除", "bob")
    await _click(ui, pending, "放弃操作", "bob")
    await _click(ui, pending, "确认删除", "bob")
    assert (await store.get(GROUP, task.id)).status == "open"
    pending = await _click(ui, detail, "删除", "bob")
    clock[0] += 301
    await _click(ui, pending, "确认删除", "bob")
    assert (await store.get(GROUP, task.id)).status == "open"
    pending = await _click(ui, detail, "删除", "bob")
    await _click(ui, pending, "确认删除", "alice")
    assert (await store.get(GROUP, task.id)).status == "open"
    result = await _click(ui, pending, "确认删除", "bob")
    assert "任务已取消" in result.get_plain_text()
    assert (await store.get(GROUP, task.id)).status == "cancelled"
