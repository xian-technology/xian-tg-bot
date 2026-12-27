"""A bot with real storage and the real SDK in front of a strict network in memory."""

from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest
from xian_py.account_master import account_backup_from_master, create_account_master
from xian_py.hybrid import HybridWallet

import constants
import registration
from config import ConfigManager
from main import TelegramBot
from tests.bot_world import PASSWORD, World
from tests.fake_chain import CHAIN_ID, NODE, Chain
from wallet_crypto import WalletCipher

KEY_HEX = "11" * 32


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch) -> Chain:
    return Chain().install(monkeypatch)


@pytest.fixture
async def bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TelegramBot]:
    monkeypatch.setattr(constants, "DIR_DAT", tmp_path / "dat")
    bot = TelegramBot()
    bot.cfg = ConfigManager(tmp_path / "global.json")
    bot.cfg.set({"node": NODE, "chain_id": CHAIN_ID, "explorer": "http://explorer"}, "xian")
    bot.cfg.set(1, "admin_tg_id")
    bot.wallet_cipher = WalletCipher.from_hex(KEY_HEX)
    yield bot
    await bot.close_xian_session()


@pytest.fixture(scope="session")
def operator_account() -> tuple[HybridWallet, str]:
    operator = HybridWallet(account_backup_from_master(create_account_master(CHAIN_ID, policy_version=2), "active"))
    return operator, operator.export_active_backup(PASSWORD)


@pytest.fixture
async def world(
    operator_account: tuple[HybridWallet, str], bot: TelegramBot, chain: Chain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> World:
    world = World(bot, chain, tmp_path)
    operator, backup = operator_account
    world.operator = operator.public_key
    (tmp_path / "operator.json").write_text(backup)
    monkeypatch.setenv("XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE", str(tmp_path / "operator.json"))
    monkeypatch.setenv("XIAN_BOT_OPERATOR_BACKUP_PASSWORD", PASSWORD)
    monkeypatch.setattr(registration, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(registration, "POLL_SECONDS", 0.01)
    chain.records[world.operator] = operator.public_record
    chain.balances[world.operator] = Decimal(1000)
    await world.start()
    return world
