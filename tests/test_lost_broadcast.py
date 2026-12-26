"""The node takes a transaction, but its answer never reaches the bot."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from xian_py import NonceReservationError
from xian_py.exception import TransportError, TxTimeoutError
from xian_py.wallet import Wallet

from plugin import SharedXian
from transactions import confirm_submission


def shared_client(broadcast: AsyncMock) -> Any:
    client: Any = SharedXian("http://node", chain_id="chain", wallet=Wallet(), nonce_states={})
    client._broadcast_once = broadcast
    client._reserve_nonce = AsyncMock(return_value=7)
    client.get_state = AsyncMock(return_value=None)
    return client


async def pay(client: Any) -> Any:
    return await client.send_tx("currency", "transfer", {"amount": 5, "to": "x"}, chi=100)


async def test_the_receipt_settles_a_payment_whose_reply_was_lost() -> None:
    client = shared_client(AsyncMock(side_effect=TransportError("Server disconnected")))
    submission = await pay(client)
    client.wait_for_tx = AsyncMock(return_value=SimpleNamespace(success=True, execution={}, message=None))

    assert await confirm_submission(client, submission) == (True, " ")
    assert client.wait_for_tx.await_args.args == (submission.tx_hash,)
    assert (submission.admission, submission.nonce) == ("unknown", 7)


async def test_an_unanswered_payment_is_not_reported_as_failed() -> None:
    client = shared_client(AsyncMock(side_effect=TransportError("Server disconnected")))
    submission = await pay(client)
    client.wait_for_tx = AsyncMock(side_effect=TxTimeoutError("no receipt"))

    outcome, text = await confirm_submission(client, submission)

    assert outcome is None
    assert submission.tx_hash in text
    assert "check the explorer before retrying" in text


async def test_a_payment_that_was_never_broadcast_still_fails() -> None:
    client = shared_client(AsyncMock())
    client._reserve_nonce = AsyncMock(side_effect=TransportError("node down"))

    with pytest.raises(TransportError, match="node down"):
        await pay(client)
    client._broadcast_once.assert_not_awaited()


async def test_a_blocked_nonce_is_refused_and_released() -> None:
    client = shared_client(AsyncMock())
    client._reserve_nonce = AsyncMock(side_effect=NonceReservationError("held", details={"tx_hash": "OLD"}))

    with pytest.raises(NonceReservationError):
        await pay(client)
    assert client._shared_states == {}
