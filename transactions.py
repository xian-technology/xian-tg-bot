"""Confirm transaction outcomes for bot commands."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import aiohttp
from xian_py import XianAsync
from xian_py.exception import TransportError, XianException
from xian_py.models import TransactionSubmission
from xian_runtime_types.decimal import canonical_fixed
from xian_runtime_types.numeric_wire import decode_wire_numbers


def event_subscription(event: str = "Tx") -> dict[str, Any]:
    """Build the node subscription shared by the transaction listeners."""
    return {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "id": 0,
        "params": {"query": f"xian.event='{event}'"},
    }


def parse_amount(text: str | int) -> Decimal:
    return Decimal(canonical_fixed(text))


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
        return None, (
            f"Unable to confirm transaction {submission.tx_hash}: {str(exc) or type(exc).__name__}. "
            "It may still complete; check the explorer before retrying."
        )
    result = (receipt.execution or {}).get("result", receipt.message)
    return receipt.success, " " if result is None or result == "None" else result
