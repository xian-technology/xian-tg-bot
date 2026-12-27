import asyncio
import html
import os
import time
from decimal import Decimal
from typing import Any

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_py import XianAsync
from xian_py.exception import TransportError
from xian_py.signers import load_signing_wallet

import constants as con
from account_keys import AccountError
from credentials import OPERATOR_PASSWORD, read_secret
from custody import verify_hybrid_wallet
from logging_setup import error_context
from plugin import TGBFPlugin, current_message
from registration import (
    DAY,
    STAY,
    LimitError,
    Limits,
    Registration,
    SetupError,
    plain,
)
from transactions import trade_amount

OPERATOR_FILE = "XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE"


class Accounts(TGBFPlugin):
    """Opens the accounts of users on a strict network and pays for them."""

    async def init(self):
        self.paying = asyncio.Lock()  # one payment at a time, so each gets its own nonce
        self._opening: dict[str, asyncio.Lock] = {}
        for resource in ("create_payments.sql", "create_payment_index.sql"):
            await self.sql(resource)
        await self.add_handler(CommandHandler(self.handle, self.accounts_callback, block=False))

    async def register(self, client: XianAsync, contract: str, function: str, kwargs: dict) -> None:
        """Open the account of ``client.wallet``, which is about to make this call"""
        async with self._opening.setdefault(client.wallet.public_key, asyncio.Lock()):
            if (client.chain_id, client.wallet.public_key) in self.tgb.registered_accounts:
                return  # by another command, meanwhile
            try:
                await Registration(self, client, (contract, function, kwargs)).run()
            except LimitError as e:
                await self.alert(e.kind, e.operator_text)
                raise
            except SetupError as e:
                self.log.bind(**error_context(e), handler='register').error('Accounts are not set up')
                await self.alert("setup", f"Nobody can open an account: {e}")
                raise AccountError(
                    f"The operator of this bot has to finish its setup before you can spend. {STAY}") from e
            self.tgb.registered_accounts.add((client.chain_id, client.wallet.public_key))

    # --- what a registration needs ---

    async def sql(self, resource: str, *args: Any) -> list[tuple]:
        result = await self.exec_sql_global(await self.get_resource(resource), *args)
        if not result["success"]:
            raise RuntimeError("The bot could not use its database. Nothing was sent.")
        return result["data"]

    def settings(self, name: str) -> Any:
        return self.cfg.get(name)

    def master(self, account: Any) -> dict:
        return account.master(self.tgb.wallet_cipher)

    async def tell(self, text: str) -> None:
        try:
            await current_message.get().reply_text(text)
        except Exception as e:
            self.log.bind(**error_context(e), handler='tell').warning('Message not delivered')

    async def alert(self, kind: str, text: str) -> None:
        """Tell the operator, but the same thing only once a day"""
        told = await self.kv_get(kind)
        if told and time.time() - told < DAY:
            return
        if await self.notify(html.escape(text)):
            await self.kv_set(kind, time.time())

    async def operator(self, client: XianAsync) -> XianAsync:
        """A client of the same network that signs with the operator's account"""
        try:
            wallet = await asyncio.to_thread(self._load_operator, client.chain_id)
            wallet = await verify_hybrid_wallet(client, wallet)
        except (TransportError, SetupError):
            raise
        except Exception as e:
            raise SetupError(f"the account in {OPERATOR_FILE} cannot be used ({str(e) or type(e).__name__})") from e
        return await self.get_xian(client.node_url, client.chain_id, wallet)

    @staticmethod
    def _load_operator(chain_id: str) -> Any:
        path, password = os.getenv(OPERATOR_FILE), read_secret(OPERATOR_PASSWORD)
        if not path or not password:
            raise SetupError(f"{OPERATOR_FILE} and {OPERATOR_PASSWORD} must be set")
        return load_signing_wallet(
            active_backup_file=path, backup_password=password, chain_id=chain_id,
            policy_version=os.getenv("XIAN_ACCOUNT_POLICY_VERSION"))

    # --- for the operator ---

    @TGBFPlugin.owner(hidden=True)
    @TGBFPlugin.private(hidden=True)
    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def accounts_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        rows = await self.sql("select_paid.sql")
        today = sum(created > time.time() - DAY for _, _, created in rows)
        paid = [Decimal(amount) for amount, status, _ in rows if status == "paid"]
        waiting = sum(status == "sent" for _, status, _ in rows)
        lines = [
            "<b>Accounts the bot paid for</b>",
            f"{len(paid)} in total, {plain(sum(paid, Decimal(0)))} XIAN",
            f"{today} of {self.cfg.get('per_day')} in the last 24 hours",
            f"{waiting} not confirmed yet",
            "",
            *await self._operator_lines(),
        ]
        await update.message.reply_text("\n".join(lines))

    async def _operator_lines(self) -> list[str]:
        try:
            limits = Limits.parse(self.settings)
            operator = await self.operator(await self.get_xian())
            balance = Decimal(trade_amount(await operator.get_balance()))
        except Exception as e:
            self.log.bind(**error_context(e), handler='accounts_callback').warning('Operator account unavailable')
            return [f"{con.ERROR} {html.escape(str(e))}"]
        if limits is None:
            return [f"{con.WARNING} Switched off with <code>pay</code>"]
        return [
            f"Operator account: <code>{operator.wallet.public_key}</code>",
            f"Balance: {plain(balance)} XIAN",
            f"Reserve: {plain(limits.reserve)} XIAN",
        ]
