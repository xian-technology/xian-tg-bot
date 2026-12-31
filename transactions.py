"""Confirm transaction outcomes for bot commands."""

import html
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Any

import aiohttp
from xian_py import XianAsync
from xian_py.exception import TransportError, XianException
from xian_py.models import TransactionSubmission
from xian_runtime_types.decimal import MAX_LOWER_PRECISION, canonical_fixed
from xian_runtime_types.numeric_wire import decode_wire_numbers

import constants as con
from logging_setup import error_context, transaction_context

if TYPE_CHECKING:
    from telegram import Message

    from plugin import TGBFPlugin


def is_payment_contract(name: str) -> bool:
    return name == "currency" or name.startswith("con_")


def payment_token(tokens: Sequence[Sequence[Any]], name: str) -> tuple[str, str] | str:
    """Resolve one listed token or tell the user how to choose it unambiguously."""
    contract = name.lower()
    if is_payment_contract(contract):
        matches = [token for token in tokens if token[1] == contract]
    else:
        symbol = name.upper()
        matches = [token for token in tokens if token[2].upper() == symbol]
    if not matches:
        return (
            f"{con.ERROR} Unknown contract. Make sure you added this token to "
            "your token list first with <code>/tokens add contract_name</code>"
        )
    if len(matches) > 1:
        return f"{con.ERROR} Several tokens use this ticker. Use the contract name from /tokens list."
    return matches[0][1], matches[0][2]


def event_subscription() -> dict[str, Any]:
    """Build the subscription to every transaction of the node."""
    return {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "id": 0,
        "params": {"query": "xian.event='Tx'"},
    }


def parse_amount(text: str | int) -> Decimal:
    return Decimal(canonical_fixed(text))


def display_decimals(value: str | int) -> int | None:
    """Only request decimal places that a Xian balance can actually have."""
    try:
        places = int(value)
    except (TypeError, ValueError):
        return None
    return places if 0 <= places <= MAX_LOWER_PRECISION else None


def transfer_details(
    args: Sequence[str], tokens: Sequence[Sequence[Any]],
) -> tuple[str, str, Decimal] | str:
    """Parse [token] amount for a send or tip, or return the refusal message."""
    token = payment_token(tokens, args[0]) if len(args) == 2 else ("currency", "XIAN")
    if isinstance(token, str):
        return token
    try:
        amount = parse_amount(args[-1])
    except (ValueError, TypeError, ArithmeticError):
        amount = None
    if amount is None or amount <= 0:
        return f"{con.ERROR} Amount not valid"
    return token[0], token[1], amount


def encode_trade_amount(amount: Decimal) -> bytes:
    """Bind decimal text as bytes to preserve it in existing SQLite REAL columns."""
    return canonical_fixed(amount).encode("ascii")


def decode_trade_amount(stored: bytes | str | float | int) -> Decimal:
    text = stored.decode("ascii") if isinstance(stored, bytes) else str(stored)
    return parse_amount(text)


def trade_amount(value: Any) -> Decimal:
    """Read an SDK receipt value or a numeric field from an indexed trade."""
    if isinstance(value, dict):
        value = decode_wire_numbers(value)
    elif isinstance(value, float):
        # Historical index rows may contain an untagged fractional number.
        value = str(value)
    return Decimal(canonical_fixed(value))


def trade_deadline() -> dict[str, list[int]]:
    expires = datetime.now(UTC) + timedelta(minutes=5)
    return {"__time__": [*expires.timetuple()[:6], expires.microsecond]}


def split_amount(total: Decimal, recipients: int) -> Decimal:
    # Round down to the bot's four-place payout precision without overspending.
    units = Fraction(total) * 10_000 // recipients
    whole, fraction = divmod(units, 10_000)
    return Decimal(f"{whole}.{fraction:04d}")


def error_text(error: Exception) -> str:
    """What a chat may read about a failure: connection errors carry the operator's node address."""
    cause = getattr(error, "ex", None) or error
    if isinstance(error, TransportError) or isinstance(cause, (aiohttp.ClientError, TimeoutError)):
        return "The node did not answer. Try again later."
    return str(error)


def can_confirm_submission(submission: TransactionSubmission) -> bool:
    if submission.finalized:
        return bool(submission.tx_hash)
    return submission.submitted and submission.admission != "rejected" and bool(submission.tx_hash)


async def confirm_submission(
    client: XianAsync,
    submission: TransactionSubmission,
    *,
    timeout: float = 30,
) -> tuple[bool | None, Any]:
    """Resolve finality by hash, including transactions finalized before this call.

    Returns ``True`` or ``False`` for a known outcome and ``None`` when a
    submitted transaction may still execute. Confirmation never resubmits.
    """
    if not can_confirm_submission(submission):
        return False, submission.message or "Transaction was not submitted"
    assert submission.tx_hash is not None
    try:
        receipt = submission.receipt if submission.finalized else None
        if receipt is None:
            receipt = await client.wait_for_tx(submission.tx_hash, timeout_seconds=timeout)
    except (TimeoutError, XianException) as exc:
        # A receipt timeout can include the last HTTP error, including the operator's RPC URL.
        return None, (
            f"Unable to confirm transaction {submission.tx_hash}: {type(exc).__name__}. "
            "It may still complete; check the explorer before retrying."
        )
    result = (receipt.execution or {}).get("result", receipt.message)
    return receipt.success, " " if result is None or result == "None" else result


async def send_transfer(
    plugin: TGBFPlugin, client: XianAsync, message: Message, *,
    to: str, amount: Decimal, contract: str, success_text: str,
) -> None:
    """Send once and show the payment only after a successful receipt."""
    try:
        sent = await client.send(amount, to, token=contract)
        plugin.log.bind(**transaction_context(sent)).debug("Transaction response received")
    except Exception as exc:
        plugin.log.bind(**error_context(exc), handler=f"{plugin.name}_callback").error("Transfer failed")
        await plugin.notify(exc)
        await message.edit_text(f"{con.ERROR} {html.escape(error_text(exc))}")
        return
    if not can_confirm_submission(sent):
        await message.edit_text(f"{con.STOP} {html.escape(str(sent.message))}")
        return

    async def report(success: bool | None, result: Any) -> None:
        if not success:
            await message.edit_text(f"{con.STOP} {html.escape(str(result))}")
            return
        explorer = plugin.cfg_global.get("xian", "explorer")
        link = f'<a href="{explorer}/tx/{sent.tx_hash}">View Transaction</a>'
        await message.edit_text(f"{con.MONEY} {success_text}\n{link}", disable_web_page_preview=True)

    await plugin.confirm_tx(client, sent, report)
