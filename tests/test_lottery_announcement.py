"""A deposited lottery always gets its message, whose button is the only way to end it."""

import asyncio
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram.error import NetworkError
from test_command_safety import ROOT, config, plugin_instance, receipt, submission
from xian_py.models import TransactionSubmission
from xian_py.wallet import Wallet

CREATOR = Wallet("1" * 64)


class Chain:
    """The bot's view of a node that holds one lottery contract."""

    def __init__(self) -> None:
        self.data: dict[tuple, Any] = {}
        self.outcome: Any = receipt()
        self.sent: Any = submission()
        self.executes = True

    async def get_approved_amount(self, *_args: Any, **_kwargs: Any) -> int:
        return 1000

    async def get_state(self, contract: str, _name: str, *keys: Any) -> Any:
        return self.data.get(keys) if contract == "con_tg_lottery" else "XIAN"

    async def send_tx(self, _contract: str, _function: str, kwargs: dict[str, Any]) -> Any:
        if self.executes:
            self.execute(kwargs["lottery_id"])
        if isinstance(self.sent, Exception):
            raise self.sent
        return self.sent

    def execute(self, lottery_id: int, creator: str = CREATOR.public_key) -> None:
        self.data[lottery_id, "state"] = "ACTIVE"
        self.data[lottery_id, "creator"] = creator

    async def wait_for_tx(self, *_args: Any, **_kwargs: Any) -> Any:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@pytest.fixture
def lottery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from plg.lottery.lottery import Lottery

    monkeypatch.chdir(tmp_path)
    banner = tmp_path / "plg/lottery/res/banner.jpg"
    banner.parent.mkdir(parents=True)
    banner.write_bytes(b"picture")

    def make(chain: Chain, bot: Any) -> Any:
        plugin = plugin_instance(Lottery, "lottery")
        plugin._cfg = config(json.loads((ROOT / "plg/lottery/cfg/lottery.json").read_text()))
        plugin.get_wallet = AsyncMock(return_value=CREATOR)
        plugin.get_xian = AsyncMock(return_value=chain)
        plugin.tgb.bot = SimpleNamespace(bot=bot)
        return plugin

    return make


def telegram() -> SimpleNamespace:
    return SimpleNamespace(send_photo=AsyncMock())


async def start(plugin: Any, message_id: int = 5) -> Any:
    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(
        id=message_id, chat_id=-100, reply_text=reply,
        from_user=SimpleNamespace(id=1, username="alice", first_name="Alice"),
    ))
    context = SimpleNamespace(args=["10"], bot=plugin.tgb.bot.bot)
    await inspect.unwrap(type(plugin).lottery_callback)(plugin, update, context)
    return reply


def end_button(bot: SimpleNamespace) -> str:
    post = bot.send_photo.await_args.kwargs
    assert post["chat_id"] == -100
    assert "@alice" in post["caption"]
    return post["reply_markup"].inline_keyboard[0][1].callback_data


async def test_a_confirmed_lottery_is_posted_once(lottery: Any) -> None:
    bot = telegram()
    plugin = lottery(Chain(), bot)
    await start(plugin)
    await plugin.announce_pending()
    assert bot.send_photo.await_count == 1
    assert end_button(bot) == "lottery_5_end"
    assert "10" in await plugin.kv_get("5")


async def test_the_command_and_the_check_do_not_both_post(lottery: Any) -> None:
    chain, bot = Chain(), telegram()

    async def slow_photo(**_post: Any) -> None:
        await asyncio.sleep(0.01)

    bot.send_photo.side_effect = slow_photo
    chain.outcome = TimeoutError()
    plugin = lottery(chain, bot)
    await start(plugin)
    key = (await plugin.kv_all())[0]
    await asyncio.gather(plugin.announce(chain, key), plugin.announce_pending(), plugin.announce(chain, key))
    assert bot.send_photo.await_count == 1


