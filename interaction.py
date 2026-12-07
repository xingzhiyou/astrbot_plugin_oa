"""QQ card interaction and per-member input drafts for the OA plugin."""

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from time import monotonic, time
from uuid import uuid4

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import (
    ActionRow,
    At,
    AtAll,
    BaseMessageComponent,
    Button,
    Plain,
    Reply,
)

from .reminders import BEIJING
from .store import NO_DEADLINE, Task, TaskError, TaskStore

BUTTON_PREFIX = "astrbot_oa:"
_DRAFT_SECONDS = 300
_PAGE_SIZE = 4
_CONTENT_LIMIT = 300
_MEMBER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_INPUT_PREFIX = re.compile(r"^/?oa(?:\s+|$)", re.IGNORECASE)
_AT_ALL_TAG = re.compile(r'<@!?all>|<qqbot-at-user\s+id="all"\s*/>', re.IGNORECASE)
_DEADLINE = re.compile(
    r"(?:(\d{4}-\d{2}-\d{2})[ \t]+|(今天|明天|后天)[ \t]*)"
    r"(\d{1,2})[:：](\d{2})(?=\s|$)"
)
_MONTH_DAY = re.compile(
    r"(\d{1,2})月(\d{1,2})(?:日|号)(?:[ \t]*(\d{1,2})[:：](\d{2}))?(?=\s|$)"
)
_DEADLINE_LIKE = re.compile(
    r"^(?:\d{4}-\d{1,2}-\d|\d{1,2}月\d|(?:今天|明天|后天)\s*\d)"
)
_PROMPTS = {
    "create": "请发送 /oa @负责人 任务内容。不填截止时间即为长期任务。也可在内容前加 明天18:00 或 12月9号。",
    "person": "请直接发送 @要查询的成员。",
    "assignee": "请直接发送 @新的负责人。",
    "deadline": "请发送 OA 明天18:00 设置截止时间，或发送 OA 长期 取消截止时间。",
    "content": "请发送 OA 新任务内容。",
}
_CHANGE_LABELS = {
    "created": "布置了任务",
    "content": "修改了内容",
    "deadline": "修改了截止时间",
    "assignee": "更换了负责人",
    "completed": "完成了任务",
    "cancelled": "取消了任务",
}
_ERROR_TEXT = {
    "missing": "当前群里找不到这项任务。",
    "forbidden": "只有布置人和当前负责人可以操作这项任务。",
    "stale": "这张任务卡已过期，请使用最新任务卡。",
    "closed": "这项任务已结束。",
    "invalid": "操作内容无效，请检查后重试。",
}


@dataclass(frozen=True)
class _Draft:
    """One pending action owned by the member who opened it."""

    action: str
    token: str
    expires_at: float
    task_id: int | None = None
    version: int | None = None
    actor_name: str = ""
    assignee_id: str | None = None
    assignee_name: str | None = None
    content: str | None = None
    deadline: int | None = None
    confirming: bool = False


def _button(
    action: str, label: str, *, slot: str | int = "", **data: str | int | bool
) -> Button:
    """Build a callback button with an ID unique within its card.

    Args:
        action: OA action handled by the plugin.
        label: Button label displayed by QQ.
        slot: Suffix for repeated actions on the same card.
        **data: Context stored by AstrBot for this callback.

    Returns:
        A portable button that renders on a QQ keyboard.
    """
    id_suffix = f":{slot}" if slot != "" else ""
    return Button(
        id=f"{BUTTON_PREFIX}{action}{id_suffix}",
        label=label,
        action=Button.CallbackAction(data=data),
    )


def _card(text: str, *rows: list[Button], at: At | None = None) -> MessageChain:
    """Build a QQ card without text-to-image conversion.

    Args:
        text: Markdown-safe body text.
        *rows: Interactive button rows.
        at: Optional mention to prepend, sourced from a verified member ID.

    Returns:
        The message chain for sending or replying.
    """
    chain = MessageChain(use_t2i_=False, use_markdown_=True)
    if at is not None:
        chain.chain.extend((at, Plain(" ")))
    chain.chain.append(Plain(text))
    chain.chain.extend(ActionRow(buttons=row) for row in rows if row)
    return chain


def _escape(text: str) -> str:
    """Escape member-supplied text before inserting it into QQ card bodies.

    Args:
        text: Raw content or display name supplied by a group member.

    Returns:
        Text that cannot create Markdown formatting or QQ mention markup.
    """
    text = text.replace("<", "＜").replace(">", "＞").replace("&", "＆")
    return re.sub(r"([\\`*_{}\[\]()#+!|~\-])", r"\\\1", text)


