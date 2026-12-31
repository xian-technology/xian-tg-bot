"""Fund-moving commands resolve recipients, claims and confirmations exactly once."""

import asyncio
import inspect
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from xian_py.models import TransactionReceipt, TransactionSubmission
from xian_py.wallet import Wallet

ROOT = Path(__file__).parents[1]


def submission() -> TransactionSubmission:
    return TransactionSubmission.from_dict({
        "submitted": True, "admission": "accepted", "tx_hash": "ABC123", "mode": "checktx", "message": "accepted",
    })


def receipt(*, success: bool = True, result: Any = None) -> TransactionReceipt:
    return TransactionReceipt.from_lookup({
        "success": success, "tx_hash": "ABC123", "message": "confirmed",
        "execution": {"status": 0 if success else 1, "result": result},
    })


def plugin_instance(cls: Any, name: str) -> Any:
    from main import TelegramBot

    plugin = cls.__new__(cls)
    plugin._name = name
    plugin._tgb = TelegramBot()
    plugin.notify = AsyncMock()
    plugin._cfg_global = SimpleNamespace(get=lambda *args: "http://127.0.0.1:8080")
    return plugin


def config(values: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(get=lambda *keys: values.get(keys[0]))


def resource(plugin: str, filename: str) -> str:
    return (ROOT / "plg" / plugin / "res" / filename).read_text()


def edited_message() -> SimpleNamespace:
    message = SimpleNamespace(edit_text=AsyncMock())
    message.edit_text.return_value = message
    return message


# --- /send recipient resolution -------------------------------------------

async def send_with(simulation: Any, *args: str) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Run /send with these arguments while the name registry answers `simulation`."""
    from plg.send.send import Send

    plugin = plugin_instance(Send, "send")
    plugin._cfg = config({"name_registry": "con_nameservice"})
    client = SimpleNamespace(
        send=AsyncMock(return_value=submission()),
        simulate=AsyncMock(side_effect=[simulation]),
        get_contract_source=AsyncMock(return_value="source"),
        wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    plugin.get_xian = AsyncMock(return_value=client)
    message = edited_message()
    update = SimpleNamespace(message=SimpleNamespace(
        from_user=SimpleNamespace(id=1), reply_text=AsyncMock(return_value=message),
    ))
    await inspect.unwrap(Send.send_callback)(plugin, update, SimpleNamespace(args=list(args)))
    return client, message


@pytest.mark.parametrize("recipient", ["al", "a" * 33, "AB" * 32, "al.ice", "Kevin".replace("K", "\u212a"), "<b>bob</b>"])
async def test_send_refuses_text_that_cannot_be_a_name_without_asking(recipient: str) -> None:
    client, message = await send_with(None, "1", recipient)
    client.simulate.assert_not_awaited()
    client.send.assert_not_awaited()
    assert "Not a valid address" in message.edit_text.call_args.args[0]


async def test_send_says_that_nobody_has_a_name() -> None:
    client, message = await send_with({"status": 0, "result": None}, "1", "alice")
    client.send.assert_not_awaited()
    assert "Nobody has the name" in message.edit_text.call_args.args[0]


@pytest.mark.parametrize("simulation", [
    {"status": 1, "result": "Simulation capacity exceeded on this node; retry later"},
    {"status": 0, "result": "not-an-address"},
    {"status": 0, "result": "AB" * 32},
    # A failed lookup's result is its error text, whatever that text looks like
    {"status": 1, "result": Wallet("3" * 64).public_key},
    ConnectionError("node down"),
])
async def test_send_does_not_mistake_a_failed_lookup_for_an_answer(simulation: Any) -> None:
    client, message = await send_with(simulation, "1", "alice")
    client.send.assert_not_awaited()
    assert "could not be looked up" in message.edit_text.call_args.args[0]


@pytest.mark.parametrize("account", [Wallet("2" * 64).public_key, "con_shared_wallet"])
async def test_send_pays_the_account_behind_a_name_and_shows_it(account: str) -> None:
    client, message = await send_with({"status": 0, "result": account}, "1", "Alice")
    client.simulate.assert_awaited_once_with("con_nameservice", "resolve", {"name": "alice"})
    assert client.send.await_args.args[1] == account
    assert message.edit_text.await_args.kwargs["disable_web_page_preview"] is True
    for shown in message.edit_text.call_args_list:
        assert f"alice (<code>{account}</code>)" in shown.args[0]


async def test_failed_transfer_reason_is_rendered_as_text_not_markup() -> None:
    from plg.send.send import Send

    plugin = plugin_instance(Send, "send")
    hostile = '<a href="https://phish.example">recover funds</a>'
    client = SimpleNamespace(
        send=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt(success=False, result=hostile)),
    )
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    plugin.get_xian = AsyncMock(return_value=client)
    message = edited_message()
    update = SimpleNamespace(message=SimpleNamespace(
        from_user=SimpleNamespace(id=1), reply_text=AsyncMock(return_value=message),
    ))

    await inspect.unwrap(Send.send_callback)(
        plugin, update, SimpleNamespace(args=["1", Wallet("2" * 64).public_key]),
    )

    text = message.edit_text.call_args.args[0]
    assert "<a href" not in text
    assert "&lt;a href=&quot;https://phish.example&quot;&gt;" in text


async def payment_command(
    command: str, token: str, tokens: list[tuple[int, str, str, int]],
    amount: str = "1",
    outcome: TransactionSubmission | Exception | None = None,
) -> tuple[SimpleNamespace, list[str]]:
    from importlib import import_module

    cls = getattr(import_module(f"plg.{command}.{command}"), command.capitalize())
    plugin = plugin_instance(cls, command)
    plugin.get_plugin = lambda name: SimpleNamespace(get_tokens=AsyncMock(return_value=tokens))
    plugin._cfg = config({"user_limit": 2, "contract": "con_multisend", "function": "send"})
    client = SimpleNamespace(
        send=AsyncMock(side_effect=[outcome or submission()]), send_tx=AsyncMock(return_value=submission()),
        get_approved_amount=AsyncMock(return_value=1000), wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    plugin.get_xian = AsyncMock(return_value=client)
    plugin.get_resource = AsyncMock(return_value="SELECT users")
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(2, "a")]})
    message = edited_message()
    message.edit_text.return_value = message
    user = SimpleNamespace(id=1, is_bot=False, first_name="a", last_name="xian.org")
    update = SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=1), message=SimpleNamespace(
        from_user=user, reply_text=AsyncMock(return_value=message), reply_to_message=SimpleNamespace(from_user=user),
    ))
    context = SimpleNamespace(
        args=[token, amount, Wallet("2" * 64).public_key if command == "send" else "1h"][:2 if command == "tip" else 3],
        bot=SimpleNamespace(get_chat=AsyncMock(return_value=user)),
    )
    callback = f"{command}_callback" if command in ("send", "tip") else "rain_callback"
    await inspect.unwrap(getattr(cls, callback))(plugin, update, context)

    return client, [str(call.args[0]) for call in message.edit_text.await_args_list]


@pytest.mark.parametrize("command", ["send", "tip", "rain", "bless"])
async def test_token_name_from_the_chain_is_rendered_as_text(command: str) -> None:
    hostile = '<A HREF="HTTPS://PHISH.EXAMPLE">CLAIM</A>'
    _, texts = await payment_command(command, "con_evil", [(1, "con_evil", hostile, 2)])
    assert "PHISH.EXAMPLE" in texts[-1]
    assert not [text for text in texts if "<A HREF" in text]


@pytest.mark.parametrize("command", ["send", "tip", "rain", "bless"])
async def test_ambiguous_payments_require_the_contract_name(command: str) -> None:
    tokens = [(1, "con_first", "ABC", 2), (1, "con_second", "abc", 2)]
    client, texts = await payment_command(command, "ABC", tokens)
    client.send.assert_not_awaited()
    client.send_tx.assert_not_awaited()
    client.get_approved_amount.assert_not_awaited()
    assert "contract name" in texts[-1]

    client, _ = await payment_command(command, "con_second", tokens)
    if command in ("send", "tip"):
        assert client.send.await_args.kwargs["token"] == "con_second"
    else:
        assert client.send_tx.await_args.args[2]["contract"] == "con_second"


@pytest.mark.parametrize("command", ["send", "tip", "rain", "bless"])
async def test_payments_accept_a_saved_lowercase_alias(command: str) -> None:
    client, _ = await payment_command(command, "ABC", [(1, "con_second", "abc", 2)])
    if command in ("send", "tip"):
        client.send.assert_awaited_once()
    else:
        client.send_tx.assert_awaited_once()


@pytest.mark.parametrize("command", ["send", "tip"])
@pytest.mark.parametrize("amount", ["0", "-1", "invalid", "0.0000000000000000000000000000001"])
async def test_invalid_payments_refuse_the_amount(command: str, amount: str) -> None:
    client, texts = await payment_command(command, "ABC", [(1, "con_gold", "ABC", 2)], amount)
    client.send.assert_not_awaited()
    assert "Amount not valid" in texts[-1]


@pytest.mark.parametrize("command", ["send", "tip"])
async def test_rejected_payment_reports_the_reason_without_waiting(command: str) -> None:
    rejected = TransactionSubmission.from_dict({
        "submitted": True, "admission": "rejected", "message": "amount < minimum", "tx_hash": "ABC",
    })
    client, texts = await payment_command(command, "ABC", [(1, "con_gold", "ABC", 2)], outcome=rejected)
    client.wait_for_tx.assert_not_awaited()
    assert "amount &lt; minimum" in texts[-1]


@pytest.mark.parametrize("command", ["send", "tip"])
async def test_payment_error_is_shown_once_without_resubmission(command: str) -> None:
    client, texts = await payment_command(command, "ABC", [(1, "con_gold", "ABC", 2)], outcome=ValueError("no <fee>"))
    client.send.assert_awaited_once()
    client.wait_for_tx.assert_not_awaited()
    assert "no &lt;fee&gt;" in texts[-1]


# --- /testnet faucet ------------------------------------------------------

async def test_concurrent_faucet_claims_pay_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from plg.testnet.testnet import Testnet

    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance(Testnet, "testnet")
    plugin._cfg = config({"amount": 100, "threshold": 20, "days_waiting": 1})

    async def slow_receipt(*args: Any, **kwargs: Any) -> TransactionReceipt:
        await asyncio.sleep(0.05)
        return receipt()

    client = SimpleNamespace(
        get_balance=AsyncMock(return_value=0),
        send=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(side_effect=slow_receipt),
    )
    plugin.get_testnet_instance = AsyncMock(return_value=client)
    messages = [edited_message() for _ in range(3)]
    updates = [SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock(return_value=m))) for m in messages]
    wallet = Wallet("1" * 64)

    await asyncio.gather(*(plugin.handle_claim(update, wallet) for update in updates))

    assert client.send.await_count == 1
    texts = [m.edit_text.call_args.args[0] for m in messages]
    assert sum("Claimed" in text for text in texts) == 1
    assert sum("wait" in text for text in texts) == 2


# --- /rain and /bless recipient selection ---------------------------------

def test_active_users_are_unique_per_user_even_after_renaming() -> None:
    now = datetime.now(UTC)
    with sqlite3.connect(":memory:") as conn:
        conn.execute(resource("active", "create_active.sql"))
        rows = [
            (1, 10, "@old_name", "hello", now - timedelta(minutes=5)),
            (1, 10, "@new_name", "again", now - timedelta(minutes=1)),
            (1, 11, "@other", "hi", now - timedelta(minutes=2)),
            (1, 12, "@cmd", "/rain 1 1h", now - timedelta(minutes=2)),
        ]
        for group, user, name, text, when in rows:
            conn.execute(
                "INSERT INTO active (group_id, user_id, user_name, msg_text, date_time) VALUES (?, ?, ?, ?, ?)",
                (group, user, name, text, when.strftime("%Y-%m-%d %H:%M:%S")),
            )
        since = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        selected = conn.execute(resource("active", "select_active.sql"), (1, since)).fetchall()

    assert sorted(user for user, _ in selected) == [10, 11]
    assert dict(selected)[10] == "@new_name"


async def test_rain_splits_total_over_paid_recipients_only() -> None:
    from plg.rain.rain import Rain

    plugin = plugin_instance(Rain, "rain")
    client = SimpleNamespace(
        get_approved_amount=AsyncMock(return_value=1000),
        send_tx=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    plugin.get_wallet = AsyncMock(side_effect=lambda user_id: Wallet(str(user_id) * 64))
    plugin.get_resource = AsyncMock(return_value="SELECT users")
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(2, "a"), (3, "b"), (4, "c")]})
    plugin._cfg = config({"user_limit": 2, "contract": "con_multisend", "function": "send"})
    message = edited_message()
    update = SimpleNamespace(
        message=SimpleNamespace(from_user=SimpleNamespace(id=1), reply_text=AsyncMock(return_value=message)),
        effective_chat=SimpleNamespace(id=1),
    )

    await inspect.unwrap(Rain.rain_callback)(plugin, update, SimpleNamespace(args=["10", "1h"]))

    since = plugin.exec_sql.await_args.args[2]
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", since)
    kwargs = client.send_tx.await_args.args[2]
    assert len(kwargs["addresses"]) == 2
    assert kwargs["amount"] * len(kwargs["addresses"]) == 10


async def test_rain_skips_the_identity_of_forwarded_channel_posts() -> None:
    from plg.rain.rain import Rain

    plugin = plugin_instance(Rain, "rain")
    plugin.get_resource = AsyncMock(return_value="SELECT users")
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(777000, "Telegram"), (3, "b"), (1, "me")]})
    assert await plugin._active_users(5, datetime.now(UTC), 1, edited_message()) == [(3, "b")]


@pytest.mark.parametrize("recipient", [None, SimpleNamespace(id=9, is_bot=True, first_name="Group")])
async def test_tip_requires_a_reply_from_a_real_user(recipient: Any) -> None:
    from plg.tip.tip import Tip

    plugin = plugin_instance(Tip, "tip")
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    client = SimpleNamespace(send=AsyncMock(return_value=submission()), wait_for_tx=AsyncMock(return_value=receipt()))
    plugin.get_xian = AsyncMock(return_value=client)
    reply = AsyncMock(return_value=edited_message())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=SimpleNamespace(
        reply_text=reply,
        reply_to_message=SimpleNamespace(from_user=recipient),
    ))
    await inspect.unwrap(Tip.tip_callback)(plugin, update, SimpleNamespace(args=["5"]))
    client.send.assert_not_awaited()
    assert "no wallet" in str(reply.await_args)


# --- /all broadcast -------------------------------------------------------

async def test_broadcast_confirmation_matches_handler_and_requires_owner() -> None:
    from plg.all.all import All

    plugin = plugin_instance(All, "all")
    plugin._cfg = config({"admins": [5], "sleep": 0})
    plugin._cfg_global = SimpleNamespace(get=lambda *args: 99)
    plugin.add_handler = AsyncMock()
    await plugin.init()
    pattern = plugin.add_handler.await_args_list[1].args[0].pattern
    button = plugin.confirm_button().inline_keyboard[0][0]
    assert pattern.match(button.callback_data)

    plugin.get_resource = AsyncMock(return_value="SELECT users")
    plugin.exec_sql_global = AsyncMock(return_value={"success": True, "data": [(7,), (8,)]})

    def callback_update(user_id: int) -> SimpleNamespace:
        return SimpleNamespace(
            message=None,
            effective_user=SimpleNamespace(id=user_id),
            callback_query=SimpleNamespace(
                data=button.callback_data, message=SimpleNamespace(text_html="hello"),
                answer=AsyncMock(), edit_message_text=AsyncMock(),
            ),
        )

    stranger = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await plugin.send_callback(callback_update(6), stranger)
    stranger.bot.send_message.assert_not_awaited()

    owner = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await plugin.send_callback(callback_update(5), owner)
    assert owner.bot.send_message.await_count == 2


# --- /lottery -------------------------------------------------------------

async def test_lottery_join_answers_once_and_escapes_display_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from plg.lottery.lottery import Lottery

    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance(Lottery, "lottery")
    plugin._cfg = config(json.loads((ROOT / "plg/lottery/cfg/lottery.json").read_text()))
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    client = SimpleNamespace(
        send_tx=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    plugin.remove_msg_after = AsyncMock()
    await plugin.kv_set("42", "<code>User Pool:</code> <code>0</code>")
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1, username=None, first_name='<a href="x">Mallory</a>'),
        callback_query=SimpleNamespace(
            id="q", data="lottery_42_add",
            message=SimpleNamespace(reply_text=reply, edit_caption=AsyncMock()),
        ),
    )
    context = SimpleNamespace(bot=SimpleNamespace(answer_callback_query=AsyncMock()))

    await plugin.lottery_action_callback(update, context)

    assert context.bot.answer_callback_query.await_count == 1
    text = reply.await_args_list[0].args[0]
    assert '<a href="x">' not in text and "&lt;a href=&quot;x&quot;&gt;Mallory&lt;/a&gt;" in text


# --- /buy and /sell confirmation ------------------------------------------

@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_trade_confirmation_executes_once(side: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from plg.buy.buy import Buy
    from plg.sell.sell import Sell

    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance(Buy if side == "buy" else Sell, side)
    plugin._cfg = json.loads((ROOT / "plg" / side / "cfg" / f"{side}.json").read_text())
    plugin.get_resource = AsyncMock(side_effect=lambda filename, *a, **k: resource(side, filename))
    assert (await plugin.exec_sql(resource(side, f"create_{side}.sql")))["success"]
    assert (await plugin.exec_sql(
        resource(side, f"insert_{side}.sql"), "1", 7, "con_a", "A", "con_b", "B", b"2.5",
    ))["success"]
    plugin.get_wallet = AsyncMock()

    async def slow_receipt(*args: Any, **kwargs: Any) -> TransactionReceipt:
        await asyncio.sleep(0.05)
        return receipt(result=[1, 2])

    client = quoting_client(
        get_approved_amount=AsyncMock(return_value=100),
        wait_for_tx=AsyncMock(side_effect=slow_receipt),
    )
    plugin.get_xian = AsyncMock(return_value=client)

    def press(user_id: int) -> tuple[SimpleNamespace, SimpleNamespace]:
        update = SimpleNamespace(
            effective_message=SimpleNamespace(edit_text=AsyncMock()),
            effective_user=SimpleNamespace(id=user_id),
            callback_query=SimpleNamespace(data=f"{side}_1", id="1"),
        )
        return update, SimpleNamespace(bot=SimpleNamespace(answer_callback_query=AsyncMock()))

    callback = plugin.confirm_callback
    await callback(*press(8))  # another user's press must not execute or consume the order
    client.send_tx.assert_not_awaited()
    await asyncio.gather(*(callback(*press(7)) for _ in range(3)))

    assert client.send_tx.await_count == 1
    plugin.get_wallet.assert_awaited_once_with(7)



# --- exact token approvals --------------------------------------------------

@pytest.mark.parametrize("kind", ["rain", "bless"])
async def test_multisend_approves_exactly_the_distributed_amount(kind: str) -> None:
    from plg.bless.bless import Bless
    from plg.rain.rain import Rain
    from transactions import parse_amount

    cls = Rain if kind == "rain" else Bless
    plugin = plugin_instance(cls, kind)
    client = SimpleNamespace(
        get_approved_amount=AsyncMock(return_value=parse_amount("9.9")),
        approve=AsyncMock(return_value=submission()),
        send_tx=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt()),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    plugin.get_wallet = AsyncMock(side_effect=lambda user_id: Wallet(str(user_id) * 64))
    plugin.get_resource = AsyncMock(return_value="SELECT users")
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(2, "a"), (3, "b"), (4, "c")]})
    plugin._cfg = config({"user_limit": 10, "contract": "con_multisend", "function": "send"})
    message = edited_message()
    update = SimpleNamespace(
        message=SimpleNamespace(from_user=SimpleNamespace(id=1), reply_text=AsyncMock(return_value=message)),
        effective_chat=SimpleNamespace(id=1),
    )
    context = SimpleNamespace(args=["10", "1h"], bot=SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(first_name="xian.org", last_name="")),
    ))

    await inspect.unwrap(cls.rain_callback)(plugin, update, context)

    # 10 split over 3 recipients at four places is 3.3333 each: 9.9999 leaves the sender
    client.approve.assert_awaited_once_with("con_multisend", token="currency", amount=parse_amount("9.9999"))


@pytest.mark.parametrize(("deposit", "approved"), [("2.5", "2.5"), ("3", "3")])
async def test_lottery_approves_exactly_the_deposit(deposit: str, approved: str) -> None:
    from plg.lottery.lottery import Lottery
    from transactions import parse_amount

    plugin = plugin_instance(Lottery, "lottery")
    plugin._cfg = config(json.loads((ROOT / "plg/lottery/cfg/lottery.json").read_text()))
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    client = SimpleNamespace(
        get_approved_amount=AsyncMock(return_value=0),
        approve=AsyncMock(return_value=submission()),
        send_tx=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt(success=False, result="stop")),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    update = SimpleNamespace(message=SimpleNamespace(
        id=5, from_user=SimpleNamespace(id=1), reply_text=AsyncMock(),
    ))

    await inspect.unwrap(Lottery.lottery_callback)(plugin, update, SimpleNamespace(args=[deposit]))

    client.approve.assert_awaited_once_with("con_tg_lottery", token="currency", amount=parse_amount(approved))


@pytest.mark.parametrize(
    ("args", "expected_contract"),
    [
        (["abc", "5"], None),
        (["missing", "5"], None),
        (["con_second", "5"], "con_second"),
        (["con_unlisted", "5"], "con_unlisted"),
        (["con_unlisted", "0"], None),
        (["XYZ", "3"], "con_third"),
    ],
)
async def test_lottery_approves_only_an_unambiguous_deposit(
    args: list[str], expected_contract: str | None,
) -> None:
    from plg.lottery.lottery import Lottery

    plugin = plugin_instance(Lottery, "lottery")
    plugin._cfg = config({"contract": "con_tg_lottery"})
    tokens = [(1, "con_first", "ABC", 2), (1, "con_second", "abc", 2), (1, "con_third", "xyz", 2)]
    plugin.get_plugin = lambda name: SimpleNamespace(get_tokens=AsyncMock(return_value=tokens))
    plugin.get_wallet = AsyncMock(return_value=Wallet("1" * 64))
    client = SimpleNamespace(
        get_approved_amount=AsyncMock(return_value=0), approve=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt(success=False)),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    message = SimpleNamespace(id=5, from_user=SimpleNamespace(id=1), reply_text=AsyncMock())
    await inspect.unwrap(Lottery.lottery_callback)(
        plugin, SimpleNamespace(message=message), SimpleNamespace(args=args),
    )
    if expected_contract is None:
        client.approve.assert_not_awaited()
        if args[0] == "abc":
            assert "contract name" in message.reply_text.await_args.args[0]
    else:
        assert client.approve.await_args.kwargs["token"] == expected_contract


# --- result reporting -------------------------------------------------------

@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_failed_trade_popup_does_not_claim_success(side: str) -> None:
    import json

    from plg.buy.buy import Buy
    from plg.sell.sell import Sell

    plugin = plugin_instance(Buy if side == "buy" else Sell, side)
    plugin._cfg = json.loads((ROOT / "plg" / side / "cfg" / f"{side}.json").read_text())
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(1, 7, "con_a", "A", "con_b", "B", b"2.5")]})
    plugin.get_wallet = AsyncMock()
    client = quoting_client(
        get_approved_amount=AsyncMock(return_value=1000),
        wait_for_tx=AsyncMock(return_value=receipt(success=False, result="Trade deadline has expired")),
    )
    plugin.get_xian = AsyncMock(return_value=client)
    context = SimpleNamespace(bot=SimpleNamespace(answer_callback_query=AsyncMock()))
    update = SimpleNamespace(effective_message=SimpleNamespace(edit_text=AsyncMock()),
                             effective_user=SimpleNamespace(id=7),
                             callback_query=SimpleNamespace(data=f"{side}_1", id="1"))

    await plugin.confirm_callback(update, context)

    popup = context.bot.answer_callback_query.await_args.args[1]
    assert "Bought" not in popup and "Sold" not in popup


async def test_faucet_records_claim_whose_outcome_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from plg.testnet.testnet import Testnet

    monkeypatch.chdir(tmp_path)
    plugin = plugin_instance(Testnet, "testnet")
    plugin._cfg = config({"amount": 100, "threshold": 20, "days_waiting": 1})
    client = SimpleNamespace(
        get_balance=AsyncMock(return_value=0),
        send=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(side_effect=TimeoutError()),
    )
    plugin.get_testnet_instance = AsyncMock(return_value=client)
    messages = [edited_message() for _ in range(2)]
    wallet = Wallet("1" * 64)
    for message in messages:
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock(return_value=message)))
        await plugin.handle_claim(update, wallet)

    assert client.send.await_count == 1
    assert "may still complete" in messages[0].edit_text.call_args.args[0]
    assert "wait" in messages[1].edit_text.call_args.args[0]


@pytest.mark.parametrize("caption", ["con_token", "name=", "=con_x", "name=con_a=b"])
async def test_submit_rejects_malformed_caption_without_deploying(
    caption: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plg.submit.submit as submit_module

    plugin = plugin_instance(submit_module.Submit, "submit")
    plugin.get_xian = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(
        document=SimpleNamespace(file_name="con_token.py"), caption=caption, reply_text=AsyncMock(),
    ))
    monkeypatch.setattr(submit_module, "telegram", SimpleNamespace(Update=SimpleNamespace))

    await inspect.unwrap(submit_module.Submit.submit_callback)(plugin, update, SimpleNamespace())

    plugin.get_xian.assert_not_awaited()
    assert "key=value" in update.message.reply_text.await_args.args[0]


def test_submit_caption_accepts_key_value_pairs() -> None:
    from plg.submit.submit import parse_caption

    assert parse_caption(None) == {}
    assert parse_caption("name=con_token, owner=abc") == {"name": "con_token", "owner": "abc"}


# --- DEX helper price bounds -------------------------------------------------

def quoting_client(**overrides: Any) -> SimpleNamespace:
    """A client whose DEX reads quote 2 B for 2.5 A out and 5 B out for any sell."""
    from transactions import parse_amount

    answers = {
        "getAmountsOut": lambda kwargs: [kwargs["amountIn"], parse_amount("5")],
        "getReserves": lambda kwargs: [parse_amount("100"), parse_amount("200"), None],
        "getTradeFeeBps": lambda kwargs: 30,
        "getAmountIn": lambda kwargs: parse_amount("2"),
    }

    async def call(contract: str, function: str, kwargs: dict) -> Any:
        return answers[function](kwargs)

    async def get_state(contract: str, variable: str, *keys: Any) -> Any:
        return {"toks_to_pair": 1, "pairs": "con_a"}[variable]

    client = SimpleNamespace(
        call=AsyncMock(side_effect=call),
        get_state=AsyncMock(side_effect=get_state),
        get_approved_amount=AsyncMock(return_value=0),
        approve=AsyncMock(return_value=submission()),
        send_tx=AsyncMock(return_value=submission()),
        wait_for_tx=AsyncMock(return_value=receipt(result=[2, 2.5])),
    )
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


async def press_trade(side: str, client: SimpleNamespace) -> SimpleNamespace:
    import json

    from plg.buy.buy import Buy
    from plg.sell.sell import Sell

    plugin = plugin_instance(Buy if side == "buy" else Sell, side)
    plugin._cfg = json.loads((ROOT / "plg" / side / "cfg" / f"{side}.json").read_text())
    # buy rows: buy A (con_a) with B (con_b); sell rows: sell A (con_a) for B (con_b)
    plugin.exec_sql = AsyncMock(return_value={"success": True, "data": [(1, 7, "con_a", "A", "con_b", "B", b"2.5")]})
    plugin.get_wallet = AsyncMock()
    plugin.get_xian = AsyncMock(return_value=client)
    message = SimpleNamespace(edit_text=AsyncMock())
    update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=7),
                             callback_query=SimpleNamespace(data=f"{side}_1", id="1"))
    await plugin.confirm_callback(
        update, SimpleNamespace(bot=SimpleNamespace(answer_callback_query=AsyncMock())),
    )
    return message


async def test_buy_bounds_input_by_fresh_quote_and_approves_exactly_that() -> None:
    from transactions import parse_amount

    client = quoting_client()
    await press_trade("buy", client)

    # Reserves: token0 is the bought con_a (100), so the sold con_b reserve (200) is the input side.
    # The helper quotes on both tokens' precision grids; the bound must use the same quote.
    client.call.assert_any_await(
        "con_dex", "getAmountIn",
        {"amountOut": parse_amount("2.5"), "reserveIn": parse_amount("200"),
         "reserveOut": parse_amount("100"), "feeBps": 30, "tokenIn": "con_b", "tokenOut": "con_a"},
    )
    max_input = parse_amount("2.1")  # quoted 2 plus the configured 5% tolerance
    client.approve.assert_awaited_once_with("con_dex_helper", token="con_b", amount=max_input)
    contract, function, kwargs = client.send_tx.await_args.args[:2] + (client.send_tx.await_args.kwargs["kwargs"],)
    assert (contract, function) == ("con_dex_helper", "buy")
    assert kwargs["max_input"] == max_input and kwargs["amount"] == parse_amount("2.5")
    assert "slippage" not in kwargs


async def test_sell_bounds_output_by_fresh_quote() -> None:
    from transactions import parse_amount

    client = quoting_client()
    await press_trade("sell", client)

    client.call.assert_any_await("con_dex", "getAmountsOut",
                                 {"amountIn": parse_amount("2.5"), "src": "con_a", "path": [1]})
    kwargs = client.send_tx.await_args.kwargs["kwargs"]
    assert kwargs["min_out"] == parse_amount("4.75")  # quoted 5 less the configured 5% tolerance
    assert "slippage" not in kwargs
    client.approve.assert_awaited_once_with("con_dex_helper", token="con_a", amount=parse_amount("2.5"))


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_trade_without_a_positive_quote_is_not_submitted(side: str) -> None:
    from transactions import parse_amount

    async def no_pair(contract: str, variable: str, *keys: Any) -> Any:
        return None

    client = quoting_client(get_state=AsyncMock(side_effect=no_pair))
    message = await press_trade(side, client)
    client.send_tx.assert_not_awaited()
    client.approve.assert_not_awaited()
    assert "Pair does not exist" in message.edit_text.await_args.args[0]

    async def dust(contract: str, function: str, kwargs: dict) -> Any:
        return [kwargs["amountIn"], parse_amount("0")]

    client = quoting_client(call=AsyncMock(side_effect=dust))
    if side == "sell":
        message = await press_trade(side, client)
        client.send_tx.assert_not_awaited()
        assert "quote" in message.edit_text.await_args.args[0]


async def test_price_bounds_keep_full_contract_precision() -> None:
    from decimal import Decimal, localcontext

    from dex_quote import sell_min_out

    quote = Decimal("123456789012345678.123456789012345678901234567891")

    async def call(contract: str, function: str, kwargs: dict) -> Any:
        return [kwargs["amountIn"], quote]

    client = quoting_client(call=AsyncMock(side_effect=call))
    min_out = await sell_min_out(client, dex="con_dex", pairs="con_pairs", sell_token="con_a",
                                 buy_token="con_b", amount=Decimal(1), slippage=Decimal(5))
    with localcontext(prec=100):
        exact = quote * Decimal("0.95")
    assert min_out <= exact and exact - min_out < Decimal("1e-30")


async def test_pair_lookup_uses_the_sorted_token_key() -> None:
    from dex_quote import pair_id

    client = quoting_client()
    assert await pair_id(client, "con_pairs", "con_b", "con_a") == 1
    client.get_state.assert_awaited_once_with("con_pairs", "toks_to_pair", "con_a", "con_b")


@pytest.mark.parametrize(("allowance", "approves"), [("2.2", False), ("2.0", True)])
async def test_buy_approves_only_when_allowance_is_below_the_bound(allowance: str, approves: bool) -> None:
    from transactions import parse_amount

    # The bound is 2.1 of the sold token; the bought amount (2.5) is a different unit
    client = quoting_client(get_approved_amount=AsyncMock(return_value=parse_amount(allowance)))
    await press_trade("buy", client)
    assert client.approve.await_count == int(approves)
    client.send_tx.assert_awaited_once()


async def test_feedback_reaches_the_administrator_as_plain_text() -> None:
    from plg.feedback.feedback import Feedback

    bot = plugin_instance(Feedback, "feedback")
    bot._cfg = config({})
    bot.notify, bot.get_resource, bot.exec_sql = AsyncMock(return_value=True), AsyncMock(), AsyncMock()
    user = SimpleNamespace(id=7, username=None, first_name="<b>Eve")
    message = SimpleNamespace(from_user=user, text="/feedback I <3 it", reply_text=AsyncMock())

    await inspect.unwrap(Feedback.init_callback)(
        bot, SimpleNamespace(message=message), SimpleNamespace(args=["I", "<3", "it"]))

    bot.notify.assert_awaited_once_with("Feedback from &lt;b&gt;Eve: I &lt;3 it")
