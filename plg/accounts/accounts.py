from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_py import XianAsync

import constants as con
from account_keys import can_keep, upgrades_open
from logging_setup import error_context
from plugin import TGBFPlugin


class Accounts(TGBFPlugin):
    """Upgrades the old addresses of all users before the network closes this."""

    async def init(self):
        await self.add_handler(CommandHandler(self.handle, self.accounts_callback, block=False))

    @TGBFPlugin.owner(hidden=True)
    @TGBFPlugin.private(hidden=True)
    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def accounts_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        network = await self.get_xian()
        if not await upgrades_open(network):
            await update.message.reply_text(f"{con.INFO} This network has no upgrade for old addresses, or it is closed")
            return

        waiting = await self._waiting(network)
        if context.args == ["upgrade"]:
            await update.message.reply_text(await self._upgrade(waiting))
            return
        await update.message.reply_text(
            f"{len(waiting)} old addresses of users can be upgraded for now. "
            f"Any fee comes from that address. Use <code>/{self.handle} upgrade</code>")

    async def _waiting(self, network: XianAsync) -> list[int]:
        """Users whose old address is listed and has no new keys yet, also those who never come back"""
        users = await self.exec_sql_global(await self.get_resource("select_old_addresses.sql"))
        if not users["success"]:
            raise RuntimeError("Wallet lookup failed")
        return [user_id for user_id, address in users["data"] if await can_keep(network, address, None)]

    async def _upgrade(self, users: list[int]) -> str:
        failed = 0
        for user_id in users:
            try:
                await self.upgrade_address(await self.get_xian(wallet=await self.get_wallet(user_id)), None)
            except Exception as e:
                self.log.bind(**error_context(e), handler='upgrade_all').warning(f'No upgrade for user ID {user_id}')
                failed += 1
        return f"{len(users) - failed} old addresses upgraded, {failed} not"
