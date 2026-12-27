"""Everybody has an address at once and for free, and just spends from it: the first transaction
carries the keys and costs the same as any other.
"""

import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from xian_py.account import AccountWallet
from xian_py.exception import TransportError

from account_keys import AccountError
from custody import verify_hybrid_wallet
from plugin import TGBFPlugin, current_message
from tests.bot_world import FRIEND, Crash, World, crash_at
from tests.fake_chain import CHAIN_ID
from transactions import can_confirm_submission, confirm_submission

TRANSFER = Decimal(326) / 500


async def test_the_first_spend_is_what_was_asked_and_nothing_else(world: World) -> None:
    address = await world.tip(7, "5")
    assert world.chain.sent == [] and world.chain.records == {}

    assert await world.send(7, "2") == (True, " ")

    assert [p["function"] for p in world.chain.sent] == ["transfer"]
    assert world.chain.balances == {address: 5 - 2 - TRANSFER, FRIEND: 2}
    assert set(world.chain.records) == {address}
    assert world.replies == [] and world.alerts == []


async def test_the_second_spend_costs_the_same(world: World) -> None:
    address = await world.tip(7, "5")
    await world.send(7)
    await world.start()
    assert await world.send(7) == (True, " ")
    assert world.chain.balances[address] == 5 - 2 * (1 + TRANSFER)
    assert [p["nonce"] for p in world.chain.sent] == [0, 1]


async def test_a_bot_without_the_accounts_plugin_spends_as_well(world: World) -> None:
    await world.tip(7, "5")
    del world.bot.plugins["accounts"]
    assert (await world.send(7))[0]


async def test_twenty_first_spends_at_once(world: World) -> None:
    for user in range(20):
        await world.tip(user, "5")
    assert await asyncio.gather(*(world.send(user) for user in range(20))) == [(True, " ")] * 20
    assert world.chain.balances[FRIEND] == 20
    assert len(world.chain.records) == 20


@pytest.mark.parametrize("running", [True, False])
async def test_many_first_commands_of_one_user_at_once(world: World, running: bool) -> None:
    address = await world.tip(7, "50")
    world.chain.running = running
    sending = asyncio.gather(*(world.send(7) for _ in range(10)))
    while not sending.done():
        await asyncio.sleep(0.05)
        world.chain.block()
    assert await sending == [(True, " ")] * 10
    assert world.chain.balances == {address: 50 - 10 * (1 + TRANSFER), FRIEND: 10}


@pytest.mark.parametrize("error", [Crash(), TransportError("Server disconnected")])
@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("moment", ["before", "after"])
async def test_a_stop_during_the_first_spend(world: World, moment: str, running: bool, error: BaseException) -> None:
    """The transaction left or not, the network ran it at once or only later, the bot died or not."""
    address = await world.tip(7, "20")
    crash_at(world, "transfer", moment, error)
    world.chain.running = running
    client = await world.accounts.get_xian(wallet=await world.accounts.get_wallet(7))
    try:
        # A lost answer is no failure that a user should repeat.
        assert can_confirm_submission(await client.send(1, FRIEND))
    except Crash:
        assert isinstance(error, Crash)

    world.chain.running = True
    world.chain.block()
    # The client sends the same transaction again after a lost answer.
    arrived = moment == "after" or not isinstance(error, Crash)
    assert world.chain.paid(FRIEND) == arrived
    await world.start()
    assert await world.send(7) == (True, " ")
    assert world.chain.paid(FRIEND) == arrived + 1
    assert world.chain.balances[address] == 20 - (arrived + 1) * (1 + TRANSFER)


async def test_a_first_spend_that_fails_costs_its_fee_only(world: World) -> None:
    address = await world.tip(7, "5")

    async def spend_elsewhere(payload: dict) -> None:
        world.chain.balances[address] = Decimal(1)

    world.chain.before = spend_elsewhere
    success, reason = await world.send(7, "2")
    assert success is False and "Not enough coins" in reason
    world.chain.before = None
    await world.tip(7, "5")
    assert (await world.send(7, "2"))[0]
    assert world.chain.balances[address] == 6 - 2 - 2 * TRANSFER


async def test_an_account_with_other_keys_on_the_network_is_not_used(world: World) -> None:
    address = await world.tip(7, "5")
    world.chain.records[address] = AccountWallet.generate().public_record
    with pytest.raises(Exception, match="keys"):
        await world.send(7)
    assert world.chain.sent == []


# --- accounts in backup files --------------------------------------------------------

async def test_an_account_in_a_file_may_be_new(world: World) -> None:
    """The account of the faucet, or one that the operator prepared for a user."""
    new = AccountWallet.generate()
    world.chain.balances[new.public_key] = Decimal(5)
    client = await world.accounts.get_xian()
    wallet = await verify_hybrid_wallet(client, new.on_chain(CHAIN_ID))
    client = await world.accounts.get_xian(wallet=wallet)
    assert (await confirm_submission(client, await client.send(1, FRIEND)))[0]
    # The network knows it now, so the next transaction does not carry the keys.
    assert not (await verify_hybrid_wallet(client, AccountWallet(new.master_seed).on_chain(CHAIN_ID))).opens


# --- messages ------------------------------------------------------------------------

async def test_a_refusal_is_no_alarm_for_the_operator() -> None:
    send = AsyncMock()
    plugin = TGBFPlugin.__new__(TGBFPlugin)
    plugin._tgb = SimpleNamespace(bot=SimpleNamespace(updater=SimpleNamespace(bot=SimpleNamespace(send_message=send))))
    plugin._cfg_global = SimpleNamespace(get=lambda key: 1)
    assert not await plugin.notify(AccountError("Try again later."))
    send.assert_not_awaited()
    assert await plugin.notify(RuntimeError("x"))
    send.side_effect = RuntimeError("Telegram is down")
    assert not await plugin.notify("x")


async def test_every_command_remembers_its_message() -> None:
    message = SimpleNamespace(reply_text=AsyncMock())
    seen = []

    class Command(TGBFPlugin):
        @TGBFPlugin.logging()
        async def callback(self, update: Any, context: Any) -> None:
            seen.append(current_message.get())

    await Command.callback(SimpleNamespace(), SimpleNamespace(effective_message=message), None)
    assert seen == [message]


def test_nothing_is_left_of_paying_for_users() -> None:
    settings = Path("plg/accounts/cfg/accounts.json").read_text()
    assert not any(name in settings for name in ("pay", "per_day", "reserve", "min_balance"))
