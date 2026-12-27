"""The first spend opens the user's account, and the operator pays for it once.

Money may not get lost, be paid twice or leave with the user, whatever stops in between.
"""

import asyncio
import json
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from xian_py.account_master import account_backup_from_master, create_account_master
from xian_py.exception import TransportError
from xian_py.hybrid import encrypt_backup

import registration
from account_keys import AccountError
from plugin import TGBFPlugin, current_message
from tests.bot_world import FEE, FRIEND, PASSWORD, SETTINGS, Crash, World, crash_at, overview
from tests.fake_chain import POLICY, number
from transactions import confirm_submission

# --- the way it should go ----------------------------------------------------------

async def test_the_first_spend_opens_the_account_and_then_does_what_was_asked(world: World) -> None:
    address = await world.tip(7, "5")
    assert world.chain.sent == []

    assert await world.send(7, "2") == (True, " ")

    assert world.chain.balances[FRIEND] == 2
    assert [p["function"] for p in world.chain.executed] == ["transfer", "create", "transfer"]
    assert world.chain.paid(address) == FEE
    # The user pays for the transfer only, and the operator for the account.
    assert world.chain.balances[address] == Decimal(5) - 2 - Decimal(326) / 500
    assert world.replies == [registration.WELCOME]
    assert world.alerts == []


async def test_the_second_spend_is_an_ordinary_one(world: World) -> None:
    await world.tip(7, "5")
    await world.send(7)
    sent = len(world.chain.sent)
    await world.send(7)
    assert len(world.chain.sent) == sent + 1
    assert len(world.replies) == 1 and len(world.payments()) == 1


async def test_twenty_first_spends_at_once(world: World) -> None:
    for user in range(20):
        await world.tip(user, "5")
    results = await asyncio.gather(*(world.send(user) for user in range(20)))
    assert results == [(True, " ")] * 20
    assert len(world.payments()) == 20
    assert {world.chain.paid(await world.address(user)) for user in range(20)} == {FEE}
    assert world.chain.balances[FRIEND] == 20


async def test_whoever_waits_for_others_is_told_at_once(world: World) -> None:
    await world.tip(7, "5")
    async with world.accounts.paying:
        waiting = asyncio.create_task(world.send(7))
        await asyncio.sleep(0.5)
        assert world.replies == [registration.WELCOME]
    assert (await waiting)[0] and len(world.replies) == 1


async def test_many_commands_of_one_user_at_once_pay_once(world: World) -> None:
    address = await world.tip(7, "50")
    results = await asyncio.gather(*(world.send(7) for _ in range(10)))
    assert results == [(True, " ")] * 10
    assert world.chain.paid(address) == FEE
    assert len(world.replies) == 1


async def test_a_tip_that_arrives_in_between_belongs_to_the_user(world: World) -> None:
    address = await world.tip(7, "5")

    async def tip(payload: dict) -> None:
        if payload["function"] == "create":
            world.chain.balances[address] += 100

    world.chain.before = tip
    await world.send(7, "2")
    assert world.chain.balances[address] == Decimal(105) - 2 - Decimal(326) / 500


# --- who gets one ------------------------------------------------------------------

@pytest.mark.parametrize(("balance", "amount", "reason"), [
    ("0", "1", "at least 1 XIAN"),
    ("0.99", "0.1", "at least 1 XIAN"),
    ("2", "2", "Not enough coins"),
])
async def test_nothing_is_paid_for_a_spend_that_would_fail(
    world: World, balance: str, amount: str, reason: str,
) -> None:
    await world.tip(7, balance)
    with pytest.raises(AccountError, match=reason):
        await world.send(7, amount)
    assert world.chain.sent == [] and world.replies == []


async def test_nothing_is_paid_if_the_fee_of_the_spend_is_missing(world: World) -> None:
    """An approval succeeds in a simulation even without a balance."""
    world.settings["min_balance"] = 0
    client = await world.accounts.get_xian(wallet=await world.accounts.get_wallet(7))
    with pytest.raises(AccountError, match="fee"):
        await client.approve("con_x", amount=1)
    assert world.chain.sent == []


