"""Old Ed25519 addresses on a strict network that lists them for one upgrade."""

import asyncio
import sqlite3
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from xian_py import FeePolicy
from xian_py.account import AccountWallet
from xian_py.exception import AbciError, TransactionError, TransportError

import constants
import upgrade
from account_keys import AccountError
from plugin import current_message
from tests.bot_world import FEE, FRIEND, World, crash_at, overview
from tests.fake_chain import POLICY
from transactions import confirm_submission

OPEN = {**POLICY, "enrollment_open": True}
CLOSED = {**POLICY, "enrollment_open": False}


def origins() -> list[tuple]:
    con = sqlite3.connect(constants.DIR_DAT / constants.FILE_DAT)
    try:
        return con.execute("SELECT user_id, origin, address FROM accounts ORDER BY origin DESC").fetchall()
    finally:
        con.close()


@pytest.fixture
async def old(world: World) -> str:
    """User 7 got an old address earlier, and the new network lists it with 10 XIAN."""
    world.chain.policy = None
    address = (await world.accounts.get_wallet(7)).public_key
    world.chain.policy = dict(OPEN)
    world.chain.legacy.add(address)
    world.chain.balances[address] = Decimal(10)
    return address


async def test_a_listed_address_stays_and_pays_for_itself(world: World, old: str) -> None:
    assert await world.address(7) == old
    assert world.chain.sent == []
    assert await world.send(7) == (True, " ")
    assert [p["function"] for p in world.chain.executed] == ["enroll", "transfer"]
    assert world.chain.balances[old] == 10 - FEE - 1 - Decimal(326) / 500
    assert world.replies == [upgrade.NOTICE.format("8.192")]
    await world.start()
    assert await world.address(7) == old


@pytest.mark.parametrize("quoted", [True, False])
async def test_free_upgrade_and_exact_balance_transfer(world: World, old: str, quoted: bool) -> None:
    world.chain.fee_mode = "free_metered"
    world.chain.quote_fees = quoted
    world.chain.balances[old] = Decimal(1)
    assert (await world.send(7))[0]
    assert [tx["chi_supplied"] for tx in world.chain.executed] == [4096, 326]
    assert world.chain.balances[old] == 0
    assert world.replies == [upgrade.NOTICE.format("0")]


async def test_operator_can_upgrade_without_cash_on_free_chains(world: World, old: str) -> None:
    world.chain.fee_mode = "free_metered"
    world.chain.balances[old] = Decimal(0)
    client = await world.accounts.get_xian(wallet=await world.accounts.get_wallet(7))
    await world.accounts.upgrade_address(client, None)
    assert [tx["function"] for tx in world.chain.sent] == ["enroll"]


async def test_missing_fee_data_cannot_authorize_a_paid_upgrade(world: World, old: str) -> None:
    world.chain.fee_mode = None
    with pytest.raises(AbciError):
        await world.send(7)
    assert world.chain.sent == [] and world.replies == []


async def test_transition_budget_must_fit_the_governed_cap(world: World, old: str) -> None:
    world.chain.max_tx_chi = 4095
    with pytest.raises(TransactionError):
        await world.send(7)
    assert world.chain.sent == [] and world.replies == []


async def test_upgrade_cannot_consume_the_first_transfers_margin(world: World, old: str) -> None:
    # 4096 for enrollment, 324 simulated + 2 supplied as margin, 500 chi/XIAN.
    world.chain.quote_fees = True
    world.chain.balances[old] = Decimal("9.843999999999999999999999999999")
    with pytest.raises(AccountError, match="9.844 XIAN"):
        await world.send(7)
    assert world.chain.sent == [] and world.replies == []
    world.chain.balances[old] = Decimal("9.844")
    assert (await world.send(7))[0]
    assert world.chain.balances[old] == 0


