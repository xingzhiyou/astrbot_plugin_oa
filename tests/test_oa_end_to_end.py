"""Exercise the OA workflow through QQ events, buttons, and group delivery."""

import asyncio
from datetime import datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from botpy.interaction import Interaction

from astrbot.api.star import StarTools
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    PatchedGroupMessage,
    QQOfficialPlatformAdapter,
)
from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_adapter import (
    QQOfficialWebhookPlatformAdapter,
)
from astrbot.core.star.star import star_map
from astrbot_plugin_oa import reminders, store
from astrbot_plugin_oa.reminders import BEIJING, ReminderService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_class",
    [QQOfficialPlatformAdapter, QQOfficialWebhookPlatformAdapter],
    ids=["websocket", "webhook"],
)
async def test_three_members_follow_a_task_from_assignment_to_reminder(
    tmp_path, monkeypatch, adapter_class
):
    """Create, look up, reschedule and complete a task through QQ cards.

    Args:
        tmp_path: Storage isolated from the user's AstrBot instance.
        monkeypatch: Controls test clocks and network I/O.
        adapter_class: AstrBot's QQ group adapter for this run.
    """
    from astrbot_plugin_oa.main import OAPlugin

    monkeypatch.setattr(star_map[OAPlugin.__module__], "name", "astrbot_plugin_oa")
    monkeypatch.setattr(StarTools, "get_data_dir", lambda *_: tmp_path)
    monkeypatch.setenv("ASTRBOT_DISABLE_METRICS", "1")

    deadline = (datetime.now(BEIJING) + timedelta(days=3)).replace(
        hour=18, minute=0, second=0, microsecond=0
    )
    clock = (deadline - timedelta(days=2)).timestamp()
    monkeypatch.setattr(store, "time", lambda: clock)
    monkeypatch.setattr(reminders, "time", lambda: clock)

    async def manual_reminder_ticks(self):
        """Let the test advance reminder polling via run_once."""
        await asyncio.Future()

    monkeypatch.setattr(ReminderService, "run", manual_reminder_ticks)

    group_id = "office_group_openid"
    creator, assignee, viewer = "creator-id", "assignee-id", "viewer-id"
    member_names = {creator: "布置者", assignee: "小王", viewer: "同事"}
    if adapter_class is QQOfficialWebhookPlatformAdapter:
        at_bot = f"<@{group_id}>"
        at_assignee = '<qqbot-at-user id="rendered-assignee-id" />'
    else:
        # Current GROUP_AT_MESSAGE_CREATE removes the bot mention prefix.
        at_bot = ""
        at_assignee = f"<@{assignee}>"
    target = {
        "id": "rendered-assignee-id",
        "member_openid": assignee,
        "member_nickname": member_names[assignee],
    }
    queue = asyncio.Queue()
    incoming_ids = count(1)
    outgoing_ids = count(1)
    config = {
        "admins_id": [],
        "wake_prefix": ["/"],
        "platform_settings": {},
        "plugin_set": ["astrbot_plugin_oa"],
    }

    def make_adapter():
        """Create a QQ adapter with empty caches and synthetic API responses."""
        adapter = adapter_class(
            {
                "id": "oa-qq",
                "appid": "test-app",
                "secret": "test-secret",
                "enable_group_c2c": True,
                "enable_guild_direct_message": False,
            },
            {},
            queue,
        )
        client = adapter.client
        client.http._token = object()
        client.http.request = AsyncMock(return_value={"group_name": "OA 回归测试"})
        client.api.on_interaction_result = AsyncMock()
        client.api.post_group_message = AsyncMock(
            side_effect=lambda **_: {"id": f"sent-{next(outgoing_ids)}"}
        )
        return adapter

    platform = make_adapter()
    context = SimpleNamespace(
        get_platform_inst=lambda platform_id: (
            platform if platform_id == platform.meta().id else None
        ),
        get_config=lambda **_: config,
    )
    plugin = OAPlugin(context)
    stage = WakingCheckStage()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config=config,
            astrbot_config_id="oa-test",
            db_helper=None,
            plugin_manager=SimpleNamespace(context=context),
        )
    )

    async def dispatch():
        """Run the registered OA handler selected for the queued QQ event."""
        event = queue.get_nowait()
        await stage.process(event)
        (handler,) = event.get_extra("activated_handlers")
        assert event.is_wake
        assert handler.handler_module_path == OAPlugin.__module__
        post = platform.client.api.post_group_message
        before = post.await_count
        await handler.handler(plugin, event)
        assert event.is_stopped()
        assert post.await_count == before + 1
        return post.await_args.kwargs

    async def message(sender: str, content: str, mentions=(), *, address_bot=True):
        """Dispatch a simulated QQ group message.

        Args:
            sender: Group member OpenID.
            content: Group text and native mention markup.
            mentions: Member mention metadata from QQ.
            address_bot: Whether the sender also mentions the bot.

        Returns:
            QQ payload for the handler's reply.
        """
        event_number = next(incoming_ids)
        raw = PatchedGroupMessage(
            platform.client.api,
            f"event-{event_number}",
            {
                "id": f"message-{event_number}",
                "group_openid": group_id,
                "author": {
                    "member_openid": sender,
                    "member_nickname": member_names[sender],
                },
                "content": f"{at_bot} {content}" if address_bot else content,
                "timestamp": datetime.fromtimestamp(clock, BEIJING).isoformat(),
                "mentions": list(mentions),
            },
        )
        if address_bot:
            await platform.client.on_group_at_message_create(raw)
        else:
            await platform.client.on_group_message_create(raw)
        return await dispatch()

    async def click(sender: str, payload: dict, label: str):
        """Use the QQ-rendered callback data to click a card button.

        Args:
            sender: QQ group member clicking the button.
            payload: Previously posted card payload.
            label: The button label as shown in the client.

        Returns:
            QQ payload for the next card.
        """
        (button,) = (
            item
            for row in payload["keyboard"]["content"]["rows"]
            for item in row["buttons"]
            if item["render_data"]["label"] == label
        )
        event_number = next(incoming_ids)
        interaction_id = f"click-{event_number}"
        event_id = f"event-{event_number}"
        raw = Interaction(
            api=platform.client.api,
            event_id=event_id,
            data={
                "id": interaction_id,
                "application_id": "test-app",
                "type": 11,
                "chat_type": 1,
                "scene": "group",
                "group_openid": group_id,
                "group_member_openid": sender,
                "timestamp": datetime.fromtimestamp(clock, BEIJING).isoformat(),
                "version": 1,
                "data": {
                    "type": 11,
                    "resolved": {
                        "message_id": "posted-card",
                        "button_id": button["id"],
                        "button_data": button["action"]["data"],
                    },
                },
            },
        )
        await platform.client.on_interaction_create(raw)
        platform.client.api.on_interaction_result.assert_awaited_with(interaction_id, 0)
        result = await dispatch()
        assert result["event_id"] == event_id
        return result

    await plugin.initialize()
    try:
        confirmation = await message(
            creator,
            f"/oa {at_assignee} {deadline.month}月{deadline.day}号 提交周报",
            (target,),
            address_bot=False,
        )
        assert "23:59" in confirmation["markdown"]["content"]
        assigned = await click(creator, confirmation, "确认提交")
        assert "任务已布置" in assigned["markdown"]["content"]
        assert "负责人：小王" in assigned["markdown"]["content"]

        mine = await message(assignee, "/oa 任务", address_bot=False)
        assert "提交周报" in mine["markdown"]["content"]
        looked_up = await message(
            viewer, f"/oa 任务 {at_assignee}", (target,), address_bot=False
        )
        assert "提交周报" in looked_up["markdown"]["content"]
        viewer_tasks = await click(viewer, looked_up, "查查我的")
        assert "提交周报" not in viewer_tasks["markdown"]["content"]

        panel = await message(viewer, "/oa", address_bot=False)
        await click(viewer, panel, "按负责人查询")
        listing = await message(
            viewer,
            "" if adapter_class is QQOfficialWebhookPlatformAdapter else at_assignee,
            (target,),
            address_bot=False,
        )
        assert "提交周报" in listing["markdown"]["content"]
        assert "<qqbot-at-user" not in listing["markdown"]["content"]
        details = await click(viewer, listing, "#1")
        denied = await click(viewer, details, "修改")
        assert "只有布置人和当前负责人" in denied["markdown"]["content"]

        edits = await click(assignee, assigned, "修改")
        await click(assignee, edits, "截止时间")
        deadline += timedelta(days=1)
        change = await message(assignee, f"OA {deadline:%Y-%m-%d %H:%M}")
        updated = await click(assignee, change, "确认提交")
        assert "任务已更新" in updated["markdown"]["content"]

        await plugin.terminate()
        await platform.client.close()
        platform = make_adapter()
        plugin = OAPlugin(context)
        await plugin.initialize()
        assert not platform._session_scene
        assert not platform._session_last_message_id

        clock = (deadline - timedelta(days=1, hours=9)).timestamp()
        await plugin._reminders.run_once()
        outgoing = platform.client.api.post_group_message
        outgoing.assert_awaited_once()
        reminder = outgoing.await_args.kwargs
        assert reminder["group_openid"] == group_id
        assert "msg_id" not in reminder and "event_id" not in reminder
        assert "截止前一天提醒" in reminder["markdown"]["content"]
        assert f'<qqbot-at-user id="{assignee}" />' in reminder["markdown"]["content"]

        completed = await click(assignee, reminder, "完成")
        assert "任务已完成" in completed["markdown"]["content"]
        history = await click(viewer, completed, "操作记录")
        for entry in ("布置了任务", "修改了截止时间", "完成了任务"):
            assert entry in history["markdown"]["content"]

        before = outgoing.await_count
        clock = deadline.timestamp()
        await plugin._reminders.run_once()
        assert outgoing.await_count == before
        assert await plugin._store.list_open_tasks() == []
    finally:
        await plugin.terminate()
        await platform.client.close()
