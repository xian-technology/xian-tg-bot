"""On a strict network the bot gives everybody an address that new keys can spend, and that costs nothing."""

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from xian_py.wallet import Wallet

import constants
from main import TelegramBot
from plg.api.api import Api
from plugin import SharedSenderError, TGBFPlugin
from tests.fake_chain import NODE, Chain
from wallet_crypto import WalletKeyError, validate_wallet_storage


@pytest.fixture
async def plugin(bot: TelegramBot) -> TGBFPlugin:
    plugin = TGBFPlugin(bot)
    plugin.init = AsyncMock()
    plugin.notify = AsyncMock()
    return await plugin.__aenter__()


def rows(query: str) -> list[tuple]:
    con = sqlite3.connect(constants.DIR_DAT / constants.FILE_DAT)
    try:
        return con.execute(query).fetchall()
    finally:
        con.close()


async def test_an_address_is_stored_before_it_is_shown_and_costs_nothing(plugin: TGBFPlugin, chain: Chain) -> None:
    wallet = await plugin.get_wallet(23)
    assert rows("SELECT user_id, chain_id, address, origin FROM accounts") == [
        (23, "xian-test-1", wallet.public_key, "new"),
    ]
    assert wallet.policy_version == 2 and not hasattr(wallet, "private_key")
    assert (await plugin.get_wallet(23)).public_key == wallet.public_key
    assert (await plugin.get_wallet(24)).public_key != wallet.public_key
    assert chain.sent == []


async def test_known_addresses_need_no_node(plugin: TGBFPlugin, chain: Chain) -> None:
    address = (await plugin.get_wallet(23)).public_key
    chain.down = True
    assert (await plugin.get_wallet(23)).public_key == address


async def test_the_seed_is_sealed_for_its_user(plugin: TGBFPlugin, chain: Chain) -> None:
    await plugin.get_wallet(23)
    [(seed,)] = rows("SELECT seed FROM accounts")
    cipher = plugin.tgb.wallet_cipher
    assert seed.startswith("xs1:")
    assert cipher.open_seed(23, seed) not in seed
    for wrong in (lambda: cipher.open_seed(24, seed), lambda: cipher.decrypt(23, seed),
                  lambda: cipher.open_seed(23, cipher.encrypt(23, "a" * 64))):
        with pytest.raises(WalletKeyError):
            wrong()


async def test_concurrent_first_use_gives_one_address(plugin: TGBFPlugin, chain: Chain) -> None:
    import asyncio

    wallets = await asyncio.gather(*(plugin.get_wallet(23) for _ in range(20)))
    assert len({w.public_key for w in wallets}) == 1
    assert len(rows("SELECT * FROM accounts")) == 1


@pytest.mark.parametrize("trigger", [
    "BEFORE INSERT ON accounts BEGIN SELECT RAISE(ABORT, 'disk full'); END",
    "AFTER INSERT ON accounts BEGIN DELETE FROM accounts; END",
    "AFTER INSERT ON accounts BEGIN UPDATE accounts SET address = 'ff'; END",
])
async def test_an_address_that_was_not_stored_is_not_shown(plugin: TGBFPlugin, chain: Chain, trigger: str) -> None:
    await plugin.exec_sql_global(f"CREATE TRIGGER broken {trigger}")
    with pytest.raises(RuntimeError, match="[Ww]allet"):
        await plugin.get_wallet(23)


@pytest.mark.parametrize(("network", "synced"), [("other", True), ("xian-test-1", False)])
async def test_no_address_for_a_network_the_node_does_not_have(
    plugin: TGBFPlugin, chain: Chain, network: str, synced: bool,
) -> None:
    chain.network, chain.synced = network, synced
    with pytest.raises(RuntimeError, match="node"):
        await plugin.get_wallet(23)
    assert rows("SELECT * FROM accounts") == []


async def test_an_unreachable_node_makes_no_wallet_of_the_wrong_kind(plugin: TGBFPlugin, chain: Chain) -> None:
    chain.down = True
    with pytest.raises(Exception, match="Cannot connect"):
        await plugin.get_wallet(23)
    assert rows("SELECT user_id FROM wallets UNION SELECT user_id FROM accounts") == []


async def test_an_old_key_is_kept_and_its_user_gets_a_new_address(plugin: TGBFPlugin, chain: Chain) -> None:
    chain.policy = None
    old = await plugin.get_wallet(23)
    assert isinstance(old, Wallet)
    before = rows("SELECT * FROM wallets")

    chain.policy = {"version": 2, "transition_chi": 4096}
    new = await plugin.get_wallet(23)
    assert new.public_key != old.public_key
    assert (await plugin.get_wallet(23)).public_key == new.public_key
    assert rows("SELECT * FROM wallets") == before

    # The same database on a network that still takes old keys.
    plugin.cfg_global.set("xian-old-1", "xian", "chain_id")
    chain.policy, chain.network = None, "xian-old-1"
    assert (await plugin.get_wallet(23)).private_key == old.private_key


async def test_every_network_has_its_own_address(plugin: TGBFPlugin, chain: Chain) -> None:
    first = await plugin.get_wallet(23)
    chain.network = "xian-test-2"
    plugin.cfg_global.set("", "xian", "node")
    second = await plugin.get_wallet(23, node=NODE, chain_id="xian-test-2")
    plugin.cfg_global.set(NODE, "xian", "node")
    assert second.public_key != first.public_key and second.chain_id == "xian-test-2"
    assert (await plugin.get_wallet(23)).public_key == first.public_key


