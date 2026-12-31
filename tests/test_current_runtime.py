import asyncio
import inspect
import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from xian_py.models import TransactionAdmission, TransactionReceipt, TransactionSubmission
from xian_py.wallet import Wallet

from plugin import TGBFPlugin
from transactions import confirm_submission


def submission() -> TransactionSubmission:
    return TransactionSubmission.from_dict({
        "submitted": True, "admission": "accepted", "tx_hash": "ABC123",
        "mode": "checktx", "message": "accepted",
    })


def receipt(*, success: bool = True) -> TransactionReceipt:
    return TransactionReceipt.from_lookup({
        "success": success, "tx_hash": "ABC123", "message": "confirmed",
        "execution": {"status": 0 if success else 1, "result": "None" if success else "failed"},
    })


def plugin_instance(cls: Any = TGBFPlugin) -> Any:
    from main import TelegramBot

    plugin = cls.__new__(cls)
    plugin._name = "test"
    plugin._tgb = TelegramBot()
    return plugin


async def test_kv_round_trip_and_prefix_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance()
    assert await plugin.kv_set("user:1", {"value": 1})
    assert await plugin.kv_set("user:2", 0)
    assert await plugin.kv_set("other", False)
    # A fresh plugin reads the persisted values, not an in-memory cache.
    fresh = plugin_instance()
    assert await fresh.kv_get("user:1") == {"value": 1}
    assert set(await fresh.kv_all()) == {"user:1", "user:2", "other"}
    await fresh.kv_del("user:", is_prefix=True)
    assert await plugin.kv_all() == ["other"]
    assert await plugin.kv_del("other")
    assert await fresh.kv_get("other") is None


async def test_kv_concurrent_writes_share_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance()
    other = plugin_instance()
    other._tgb = plugin._tgb
    await asyncio.gather(*(p.kv_set(str(i), i) for i, p in enumerate([plugin, other] * 10)))
    assert len(await plugin.kv_all()) == 20


async def test_kv_updates_pickledb_file_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance()
    path = plugin.get_dat_path("shared") / "custom.kv"
    path.parent.mkdir(parents=True)
    # UTF-8 bytes from PickleDB 1.6, including a key originally supplied as an integer.
    legacy = '{"42":{"label":"München 🎉","amount":0,"items":[false,null,1.25]},"old":false}'
    path.write_bytes(legacy.encode())
    assert await plugin.kv_get(42, "shared", "custom") == json.loads(legacy)["42"]
    assert path.read_bytes() == legacy.encode()
    assert await plugin.kv_set(7, "new", "shared", "custom.kv")
    assert await plugin.kv_del("old", "shared", "custom")
    assert not await plugin.kv_del("missing", "shared", "custom")
    assert json.loads(path.read_bytes()) == {"42": json.loads(legacy)["42"], "7": "new"}
    assert "München 🎉".encode() in path.read_bytes()
    assert await plugin.kv_all() == []