def _member_name(name: str, member_id: str) -> str:
    return _escape(" ".join(name.split())[:48] or f"成员 …{member_id[-6:]}")


def _local_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M")


def _deadline_label(deadline: int) -> str:
    return (
        "长期任务"
        if deadline == NO_DEADLINE
        else f"截止：{_local_time(deadline)}（北京时间）"
    )


def _status(task: Task) -> str:
    if task.status == "open":
        return (
            "已逾期"
            if task.deadline != NO_DEADLINE and task.deadline <= time()
            else "待完成"
        )
    return "已完成" if task.status == "completed" else "已取消"


def task_card(
    task: Task, *, heading: str = "OA 任务", mention: bool = False
) -> MessageChain:
    """Render current task details and applicable lifecycle actions.

    Args:
        task: Latest task snapshot to display.
        heading: Heading displayed above task fields.
        mention: Whether a reminder should mention the current assignee.

    Returns:
        An interactive task or reminder card.
    """
    text = "\n\n".join(
        (
            f"{_escape(heading)} #{task.id} · {_status(task)}",
            f"内容：{_escape(task.content)}",
            f"布置人：{_member_name(task.creator_name, task.creator_id)}",
            f"负责人：{_member_name(task.assignee_name, task.assignee_id)}",
            _deadline_label(task.deadline),
        )
    )
    data = {"scope": task.scope, "task_id": task.id, "version": task.version}
    actions = [_button("view", "刷新", **data)]
    if task.status == "open":
        actions.extend(
            (
                _button("edit", "修改", **data),
                _button("complete", "完成", **data),
                _button("delete", "删除", **data),
            )
        )
    at = (
        At(qq=task.assignee_id)
        if mention
        and _MEMBER_ID.fullmatch(task.assignee_id)
        and task.assignee_id != "all"
        else None
    )
    return _card(
        text,
        actions,
        [
            _button("history", "操作记录", **data),
            _button("mine", "查查我的"),
            _button("panel", "OA 面板"),
        ],
        at=at,
    )


def _read_deadline(text: str) -> tuple[int, str]:
    """Read a Beijing deadline at the start of text and return the remainder.

    Args:
        text: Input with an absolute date, a Chinese month and day, or a relative date.

    Returns:
        The deadline in Unix seconds and trailing input.

    Raises:
        ValueError: If the deadline has an invalid format or is in the past.
    """
    now = datetime.now(BEIJING)
    month_day = _MONTH_DAY.match(text)
    if month_day:
        month, day, hour, minute = month_day.groups()
        deadline = datetime(
            now.year,
            int(month),
            int(day),
            int(hour or "23"),
            int(minute or "59"),
            tzinfo=BEIJING,
        )
        if deadline <= now:
            raise ValueError("Deadline must be in the future")
        return int(deadline.timestamp()), text[month_day.end() :].strip()
    match = _DEADLINE.match(text)
    if match is None:
        raise ValueError("Missing deadline")
    date, relative, hour, minute = match.groups()
    if date is not None:
        day = datetime.strptime(date, "%Y-%m-%d").date()
    else:
        day = now.date() + timedelta(days={"今天": 0, "明天": 1, "后天": 2}[relative])
    deadline = datetime(
        day.year, day.month, day.day, int(hour), int(minute), tzinfo=BEIJING
    )
    if deadline <= now:
        raise ValueError("Deadline must be in the future")
    return int(deadline.timestamp()), text[match.end() :].strip()


