"""Open a user's account on a strict network and let the operator pay for it, once.

Three facts keep the money safe:

- An address whose account is not open cannot send anything. What it receives stays there until
  the registration takes its fee out, and only the bot has the keys for that.
- The operator's payment is signed and stored before it is sent. Sending the same bytes again
  cannot pay twice, and its nonce tells whether it can still run.
- The table `payments` refuses a second payment for a user while one may count.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil
from typing import Any, Protocol

from xian_py import XianAsync
from xian_py import transaction as tr
from xian_py.chi import chi_to_supply
from xian_py.exception import TransportError, TxNotFoundError, TxTimeoutError
from xian_runtime_types.decimal import ContractingDecimal

import constants as con
from account_keys import UPGRADE as OLD_ADDRESS
from account_keys import AccountError, is_registered, sign_registration
from custody import require_synced
from transactions import parse_amount, trade_amount

WAIT_SECONDS = 30.0
POLL_SECONDS = 0.5
DAY = 86_400
WELCOME = f"{con.WAIT} One moment, the bot opens your account first. This happens only once."
UPGRADE = (
    f"{con.WAIT} One moment, the bot upgrades your old address first. "
    "This happens only once and costs {} XIAN of your balance."
)
STAY = "Your funds stay at your address."
PENDING = "Your account is still being set up. Nothing was sent. Try again in a minute."


class LimitError(AccountError):
    """The operator pays for no more accounts now. The operator hears it once."""

    def __init__(self, kind: str, user_text: str, operator_text: str):
        super().__init__(user_text)
        self.kind, self.operator_text = kind, operator_text


class SetupError(RuntimeError):
    """What the operator has to finish. For the operator only."""


# --- rules ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Limits:
    per_day: int
    reserve: Decimal
    min_balance: Decimal

    @classmethod
    def parse(cls, get: Callable[[str], Any]) -> Limits | None:
        """The settings of the plugin, None if the operator pays for nobody."""
        pay, per_day = get("pay"), get("per_day")
        if type(pay) is not bool:
            raise SetupError("pay must be true or false")
        if type(per_day) is not int or per_day < 0:
            raise SetupError("per_day must be a whole number")
        limits = cls(per_day, _setting(get, "reserve"), _setting(get, "min_balance"))
        return limits if pay else None

    def check_day(self, created: list[float], now: float) -> None:
        """`created`: when the payments of the last 24 hours were made."""
        if len(created) < self.per_day:
            return
        # A place is free again once all but `per_day - 1` of them are a day old.
        wait = sorted(created)[-self.per_day] + DAY - now if self.per_day else DAY
        raise LimitError(
            "limit",
            f"The bot opened as many accounts today as it may. Try again in {duration(wait)}. {STAY}",
            f"The bot opened {len(created)} accounts in 24 hours, the limit set in per_day. More users are waiting.",
        )

    def check_reserve(self, balance: Decimal, cost: Decimal, operator: str) -> None:
        if balance - cost < self.reserve:
            raise LimitError(
                "reserve",
                f"The bot cannot open more accounts at the moment. Try again tomorrow. {STAY}",
                f"The bot opens no more accounts: its operator account {operator} has {plain(balance)} XIAN, "
                f"and the reserve is {plain(self.reserve)} XIAN.",
            )


def _setting(get: Callable[[str], Any], name: str) -> Decimal:
    try:
        amount = parse_amount(str(get(name)))
    except Exception as exc:
        raise SetupError(f"{name} must be an amount of XIAN") from exc
    if amount < 0:
        raise SetupError(f"{name} must not be negative")
    return amount


def duration(seconds: float) -> str:
    minutes = max(1, ceil(seconds / 60))
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes > 1 else ''}"
    hours = ceil(minutes / 60)
    return f"{hours} hour{'s' if hours > 1 else ''}"


def plain(amount: Decimal) -> str:
    text = f"{amount:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def xian(chi: int, rate: Any) -> Decimal:
    """What this much chi costs, rounded up at the eighth place."""
    units = ceil(Fraction(chi) * 10**8 / Fraction(str(rate)))
    return Decimal(units).scaleb(-8)


@dataclass(frozen=True, slots=True)
class Payment:
    """A row of the table `payments`: XIAN from the operator for one registration."""

    id: int
    address: str
    amount: str
    balance_before: str
    sender: str
    nonce: int
    tx: str
    tx_hash: str
    status: str


def payment_status(receipt: bool | None, next_nonce: int, balance: Decimal, payment: Payment) -> str:
    """What became of a payment: paid, failed, void (it can never run) or still sent.

    Call it only for an address whose account is not open: its balance cannot shrink.
    """
    if receipt is not None:
        return "paid" if receipt else "failed"
    if next_nonce <= payment.nonce:
        return "sent"
    # Another transaction or this one used the nonce. Without a receipt the money itself tells.
    arrived = balance - Decimal(payment.balance_before) >= Decimal(payment.amount)
    return "paid" if arrived else "void"


# --- one registration ----------------------------------------------------------------


class Bot(Protocol):
    """What a registration needs from the plugin."""

    paying: asyncio.Lock

    async def sql(self, resource: str, *args: Any) -> list[tuple]: ...
    async def tell(self, text: str) -> None: ...
    async def alert(self, kind: str, text: str) -> None: ...
    async def operator(self, client: XianAsync) -> XianAsync: ...
    def settings(self, name: str) -> Any: ...
    def master(self, account: Any) -> Mapping[str, Any]: ...
    async def old_key(self, account: Any) -> str: ...


class Registration:
    """Open the account of `client.wallet`.

    `call` is what its user wants to send first. It is None if the operator upgrades an old
    address, and then nobody is told.
    """

    def __init__(self, bot: Bot, client: XianAsync, call: tuple[str, str, dict] | None):
        self.bot, self.client, self.call = bot, client, call
        self.account = client.wallet.stored
        self.address = self.account.address
        self.upgrade = self.account.origin == OLD_ADDRESS
        self.told = call is None

    async def run(self) -> None:
        await require_synced(self.client, self.account.chain_id)
        policy = await self.client.get_state("_accounts", "policy")
        self.chi: int = policy["transition_chi"]
        self.rate = await self.client.get_state("chi_cost", "S", "value")
        self.fee = xian(self.chi, self.rate)
        # An old address pays for its upgrade: genesis left it enough XIAN for that.
        if self.upgrade:
            await self._check_call(Decimal(0))
        elif await self._last_payment() != "paid":
            await self._check_call(self._limits().min_balance)
            if self.bot.paying.locked():
                await self._tell()  # others are first, so this takes longer
            async with self.bot.paying:
                await self._pay()
        await self._register()

    async def _tell(self) -> None:
        if not self.told:
            self.told = True
            await self.bot.tell(UPGRADE.format(plain(self.fee)) if self.upgrade else WELCOME)

    async def _balance(self, client: XianAsync, address: str) -> Decimal:
        return Decimal(trade_amount(await client.get_balance(address)))

    # --- the operator's payment ---

    async def _last_payment(self) -> str | None:
        """The state of the payment that an earlier command made for this user, if one counts."""
        rows = await self.bot.sql("select_payment.sql", self.account.chain_id, self.account.user_id)
        if not rows:
            return None
        payment = Payment(*rows[0])
        if payment.status == "paid":
            return "paid"
        await self._tell()
        return await self._settle(payment)

    async def _check_call(self, minimum: Decimal) -> None:
        """Nobody pays for an account whose first call would then fail."""
        if self.call is None:
            return
        balance = await self._balance(self.client, self.address)
        if balance < minimum:
            raise AccountError(
                f"Your account needs at least {plain(minimum)} XIAN before it can be opened. "
                f"It has {plain(balance)} XIAN.")
        estimate = await self.client.estimate_chi(*self.call)
        if estimate["simulation"]["status"] != 0:
            raise AccountError(str(estimate["simulation"]["result"]))
        cost = xian(chi_to_supply(estimate["estimated"], *self.call[:2]), self.rate)
        if balance < cost:
            raise AccountError(f"The fee of this transaction is {plain(cost)} XIAN. You have {plain(balance)} XIAN.")

    def _limits(self) -> Limits:
        limits = Limits.parse(self.bot.settings)
        if limits is None:
            raise AccountError(f"The operator of this bot has switched off new accounts. {STAY}")
        return limits

    async def _pay(self) -> None:
        limits = self._limits()
        operator = await self.bot.operator(self.client)
        for _ in range(3):
            payment = await self._new_payment(limits, operator)
            await self._tell()
            status = await self._settle(payment)
            if status == "paid":
                return
            # Void: another transaction of the operator's account took the nonce.
        raise AccountError(PENDING)

    async def _new_payment(self, limits: Limits, operator: XianAsync) -> Payment:
        """Check the limits, then sign the payment and store it. Sending comes later."""
        now = time.time()
        created = await self.bot.sql("select_payment_times.sql", now - DAY)
        limits.check_day([row[0] for row in created], now)

        sender = operator.wallet.public_key
        balance = await self._balance(operator, sender)
        call = ("currency", "transfer", {"amount": ContractingDecimal(plain(self.fee)), "to": self.address})
        nonce = await tr.get_nonce_async(operator.node_url, sender, session=operator.session)
        estimate = await operator.estimate_chi(*call, nonce=nonce)
        chi = chi_to_supply(estimate["estimated"], *call[:2])
        limits.check_reserve(balance, self.fee + xian(chi, self.rate), sender)

        before = await self._balance(self.client, self.address)
        payload = {
            "chain_id": self.account.chain_id, "sender": sender, "nonce": nonce,
            "contract": call[0], "function": call[1], "kwargs": call[2], "chi_supplied": chi,
        }
        signed = tr.prepare_transaction(tr.create_tx(payload, operator.wallet, vm_profile="xian_vm_v2"))
        rows = await self.bot.sql(
            "insert_payment.sql", self.account.chain_id, self.account.user_id, self.address, plain(self.fee),
            plain(before), sender, nonce, signed.json_bytes.decode(), signed.tx_hash, now)
        return Payment(*rows[0])

    async def _settle(self, payment: Payment) -> str:
        """Send a stored payment, again if need be, and find out what became of it."""
        receipt = await self._receipt(payment.tx_hash)
        refusal = None
        if receipt is None:
            refusal = await self._broadcast(payment.tx)
            receipt = await self._receipt(payment.tx_hash, wait=refusal is None)
        next_nonce = await tr.get_nonce_async(self.client.node_url, payment.sender, session=self.client.session)
        balance = await self._balance(self.client, self.address)
        status = payment_status(receipt, next_nonce, balance, payment)
        if status == "sent":
            if refusal:
                await self.bot.alert(f"payment {payment.id}", f"The network refuses the payment {payment.tx_hash}: {refusal}")
            raise AccountError(PENDING)
        await self.bot.sql("update_payment.sql", status, payment.id)
        return status

    async def _receipt(self, tx_hash: str, wait: bool = False) -> bool | None:
        try:
            if wait:
                return (await self.client.wait_for_tx(tx_hash, timeout_seconds=WAIT_SECONDS)).success
            return (await self.client.get_tx(tx_hash)).success
        except (TxNotFoundError, TxTimeoutError):
            return None

    async def _broadcast(self, transaction: str | tr.PreparedTransaction) -> str | None:
        """Why the node refused it, or None if it may be on its way."""
        try:
            reply = await tr.broadcast_tx_wait_async(
                self.client.node_url, tr.prepare_transaction(transaction), session=self.client.session)
        except TransportError:
            return None  # the answer is lost, not necessarily the transaction
        outcome = tr.classify_broadcast_response(reply)
        return str(outcome.message) if outcome.admission == "rejected" else None

    # --- the registration ---

    async def _register(self) -> None:
        """Register the keys. The network takes one registration for an address, so repeating is safe."""
        balance = await self._balance(self.client, self.address)
        if balance < self.fee:
            raise AccountError(
                f"Opening your account costs {plain(self.fee)} XIAN, and {plain(balance)} XIAN are there. "
                f"Send {plain(self.fee - balance)} XIAN to your address, then try again.")
        nonce = await tr.get_nonce_async(self.client.node_url, self.address, session=self.client.session)
        if nonce and not await is_registered(self.client):
            # Only a registration can use a nonce here. It took its fee and failed.
            await self.bot.alert(
                f"registration {self.address}",
                f"The registration of {self.address} failed. Look it up before anybody pays again.")
            raise AccountError(f"Your account could not be opened. The operator of this bot was told. {STAY}")
        await self._tell()
        old_key = await self.bot.old_key(self.account) if self.upgrade else None
        refusal = await self._broadcast(sign_registration(self.bot.master(self.account), nonce, self.chi, old_key))
        if not await self._wait_until_registered(0 if refusal else WAIT_SECONDS):
            if refusal:
                await self.bot.alert(f"registration {self.address}", f"The network refuses to register {self.address}: {refusal}")
            raise AccountError(PENDING)

    async def _wait_until_registered(self, seconds: float) -> bool:
        clock = asyncio.get_running_loop().time
        end = clock() + seconds
        while True:
            try:
                if await is_registered(self.client):
                    return True
            except TransportError:
                pass  # sent is sent: keep asking
            if clock() >= end:
                return False
            await asyncio.sleep(POLL_SECONDS)