@pytest.mark.parametrize("invalid", [b'{"unfinished":', b'[]', b'null'])
async def test_kv_rejects_damaged_files_without_overwriting(
    invalid: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance()
    path = plugin.get_dat_path() / "test.kv"
    path.parent.mkdir(parents=True)
    path.write_bytes(invalid)
    with pytest.raises(ValueError):
        await plugin.kv_set("new", True)
    assert path.read_bytes() == invalid


async def test_kv_failed_save_preserves_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance()
    path = plugin.get_dat_path() / "test.kv"
    path.parent.mkdir(parents=True)
    path.touch()
    assert await plugin.kv_set("saved", "before")

    def interrupt_save(src: object, dst: object) -> None:
        raise OSError("interrupted save")

    monkeypatch.setattr(os, "replace", interrupt_save)
    with pytest.raises(OSError, match="interrupted save"):
        await plugin.kv_set("saved", "after")
    assert await plugin.kv_get("saved") == "before"
    assert list(path.parent.iterdir()) == [path]


async def test_kv_rejects_non_json_numbers_before_replacing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance()
    assert await plugin.kv_set("value", 0)
    with pytest.raises(ValueError):
        await plugin.kv_set("value", float("nan"))
    assert await plugin.kv_get("value") == 0


@pytest.mark.parametrize("admission", ["accepted", "rejected", "unknown"])
async def test_send_command_handles_current_sdk_result(admission: str) -> None:
    from plg.send.send import Send

    plugin = plugin_instance(Send)
    wallet = Wallet("1" * 64)
    receiver = Wallet("2" * 64).public_key
    message = SimpleNamespace(edit_text=AsyncMock())
    update = SimpleNamespace(message=SimpleNamespace(
        from_user=SimpleNamespace(id=1), reply_text=AsyncMock(return_value=message),
    ))
    client = SimpleNamespace(
        send=AsyncMock(return_value=TransactionSubmission.from_dict({
            "submitted": True, "admission": admission,
            "tx_hash": "ABC123", "mode": "checktx", "message": admission,
        })),
        wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_wallet = AsyncMock(return_value=wallet)
    plugin.get_xian = AsyncMock(return_value=client)
    plugin._cfg_global = SimpleNamespace(get=lambda *args: "http://127.0.0.1:8080")
    await inspect.unwrap(Send.send_callback)(plugin, update, SimpleNamespace(args=["1", receiver]))
    text = message.edit_text.call_args.args[0]
    if admission != "rejected":
        assert "Sent" in text
        client.wait_for_tx.assert_awaited_once()
    else:
        assert "rejected" in text
        client.wait_for_tx.assert_not_awaited()


@pytest.mark.parametrize("success", [True, False])
async def test_confirmation_distinguishes_acceptance_from_execution(success: bool) -> None:
    client = SimpleNamespace(wait_for_tx=AsyncMock(return_value=receipt(success=success)))
    confirmed, result = await confirm_submission(client, submission())
    assert confirmed is success
    assert result == (" " if success else "failed")


@pytest.mark.parametrize("admission", ["accepted", "rejected", "unknown"])
async def test_confirmation_uses_existing_receipt_without_second_lookup(
    admission: TransactionAdmission,
) -> None:
    from dataclasses import replace

    client = SimpleNamespace(wait_for_tx=AsyncMock())
    sent = replace(
        submission(),
        admission=admission,
        finalized=True,
        receipt=receipt(),
    )
    assert await confirm_submission(client, sent) == (True, " ")
    client.wait_for_tx.assert_not_awaited()


async def test_confirmation_timeout_retains_hash_and_does_not_resubmit() -> None:
    client = SimpleNamespace(wait_for_tx=AsyncMock(side_effect=TimeoutError()), send=AsyncMock())
    success, result = await confirm_submission(client, submission())
    assert not success
    assert "ABC123" in result and "may still complete" in result
    client.send.assert_not_awaited()


async def test_unreachable_receipt_lookup_does_not_show_the_node_in_chat() -> None:
    from xian_py import XianAsync

    # Bound but not listening, so only the local receipt lookup can fail.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
        async with XianAsync(url, chain_id="test", timeout=aiohttp.ClientTimeout(sock_connect=0.03)) as client:
            success, result = await confirm_submission(client, submission(), timeout=0.5)
    assert success is None
    assert "ABC123" in result and "check the explorer before retrying" in result
    assert "127.0.0.1" not in result


@pytest.mark.parametrize(
    ("error", "reason"),
    [(TimeoutError(), "TimeoutError"), (TimeoutError("http://node.example/private"), "TimeoutError")],
)
async def test_unconfirmed_outcome_names_the_lookup_failure(error: Exception, reason: str) -> None:
    client = SimpleNamespace(wait_for_tx=AsyncMock(side_effect=error))
    success, result = await confirm_submission(client, submission())
    assert success is None
    assert result.startswith(f"Unable to confirm transaction ABC123: {reason}. ")


async def test_confirmation_preserves_task_cancellation() -> None:
    client = SimpleNamespace(wait_for_tx=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await confirm_submission(client, submission())


async def test_sdk_clients_share_session_and_discover_chain_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from xian_py import XianAsync

    from config import ConfigManager

    cfg_path = tmp_path / "global.json"
    cfg_path.write_text('{"xian": {"node": "http://127.0.0.1:26657"}}')
    plugin = plugin_instance()
    plugin._cfg_global = ConfigManager(cfg_path)

    async def discover(client: XianAsync) -> None:
        client.chain_id = "xian-localnet-1"

    monkeypatch.setattr(XianAsync, "ensure_chain_id", discover)
    try:
        first = await plugin.get_xian()
        second = await plugin.get_xian()
        session = first.session
        assert session is second.session
        assert plugin.cfg_global.get("xian", "chain_id") == "xian-localnet-1"
        await first.close()
        assert not session.closed  # Individual clients don't own the shared session.
    finally:
        await plugin.tgb.close_xian_session()
    assert session.closed


async def test_concurrent_sends_from_one_bot_wallet_use_distinct_nonces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two handlers paying from one wallet (the faucet) must not sign the same nonce."""
    from xian_py import transaction as transport

    from config import ConfigManager

    cfg_path = tmp_path / "global.json"
    cfg_path.write_text('{"xian": {"node": "http://127.0.0.1:26657", "chain_id": "xian-localnet-1"}}')
    plugin = plugin_instance()
    plugin._cfg_global = ConfigManager(cfg_path)
    signed_nonces = []

    async def broadcast(_url: str, prepared: Any, **_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        signed_nonces.append(json.loads(prepared.json_bytes)["payload"]["nonce"])
        return {"result": {"code": 0, "hash": prepared.tx_hash}}

    monkeypatch.setattr(transport, "get_nonce_async", AsyncMock(return_value=7))
    monkeypatch.setattr(transport, "broadcast_tx_wait_async", broadcast)
    try:
        first = await plugin.get_xian(wallet=Wallet("1" * 64))
        second = await plugin.get_xian(wallet=Wallet("1" * 64))
        sent = await asyncio.gather(
            first.send_tx("currency", "transfer", {"amount": 1, "to": "2" * 64}, chi=1000),
            second.send_tx("currency", "transfer", {"amount": 1, "to": "3" * 64}, chi=1000),
        )
    finally:
        await plugin.tgb.close_xian_session()
    assert [s.admission for s in sent] == ["accepted", "accepted"]
    assert sorted(signed_nonces) == [7, 8]


async def test_unresolved_bot_wallet_send_falls_back_to_the_committed_nonce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost broadcast blocks one request, not every later payout of that wallet."""
    from xian_py import NonceReservationError
    from xian_py import transaction as transport
    from xian_py.exception import TransportError

    from config import ConfigManager

    cfg_path = tmp_path / "global.json"
    cfg_path.write_text('{"xian": {"node": "http://127.0.0.1:26657", "chain_id": "xian-localnet-1"}}')
    plugin = plugin_instance()
    plugin._cfg_global = ConfigManager(cfg_path)
    broadcast = AsyncMock(side_effect=[TransportError("lost")] * 3 + [{"result": {"code": 0}}])
    monkeypatch.setattr(transport, "get_nonce_async", AsyncMock(return_value=7))
    monkeypatch.setattr(transport, "broadcast_tx_wait_async", broadcast)
    try:
        wallet = Wallet("1" * 64)
        lost = await (await plugin.get_xian(wallet=wallet)).send_tx("currency", "transfer", {}, chi=1000)
        assert (lost.admission, lost.nonce) == ("unknown", 7)
        with pytest.raises(NonceReservationError):
            await (await plugin.get_xian(wallet=wallet)).send_tx("currency", "transfer", {}, chi=1000)
        # At most one of the lost transaction and this one can use nonce 7.
        sent = await (await plugin.get_xian(wallet=wallet)).send_tx("currency", "transfer", {}, chi=1000)
    finally:
        await plugin.tgb.close_xian_session()
    assert (sent.admission, sent.nonce) == ("accepted", 7)


async def test_custom_node_discovers_its_own_chain_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from xian_py import XianAsync

    from config import ConfigManager

    cfg_path = tmp_path / "global.json"
    cfg_path.write_text('{"xian": {"node": "http://127.0.0.1:26657", "chain_id": "default-local"}}')
    plugin = plugin_instance()
    plugin._cfg_global = ConfigManager(cfg_path)

    async def discover(client: XianAsync) -> None:
        assert client.chain_id is None
        client.chain_id = "other-local"

    monkeypatch.setattr(XianAsync, "ensure_chain_id", discover)
    try:
        client = await plugin.get_xian(node="http://127.0.0.1:26658")
        assert client.chain_id == "other-local"
        assert plugin.cfg_global.get("xian", "chain_id") == "default-local"
    finally:
        await plugin.tgb.close_xian_session()


@pytest.mark.parametrize("operation,args", [
    ("send", (1, "2" * 64)),
    ("approve", ("con_example",)),
    ("submit_contract", ("con_example", "@export\ndef value():\n    return 1\n")),
])
async def test_real_sdk_submission_and_confirmation(
    operation: str, args: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from xian_py import XianAsync
    from xian_py import transaction as transport

    # Only mock the RPC boundary; create/sign the actual current transaction.
    broadcast = AsyncMock(return_value={"result": {"code": 0, "hash": "ABC123"}})
    monkeypatch.setattr(transport, "broadcast_tx_wait_async", broadcast)
    async with XianAsync("http://127.0.0.1:26657", "xian-localnet-1", Wallet("1" * 64)) as client:
        monkeypatch.setattr(client, "_reserve_nonce", AsyncMock(return_value=1))
        monkeypatch.setattr(client, "wait_for_tx", AsyncMock(return_value=receipt()))
        sent = await getattr(client, operation)(*args, chi=1000)
        assert isinstance(sent, TransactionSubmission)
        assert sent.admission == "accepted"
        assert await confirm_submission(client, sent) == (True, " ")
    broadcast.assert_awaited_once()


@pytest.mark.parametrize("success", [True, False])
async def test_faucet_only_records_claim_after_successful_execution(success: bool) -> None:
    from plg.testnet.testnet import Testnet

    plugin = plugin_instance(Testnet)
    client = SimpleNamespace(
        send=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt(success=success)),
    )
    plugin.get_testnet_instance = AsyncMock(return_value=client)
    plugin.validate_claim = AsyncMock()
    plugin.kv_set = AsyncMock()
    plugin.notify = AsyncMock()
    plugin._cfg = SimpleNamespace(get=lambda key: 10)
    message = SimpleNamespace(edit_text=AsyncMock())
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock(return_value=message)))
    await plugin.handle_claim(update, Wallet("1" * 64))
    if success:
        plugin.kv_set.assert_awaited_once()
        assert "Claimed" in message.edit_text.call_args.args[0]
    else:
        plugin.kv_set.assert_not_awaited()
        assert "not confirmed" in message.edit_text.call_args.args[0]


@pytest.mark.parametrize("kind", ["rain", "bless"])
@pytest.mark.parametrize("needs_approval", [True, False])
async def test_multisend_confirms_transfer_after_any_approval(kind: str, needs_approval: bool) -> None:
    from dataclasses import replace

    from plg.bless.bless import Bless
    from plg.rain.rain import Rain

    cls = Rain if kind == "rain" else Bless
    plugin = plugin_instance(cls)
    approval = replace(submission(), tx_hash="APPROVAL")
    transfer = replace(submission(), tx_hash="TRANSFER")
    client = SimpleNamespace(
        get_approved_amount=AsyncMock(return_value=0 if needs_approval else 100),
        approve=AsyncMock(return_value=approval),
        send_tx=AsyncMock(return_value=transfer),
        wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    plugin.get_resource = AsyncMock(return_value="SELECT users")
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(2, "recipient")]})
    plugin._cfg = SimpleNamespace(get=lambda key: {
        "user_limit": 10, "contract": "con_multisend", "function": "send",
    }.get(key))
    plugin._cfg_global = SimpleNamespace(get=lambda *keys: "http://127.0.0.1:8080")
    plugin.notify = AsyncMock()
    message = SimpleNamespace(edit_text=AsyncMock())
    message.edit_text.return_value = message
    update = SimpleNamespace(
        message=SimpleNamespace(from_user=SimpleNamespace(id=1), reply_text=AsyncMock(return_value=message)),
        effective_chat=SimpleNamespace(id=1),
    )
    context = SimpleNamespace(args=["10", "1h"], bot=SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(first_name="xian.org", last_name="")),
    ))
    await inspect.unwrap(cls.rain_callback)(plugin, update, context)
    hashes = [call.args[0] for call in client.wait_for_tx.await_args_list]
    assert hashes == (["APPROVAL", "TRANSFER"] if needs_approval else ["TRANSFER"])
    assert "TRANSFER" in message.edit_text.call_args.args[0]
    plugin.notify.assert_not_awaited()


