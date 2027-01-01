"""Whether an inbound QQ group message should get a reply.

Mention mode (the default) replies only when the bot is @-ed. Always mode
replies to every group message the platform delivers. ``GROUP_AT_MESSAGE_CREATE``
is itself proof of an @. Full-push ``GROUP_MESSAGE_CREATE`` is checked against
``mentions[].is_you`` and an ``<@id>`` tag whose id is our app id or the ``member_openid``
QQ reports for this bot in that group. Only the tags that address this bot are stripped
from the text; @s of other members are kept.
"""

from __future__ import annotations

import re
from typing import Any, Optional

GROUP_AT_MESSAGE_CREATE = "GROUP_AT_MESSAGE_CREATE"
GROUP_MESSAGE_CREATE = "GROUP_MESSAGE_CREATE"

# An @ of some other member must not count. The captured id has to be one of ours.
_MENTION_TAG_RE = re.compile(r"<@!?([^<>\s]+)>")


def config_flag(value: Any, default: bool) -> bool:
    """YAML bool, or the strings true/false. Missing stays at *default*."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def per_group_require_mention(groups: Any) -> dict[str, bool]:
    """``groups.{openid}.require_mention`` overrides. Other keys are ignored."""
    if not isinstance(groups, dict):
        return {}
    overrides: dict[str, bool] = {}
    for group_id, cfg in groups.items():
        if isinstance(cfg, dict) and "require_mention" in cfg:
            overrides[str(group_id)] = config_flag(cfg["require_mention"], True)
    return overrides


def history_limit(value: Any, default: int = 20) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def has_mention_tag(content: str) -> bool:
    return bool(_MENTION_TAG_RE.search(content))


def detect_mentioned(
    event_type: str, payload: dict[str, Any], content: str, app_id: str = "", own_openid: str = "",
) -> bool:
    """True when this message addresses the bot.

    ``GROUP_AT_MESSAGE_CREATE`` always does. A full-push event does when a
    mention entry has ``is_you is True``, or the raw text tags one of our own ids.
    """
    if event_type == GROUP_AT_MESSAGE_CREATE:
        return True
    mentions = payload.get("mentions")
    if isinstance(mentions, list):
        for entry in mentions:
            if isinstance(entry, dict) and entry.get("is_you") is True:
                return True
    own_ids = {str(i) for i in (app_id, own_openid) if i}
    return any(tag_id in own_ids for tag_id in _MENTION_TAG_RE.findall(content))


def bot_mention_ids(payload: dict[str, Any], app_id: str = "", own_openid: str = "") -> list[str]:
    """Tag ids that address this bot: our app id, our openid in the group, then the ids of ``is_you`` mention entries.

    ``is_you`` is the platform's own answer, so its id is trusted even when it differs
    from the configured app id.
    """
    ids = [str(i) for i in (app_id, own_openid) if i]
    mentions = payload.get("mentions")
    if isinstance(mentions, list):
        for entry in mentions:
            if isinstance(entry, dict) and entry.get("is_you") is True:
                ids += [str(entry[key]) for key in ("id", "member_openid") if entry.get(key)]
    return ids


def strip_bot_mention(content: str, tag_ids: list[str]) -> str:
    """Drop ``<@!id>`` tags that address the bot, or else a leading ``@name`` prefix.

    Tags of other members are left in place so the agent can see who was asked.
    """
    text, removed = content or "", 0
    for tag_id in tag_ids:
        text, count = re.subn(rf"<@!?{re.escape(tag_id)}>", "", text)
        removed += count
    text = text.strip()
    return text if removed else re.sub(r"^@\S+\s*", "", text).strip()


def name_mentions(content: str, payload: dict[str, Any]) -> str:
    """``<@id>`` of a member QQ names in ``mentions`` becomes ``@name (<@id>)``; an unknown id stays as it is."""
    mentions = payload.get("mentions")
    names: dict[str, str] = {}
    for entry in mentions if isinstance(mentions, list) else ():
        if isinstance(entry, dict):
            # Members choose their name, so it must not be able to look like a tag or a new line.
            name = " ".join(re.sub(r"[<>@]", "", str(entry.get("member_nickname") or entry.get("username") or "")).split())
            names.update({str(entry[key]): name for key in ("id", "member_openid") if name and entry.get(key)})
    return _MENTION_TAG_RE.sub(lambda tag: f"@{names[tag[1]]} ({tag[0]})" if tag[1] in names else tag[0], content)


def resolve_require_mention(
    group_openid: str, *, global_default: bool,
    per_group: Optional[dict[str, bool]] = None,
    runtime_overrides: Optional[dict[str, bool]] = None,
) -> bool:
    """Effective mention gate. Runtime override, then per-group, then global.

    True means reply only when @-ed. False means every delivered group message
    may start a turn.
    """
    if runtime_overrides and group_openid in runtime_overrides:
        return bool(runtime_overrides[group_openid])
    if per_group and group_openid in per_group:
        return bool(per_group[group_openid])
    return bool(global_default)
