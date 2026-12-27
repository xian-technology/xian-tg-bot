"""Old Ed25519 addresses on a strict network that lists them for one upgrade."""

import sqlite3
from decimal import Decimal

import pytest
from xian_py.exception import TransportError
from xian_py.hybrid import committed_policy_version

import constants
import registration
from account_keys import AccountError
from tests.bot_world import FEE, World, crash_at, overview
from tests.fake_chain import POLICY

OPEN = {**POLICY, "enrollment_open": True}
CLOSED = {**POLICY, "enrollment_open": False}


def sdk_knows_the_upgrade() -> bool:
    try:
        return committed_policy_version(OPEN) == 2
    except ValueError:
        return False


pytestmark = pytest.mark.skipif(not sdk_knows_the_upgrade(), reason="needs an xian-py that reads enrollment_open")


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
    assert world.payments() == [] and world.chain.balances[world.operator] == 1000
    assert world.replies == [registration.UPGRADE.format("8.192")]
    await world.start()
    assert await world.address(7) == old


async def test_the_upgrade_needs_no_operator_and_no_place_in_the_limit(
    world: World, old: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.settings.update(pay=False, per_day=0)
    monkeypatch.delenv("XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE")
    assert (await world.send(7))[0]


async def test_a_spend_that_would_fail_costs_nothing(world: World, old: str) -> None:
    with pytest.raises(AccountError, match="Not enough coins"):
        await world.send(7, "11")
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
    assert world.chain.paid(new) == FEE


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
    world.chain.records[old] = world.chain.records[world.operator]
    assert await world.address(7) != old


async def test_a_node_that_does_not_answer_decides_nothing(world: World, old: str) -> None:
    world.bot.strict_chains.add("xian-test-1")
    world.chain.down = True
    with pytest.raises(TransportError):
        await world.address(7)
    assert origins() == []


@pytest.mark.parametrize("table", ["wallets", "accounts"])
@pytest.mark.parametrize("used_before", [True, False])
async def test_a_changed_row_is_not_used(world: World, old: str, table: str, used_before: bool) -> None:
    """Whoever deposits must not get an address that the stored keys cannot move."""
    if used_before:
        await world.address(7)
    elif table == "accounts":
        pytest.skip("there is no such row yet")
    world.chain.legacy.add("ab" * 32)
    await world.accounts.exec_sql_global(f"UPDATE {table} SET address = ?", "ab" * 32)
    with pytest.raises(RuntimeError, match="does not match"):
        await world.address(7)


async def test_the_operator_upgrades_everybody_before_the_window_closes(world: World, old: str) -> None:
    world.chain.policy = None
    others = [(await world.accounts.get_wallet(user)).public_key for user in (8, 9, 10)]
    world.chain.policy = OPEN
    world.chain.legacy.update(others[:2])  # the address of user 10 is not listed
    world.chain.balances[others[0]] = Decimal(500)  # and the one of user 9 has nothing
    assert "/accounts upgrade" in await overview(world)
    text = await overview(world, "upgrade")
    assert "2 old addresses upgraded" in text and "1 not" in text
    assert set(world.chain.records) == {world.operator, old, others[0]}
    assert "0 old addresses upgraded" in await overview(world, "upgrade")
    assert world.payments() == [] and world.replies == []
    # Nobody got a new address on the way.
    assert {row[1] for row in origins()} == {"upgrade"}


async def test_the_hint_also_shows_when_the_operator_pays_for_nobody(world: World, old: str) -> None:
    world.settings["pay"] = False
    text = await overview(world)
    assert "Switched off" in text and "/accounts upgrade" in text


@pytest.mark.parametrize("policy", [CLOSED, POLICY, None])
async def test_no_upgrade_command_without_an_open_window(world: World, old: str, policy: dict | None) -> None:
    world.chain.policy = policy
    assert "/accounts upgrade" not in await overview(world)
    assert "no upgrade" in await overview(world, "upgrade")
    assert origins() == []