async def test_smoke_propagates_connection_failure_without_hanging() -> None:
    from scripts.tx_smoke import wait_for_event_ready

    async def fail() -> None:
        raise ConnectionError("connection refused")

    task = asyncio.create_task(fail())
    with pytest.raises(ConnectionError, match="connection refused"):
        await asyncio.wait_for(wait_for_event_ready(task, asyncio.Event(), 30), 0.5)


async def test_smoke_subscription_rejection_does_not_signal_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from scripts import tx_smoke

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(
            send=AsyncMock(),
            recv=AsyncMock(return_value='{"id":0,"error":{"message":"subscription limit reached"}}'),
        )

    monkeypatch.setattr(tx_smoke.websockets, "connect", connect)
    ready = asyncio.Event()
    tx_hash: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(tx_smoke.wait_for_tx_event(
        "http://127.0.0.1:26657", tx_hash, ready, timeout_seconds=1,
    ))
    try:
        with pytest.raises(RuntimeError, match="subscription limit reached"):
            await tx_smoke.wait_for_event_ready(task, ready, 1)
        assert not ready.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_smoke_bounds_connection_wait() -> None:
    from scripts.tx_smoke import wait_for_event_ready

    task = asyncio.create_task(asyncio.Event().wait())
    try:
        with pytest.raises(TimeoutError, match="connecting transaction websocket"):
            await wait_for_event_ready(task, asyncio.Event(), 0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_trade_amount_survives_existing_sqlite_real_affinity() -> None:
    import sqlite3

    from transactions import decode_trade_amount, encode_trade_amount, parse_amount, split_amount

    exact = parse_amount("9007199254740993.12345678901234567890123456789")
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE trades(amount REAL)")
        conn.execute("INSERT INTO trades VALUES (?)", (encode_trade_amount(exact),))
        stored = conn.execute("SELECT amount FROM trades").fetchone()[0]
    assert decode_trade_amount(stored) == exact
    assert decode_trade_amount(1.25) == parse_amount("1.25")
    assert split_amount(parse_amount("1"), 6) == parse_amount("0.1666")


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_trade_callback_submits_deadline_and_formats_typed_receipt(side: str) -> None:
    import json
    from dataclasses import replace

    from xian_runtime_types.numeric_wire import decode_wire_numbers

    from plg.buy.buy import Buy
    from plg.sell.sell import Sell

    plugin = plugin_instance(Buy if side == "buy" else Sell)
    plugin._name = side
    plugin._cfg = json.loads((Path(__file__).parents[1] / "plg" / side / "cfg" / f"{side}.json").read_text())
    plugin._cfg_global = SimpleNamespace(get=lambda *args: "http://127.0.0.1:8080")
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(1, 7, "con_a", "A", "con_b", "B", b"2.5")]})
    plugin.get_wallet = AsyncMock()
    typed_result = decode_wire_numbers([{"__fixed__": "2.500000000000000000000000000001"}, 3])
    async def quote(contract: str, function: str, kwargs: dict) -> Any:
        return {"getAmountsOut": [2, 3], "getReserves": [10, 10, None],
                "getTradeFeeBps": 30, "getAmountIn": 3}[function]

    client = SimpleNamespace(
        call=AsyncMock(side_effect=quote),
        get_state=AsyncMock(return_value=1),
        send_tx=AsyncMock(return_value=submission()),
        get_approved_amount=AsyncMock(return_value=100),
        wait_for_tx=AsyncMock(return_value=replace(receipt(), execution={"status": 0, "result": typed_result})),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    message = SimpleNamespace(edit_text=AsyncMock())
    context = SimpleNamespace(bot=SimpleNamespace(answer_callback_query=AsyncMock()))
    update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=7),
                             callback_query=SimpleNamespace(data=f"{side}_1", id="1"))

    await plugin.confirm_callback(update, context)

    call = client.send_tx.call_args
    assert call.args == ("con_dex_helper", side)
    assert len(call.kwargs["kwargs"]["deadline"]["__time__"]) == 7
    assert "2.500000000000000000000000000001" in message.edit_text.call_args.args[0]


@pytest.mark.parametrize(("balance", "expected"), [
    # The SDK returns on-chain balances as ContractingDecimal and zero as int
    ("contracting", "XDT: 1234.5679"),
    (0, "XDT: 0.0000"),
])
def test_balance_formats_sdk_balance_values(balance: Any, expected: str) -> None:
    from xian_runtime_types.decimal import ContractingDecimal

    from plg.balance.balance import Balance

    value = ContractingDecimal("1234.567891234567891234567891234") if balance == "contracting" else balance
    assert Balance.format_balance(plugin_instance(Balance), "XDT", value, 4) == expected
