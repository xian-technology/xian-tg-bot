import json
from base64 import b64encode
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plg.buybot.buybot import Buybot
from tests.test_command_safety import plugin_instance


@pytest.mark.parametrize(
    ("pair_id", "pair", "side", "spent", "received"),
    [
        (1, ("currency", "con_abc", "XIAN", "ABC"), 0, "XIAN", "ABC"),
        (9, ("currency", "con_usdc", "XIAN", "XUSDC"), 1, "XUSDC", "XIAN"),
    ],
)
async def test_buy_alert_uses_the_committed_swap_and_actual_pair_tokens(
    pair_id: int,
    pair: tuple[str, str, str, str],
    side: int,
    spent: str,
    received: str,
) -> None:
    swap = {
        "caller": "con_dex",
        "contract": "con_pairs",
        "event": "Swap",
        "data_indexed": {"pair": pair_id, "to": "a" * 64},
        "data": {f"amount{side}In": {"__fixed__": "2.5"}, f"amount{1 - side}Out": 7},
    }
    def receipt_data(status: int) -> str:
        return b64encode(json.dumps({"status": status, "events": [swap]}).encode()).decode()

    receipt = {"code": 0, "data": receipt_data(1)}
    result = {
        "events": {"tx.hash": ["ABCD"]},
        "data": {"value": {"TxResult": {"result": receipt}}},
    }
    bot = plugin_instance(Buybot, "buybot")
    bot.watched_contracts = ["con_dex"]
    bot.watched_chats = [{"chat_id": 8}]
    bot.get_pair_tokens = AsyncMock(return_value=pair)
    send_message = AsyncMock()
    bot._tgb.bot = SimpleNamespace(updater=SimpleNamespace(bot=SimpleNamespace(send_message=send_message)))

    await bot.process_transaction(result)
    send_message.assert_not_awaited()

    receipt["data"] = receipt_data(0)
    await bot.process_transaction(result)
    send_message.assert_awaited_once()
    text = send_message.await_args_list[0].kwargs["text"]
    assert f"Spent <code>2.5</code> {spent}" in text
    assert f"Got <code>7</code> {received}" in text


async def test_alert_shows_an_attackers_token_name_as_text() -> None:
    """Anyone can create a token and swap it; its name must not become a link."""
    hostile = '<a href="https://phish.example">Claim XIAN</a>'
    bot = plugin_instance(Buybot, "buybot")
    bot.watched_chats = [{"chat_id": 8, "allowed_tokens": [hostile]}]
    send_message = AsyncMock()
    bot._tgb.bot = SimpleNamespace(updater=SimpleNamespace(bot=SimpleNamespace(send_message=send_message)))
    pair = ("currency", "con_evil", "XIAN", hostile)

    await bot.send_dex_notification(pair, "currency", Decimal(5), Decimal(7), "a' title='" + "b" * 60, "ABCD")

    text = send_message.await_args_list[0].kwargs["text"]
    assert "phish.example" in text and "<a href=\"" not in text
    assert "title='" not in text
