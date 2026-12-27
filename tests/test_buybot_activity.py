import json
from base64 import b64encode
from collections.abc import Iterator
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

import plg.buybot.buybot as buybot
from plg.buybot.buybot import Buybot
from tests.test_command_safety import ROOT, plugin_instance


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


async def test_buybot_subscribes_to_transactions() -> None:
    ws = SimpleNamespace(send=AsyncMock())
    await plugin_instance(Buybot, "buybot").on_open(ws)
    [request] = [json.loads(sent.args[0]) for sent in ws.send.await_args_list]
    assert (request["method"], request["params"]) == ("subscribe", {"query": "xian.event='Tx'"})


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


async def test_buy_alerts_come_back_after_a_long_outage_of_the_node(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stop(BaseException):
        """Ends the endless loop of the plugin."""

    class Connection:
        def __init__(self, *messages: str) -> None:
            self.messages = list(messages)

        async def __aenter__(self) -> "Connection":
            return self

        async def __aexit__(self, *_exc: object) -> None:
            pass

        def __aiter__(self) -> "Connection":
            return self

        async def __anext__(self) -> str:
            if not self.messages:
                raise StopAsyncIteration  # the node closed the connection
            return self.messages.pop(0)

    outage = [OSError("connection refused")] * 9
    connections: Iterator[Any] = iter([*outage, Connection("swap"), Stop()])

    def connect(uri: str) -> Connection:
        assert uri == "wss://node.example/websocket"
        result = next(connections)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(buybot.websockets, "connect", connect)
    sleep = AsyncMock()
    monkeypatch.setattr(buybot.asyncio, "sleep", sleep)
    bot = plugin_instance(Buybot, "buybot")
    bot._cfg_global = SimpleNamespace(get=lambda *_keys: "https://node.example")
    bot.on_open, bot.on_message = AsyncMock(), AsyncMock()

    with pytest.raises(Stop):
        await bot.websocket_loop()

    bot.on_message.assert_awaited_once_with("swap")
    # Slower with every failure, at most a minute, and fast again after a message
    assert sleep.await_args_list == [call(secs) for secs in (1, 2, 4, 8, 16, 32, 60, 60, 60, 1)]


def test_the_shipped_settings_watch_the_dex_that_buy_and_sell_use() -> None:
    def shipped(plugin: str) -> dict[str, Any]:
        return json.loads((ROOT / f"plg/{plugin}/cfg/{plugin}.json").read_text())

    assert shipped("buy")["dex_contract"] in shipped("buybot")["watched_contracts"]
