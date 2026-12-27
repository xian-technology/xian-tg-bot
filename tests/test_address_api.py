"""The lookup other programs use to pay a Telegram user."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import constants
from config import ConfigManager
from plg.api.api import Api


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Api:
    monkeypatch.setattr(constants, "DIR_DAT", tmp_path / "data")
    plugin = Api(SimpleNamespace(cfg=ConfigManager(tmp_path / "global.json")))
    plugin.notify = AsyncMock()
    return plugin


async def lookup(api: Api, telegram_id: str) -> dict:
    return json.loads((await api.address(telegram_id)).body)


async def test_the_address_of_a_known_user(api: Api) -> None:
    await api.exec_sql_global(await api.get_resource_global("create_wallets.sql"))
    await api.exec_sql_global(await api.get_resource_global("insert_wallet.sql"), 7, "ab" * 32, "secret")

    assert await lookup(api, "7") == {"error": "", "success": True, "public_key": "ab" * 32}
    assert await lookup(api, "8") == {"error": "Unknown Telegram ID", "success": False, "public_key": ""}
    assert await lookup(api, "x") == {"error": "Invalid Telegram ID", "success": False, "public_key": ""}


@pytest.mark.parametrize("telegram_id", ["7", "9" * 30])
async def test_a_failed_lookup_never_returns_an_address(api: Api, telegram_id: str) -> None:
    # No table yet, and a number beyond the range of the database.
    assert await lookup(api, telegram_id) == {"error": "Lookup failed", "success": False, "public_key": ""}
