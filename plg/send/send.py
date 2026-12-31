import html
import re

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_py.wallet import Wallet

import constants as con
from logging_setup import error_context
from plugin import TGBFPlugin
from transactions import send_transfer, transfer_details

# Names are checked before lowercasing: other alphabets have letters that become ASCII ones.
NAME = re.compile(r'[A-Za-z0-9]{3,32}')
ACCOUNT = re.compile(r'[0-9a-f]{64}|con_[a-z0-9_]+')


class Send(TGBFPlugin):

    async def resolve_name(self, xian, name: str) -> str | None:
        """Return the account an XSC-006 name stands for, or None if nobody has it.

        Raises LookupError when the registry gave no usable answer, so that a
        failed lookup never looks like a free name and never becomes a recipient.
        """
        try:
            lookup = await xian.simulate(self.cfg.get('name_registry'), 'resolve', {"name": name})
        except Exception as e:
            self.log.bind(**error_context(e), handler='resolve_name').warning('Name lookup failed')
            raise LookupError(name) from e

        account = lookup.get("result")
        if lookup.get("status") == 0 and account is None:
            return None
        if lookup.get("status") != 0 or not isinstance(account, str) or not ACCOUNT.fullmatch(account):
            raise LookupError(name)
        return account

    async def init(self):
        await self.add_handler(CommandHandler(self.handle, self.send_callback, block=False))
        await self.add_handler(CommandHandler('withdraw', self.send_callback, block=False))

    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def send_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        if len(context.args) not in (2, 3):
            await update.message.reply_text(
                await self.get_info()
            )
            return

        user_id = update.message.from_user.id
        from_wallet = await self.get_wallet(user_id)
        xian = await self.get_xian(wallet=from_wallet)

        message = await update.message.reply_text(f"{con.WAIT} Preparing ...")

        args = context.args[:-1]
        tokens = await self.get_plugin('tokens').get_tokens(user_id) if len(args) == 2 else []
        transfer = transfer_details(args, tokens)
        if isinstance(transfer, str):
            await message.edit_text(transfer)
            return
        contract, ticker, amount = transfer

        target = await self._recipient(xian, context.args[-1], message)
        if target is None:
            return
        to, recipient = target
        await message.edit_text(f"{con.WAIT} Sending {html.escape(ticker)}{recipient} ...")

        await send_transfer(
            self, xian, message, to=to, amount=amount, contract=contract,
            success_text=f"Sent <code>{amount}</code> {html.escape(ticker)}{recipient}",
        )

    async def _recipient(self, xian, to: str, message) -> tuple[str, str] | None:
        """Resolve the destination and the text the sender will see together."""
        recipient = ''
        # Neither an address nor a contract: it can only be a name
        if not Wallet.is_valid_key(to) and not to.startswith('con_'):
            if not NAME.fullmatch(to):
                await message.edit_text(f"{con.ERROR} Not a valid address, contract or name!")
                return None

            name = to.lower()
            try:
                to = await self.resolve_name(xian, name)
            except LookupError:
                await message.edit_text(f"{con.ERROR} The name {name} could not be looked up. Try again later.")
                return None

            if to is None:
                await message.edit_text(f"{con.ERROR} Nobody has the name {name}!")
                return None

            recipient = f" to {name} (<code>{to}</code>)"

        if to.startswith('con_') and not await xian.get_contract_source(to):
            await message.edit_text(f"{con.ERROR} Contract doesn't exist!")
            return None
        return to, recipient
