"""Connect the OA task workflow to the official QQ group adapters."""

import asyncio
from contextlib import suppress
from random import randrange

from botpy import Client
from botpy.errors import SequenceNumberError
from botpy.interaction import Interaction
from botpy.message import GroupMessage

from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)

from .interaction import BUTTON_PREFIX, OAInteraction, task_card
from .qq import QQ_INPUT_EXTRA, QQOAInputFilter
from .reminders import ReminderService, ReminderUnavailable
from .store import Task, TaskStore

_QQ_OFFICIAL = (
    filter.PlatformAdapterType.QQOFFICIAL
    | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK
)
_QQ_PLATFORM_NAMES = {"qq_official", "qq_official_webhook"}


class OAPlugin(Star):
    """Manage group tasks and their reminders with QQ button cards."""

    def __init__(self, context: Context) -> None:
        super().__init__(context)
        path = StarTools.get_data_dir("astrbot_plugin_oa") / "oa.sqlite3"
        self._store = TaskStore(path)
        self._interaction = OAInteraction(self._store)
        self._reminders = ReminderService(path, self._store, self._send_reminder)
        self._worker: asyncio.Task[None] | None = None

    async def initialize(self) -> None:
        """Prepare plugin storage before starting the reminder worker."""
        await self._store.initialize()
        await self._reminders.initialize()
        self._worker = asyncio.create_task(self._reminders.run(), name="oa-reminders")

    async def terminate(self) -> None:
        """Stop the reminder worker when AstrBot unloads the plugin."""
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None

    @staticmethod
    def _scope(event: AstrMessageEvent) -> str | None:
        """Build a stable group key independent of AstrBot's session settings.

        Args:
            event: Incoming message or button click.

        Returns:
            The canonical group origin for a QQ group member, if available.
        """
        source = event.message_obj.raw_message
        if isinstance(source, GroupMessage) or (
            isinstance(source, Interaction) and source.scene == "group"
        ):
            if source.group_openid and event.get_sender_id():
                return str(
                    MessageSession(
                        event.get_platform_id(),
                        MessageType.GROUP_MESSAGE,
                        source.group_openid,
                    )
                )
        return None

    @filter.button_action()
    @filter.platform_adapter_type(_QQ_OFFICIAL)
    async def handle_button(self, event: AstrMessageEvent) -> None:
        """Process a button belonging to an OA card."""
        button = event.get_button_interaction()
        if button is None or not button.action_id.startswith(BUTTON_PREFIX):
            return
        scope = self._scope(event)
        if scope is not None:
            card = await self._interaction.on_button(event, scope)
            if card is not None:
                await event.send(card)
                event.stop_event()

    @filter.custom_filter(QQOAInputFilter)
    @filter.platform_adapter_type(_QQ_OFFICIAL)
    async def handle_input(self, event: AstrMessageEvent) -> None:
        """Open the OA panel or collect a reply to a task card prompt."""
        scope = self._scope(event)
        group_input = event.get_extra(QQ_INPUT_EXTRA)
        if scope is None or group_input is None:
            return
        if group_input.opens_panel:
            card = self._interaction.panel()
        else:
            card = await self._interaction.on_message(
                event, scope, messages=group_input.messages, bot_id=group_input.bot_id
            )
        if card is not None:
            await event.send(card)
            event.stop_event()

    @filter.regex(r"(?i)^/?oa$")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def explain_group_entry(
        self, event: AstrMessageEvent
    ) -> MessageEventResult | None:
        """Explain how to open OA when the command arrives outside a QQ group.

        Args:
            event: Incoming message matching the OA panel command.

        Returns:
            A terminal help reply outside QQ groups.
        """
        if self._scope(event) is None:
            return event.plain_result(
                "请在有此机器人的 QQ 群发送「@机器人 /oa」，打开群任务面板。"
            ).stop_event()
        return None

    async def _send_reminder(self, task: Task, slot: str) -> None:
        """Send a reminder card to the persisted QQ group OpenID.

        Args:
            task: Latest task data, including the current assignee.
            slot: Day-before or due-day reminder.

        Raises:
            ValueError: The stored task does not have a valid group origin.
            ReminderUnavailable: The QQ client was unavailable or was rate-limited.
            RuntimeError: QQ returned no message ID for an attempted send.
        """
        session = MessageSession.from_str(task.scope)
        if session.message_type != MessageType.GROUP_MESSAGE or not session.session_id:
            raise ValueError("The reminder has no QQ group target.")
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None or platform.meta().name not in _QQ_PLATFORM_NAMES:
            raise ReminderUnavailable("The QQ adapter is unavailable.")
        client = platform.get_client()
        # qq-botpy creates the API before the adapter assigns its login token.
        if (
            not isinstance(client, Client)
            or client.is_closed()
            or client.http._token is None
        ):
            raise ReminderUnavailable("The QQ client is not connected yet.")

        heading = "截止前一天提醒" if slot == "day_before" else "截止当天提醒"
        card = task_card(task, heading=heading, mention=True)
        text, *_ = await QQOfficialMessageEvent._parse_to_qqofficial(card)
        keyboard = await asyncio.to_thread(QQOfficialMessageEvent._parse_keyboard, card)

        # The stored OpenID already identifies a QQ group. The SDK can send
        # directly even if AstrBot's in-memory scene cache is empty after boot.
        try:
            sent = await client.api.post_group_message(
                group_openid=session.session_id,
                msg_type=2,
                msg_seq=randrange(1, 2**31),
                markdown={"content": text},
                keyboard=keyboard,
            )
        except SequenceNumberError as error:
            # qq-botpy maps HTTP 429 to SequenceNumberError.
            raise ReminderUnavailable("QQ rate-limited the reminder.") from error
        if not isinstance(sent, dict) or not sent.get("id"):
            raise RuntimeError("QQ returned no message ID for the reminder.")