def test_transition_charge_and_admission_use_distinct_rounding() -> None:
    paid: FeePolicy = {"tx_fee_mode": "paid_metered", "chi_rate": 3, "max_tx_chi": 10_000}
    charge = Decimal("1365." + "3" * 30)
    with pytest.raises(AccountError, match="Upgrading your old address needs"):
        upgrade.upgrade_fee(4096, paid, charge, Decimal(0))
    sufficient = Decimal("1365." + "3" * 29 + "4")
    assert upgrade.upgrade_fee(4096, paid, sufficient, Decimal(0)) == charge


async def test_many_commands_at_once_upgrade_once(world: World, old: str) -> None:
    world.chain.balances[old] = Decimal(50)
    assert await asyncio.gather(*(world.send(7) for _ in range(10))) == [(True, " ")] * 10
    assert [p["function"] for p in world.chain.sent] == ["enroll"] + ["transfer"] * 10
    assert len(world.replies) == 1


async def test_the_upgrade_needs_no_plugin(world: World, old: str) -> None:
    del world.bot.plugins["accounts"]
    assert (await world.send(7))[0]


async def test_a_message_that_telegram_refuses_stops_nothing(world: World, old: str) -> None:
    client = await world.accounts.get_xian(wallet=await world.accounts.get_wallet(7))
    current_message.set(SimpleNamespace(reply_text=AsyncMock(side_effect=RuntimeError("chat gone"))))
    assert (await confirm_submission(client, await client.send(1, FRIEND)))[0]


async def test_a_spend_that_would_fail_costs_nothing(world: World, old: str) -> None:
    with pytest.raises(AccountError, match="Not enough coins"):
        await world.send(7, "11")
    assert world.chain.sent == []


async def test_a_call_whose_fee_is_missing_costs_nothing(world: World, old: str) -> None:
    """An approval succeeds in a simulation even without a balance."""
    world.chain.balances[old] = Decimal("0.6")
    client = await world.accounts.get_xian(wallet=await world.accounts.get_wallet(7))
    with pytest.raises(AccountError, match="The fee of this transaction is 0.652 XIAN. You have 0.6 XIAN"):
        await client.approve("con_x", amount=1)
    assert world.chain.sent == []


async def test_too_little_for_the_upgrade(world: World, old: str) -> None:
    world.chain.balances[old] = Decimal(8)
    with pytest.raises(AccountError, match="Send 0.192 XIAN to your address"):
        await world.send(7)
    assert world.chain.sent == [] and world.replies == []


@pytest.mark.parametrize("moment", ["before", "after"])
async def test_a_stop_during_the_upgrade(world: World, old: str, moment: str) -> None:
    world.chain.balances[old] = Decimal(20)
    crash_at(world, "enroll", moment, TransportError("Server disconnected"))
    try:
        await world.send(7)
    except AccountError:
        pass
    await world.start()
    assert (await world.send(7))[0]
    assert [p["function"] for p in world.chain.executed].count("enroll") == 1
    assert [row[1] for row in origins()] == ["upgrade"]


async def test_a_slow_network(world: World, old: str) -> None:
    world.chain.balances[old] = Decimal(20)
    world.chain.running = False
    for _ in range(2):
        with pytest.raises(AccountError, match="still being upgraded. Nothing was sent"):
            await world.send(7)
    world.chain.block()
    world.chain.running = True
    assert (await world.send(7))[0]
    assert [p["function"] for p in world.chain.executed] == ["enroll", "transfer"] and world.alerts == []


async def test_an_upgrade_that_the_network_refuses(world: World, old: str) -> None:
    """The fee rose after the bot read it."""
    world.chain.balances[old] = Decimal(50)

    async def rise(payload: dict) -> None:
        if payload["function"] == "enroll":
            world.chain.policy = {**OPEN, "transition_chi": 5000}

    world.chain.before = rise
    with pytest.raises(AccountError, match="still being upgraded"):
        await world.send(7)
    [alert] = world.alerts
    assert old in alert and "insufficient registry chi budget" in alert
    assert (await world.send(7))[0]


