"""The settings of `manage` and `buybot` in the repository name no real chat or user."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from plg.manage.manage import Manage

ROOT = Path(__file__).resolve().parents[1]


def shipped(plugin: str) -> dict[str, Any]:
    return json.loads((ROOT / f"plg/{plugin}/cfg/{plugin}.json").read_text())


async def post(settings: dict[str, Any], *, topic: int | None, user: int = 7) -> SimpleNamespace:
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
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")))
    await manage.manage_callback(update, SimpleNamespace(bot=bot))
    manage.notify.assert_not_awaited()
    return SimpleNamespace(deleted=message.delete.await_count, asked=bot.get_chat_member.await_count)


@pytest.mark.parametrize("topic", [None, 1, 35477])
@pytest.mark.parametrize("settings", [
    shipped("manage"),
    {},
    {"thread_id": None, "allowed_user_list": [1]},
    {"thread_id": 35477, "allowed_user_list": None},
])
async def test_manage_without_settings_leaves_every_message(settings: dict[str, Any], topic: int | None) -> None:
    result = await post(settings, topic=topic)
    assert (result.deleted, result.asked) == (0, 0)


async def test_manage_keeps_a_topic_for_the_allowed_users() -> None:
    settings = {"thread_id": 5, "allowed_user_list": [7], "remove_after_secs": 1}
    assert (await post(settings, topic=5, user=8)).deleted == 1
    assert (await post(settings, topic=5, user=7)).deleted == 0
    assert (await post(settings, topic=6, user=8)).deleted == 0
    assert (await post(settings, topic=None, user=8)).deleted == 0
    assert (await post({**settings, "allowed_user_list": []}, topic=5)).deleted == 1


def test_buybot_and_manage_start_without_a_chat_or_user() -> None:
    assert shipped("buybot")["watched_chats"] == []
    assert (shipped("manage")["thread_id"], shipped("manage")["allowed_user_list"]) == (None, [])
