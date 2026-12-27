"""The settings of `manage` and `buybot` in the repository name no real chat or user."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram.error import ChatMigrated, TelegramError

from plg.manage.manage import Manage

ROOT = Path(__file__).resolve().parents[1]


def shipped(plugin: str) -> dict[str, Any]:
    return json.loads((ROOT / f"plg/{plugin}/cfg/{plugin}.json").read_text())


async def post(
    settings: dict[str, Any], *, topic: int | None, user: int = 7, member: Any = "member",
) -> SimpleNamespace:
    """A member without rights writes into a group; returns what the bot did."""
    manage = Manage.__new__(Manage)
    manage._name = "manage"
    manage._cfg = SimpleNamespace(get=lambda key: settings.get(key))
    manage.notify = AsyncMock()
    manage.remove_msg_after = AsyncMock()
    message = SimpleNamespace(
        chat=SimpleNamespace(type="supergroup"),
        message_thread_id=topic,
        reply_text=AsyncMock(),
        delete=AsyncMock(),
    )
    update = SimpleNamespace(
        message=message,
        effective_message=message,
        effective_user=SimpleNamespace(id=user),
        effective_chat=SimpleNamespace(id=-100),
    )
    answers = member if isinstance(member, list) else [member]
    bot = SimpleNamespace(get_chat_member=AsyncMock(side_effect=[
        answer if isinstance(answer, Exception) else SimpleNamespace(status=answer) for answer in answers
    ]))
    await manage.manage_callback(update, SimpleNamespace(bot=bot))
    return SimpleNamespace(
        deleted=message.delete.await_count,
        asked=[asked.args for asked in bot.get_chat_member.await_args_list],
        errors=manage.notify.await_count,
    )


@pytest.mark.parametrize("topic", [None, 1, 35477])
@pytest.mark.parametrize("settings", [
    shipped("manage"),
    {},
    {"thread_id": None, "allowed_user_list": [1]},
    {"thread_id": 35477, "allowed_user_list": None},
])
async def test_manage_without_settings_leaves_every_message(settings: dict[str, Any], topic: int | None) -> None:
    result = await post(settings, topic=topic)
    assert (result.deleted, result.asked, result.errors) == (0, [], 0)


async def test_manage_keeps_a_topic_for_the_allowed_users() -> None:
    settings = {"thread_id": 5, "allowed_user_list": [7], "remove_after_secs": 1}
    assert (await post(settings, topic=5, user=8)).deleted == 1
    assert (await post(settings, topic=5, user=7)).deleted == 0
    assert (await post(settings, topic=6, user=8)).deleted == 0
    assert (await post(settings, topic=None, user=8)).deleted == 0
    assert (await post({**settings, "allowed_user_list": []}, topic=5)).deleted == 1


@pytest.mark.parametrize(("member", "deleted", "errors"), [
    ("administrator", 0, 0),
    ("creator", 0, 0),
    ("restricted", 1, 0),
    ([ChatMigrated(-200), "administrator"], 0, 0),
    ([ChatMigrated(-200), "member"], 1, 0),
    (TelegramError("timed out"), 0, 1),
])
async def test_manage_leaves_messages_of_admins_and_of_users_it_cannot_look_up(
    member: Any, deleted: int, errors: int,
) -> None:
    result = await post({"thread_id": 5, "allowed_user_list": []}, topic=5, member=member)
    assert (result.deleted, result.errors) == (deleted, errors)
    assert result.asked[0] == (-100, 7)
    assert result.asked[1:] == ([(-200, 7)] if isinstance(member, list) else [])


def test_buybot_and_manage_start_without_a_chat_or_user() -> None:
    assert shipped("buybot")["watched_chats"] == []
    assert (shipped("manage")["thread_id"], shipped("manage")["allowed_user_list"]) == (None, [])
