"""A bot with real storage and the real SDK in front of a strict network in memory."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

import constants
import upgrade
from config import ConfigManager
from main import TelegramBot
from tests.bot_world import World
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


@pytest.fixture
async def world(bot: TelegramBot, chain: Chain, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(bot, chain)
    monkeypatch.setattr(upgrade, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(upgrade, "POLL_SECONDS", 0.01)
    await world.start()
    return world
