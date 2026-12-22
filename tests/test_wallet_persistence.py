"""Wallet identity is the durable unique row, including concurrent first use."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from xian_py.wallet import Wallet

import constants
from config import ConfigManager
from plugin import SharedSenderError, TGBFPlugin
from wallet_crypto import WalletCipher


@pytest.fixture
def db_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TGBFPlugin:
    monkeypatch.setattr(constants, "DIR_DAT", tmp_path / "data")
    bot = SimpleNamespace(cfg=ConfigManager(tmp_path / "global.json"), wallet_cipher=WalletCipher.from_hex("11" * 32))
    plugin = TGBFPlugin(bot)
    plugin.notify = AsyncMock()
    return plugin


async def create_wallet_table(plugin: TGBFPlugin) -> None:
    statement = await plugin.get_resource_global("create_wallets.sql")
    assert (await plugin.exec_sql_global(statement))["success"]


async def test_concurrent_first_use_returns_one_persisted_wallet(
    db_plugin: TGBFPlugin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await create_wallet_table(db_plugin)
    original = db_plugin.exec_sql_global
    initial_reads = 0
    both_read = asyncio.Event()

    async def synchronized(sql: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal initial_reads
        result = await original(sql, *args, **kwargs)
        if sql.lstrip().upper().startswith("SELECT") and initial_reads < 2:
            initial_reads += 1
            if initial_reads == 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), 3)
        return result

    monkeypatch.setattr(db_plugin, "exec_sql_global", synchronized)
    first, second = await asyncio.gather(db_plugin.get_wallet(23), db_plugin.get_wallet(23))
    rows = await original("SELECT user_id, address, privkey FROM wallets")
    assert rows["success"] and len(rows["data"]) == 1
    persisted = Wallet(db_plugin.tgb.wallet_cipher.decrypt(23, rows["data"][0][2]))
    assert first.public_key == second.public_key == persisted.public_key
    assert first.private_key == second.private_key == persisted.private_key
    assert (await db_plugin.get_wallet(23)).private_key == persisted.private_key
    db_plugin.notify.assert_not_awaited()


async def test_wallet_creation_failure_never_returns_an_unpersisted_identity(
    db_plugin: TGBFPlugin,
) -> None:
    await create_wallet_table(db_plugin)
    # A real SQLite write rejection, rather than a stubbed return value.
    assert (
        await db_plugin.exec_sql_global(
            "CREATE TRIGGER reject_wallet BEFORE INSERT ON wallets "
            "BEGIN SELECT RAISE(ABORT, 'test write rejection'); END"
        )
    )["success"]
    with pytest.raises(RuntimeError, match="[Ww]allet"):
        await db_plugin.get_wallet(23)
    assert (await db_plugin.exec_sql_global("SELECT * FROM wallets"))["data"] == []


async def test_wallet_lookup_failure_never_attempts_to_create_identity(
    db_plugin: TGBFPlugin,
) -> None:
    # Missing table is a real database error, not evidence that a user is new.
    with pytest.raises(RuntimeError, match="[Ww]allet"):
        await db_plugin.get_wallet(23)
    assert not await db_plugin.table_exists_global("wallets")


async def test_sql_returning_rows_are_drained_before_commit(db_plugin: TGBFPlugin) -> None:
    assert (await db_plugin.exec_sql_global("CREATE TABLE sample(value INTEGER)"))["success"]
    result = await db_plugin.exec_sql_global("INSERT INTO sample VALUES (23) RETURNING value")
    assert result == {"success": True, "data": [(23,)]}
    assert (await db_plugin.exec_sql_global("SELECT value FROM sample"))["data"] == [(23,)]
    db_plugin.notify.assert_not_awaited()


async def test_wallet_is_not_returned_if_inserted_row_is_removed(db_plugin: TGBFPlugin) -> None:
    await create_wallet_table(db_plugin)
    assert (
        await db_plugin.exec_sql_global(
            "CREATE TRIGGER remove_wallet AFTER INSERT ON wallets "
            "BEGIN DELETE FROM wallets WHERE user_id = NEW.user_id; END"
        )
    )["success"]
    with pytest.raises(RuntimeError, match="[Ww]allet lookup failed after creation"):
        await db_plugin.get_wallet(23)
    assert (await db_plugin.exec_sql_global("SELECT * FROM wallets"))["data"] == []


async def test_sql_constraint_failure_rolls_back_entire_statement(db_plugin: TGBFPlugin) -> None:
    assert (await db_plugin.exec_sql_global("CREATE TABLE sample(value INTEGER UNIQUE)"))["success"]
    assert (await db_plugin.exec_sql_global("INSERT INTO sample VALUES (23)"))["success"]
    rejected = await db_plugin.exec_sql_global("INSERT INTO sample VALUES (7), (7)")
    assert rejected["success"] is False
    assert (await db_plugin.exec_sql_global("SELECT value FROM sample"))["data"] == [(23,)]


async def test_strict_policy_prevents_issuing_unspendable_bot_addresses(
    db_plugin: TGBFPlugin, monkeypatch: pytest.MonkeyPatch
) -> None:
    await create_wallet_table(db_plugin)
    db_plugin.cfg_global.set("http://127.0.0.1:26657", "xian", "node")
    client = SimpleNamespace(get_state=AsyncMock(return_value={"version": 2, "transition_chi": 1000}))
    monkeypatch.setattr(db_plugin, "get_xian", AsyncMock(return_value=client))
    with pytest.raises(RuntimeError, match="hybrid"):
        await db_plugin.get_wallet(23)
    records = await db_plugin.exec_sql_global(await db_plugin.get_resource_global("select_wallet.sql"), 23)
    assert records["data"] == []


async def test_hybrid_deposit_requires_current_custody(
    db_plugin: TGBFPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xian_py.hybrid import AccountTransitionDraft

    await create_wallet_table(db_plugin)
    address = (await db_plugin.get_wallet(23)).public_key
    draft = AccountTransitionDraft("local-test", address, 0)
    password = "local test backup password"
    (tmp_path / f"{address}.json").write_text(draft.export_backup("active", password))
    monkeypatch.setenv("XIAN_BOT_ACTIVE_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("XIAN_BOT_BACKUP_PASSWORD", password)
    db_plugin.cfg_global.set("local-test", "xian", "chain_id")
    status = SimpleNamespace(network="local-test", catching_up=False)
    policy = {"version": 2, "transition_chi": 1000}
    client = SimpleNamespace(get_node_status=AsyncMock(return_value=status), get_state=AsyncMock())
    monkeypatch.setattr(db_plugin, "get_xian", AsyncMock(return_value=client))

    client.get_state.side_effect = [policy, None]
    with pytest.raises(RuntimeError, match="registered"):
        await db_plugin.get_wallet(23)

    client.get_state.side_effect = [policy, AccountTransitionDraft("local-test", address, 1).active["record"]]
    with pytest.raises(ValueError, match="differs"):
        await db_plugin.get_wallet(23)

    client.get_state.side_effect = [policy, draft.active["record"]]
    wallet = await db_plugin.get_wallet(23)
    assert wallet.public_key == address and wallet.policy_version == 2
    client.get_state.assert_awaited_with("_accounts", "records", address)

    status.catching_up = True
    with pytest.raises(RuntimeError, match="synced"):
        await db_plugin.get_wallet(23)
    status.catching_up = False
    status.network = "other"
    with pytest.raises(RuntimeError, match="synced"):
        await db_plugin.get_wallet(23)


@pytest.mark.parametrize("user_id", [1087968824, 136817688, 777000])
async def test_identity_shared_by_strangers_gets_no_wallet(db_plugin: TGBFPlugin, user_id: int) -> None:
    """Telegram sends every anonymous admin and every channel under one user id."""
    await create_wallet_table(db_plugin)
    with pytest.raises(SharedSenderError):
        await db_plugin.get_wallet(user_id)
    rows = await db_plugin.exec_sql_global("SELECT user_id FROM wallets")
    assert rows == {"data": [], "success": True}


async def test_anonymous_sender_is_told_why_a_wallet_command_fails(db_plugin: TGBFPlugin) -> None:
    class Command(TGBFPlugin):
        @TGBFPlugin.logging()
        async def callback(self, update: Any, context: Any) -> None:
            await self.get_wallet(update.effective_user.id)

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1087968824), effective_message=SimpleNamespace(reply_text=reply),
    )
    await Command.callback(db_plugin, update, None)
    assert "anonymous" in str(reply.await_args)
