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
from account_keys import AccountError, can_keep, upgrades_open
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
from transactions import error_text, trade_amount

OPERATOR_FILE = "XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE"


class Accounts(TGBFPlugin):
    """Opens the accounts of users on a strict network and pays for them."""

    async def init(self):
        self.paying = asyncio.Lock()  # one payment at a time, so each gets its own nonce
        self._opening: dict[str, asyncio.Lock] = {}
        for resource in ("create_payments.sql", "create_payment_index.sql"):
            await self.sql(resource)
        await self.add_handler(CommandHandler(self.handle, self.accounts_callback, block=False))

    async def register(self, client: XianAsync, call: tuple[str, str, dict] | None) -> None:
        """Open the account of ``client.wallet``, which is about to make this call"""
        async with self._opening.setdefault(client.wallet.public_key, asyncio.Lock()):
            if (client.chain_id, client.wallet.public_key) in self.tgb.registered_accounts:
                return  # by another command, meanwhile
            try:
                await Registration(self, client, call).run()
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

    async def old_key(self, account: Any) -> str:
        [row] = await self.sql("select_old_key.sql", account.user_id)
        return self.tgb.wallet_cipher.decrypt(account.user_id, row[0])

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

        if context.args == ["upgrade"]:
            await update.message.reply_text(await self._upgrade_all())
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

    async def _upgrade_all(self) -> str:
        """Upgrade the old addresses of all users, also of those who never come back"""
        network = await self.get_xian()
        if not await upgrades_open(network):
            return f"{con.INFO} This network has no upgrade for old addresses, or it is closed"
        done = failed = 0
        for user_id, address in await self.sql("select_old_addresses.sql"):
            if not await can_keep(network, address, None):
                continue  # not listed, or upgraded already
            try:
                await self.register(await self.get_xian(wallet=await self.get_wallet(user_id)), None)
                done += 1
            except Exception as e:
                self.log.bind(**error_context(e), handler='upgrade_all').warning(f'No upgrade for user ID {user_id}')
                failed += 1
        return f"{done} old addresses upgraded, {failed} not"

    async def _operator_lines(self) -> list[str]:
        try:
            client = await self.get_xian()
            lines = await self._balance_lines(client)
            if await upgrades_open(client):
                lines += ["", "Old addresses can be upgraded for now: <code>/accounts upgrade</code>"]
            return lines
        except Exception as e:
            self.log.bind(**error_context(e), handler='accounts_callback').warning('Operator account unavailable')
            return [f"{con.ERROR} {html.escape(error_text(e))}"]

    async def _balance_lines(self, client: XianAsync) -> list[str]:
        if Limits.parse(self.settings) is None:
            return [f"{con.WARNING} Switched off with <code>pay</code>"]
        operator = await self.operator(client)
        return [
            f"Operator account: <code>{operator.wallet.public_key}</code>",
            f"Balance: {trade_amount(await operator.get_balance())} XIAN",
            f"Reserve: {self.cfg.get('reserve')} XIAN",
        ]
