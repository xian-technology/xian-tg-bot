"""Plugin removal must detach every command and live HTTP route it owns."""

import asyncio
import importlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from telegram import Chat, Message, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from config import ConfigManager
from plugin import TGBFPlugin
from web import WebAppWrapper


@pytest.fixture
def bot_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, TGBFPlugin]:
    # The Application registry is real; it is never initialized or connected.
    monkeypatch.delitem(sys.modules, "main", raising=False)
    main = importlib.import_module("main")
    bot = main.TelegramBot()
    bot.bot = Application.builder().token("123:offline-test").build()
    bot.cfg = ConfigManager(tmp_path / "global.json")
    bot.web = WebAppWrapper(Path("res"))
    from plg.send.send import Send

    plugin = Send(bot)
    bot.plugins[plugin.name] = plugin
    bot.plugin_manifests[plugin.name] = plugin.manifest
    return bot, plugin


async def test_the_leftover_folder_of_a_removed_plugin_is_no_plugin(
    bot_plugin: tuple[Any, TGBFPlugin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """git deletes the files of a removed plugin but not the folder with its __pycache__."""
    bot, _ = bot_plugin
    for folder in ("event/__pycache__", "send", "__pycache__"):
        (tmp_path / "plg" / folder).mkdir(parents=True)
    (tmp_path / "plg/send/send.py").touch()
    monkeypatch.chdir(tmp_path)
    bot.enable_plugin = AsyncMock()

    await bot.load_plugins()

    assert [enabled.args for enabled in bot.enable_plugin.await_args_list] == [("send",)]


@pytest.mark.parametrize("group", [None, 0, 7])
async def test_disabling_plugin_removes_every_alias_in_shared_group(
    bot_plugin: tuple[Any, TGBFPlugin],
    group: int | None,
) -> None:
    bot, plugin = bot_plugin
    callback = AsyncMock()
    aliases = [CommandHandler(name, callback) for name in ("send", "withdraw", "transfer")]
    other = CommandHandler("unrelated", callback)
    bot.bot.add_handler(other, 99)
    for handler in aliases:
        await plugin.add_handler(handler, group=group)

    success, _ = await bot.disable_plugin(plugin.name)

    assert success
    assert [handler for handlers in bot.bot.handlers.values() for handler in handlers] == [other]
    assert plugin.name not in bot.plugins
    assert plugin.name not in bot.plugin_manifests
    assert not plugin.handlers


async def test_removing_one_alias_keeps_other_aliases_and_their_cleanup(
    bot_plugin: tuple[Any, TGBFPlugin],
) -> None:
    bot, plugin = bot_plugin
    callback = AsyncMock()
    first = CommandHandler("send", callback)
    second = CommandHandler("withdraw", callback)
    await plugin.add_handler(first, group=7)
    await plugin.add_handler(second, group=7)

    await plugin.remove_handler(first)
    assert bot.bot.handlers[7] == [second]
    await plugin.remove_handler(first)  # Repeated removal is harmless.
    assert bot.bot.handlers[7] == [second]

    assert (await bot.disable_plugin(plugin.name))[0]
    assert not bot.bot.handlers


async def test_a_plugin_that_reads_every_message_takes_none_from_the_others(
    bot_plugin: tuple[Any, TGBFPlugin],
) -> None:
    # Telegram updates go to one handler of each group.
    from plg.send.send import Send

    bot, _ = bot_plugin
    seen: list[int] = []
    for number in range(1001):
        plugin = Send(bot)
        plugin._name = f"reader{number}"

        async def read(_update: Update, _context: Any, number: int = number) -> None:
            seen.append(number)

        await plugin.add_handler(MessageHandler(filters.ALL, read))
    bot.bot._initialized = True
    message = Message(1, datetime.now(UTC), Chat(-1, Chat.GROUP), text="/tip 5")

    await bot.bot.process_update(Update(1, message=message))

    assert sorted(seen) == list(range(1001))


async def test_disabling_plugin_cancels_only_its_scheduled_jobs(
    bot_plugin: tuple[Any, TGBFPlugin],
) -> None:
    bot, plugin = bot_plugin
    callback = AsyncMock()
    plugin.run_once(callback, when=60, name="shared")
    plugin.run_repeating(callback, interval=60, name="shared")
    unrelated = bot.bot.job_queue.run_once(callback, when=60, name="shared")

    assert (await bot.disable_plugin(plugin.name))[0]
    assert bot.bot.job_queue.jobs() == (unrelated,)


async def test_disabling_buybot_stops_its_event_listener(
    bot_plugin: tuple[Any, TGBFPlugin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plg.buybot.buybot import Buybot

    bot, _ = bot_plugin
    plugin = Buybot(bot)
    bot.plugins[plugin.name] = plugin
    bot.plugin_manifests[plugin.name] = plugin.manifest
    started = asyncio.Event()
    listener: asyncio.Task[None] | None = None

    async def listen() -> None:
        nonlocal listener
        listener = asyncio.current_task()
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(plugin, "websocket_loop", listen)
    await plugin.init()
    await asyncio.wait_for(started.wait(), timeout=1)
    assert listener is not None
    try:
        assert (await bot.disable_plugin(plugin.name))[0]
        assert listener.done()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


@pytest.mark.parametrize("registered_before_start", [True, False])
def test_http_route_removal_detaches_live_and_staged_routes(registered_before_start: bool) -> None:
    wrapper = WebAppWrapper(Path("res"))

    def endpoint() -> dict[str, str]:
        return {"owner": "first"}

    def replacement() -> dict[str, str]:
        return {"owner": "replacement"}

    def unrelated() -> dict[str, bool]:
        return {"ok": True}

    if registered_before_start:
        wrapper.add_endpoint("/owned", endpoint)
    wrapper.run()
    if not registered_before_start:
        wrapper.add_endpoint("/owned", endpoint)
    wrapper.add_endpoint("/unrelated", unrelated)
    with TestClient(wrapper.app) as client:
        assert client.get("/owned").json() == {"owner": "first"}
        assert "/owned" in client.get("/openapi.json").json()["paths"]
        wrapper.remove_endpoint("/owned")
        assert client.get("/owned").status_code == 404
        assert set(client.get("/openapi.json").json()["paths"]) == {"/unrelated"}
        assert client.get("/").status_code == 200
        assert client.get("/unrelated").json() == {"ok": True}
        wrapper.remove_endpoint("/owned")
        wrapper.add_endpoint("/owned", replacement)
        assert client.get("/owned").json() == {"owner": "replacement"}
        assert "/owned" in client.get("/openapi.json").json()["paths"]

    # Restarting the server cannot resurrect a removed route.
    wrapper.remove_endpoint("/owned")
    wrapper.run()
    with TestClient(wrapper.app) as client:
        assert client.get("/owned").status_code == 404


async def test_pattern_handlers_share_group_zero_without_losing_cleanup(
    bot_plugin: tuple[Any, TGBFPlugin],
) -> None:
    bot, plugin = bot_plugin
    first = CallbackQueryHandler(AsyncMock(), pattern="^first$")
    second = CallbackQueryHandler(AsyncMock(), pattern="^second$")
    await plugin.add_handler(first)
    await plugin.add_handler(second)
    assert bot.bot.handlers[0] == [first, second]
    assert (await bot.disable_plugin(plugin.name))[0]
    assert not bot.bot.handlers


def test_http_route_removed_before_start_does_not_appear() -> None:
    wrapper = WebAppWrapper(Path("res"))
    wrapper.add_endpoint("/owned", lambda: {"owner": "first"})
    wrapper.remove_endpoint("/owned")
    wrapper.run()
    with TestClient(wrapper.app) as client:
        assert client.get("/owned").status_code == 404