class OAInteraction:
    """Serve OA cards and interactive input inside an already scoped QQ group."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store
        self._drafts: dict[tuple[str, str], _Draft] = {}

    def panel(self) -> MessageChain:
        """Show the group OA entry point.

        Returns:
            The main navigation card.
        """
        return _card(
            "OA 任务",
            [_button("create", "布置任务"), _button("person", "按负责人查询")],
            [
                _button("mine", "查查我的"),
                _button("assigned", "我布置的"),
                _button("list", "本群任务"),
            ],
        )

    async def on_button(
        self, event: AstrMessageEvent, scope: str
    ) -> MessageChain | None:
        """Process a QQ card click in the actual group where it occurred.

        Args:
            event: Normalized QQ interaction event.
            scope: Canonical group scope supplied by the plugin entry point.

        Returns:
            A response card if the action belongs to OA, otherwise None.
        """
        interaction = event.get_button_interaction()
        if interaction is None or not interaction.action_id.startswith(BUTTON_PREFIX):
            return None
        action = interaction.action_id.removeprefix(BUTTON_PREFIX).partition(":")[0]
        data = interaction.data if isinstance(interaction.data, dict) else {}
        panel = [_button("panel", "OA 面板")]
        if data.get("scope", scope) != scope:
            return _card("请在发送这张卡片的群内使用。", panel)
        actor_id = event.get_sender_id()
        if not actor_id:
            return _card("无法识别当前操作者，请重新打开 OA 面板。", panel)
        actor_name = event.get_sender_name()
        key = (scope, actor_id)

        try:
            match action:
                case "panel":
                    return self.panel()
                case "create" | "person":
                    return self._start_draft(key, action)
                case "mine" | "assigned":
                    kind = "assignee" if action == "mine" else "creator"
                    return await self._task_list(scope, kind, actor_id, actor_name)
                case "list":
                    return await self._task_list(
                        scope,
                        data.get("kind", "group"),
                        data.get("member_id", ""),
                        data.get("member_name", ""),
                        history=data.get("history") is True,
                        page=data.get("page", 0),
                    )
                case "confirm" | "discard":
                    return await self._finish_draft(
                        key, actor_name, action, data.get("token")
                    )
                case _:
                    task_id = data.get("task_id")
                    if type(task_id) is int and task_id > 0:
                        task = await self._store.get(scope, task_id)
                        return await self._task_action(
                            action, data, task, key, actor_name
                        )
        except TaskError as error:
            return _card(_ERROR_TEXT.get(error.code, _ERROR_TEXT["invalid"]), panel)
        return _card("这个操作已失效，请重新打开 OA 面板。", panel)

    async def on_message(
        self,
        event: AstrMessageEvent,
        scope: str,
        *,
        messages: list[BaseMessageComponent] | None = None,
        bot_id: str | None = None,
    ) -> MessageChain | None:
        """Accept a direct assignment or a reply to the sender's active draft.

        Args:
            event: Incoming QQ group message with attributed mention components.
            scope: Canonical group scope supplied by the plugin entry point.
            messages: Group message components normalized for OA.
            bot_id: Identifier used for bot mentions in the provided components.

        Returns:
            A response for a recognized draft input, otherwise None.
        """
        if messages is None:
            messages = event.get_messages()
        text = "".join(
            part.text for part in messages if isinstance(part, Plain)
        ).strip()
        prefix = _INPUT_PREFIX.match(text)
        self_id = event.get_self_id() if bot_id is None else bot_id
        key = (scope, event.get_sender_id())
        mentions = [
            part
            for part in messages
            if isinstance(part, At) and str(part.qq) != self_id
        ]
        if prefix is not None and text.startswith("/"):
            command = text[prefix.end() :].split(maxsplit=1)
            if command and command[0] == "任务":
                if (
                    len(command) > 1
                    or len(mentions) > 1
                    or (
                        mentions
                        and (
                            isinstance(mentions[0], AtAll)
                            or str(mentions[0].qq).casefold() == "all"
                            or not _MEMBER_ID.fullmatch(str(mentions[0].qq))
                        )
                    )
                ):
                    return _card(
                        "发送 /oa 任务 查看自己的任务，或只 @ 一位群成员查询。",
                        [_button("mine", "查查我的")],
                    )
                member_id = str(mentions[0].qq) if mentions else key[1]
                member_name = (
                    mentions[0].name or "" if mentions else event.get_sender_name()
                )
                return await self._task_list(scope, "assignee", member_id, member_name)
            # Duplicate deliveries of one QQ message share a creation request ID.
            message_id = event.message_obj.message_id or uuid4().hex
            self._drafts[key] = _Draft(
                "create", f"qq-command:{message_id}", monotonic() + _DRAFT_SECONDS
            )
        draft = self._drafts.get(key)
        if draft is None or draft.expires_at <= monotonic():
            self._drafts.pop(key, None)
            if prefix and any(
                isinstance(part, At) and str(part.qq) == self_id for part in messages
            ):
                return _card(
                    "当前没有等待输入的 OA 操作。", [_button("panel", "OA 面板")]
                )
            return None
        if prefix is None:
            if draft.action == "create":
                if not text or not mentions:
                    return None
            elif draft.action not in {"person", "assignee"} or text:
                return None
        controls = [
            _button("discard", "放弃操作", scope=scope, token=draft.token),
        ]
        if draft.confirming:
            return _card("请在上一张卡片确认或放弃操作。", controls)

        needs_member = draft.action in {"create", "person", "assignee"}
        if needs_member:
            if (
                len(mentions) != 1
                or isinstance(mentions[0], AtAll)
                or str(mentions[0].qq).lower() == "all"
                or _AT_ALL_TAG.search(text) is not None
                or not _MEMBER_ID.fullmatch(str(mentions[0].qq))
            ):
                source = event.message_obj.raw_message
                raw_mentions = getattr(source, "mentions", None) or ()
                logger.warning(
                    "OA could not resolve one QQ group member: action=%s, parsed=%s, "
                    "QQ mentions=%s, mention fields (id, member_openid, bot, is_you)=%s",
                    draft.action,
                    len(mentions),
                    len(raw_mentions),
                    [
                        (
                            bool(getattr(item, "id", None)),
                            bool(getattr(item, "member_openid", None)),
                            getattr(item, "bot", None) is True,
                            getattr(item, "is_you", None) is True,
                        )
                        for item in raw_mentions
                    ],
                )
                message = "请用 QQ 的 @ 功能选中一位本群成员。"
                if not mentions:
                    message += "这条消息没有可识别的成员 @。"
                elif len(mentions) > 1:
                    message += "这条消息识别到了多个成员 @。"
                return _card(message, controls)
        elif mentions:
            return _card("请只 @机器人，然后发送要填写的内容。", controls)
        if any(not isinstance(part, (At, Plain, Reply)) for part in messages):
            return _card("请使用文字填写。", controls)

        if prefix:
            text = text[prefix.end() :].strip()
        member_id = str(mentions[0].qq) if needs_member else ""
        member_name = (mentions[0].name or "")[:48] if needs_member else ""
        if member_id and any(
            getattr(mention, "bot", False) is True
            and member_id
            in (getattr(mention, "member_openid", None), getattr(mention, "id", None))
            for mention in (
                getattr(event.message_obj.raw_message, "mentions", None) or ()
            )
        ):
            return _card("请选择一位群成员。", controls)
        if draft.action == "person":
            if text:
                return _card("请填写 OA @要查询的成员。", controls)
            del self._drafts[key]
            return await self._task_list(scope, "assignee", member_id, member_name)

        deadline = None
        if draft.action == "deadline" and text in {"长期", "长期任务", "无截止时间"}:
            deadline, text = NO_DEADLINE, ""
        elif draft.action == "deadline" or (
            draft.action == "create" and _DEADLINE_LIKE.match(text)
        ):
            try:
                deadline, text = _read_deadline(text)
            except ValueError:
                return _card("请输入有效的未来时间，例如明天18:00。", controls)
        content = None
        if draft.action in {"create", "content"}:
            if not 1 <= len(text) <= _CONTENT_LIMIT:
                return _card(f"任务内容需要 1 至 {_CONTENT_LIMIT} 个字。", controls)
            content = text
        elif text:
            return _card(_PROMPTS[draft.action], controls)

        draft = replace(
            draft,
            actor_name=event.get_sender_name()[:48] or draft.actor_name,
            assignee_id=member_id or None,
            assignee_name=member_name if member_id else None,
            content=content,
            deadline=deadline,
            confirming=True,
        )
        self._drafts[key] = draft
        lines = [
            "确认布置任务" if draft.action == "create" else f"确认修改 #{draft.task_id}"
        ]
        if member_id:
            lines.append(f"负责人：{_member_name(member_name, member_id)}")
        if draft.action == "create" or deadline is not None:
            lines.append(
                _deadline_label(deadline if deadline is not None else NO_DEADLINE)
            )
        if content is not None:
            lines.append(f"内容：{_escape(content)}")
        return _card(
            "\n\n".join(lines),
            [_button("confirm", "确认提交", scope=scope, token=draft.token), *controls],
        )

    def _start_draft(
        self, key: tuple[str, str], action: str, task: Task | None = None
    ) -> MessageChain:
        """Replace this member's pending action and show its prompt or confirmation.

        Args:
            key: Canonical scope and initiating member ID.
            action: Draft action selected on a card.
            task: Latest affected task for a mutation.

        Returns:
            Prompt with buttons bound to the new draft token.
        """
        now = monotonic()
        self._drafts = {
            key: draft for key, draft in self._drafts.items() if draft.expires_at > now
        }
        draft = _Draft(
            action,
            uuid4().hex,
            now + _DRAFT_SECONDS,
            task_id=task.id if task else None,
            version=task.version if task else None,
            confirming=action == "delete",
        )
        if task is not None:
            _, actor_id = key
            draft = replace(
                draft,
                actor_name=task.creator_name
                if actor_id == task.creator_id
                else task.assignee_name,
            )
        self._drafts[key] = draft
        scope, _ = key
        controls = [_button("discard", "放弃操作", scope=scope, token=draft.token)]
        if action == "delete" and task is not None:
            controls.insert(
                0, _button("confirm", "确认删除", scope=scope, token=draft.token)
            )
            return _card(f"删除任务 #{task.id} 会取消后续提醒。", controls)
        return _card(_PROMPTS[action], controls)

    async def _finish_draft(
        self, key: tuple[str, str], actor_name: str, action: str, token: object
    ) -> MessageChain:
        """Commit or discard a draft only for the member who started it.

        Args:
            key: Scope and verified clicking member ID.
            actor_name: Display name of the clicking member.
            action: Confirm or discard.
            token: Draft token stored on the clicked button.

        Returns:
            The updated task, cancellation notice or expired-action notice.
        """
        draft = self._drafts.get(key)
        if draft is None or draft.token != token or draft.expires_at <= monotonic():
            return _card(
                "此操作已失效，或由其他成员发起。",
                [_button("panel", "OA 面板")],
            )
        if action == "discard":
            del self._drafts[key]
            return _card("已放弃本次操作。", [_button("panel", "OA 面板")])
        if not draft.confirming:
            return _card("请先按提示输入。")

        # Remove the draft before any I/O so a concurrent discard cannot report
        # success after confirmation has already started.
        del self._drafts[key]
        scope, actor_id = key
        actor_name = actor_name or draft.actor_name
        if draft.action == "create":
            assert draft.content is not None
            assert draft.assignee_id is not None and draft.assignee_name is not None
            task = await self._store.create(
                scope,
                actor_id,
                actor_name,
                draft.assignee_id,
                draft.assignee_name,
                draft.content,
                draft.deadline,
                request_id=draft.token,
            )
            return task_card(task, heading="任务已布置")
        assert draft.task_id is not None and draft.version is not None
        try:
            task = await self._store.update(
                scope,
                draft.task_id,
                actor_id,
                actor_name,
                draft.version,
                content=draft.content,
                deadline=draft.deadline,
                assignee_id=draft.assignee_id,
                assignee_name=draft.assignee_name,
                status="cancelled" if draft.action == "delete" else None,
            )
        except TaskError as error:
            if error.code in {"stale", "closed"}:
                task = await self._store.get(scope, draft.task_id)
                return task_card(task, heading=_ERROR_TEXT[error.code])
            raise
        return task_card(
            task, heading="任务已取消" if draft.action == "delete" else "任务已更新"
        )

    async def _task_action(
        self,
        action: str,
        data: dict,
        task: Task,
        key: tuple[str, str],
        actor_name: str,
    ) -> MessageChain:
        """Route task card controls with version and current-actor checks.

        Args:
            action: Clicked task action.
            data: Card context restored by AstrBot's callback registry.
            task: Latest task in the clicked group.
            key: Scope and clicking member ID.
            actor_name: Display name of the clicking member.

        Returns:
            Task details, lifecycle action or a user-facing notice.
        """
        if action == "view":
            return task_card(task)
        if action == "history":
            return await self._history(task, data.get("page", 0))
        scope, actor_id = key
        if actor_id not in {task.creator_id, task.assignee_id}:
            return task_card(task, heading=_ERROR_TEXT["forbidden"])
        if data.get("version") != task.version:
            return task_card(task, heading=_ERROR_TEXT["stale"])
        if task.status != "open":
            return task_card(task, heading=_ERROR_TEXT["closed"])
        if action == "edit":
            context = {"scope": scope, "task_id": task.id, "version": task.version}
            return _card(
                f"修改任务 #{task.id}",
                [
                    _button("content", "任务内容", **context),
                    _button("deadline", "截止时间", **context),
                    _button("assignee", "负责人", **context),
                    _button("view", "返回任务", **context),
                ],
            )
        if action in {"content", "deadline", "assignee", "delete"}:
            return self._start_draft(key, action, task)
        if action == "complete":
            actor_name = actor_name or (
                task.creator_name if actor_id == task.creator_id else task.assignee_name
            )
            try:
                task = await self._store.update(
                    scope,
                    task.id,
                    actor_id,
                    actor_name,
                    task.version,
                    status="completed",
                )
            except TaskError as error:
                if error.code in {"stale", "closed"}:
                    task = await self._store.get(scope, task.id)
                    return task_card(task, heading=_ERROR_TEXT[error.code])
                raise
            return task_card(task, heading="任务已完成")
        return task_card(task)

    async def _task_list(
        self,
        scope: str,
        kind: str,
        member_id: str = "",
        member_name: str = "",
        *,
        history: bool = False,
        page: int = 0,
    ) -> MessageChain:
        """List current or historical tasks scoped to the group and optional member.

        Args:
            scope: Canonical group scope.
            kind: Group, assignee or creator list.
            member_id: Selected member's stable QQ OpenID.
            member_name: Display name, if QQ supplied one.
            history: Show completed and cancelled tasks.
            page: Zero-based page number.

        Returns:
            List card with detail and pagination buttons.
        """
        tasks = await self._store.list_tasks(
            scope,
            assignee_id=member_id if kind == "assignee" else None,
            creator_id=member_id if kind == "creator" else None,
            history=history,
            offset=page * _PAGE_SIZE,
            limit=_PAGE_SIZE + 1,
        )
        if kind == "group":
            title = "本群任务"
        else:
            role = "负责" if kind == "assignee" else "布置"
            title = f"{_member_name(member_name, member_id)}{role}的任务"
        lines = [f"{title} · {'历史' if history else '进行中'} · 第 {page + 1} 页"]
        items = []
        for task in tasks[:_PAGE_SIZE]:
            summary = " ".join(task.content.split())
            if len(summary) > 52:
                summary = summary[:52] + "…"
            lines.append(
                f"#{task.id} {_escape(summary)} · {_status(task)}\n"
                f"负责人：{_member_name(task.assignee_name, task.assignee_id)} · "
                f"{_deadline_label(task.deadline)}"
            )
            items.append(
                _button(
                    "view", f"#{task.id}", slot=task.id, scope=scope, task_id=task.id
                )
            )
        if not items:
            lines.append("这一页没有任务。")
        context = {
            "scope": scope,
            "kind": kind,
            "member_id": member_id,
            "member_name": member_name,
        }
        nav = []
        if page:
            nav.append(
                _button(
                    "list",
                    "上一页",
                    slot="prev",
                    page=page - 1,
                    history=history,
                    **context,
                )
            )
        if len(tasks) > _PAGE_SIZE:
            nav.append(
                _button(
                    "list",
                    "下一页",
                    slot="next",
                    page=page + 1,
                    history=history,
                    **context,
                )
            )
        nav.extend(
            (
                _button(
                    "list",
                    "进行中" if history else "查看历史",
                    slot="toggle",
                    history=not history,
                    **context,
                ),
                _button("mine", "查查我的"),
                _button("panel", "OA 面板"),
            )
        )
        return _card("\n\n".join(lines), items, nav)

    async def _history(self, task: Task, page: int) -> MessageChain:
        """Show who changed the task and when, with bounded history pages.

        Args:
            task: Task for which history was requested.
            page: Zero-based page number.

        Returns:
            Operation history card.
        """
        changes = await self._store.history(
            task.scope, task.id, offset=page * _PAGE_SIZE, limit=_PAGE_SIZE + 1
        )
        lines = [f"任务 #{task.id} 的操作记录 · 第 {page + 1} 页"]
        for change in changes[:_PAGE_SIZE]:
            line = (
                f"{_local_time(change.timestamp)} · "
                f"{_member_name(change.actor_name, change.actor_id)}"
                f"{_CHANGE_LABELS.get(change.action, '更新了任务')}"
            )
            if change.action == "deadline" and change.old_value and change.new_value:
                line += (
                    f"\n{_deadline_label(int(change.old_value))} → "
                    f"{_deadline_label(int(change.new_value))}"
                )
            elif change.action in {"content", "assignee"} and change.new_value:
                line += "\n新值：" + _escape(" ".join(change.new_value.split())[:75])
            lines.append(line)
        if not changes:
            lines.append("这一页没有记录。")
        context = {"scope": task.scope, "task_id": task.id}
        nav = []
        if page:
            nav.append(
                _button("history", "上一页", slot="prev", page=page - 1, **context)
            )
        if len(changes) > _PAGE_SIZE:
            nav.append(
                _button("history", "下一页", slot="next", page=page + 1, **context)
            )
        nav.append(_button("view", "返回任务", **context))
        return _card("\n\n".join(lines), nav)