async def test_the_daily_limit(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.settings["per_day"] = 2
    for user in (1, 2, 3):
        await world.tip(user, "5")
    await world.send(1)
    await world.send(2)
    for _ in range(3):
        with pytest.raises(AccountError, match=r"Try again in 24 hours\. Your funds stay"):
            await world.send(3)
    assert len(world.payments()) == 2
    [alert] = world.alerts
    assert "2 accounts" in alert
    assert world.chain.balances[await world.address(3)] == 5
    # Accounts that are open already are not limited, also after a restart.
    await world.start()
    assert (await world.send(1))[0]
    with pytest.raises(AccountError, match="Try again in"):
        await world.send(3)
    assert len(world.alerts) == 1

    now = time.time()
    monkeypatch.setattr(registration.time, "time", lambda: now + 23.5 * 3600)
    with pytest.raises(AccountError, match="Try again in 30 minutes"):
        await world.send(3)
    monkeypatch.setattr(registration.time, "time", lambda: now + 24 * 3600 + 1)
    assert (await world.send(3))[0]


async def test_a_limit_of_zero_opens_no_account(world: World) -> None:
    world.settings["per_day"] = 0
    await world.tip(7, "5")
    with pytest.raises(AccountError, match="Try again in 24 hours"):
        await world.send(7)
    assert world.chain.sent == []


async def test_the_reserve_also_covers_the_fee_of_the_payment(world: World) -> None:
    world.chain.balances[world.operator] = 50 + FEE + Decimal("0.6")
    await world.tip(7, "5")
    with pytest.raises(AccountError, match="tomorrow"):
        await world.send(7)
    assert world.chain.sent == []


async def test_the_reserve_of_the_operator(world: World) -> None:
    transfer = Decimal(326) / 500
    world.chain.balances[world.operator] = 50 + FEE + transfer
    for user in (1, 2):
        await world.tip(user, "5")
    await world.send(1)
    assert world.chain.balances[world.operator] == 50
    for _ in range(2):
        with pytest.raises(AccountError, match="Try again tomorrow. Your funds stay"):
            await world.send(2)
    [alert] = world.alerts
    assert "reserve" in alert and world.operator in alert


async def test_the_off_switch(world: World) -> None:
    await world.tip(1, "5")
    await world.send(1)
    await world.tip(2, "50")
    world.settings["pay"] = False
    with pytest.raises(AccountError, match="switched off"):
        await world.send(2)
    assert (await world.send(1))[0]
    assert len(world.payments()) == 1


@pytest.mark.parametrize("wrong", [
    {"per_day": -1}, {"per_day": None}, {"per_day": "many"}, {"per_day": True}, {"reserve": "x"},
    {"reserve": -5}, {"reserve": None}, {"min_balance": "NaN"}, {"pay": "no"}, {"pay": None},
])
async def test_a_wrong_setting_pays_nothing(world: World, wrong: dict) -> None:
    await world.tip(7, "5")
    world.settings.update(wrong)
    with pytest.raises(AccountError, match="operator"):
        await world.send(7)
    assert world.chain.sent == []
    [alert] = world.alerts
    assert next(iter(wrong)) in alert


@pytest.mark.parametrize(("seconds", "text"), [
    (-1, "1 minute"), (60, "1 minute"), (61, "2 minutes"), (59 * 60, "59 minutes"),
    (3600, "1 hour"), (3601, "2 hours"), (86_400, "24 hours"),
])
def test_when_to_try_again(seconds: float, text: str) -> None:
    assert registration.duration(seconds) == text


# --- the operator's account ----------------------------------------------------------

def no_file(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE")


def missing_file(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    (world.folder / "operator.json").unlink()


def wrong_password(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XIAN_BOT_OPERATOR_BACKUP_PASSWORD", "another test password")


def no_password(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XIAN_BOT_OPERATOR_BACKUP_PASSWORD")


def unregistered(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    del world.chain.records[world.operator]


def other_network(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    master = create_account_master("xian-other-1", policy_version=2)
    text = encrypt_backup(account_backup_from_master(master, "active"), PASSWORD)
    (world.folder / "operator.json").write_text(text)


@pytest.mark.parametrize("broken", [no_file, missing_file, wrong_password, no_password, unregistered, other_network])
async def test_without_the_operators_account_addresses_receive_but_do_not_spend(
    world: World, monkeypatch: pytest.MonkeyPatch, broken: Callable[[World, pytest.MonkeyPatch], None],
) -> None:
    broken(world, monkeypatch)
    await world.start()
    await world.tip(7, "50")
    for _ in range(2):
        with pytest.raises(AccountError, match="operator of this bot has to finish") as failure:
            await world.send(7)
    assert str(world.folder) not in str(failure.value) and PASSWORD not in str(failure.value)
    assert world.chain.sent == []
    [alert] = world.alerts
    assert "OPERATOR" in alert and PASSWORD not in alert and "()" not in alert
    assert ("must be set" in alert) == (broken in (no_file, no_password))


async def test_the_password_can_come_from_a_file(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from plg.backup.backup import Backup

    (world.folder / "password").write_text(PASSWORD + "\n")
    monkeypatch.delenv("XIAN_BOT_OPERATOR_BACKUP_PASSWORD")
    monkeypatch.setenv("XIAN_BOT_OPERATOR_BACKUP_PASSWORD_FILE", str(world.folder / "password"))
    await world.tip(7, "5")
    assert (await world.send(7))[0]
    backup = Backup.__new__(Backup)
    for name in ("password", "operator.json"):
        assert backup.should_exclude(str(world.folder / name), name)


# --- it stops in between -------------------------------------------------------------

@pytest.mark.parametrize("error", [Crash(), TransportError("Server disconnected")])
@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize(("function", "moment"), [
    ("transfer", "before"), ("transfer", "after"), ("create", "before"), ("create", "after"),
])
async def test_a_stop_at_any_step_pays_once(
    world: World, function: str, moment: str, running: bool, error: BaseException,
) -> None:
    """The transaction left or not, the network ran it at once or only later, the bot died or not."""
    address = await world.tip(7, "5")
    crash_at(world, function, moment, error)
    if function == "create" and not running:
        # The operator's payment runs, and the network stops before the registration.
        async def halt(payload: dict) -> None:
            world.chain.running = payload["function"] != "create"
            await stop(payload)
        stop = getattr(world.chain, moment) if moment == "before" else AsyncMock()
        world.chain.before = halt
    else:
        world.chain.running = running
    try:
        await world.send(7)
    except (Crash, AccountError, TransportError):
        pass

    world.chain.running, world.chain.before, world.chain.after = True, None, None
    world.chain.block()
    await world.start()
    assert await world.send(7) == (True, " ")
    assert world.chain.paid(address) == FEE
    assert len(world.payments()) == 1
    assert world.chain.balances[address] == Decimal(5) + FEE - FEE - sum(
        number(p["kwargs"]["amount"]) + Decimal(p["chi_supplied"]) / 500
        for p in world.chain.executed if p["sender"] == address and p["function"] == "transfer")


async def test_blocks_that_take_a_while(world: World) -> None:
    await world.tip(7, "5")
    world.chain.running = False
    sending = asyncio.create_task(world.send(7))
    while not sending.done():
        await asyncio.sleep(0.05)
        world.chain.block()
    assert (await sending)[0] and world.alerts == []


async def test_a_payment_that_the_network_refuses(world: World) -> None:
    """The operator's account was emptied after the checks."""
    address = await world.tip(7, "5")

    async def empty(payload: dict) -> None:
        world.chain.balances[world.operator] = Decimal(0)

    world.chain.before = empty
    with pytest.raises(AccountError, match="still being set up"):
        await world.send(7)
    [alert] = world.alerts
    assert "refuses the payment" in alert and "too few chi" in alert
    world.chain.before, world.chain.balances[world.operator] = None, Decimal(1000)
    assert (await world.send(7))[0]
    assert world.chain.paid(address) == FEE and len(world.payments()) == 1


async def test_a_registration_that_the_network_refuses(world: World) -> None:
    """The fee rose after the bot read it."""
    address = await world.tip(7, "50")

    async def rise(payload: dict) -> None:
        if payload["function"] == "create":
            world.chain.policy = {**POLICY, "transition_chi": 5000}

    world.chain.before = rise
    with pytest.raises(AccountError, match="still being set up"):
        await world.send(7)
    [alert] = world.alerts
    assert address in alert and "insufficient registry chi budget" in alert
    assert (await world.send(7))[0]
    assert world.chain.paid(address) == FEE


async def test_a_waiting_payment_is_sent_again_and_not_replaced(world: World) -> None:
    address = await world.tip(7, "5")
    world.chain.running = False
    for _ in range(3):
        with pytest.raises(AccountError, match="still being set up"):
            await world.send(7)
    assert len({p["nonce"] for p in world.chain.sent}) == 1 and world.alerts == []
    # The node forgets what waits, for example at its restart.
    world.chain.pending.clear()
    world.chain.running = True
    assert (await world.send(7))[0]
    assert world.chain.paid(address) == FEE and len(world.payments()) == 1


async def test_a_payment_whose_nonce_somebody_else_used_is_made_again(world: World) -> None:
    """The operator sends from the same account by hand, or a second bot pays from it."""
    address = await world.tip(7, "5")
    world.chain.running = False
    with pytest.raises(AccountError):
        await world.send(7)
    world.chain.pending.clear()
    world.chain.nonces[world.operator] = 0
    world.chain.running = True
    assert (await world.send(7))[0]
    assert world.chain.paid(address) == FEE and len(world.payments()) == 1


async def test_a_payment_without_a_receipt_counts_if_the_money_is_there(world: World) -> None:
    """A node without old receipts: the balance of an address that cannot spend tells the truth."""
    address = await world.tip(7, "5")
    crash_at(world, "transfer", "after", Crash())
    with pytest.raises(Crash):
        await world.send(7)
    world.chain.hide_receipts = True
    await world.start()
    await world.send(7)
    assert world.chain.paid(address) == FEE and len(world.payments()) == 1


async def test_the_users_own_money_is_not_taken_for_the_payment(world: World) -> None:
    """The payment never ran, but the user has enough for the fee. The node has no receipts."""
    address = await world.tip(7, "100")
    world.chain.running = False
    with pytest.raises(AccountError):
        await world.send(7)
    world.chain.pending.clear()
    world.chain.nonces[world.operator] = 0
    world.chain.running = world.chain.hide_receipts = True
    await world.send(7)
    assert world.chain.paid(address) == FEE


async def test_a_payment_that_is_not_stored_is_not_sent(world: World) -> None:
    await world.tip(7, "5")
    await world.accounts.exec_sql_global(
        "CREATE TRIGGER full BEFORE INSERT ON payments BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    with pytest.raises(RuntimeError):
        await world.send(7)
    assert world.chain.sent == []


async def test_two_payments_for_one_user_cannot_be_stored(world: World) -> None:
    await world.tip(7, "5")
    await world.send(7)
    copy = ("INSERT INTO payments (chain_id, user_id, address, amount, balance_before, sender, nonce, tx, tx_hash, "
            "status, created) SELECT chain_id, user_id, address, amount, balance_before, sender, nonce, tx, tx_hash, "
            "'sent', created FROM payments")
    assert not (await world.accounts.exec_sql_global(copy))["success"]


async def test_a_failed_registration_is_not_repeated_with_the_users_money(world: World) -> None:
    addresses = [await world.tip(user, "50") for user in (7, 8)]
    for user, address in zip((7, 8), addresses, strict=True):
        world.chain.nonces[address] = 0  # only a registration can use a nonce before the account exists
        for _ in range(2):
            with pytest.raises(AccountError, match="operator"):
                await world.send(user)
    assert not [p for p in world.chain.sent if p["function"] == "create"]
    # One message for each of them.
    assert [address in alert for address, alert in zip(addresses, world.alerts, strict=True)] == [True, True]


async def test_a_fee_that_rose_after_the_payment_takes_no_second_one(world: World) -> None:
    address = await world.tip(7, "2")
    crash_at(world, "create", "before", Crash())
    with pytest.raises(Crash):
        await world.send(7)
    world.chain.policy = {**POLICY, "transition_chi": 10_000}
    with pytest.raises(AccountError, match="9.808 XIAN"):
        await world.send(7)
    assert len(world.payments()) == 1
    await world.tip(7, "20")
    assert (await world.send(7))[0]
    assert world.chain.paid(address) == FEE


async def test_an_address_on_a_node_of_another_network_is_not_paid(world: World) -> None:
    await world.tip(7, "5")
    world.chain.network = "xian-other-1"
    with pytest.raises(RuntimeError, match="synced node"):
        await world.send(7)
    assert world.chain.sent == []


async def test_an_account_with_other_keys_on_the_network_is_not_used(world: World) -> None:
    address = await world.tip(7, "5")
    world.chain.records[address] = world.chain.records[world.operator]
    with pytest.raises(RuntimeError, match="other keys"):
        await world.send(7)
    assert world.chain.sent == []


# --- messages ------------------------------------------------------------------------

async def test_a_refusal_is_no_alarm_for_the_operator(world: World) -> None:
    send = AsyncMock()
    plugin = TGBFPlugin.__new__(TGBFPlugin)
    plugin._tgb = SimpleNamespace(bot=SimpleNamespace(updater=SimpleNamespace(bot=SimpleNamespace(send_message=send))))
    plugin._cfg_global = SimpleNamespace(get=lambda key: 1)
    assert not await plugin.notify(AccountError("Try again tomorrow."))
    send.assert_not_awaited()
    assert await plugin.notify(RuntimeError("x"))
    send.side_effect = RuntimeError("Telegram is down")
    assert not await plugin.notify("x")


async def test_the_operator_hears_again_what_was_not_delivered(world: World) -> None:
    world.accounts.notify = AsyncMock(side_effect=[False, True])
    for _ in range(3):
        await world.accounts.alert("reserve", "text")
    assert world.accounts.notify.await_count == 2


async def test_a_message_that_telegram_refuses_stops_nothing(world: World) -> None:
    await world.tip(7, "5")
    client = await world.accounts.get_xian(wallet=await world.accounts.get_wallet(7))
    current_message.set(SimpleNamespace(reply_text=AsyncMock(side_effect=RuntimeError("chat gone"))))
    assert (await confirm_submission(client, await client.send(1, FRIEND)))[0]


async def test_every_command_remembers_its_message() -> None:
    message = SimpleNamespace(reply_text=AsyncMock())
    seen = []

    class Command(TGBFPlugin):
        @TGBFPlugin.logging()
        async def callback(self, update: Any, context: Any) -> None:
            seen.append(current_message.get())

    await Command.callback(SimpleNamespace(), SimpleNamespace(effective_message=message), None)
    assert seen == [message]


# --- /accounts -----------------------------------------------------------------------

async def test_the_operator_sees_what_was_paid_for(world: World) -> None:
    for user in (1, 2):
        await world.tip(user, "5")
        await world.send(user)
    text = await overview(world)
    assert "2 in total" in text and "2 of 20" in text and "16.384 XIAN" in text
    assert world.operator in text and "Reserve: 50 XIAN" in text


async def test_the_operator_sees_what_is_under_way_and_what_is_old(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for user in (1, 3):
        await world.tip(user, "5")
        await world.send(user)
    monkeypatch.setattr(registration.time, "time", lambda now=time.time(): now + 86_401)
    world.chain.running = False
    await world.tip(2, "5")
    with pytest.raises(AccountError):
        await world.send(2)
    text = await overview(world)
    assert "2 in total, 16.384 XIAN" in text and "1 of 20" in text and "1 not confirmed" in text


async def test_an_upgrade_of_all_users_does_not_stop_the_bot(world: World) -> None:
    [handler] = world.accounts.add_handler.await_args.args
    assert handler.block is False


async def test_the_operator_sees_what_is_missing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    no_file(world, monkeypatch)
    text = await overview(world)
    assert "XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE" in text and "0 in total" in text


def test_the_shipped_settings() -> None:
    shipped = json.loads(Path("plg/accounts/cfg/accounts.json").read_text())
    assert {key: shipped[key] for key in SETTINGS} == SETTINGS