@pytest.mark.parametrize("lost", ["confirmation", "broadcast reply", "message"])
async def test_a_deposit_with_a_lost_answer_still_gets_its_message(lottery: Any, lost: str) -> None:
    chain, bot = Chain(), telegram()
    if lost == "confirmation":
        chain.outcome = TimeoutError()
    elif lost == "broadcast reply":
        chain.sent = ConnectionError("reply lost")
    else:
        bot.send_photo.side_effect = NetworkError("Telegram is down")
    plugin = lottery(chain, bot)
    try:
        await start(plugin)
    except NetworkError:
        pass

    bot.send_photo = AsyncMock()
    restarted = lottery(chain, bot)
    await restarted.announce_pending()
    await restarted.announce_pending()

    assert bot.send_photo.await_count == 1
    assert end_button(bot) == "lottery_5_end"


async def test_a_lottery_that_never_started_is_not_announced(lottery: Any) -> None:
    chain, bot = Chain(), telegram()
    chain.executes = False
    chain.outcome = TimeoutError()
    plugin = lottery(chain, bot)
    await start(plugin)
    await plugin.announce_pending()
    assert not bot.send_photo.await_count

    chain.execute(5, creator="b" * 64)  # the same message number in another chat
    await plugin.announce_pending()
    assert not bot.send_photo.await_count

    chain.execute(5)
    await plugin.announce_pending()
    assert bot.send_photo.await_count == 1


@pytest.mark.parametrize("refusal", ["rejected", "failed"])
async def test_a_refused_lottery_is_forgotten(lottery: Any, refusal: str) -> None:
    chain, bot = Chain(), telegram()
    chain.executes = False
    if refusal == "failed":
        chain.outcome = receipt(success=False, result="too poor")
    else:
        chain.sent = TransactionSubmission.from_dict({
            "submitted": True, "admission": "rejected", "tx_hash": "ABC123", "mode": "checktx", "message": "too poor",
        })
    plugin = lottery(chain, bot)
    reply = await start(plugin)
    assert "too poor" in reply.await_args.args[0]
    assert await plugin.kv_all() == []


async def test_the_check_runs_with_the_plugin(lottery: Any) -> None:
    plugin = lottery(Chain(), telegram())
    plugin.add_handler = AsyncMock()
    jobs = []
    plugin.run_repeating = lambda callback, interval, **_kwargs: jobs.append((callback, interval))
    await plugin.init()
    assert jobs == [(plugin.announce_pending, 60)]


async def show(plugin: Any, chat_id: int = 1) -> Any:
    """The creator asks for their lotteries, here in a private chat with the bot."""
    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(
        id=99, chat_id=chat_id, reply_text=reply, from_user=SimpleNamespace(id=1, username="alice", first_name="Alice"),
    ))
    context = SimpleNamespace(args=["show"], bot=plugin.tgb.bot.bot)
    await inspect.unwrap(type(plugin).lottery_callback)(plugin, update, context)
    return reply


async def test_the_creator_gets_the_message_of_a_running_lottery_again(lottery: Any) -> None:
    chain, bot = Chain(), telegram()
    plugin = lottery(chain, bot)
    await start(plugin, 5)
    await start(plugin, 6)
    await start(plugin, 7)
    await plugin.kv_set("5", plugin.update_user_pool(await plugin.kv_get("5")))
    chain.data[6, "state"] = "FINISHED"
    chain.data[7, "creator"] = "b" * 64
    bot.send_photo.reset_mock()

    await show(plugin)

    assert bot.send_photo.await_count == 1
    post = bot.send_photo.await_args.kwargs
    assert post["chat_id"] == 1
    assert "<code>User Pool:</code> <code>1</code>" in post["caption"]
    assert post["reply_markup"].inline_keyboard[0][1].callback_data == "lottery_5_end"


async def test_without_a_running_lottery_there_is_nothing_to_show(lottery: Any) -> None:
    bot = telegram()
    reply = await show(lottery(Chain(), bot))
    assert "no running lottery" in reply.await_args.args[0]
    assert not bot.send_photo.await_count