async def test_a_failed_upgrade_is_not_paid_twice(world: World, old: str) -> None:
    world.chain.balances[old] = Decimal(50)
    world.chain.nonces[old] = 0  # only an upgrade can use a nonce before the keys are there
    with pytest.raises(AccountError, match="operator of this bot was told"):
        await world.send(7)
    [alert] = world.alerts
    assert old in alert and world.chain.sent == []


@pytest.mark.parametrize("reason", ["unlisted", "closed", "no upgrade here"])
async def test_an_old_address_that_cannot_upgrade_is_replaced(world: World, old: str, reason: str) -> None:
    if reason == "unlisted":
        world.chain.legacy.clear()
    else:
        world.chain.policy = CLOSED if reason == "closed" else POLICY
    new = await world.address(7)
    assert new != old and origins() == [(7, "new", new)]
    await world.tip(7, "5")
    assert (await world.send(7))[0]
    assert [p["function"] for p in world.chain.executed] == ["transfer"]


async def test_the_window_closes_before_the_user_spends(world: World, old: str) -> None:
    assert await world.address(7) == old
    world.chain.policy = CLOSED
    new = await world.address(7)
    assert new != old and await world.address(7) == new
    # A new address is for good, whatever a node says later.
    world.chain.policy = OPEN
    assert await world.address(7) == new
    assert len(origins()) == 2


async def test_the_window_closes_after_the_upgrade(world: World, old: str) -> None:
    await world.send(7)
    world.chain.policy = CLOSED
    await world.start()
    assert await world.address(7) == old


async def test_the_user_upgraded_the_address_in_a_wallet(world: World, old: str) -> None:
    """/address gives users their old private key, so they may be first."""
    assert await world.address(7) == old
    world.chain.records[old] = AccountWallet.generate().public_record
    assert await world.address(7) != old


async def test_a_node_that_does_not_answer_decides_nothing(world: World, old: str) -> None:
    world.bot.strict_chains.add("xian-test-1")
    world.chain.down = True
    with pytest.raises(TransportError):
        await world.address(7)
    assert origins() == []


@pytest.mark.parametrize(("table", "used_before"), [("wallets", False), ("wallets", True), ("accounts", True)])
async def test_a_changed_row_is_not_used(world: World, old: str, table: str, used_before: bool) -> None:
    """Whoever deposits must not get an address that the stored keys cannot move."""
    if used_before:
        await world.address(7)
    world.chain.legacy.add("ab" * 32)
    await world.accounts.exec_sql_global(f"UPDATE {table} SET address = ?", "ab" * 32)
    with pytest.raises(RuntimeError, match="does not match"):
        await world.address(7)


async def test_the_operator_upgrades_everybody_before_the_window_closes(world: World, old: str) -> None:
    world.chain.policy = None
    others = [(await world.accounts.get_wallet(user)).public_key for user in (8, 9, 10)]
    world.chain.policy = OPEN
    world.chain.legacy.update(others[:2])  # the address of user 10 is not listed
    world.chain.balances[others[0]] = FEE  # and the one of user 9 has nothing
    text = await overview(world)
    assert "2 old addresses" in text or "3 old addresses" in text
    assert "/accounts upgrade" in text
    text = await overview(world, "upgrade")
    assert "2 old addresses upgraded" in text and "1 not" in text
    assert set(world.chain.records) == {old, others[0]}
    assert "0 old addresses upgraded" in await overview(world, "upgrade")
    assert world.replies == []
    # Nobody got a new address on the way.
    assert {row[1] for row in origins()} == {"upgrade"}


@pytest.mark.parametrize("policy", [CLOSED, POLICY, None])
async def test_no_upgrade_command_without_an_open_window(world: World, old: str, policy: dict | None) -> None:
    world.chain.policy = policy
    for args in ((), ("upgrade",)):
        assert "no upgrade" in await overview(world, *args)
    assert origins() == []


async def test_an_upgrade_of_all_users_does_not_stop_the_bot(world: World) -> None:
    [handler] = world.accounts.add_handler.await_args.args
    assert handler.block is False