async def test_an_old_key_sends_without_an_account(plugin: TGBFPlugin, chain: Chain) -> None:
    chain.policy = None
    wallet = await plugin.get_wallet(23)
    chain.balances[wallet.public_key] = Decimal(5)
    client = await plugin.get_xian(wallet=wallet)
    assert (await client.send(1, "ab" * 32)).submitted
    assert [payload["function"] for payload in chain.executed] == ["transfer"]


async def test_shared_senders_get_no_address(plugin: TGBFPlugin, chain: Chain) -> None:
    with pytest.raises(SharedSenderError):
        await plugin.get_wallet(1087968824)
    assert rows("SELECT * FROM accounts") == []


async def test_a_pinned_strict_network_never_gets_an_old_key(
    plugin: TGBFPlugin, chain: Chain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XIAN_ACCOUNT_POLICY_VERSION", "2")
    chain.policy = None
    with pytest.raises(RuntimeError, match="XIAN_ACCOUNT_POLICY_VERSION"):
        await plugin.get_wallet(23)
    assert rows("SELECT * FROM wallets") == []


async def test_users_without_a_prepared_account_get_one_from_the_bot(
    plugin: TGBFPlugin, chain: Chain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XIAN_BOT_ACTIVE_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("XIAN_BOT_BACKUP_PASSWORD", "backup test password")
    wallet = await plugin.get_wallet(23)
    assert rows("SELECT address FROM accounts") == [(wallet.public_key,)]

    # Somebody the operator did prepare an account for: a missing file is no reason for another address.
    await plugin.exec_sql_global("INSERT INTO wallets (user_id, address, privkey) VALUES (24, ?, 'x')", "ab" * 32)
    with pytest.raises(FileNotFoundError):
        await plugin.get_wallet(24)
    assert len(rows("SELECT * FROM accounts")) == 1


# --- storage at startup -------------------------------------------------------------

async def test_the_bot_checks_every_seed_at_the_start(plugin: TGBFPlugin, chain: Chain) -> None:
    await plugin.get_wallet(23)
    path, cipher = constants.DIR_DAT / constants.FILE_DAT, plugin.tgb.wallet_cipher
    await validate_wallet_storage(path, cipher)
    with pytest.raises(WalletKeyError, match="user 23"):
        await validate_wallet_storage(path, type(cipher).from_hex("22" * 32))


async def test_a_database_without_accounts_opens(plugin: TGBFPlugin, chain: Chain) -> None:
    await plugin.exec_sql_global("DROP TABLE accounts")
    await validate_wallet_storage(constants.DIR_DAT / constants.FILE_DAT, plugin.tgb.wallet_cipher)


# --- everything else that looks up a user -------------------------------------------

async def test_the_api_returns_the_address_that_can_be_spent(
    plugin: TGBFPlugin, bot: TelegramBot, chain: Chain,
) -> None:
    api = Api(bot)
    api.notify = AsyncMock()

    async def lookup(user: int) -> dict[str, Any]:
        return json.loads((await api.address(str(user))).body)

    chain.policy = None
    old = await plugin.get_wallet(23)
    chain.policy = {"version": 2, "transition_chi": 4096}
    answer = await lookup(23)
    assert answer["public_key"] == (await plugin.get_wallet(23)).public_key != old.public_key
    address = (await plugin.get_wallet(24)).public_key
    assert await lookup(24) == {"error": "", "success": True, "public_key": address}
    assert (await lookup(25))["error"] == "Unknown Telegram ID"


async def test_messages_to_everybody_reach_users_of_both_kinds(plugin: TGBFPlugin, chain: Chain) -> None:
    chain.policy = None
    await plugin.get_wallet(23)
    chain.policy = {"version": 2, "transition_chi": 4096}
    for user in (1, 23, 24):
        await plugin.get_wallet(user)
    users = await plugin.exec_sql_global(await plugin.get_resource("select_users.sql", plugin="all"), 1)
    assert sorted(users["data"]) == [(23,), (24,)]


@pytest.mark.parametrize("command", ["send", "testnet"])
async def test_new_accounts_can_name_a_recipient(command: str, plugin: TGBFPlugin, chain: Chain) -> None:
    """Their wallet object has no `is_valid_key`, and most new addresses are no Ed25519 key."""
    import inspect

    from plg.send.send import Send
    from plg.testnet.testnet import Testnet

    wallet = await plugin.get_wallet(23)
    message = SimpleNamespace(edit_text=AsyncMock())
    update = SimpleNamespace(message=SimpleNamespace(
        from_user=SimpleNamespace(id=23), reply_text=AsyncMock(return_value=message)))
    client = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("reached")), get_balance=AsyncMock(return_value=9))
    cls = {"send": Send, "testnet": Testnet}[command]
    handler = cls(plugin.tgb)
    handler.notify, handler.get_xian = AsyncMock(), AsyncMock(return_value=client)
    handler.get_wallet = AsyncMock(return_value=wallet)
    args = ["1", "ab" * 32] if command == "send" else ["send", "1", "ab" * 32]
    callback = getattr(cls, f"{command}_callback")
    await inspect.unwrap(callback)(handler, update, SimpleNamespace(args=args))
    client.send.assert_awaited_once()
