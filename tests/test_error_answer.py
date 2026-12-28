"""A command that fails outside its own error handling still gets an answer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import telegram
from xian_py.exception import TransportError

from plg.error.error import Error


def update(text: str = "", *, button: bool = False) -> telegram.Update:
    result = MagicMock(spec=telegram.Update)
    result.callback_query = object() if button else None
    result.effective_message = SimpleNamespace(text=text, reply_text=AsyncMock())
    return result


@pytest.mark.parametrize(("event", "answers"), [
    (update("/send 1 bob"), 1),
    (update("Lottery", button=True), 1),
    (update("just talking"), 0),
])
async def test_only_who_asked_the_bot_is_told_of_a_failure(event: telegram.Update, answers: int) -> None:
    plugin = Error(SimpleNamespace(cfg=MagicMock()))
    context = SimpleNamespace(error=ConnectionError("node away"), bot=AsyncMock())

    await plugin.init_callback(event, context)

    context.bot.send_message.assert_awaited_once()
    calls = event.effective_message.reply_text.await_args_list
    assert len(calls) == answers
    assert all("before you try again" in call.args[0] and "node away" not in call.args[0] for call in calls)


async def test_a_node_that_is_away_is_named() -> None:
    """Commands open the wallet before their own error handling, and the bot may have to ask the node for it."""
    event = update("/send 1 bob")
    context = SimpleNamespace(error=TransportError("Cannot connect to host 10.0.0.1:26657"), bot=AsyncMock())

    await Error(SimpleNamespace(cfg=MagicMock())).init_callback(event, context)

    assert event.effective_message.reply_text.await_args.args[0].endswith(" The node did not answer. Try again later.")
