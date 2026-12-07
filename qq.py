"""Read verified QQ group mentions for OA without modifying the host event."""

import re
from dataclasses import dataclass

from botpy.message import GroupMessage

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, BaseMessageComponent, Plain

QQ_INPUT_EXTRA = "astrbot_oa.group_input"
_OA_WORD = re.compile(r"\boa\b", re.IGNORECASE)
_MENTION_TAG = re.compile(
    r'<@!?([A-Za-z0-9_-]+)>|<qqbot-at-user\s+id="([A-Za-z0-9_-]+)"\s*/>'
)


@dataclass(frozen=True)
class QQInput:
    """Plugin-local interpretation of a QQ group message."""

    messages: list[BaseMessageComponent]
    bot_id: str
    opens_panel: bool


class QQOAInputFilter(filter.CustomFilter):
    """Accept OA input even when the adapter has not recognized the bot mention."""

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        """Read native mention metadata for the command or active card form.

        Args:
            event: Candidate group message.
            cfg: Active AstrBot configuration.

        Returns:
            Whether the message is an OA panel command or marked form input.
        """
        source = event.message_obj.raw_message
        if not isinstance(source, GroupMessage) or not source.group_openid:
            return False
        content = source.content or ""
        if not (
            _OA_WORD.search(content) or source.mentions or _MENTION_TAG.search(content)
        ):
            return False

        # QQ can omit the bot from mentions and address it by the group OpenID.
        bot_id = str(source.group_openid)
        mentions = {bot_id: At(qq=bot_id)}
        raw_data = getattr(source, "raw_data", None)
        raw_mentions = raw_data.get("mentions") if isinstance(raw_data, dict) else None
        # AstrBot 4.29.4 preserves the raw nickname but drops it from SDK objects.
        for member in (
            raw_mentions if isinstance(raw_mentions, list) else source.mentions or ()
        ):
            fields = member if isinstance(member, dict) else vars(member)
            marker_id = fields.get("id")
            member_id = fields.get("member_openid") or marker_id
            if not member_id:
                continue
            if fields.get("is_you") is True:
                component = At(qq=bot_id)
            else:
                name = fields.get("member_nickname") or fields.get("username")
                component = At(qq=str(member_id), name=str(name or ""))
            for alias in (marker_id, member_id):
                if alias:
                    mentions[str(alias)] = component

        messages: list[BaseMessageComponent] = []
        offset = 0
        for tag in _MENTION_TAG.finditer(content):
            component = mentions.get(tag[1] or tag[2])
            if component is None:
                continue
            if offset < tag.start():
                messages.append(Plain(content[offset : tag.start()]))
            messages.append(component)
            offset = tag.end()
        if offset < len(content):
            messages.append(Plain(content[offset:]))

        words = "".join(part.text for part in messages if isinstance(part, Plain))
        args = words.strip().casefold().split(maxsplit=1)
        # QQ can omit native @ tags from content while retaining member metadata.
        parsed_ids = {part.qq for part in messages if isinstance(part, At)}
        missing = {
            part.qq: part
            for part in mentions.values()
            if part.qq != bot_id and part.qq not in parsed_ids
        }
        messages.extend(missing.values())
        has_member = missing or parsed_ids - {bot_id}
        if not has_member and (not args or args[0] not in {"/oa", "oa"}):
            return False
        opens_panel = args == ["/oa"] and not any(
            isinstance(part, At) and part.qq != bot_id for part in messages
        )
        messages.extend(
            part for part in event.get_messages() if not isinstance(part, (At, Plain))
        )
        event.set_extra(QQ_INPUT_EXTRA, QQInput(messages, bot_id, opens_panel))
        return True
