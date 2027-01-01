"""Give an old address that a strict network lists its new keys, right before its first spend.

The address pays for this itself. The network takes one registration for an address, so sending
it again after a lost answer or a crash cannot cost the fee twice.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal, localcontext
from typing import Any

from xian_py import (
    FeePolicy,
    XianAsync,
    chi_to_supply,
    execution_fee,
    fee_policy_from_simulation,
    fee_reservation,
)
from xian_py import transaction as tr
from xian_py.exception import TransportError

import constants as con
from account_keys import AccountError, has_new_keys, sign_upgrade
from custody import require_synced
from transactions import trade_amount

WAIT_SECONDS = 30.0
POLL_SECONDS = 0.5
NOTICE = (
    f"{con.WAIT} One moment, the bot upgrades your old address first. "
    "This happens only once and costs {} XIAN of your balance."
)
PENDING = "Your address is still being upgraded. Nothing was sent. Try again in a minute."


class RefusedError(AccountError):
    """The upgrade cannot succeed without the operator."""

    def __init__(self, user_text: str, operator_text: str):
        super().__init__(user_text)
        self.operator_text = operator_text


def plain(amount: Decimal) -> str:
    text = f"{amount:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def upgrade_fee(chi: int, policy: FeePolicy, balance: Decimal, first_spend: Decimal) -> Decimal:
    """Check admission for both submissions before spending anything on enrollment."""
    required = fee_reservation(chi, policy)
    fee = execution_fee(chi, policy)
    with localcontext() as context:
        context.prec = 100  # Keep all 30 fractional digits even on large balances.
        if balance < required:
            raise AccountError(
                f"Upgrading your old address needs {plain(required)} XIAN, and {plain(balance)} XIAN are there. "
                f"Send {plain(required - balance)} XIAN to your address, then try again.")
        if balance < fee + first_spend:
            raise AccountError(
                f"Upgrading and sending this transaction needs {plain(fee + first_spend)} XIAN. "
                f"You have {plain(balance)} XIAN.")
    return fee


class Upgrade:
    """Register the new keys of `client.wallet`.

    `call` is what its user wants to send first, None if the operator upgrades the address.
    """

    def __init__(self, client: XianAsync, call: tuple[str, str, dict] | None):
        self.client, self.call = client, call
        self.address = client.wallet.public_key

    async def run(self, master: Mapping[str, Any], old_key: str, tell: Callable[[str], Awaitable[None]]) -> None:
        await require_synced(self.client, self.client.chain_id)
        policy = await self.client.get_state("_accounts", "policy")
        chi: int = policy["transition_chi"]
        balance = trade_amount(await self.client.get_balance(self.address))
        fees, first_spend = await self._check_call(balance)
        fee = upgrade_fee(chi, fees, balance, first_spend)
        nonce = await tr.get_nonce_async(self.client.node_url, self.address, session=self.client.session)
        if nonce and not await has_new_keys(self.client):
            # Only an upgrade can use a nonce here. It took its fee and failed.
            raise RefusedError(
                "Your old address could not be upgraded. The operator of this bot was told. Your funds stay there.",
                f"The upgrade of {self.address} failed. Look it up before anybody pays again.")
        await tell(NOTICE.format(plain(fee)))
        refusal = await self._broadcast(sign_upgrade(master, nonce, chi, old_key))
        if await self._wait_for_keys(0 if refusal else WAIT_SECONDS):
            return
        if refusal:
            raise RefusedError(PENDING, f"The network refuses to upgrade {self.address}: {refusal}")
        raise AccountError(PENDING)

    async def _check_call(self, balance: Decimal) -> tuple[FeePolicy, Decimal]:
        """Reserve the call's supplied chi and any direct native transfer."""
        if self.call is None:
            return await self.client.get_fee_policy(), Decimal(0)
        estimate = await self.client.estimate_chi(*self.call)
        simulation = estimate["simulation"]
        if simulation["status"] != 0:
            raise AccountError(str(simulation["result"]))
        policy = fee_policy_from_simulation(simulation) or await self.client.get_fee_policy()
        supplied = chi_to_supply(estimate["estimated"], *self.call[:2], max_tx_chi=policy["max_tx_chi"])
        cost = fee_reservation(supplied, policy)
        if balance < cost:
            raise AccountError(f"The fee of this transaction is {plain(cost)} XIAN. You have {plain(balance)} XIAN.")
        if self.call[:2] == ("currency", "transfer"):
            with localcontext() as context:
                context.prec = 100
                cost += trade_amount(self.call[2]["amount"])
        return policy, cost

    async def _broadcast(self, transaction: tr.PreparedTransaction) -> str | None:
        """Why the node refused it, or None if it may be on its way."""
        try:
            reply = await tr.broadcast_tx_wait_async(self.client.node_url, transaction, session=self.client.session)
        except TransportError:
            return None  # the answer is lost, not necessarily the transaction
        outcome = tr.classify_broadcast_response(reply)
        return str(outcome.message) if outcome.admission == "rejected" else None

    async def _wait_for_keys(self, seconds: float) -> bool:
        clock = asyncio.get_running_loop().time
        end = clock() + seconds
        while True:
            try:
                if await has_new_keys(self.client):
                    return True
            except TransportError:
                pass  # sent is sent: keep asking
            if clock() >= end:
                return False
            await asyncio.sleep(POLL_SECONDS)
