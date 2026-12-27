import html
import re

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_py.wallet import Wallet

import constants as con
from logging_setup import error_context, transaction_context
from plugin import TGBFPlugin
from transactions import can_confirm_submission, error_text, parse_amount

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

        contract = None
        ticker = None
        amount = None
        to = None

        message = await update.message.reply_text(f"{con.WAIT} Preparing ...")

        # Sending XIAN
        if len(context.args) == 2:
            contract = 'currency'
            ticker = 'XIAN'
            amount = context.args[0]
            to = context.args[1]

        # Sending token
        elif len(context.args) == 3:
            tokens = await self.get_plugin('tokens').get_tokens(user_id)

            # It is a contract
            if context.args[0].lower().startswith(('con_', 'currency')):
                for token in tokens:
                    if token[1] == context.args[0].lower():
                        contract = token[1]
                        ticker = token[2]
                        break

            # It is a ticker
            else:
                for token in tokens:
                    if token[2] == context.args[0].upper():
                        contract = token[1]
                        ticker = token[2]
                        break

            amount = context.args[1]
            to = context.args[2]

        if not contract:
            await message.edit_text(
                f'{con.ERROR} Unknown contract. Make sure you added this token to '
                f'your token list first with <code>/token add contract_name</code>'
            )
            return

        try:
            # Check if amount is valid
            amount = parse_amount(amount)

            if amount <= 0:
                raise ValueError('Amount can not be negative')
        except:
            msg = f"{con.ERROR} Amount not valid"
            await message.edit_text(msg)
            return

        recipient = ''
        # Neither an address nor a contract: it can only be a name
        if not Wallet.is_valid_key(to) and not to.startswith('con_'):
            if not NAME.fullmatch(to):
                await message.edit_text(f"{con.ERROR} Not a valid address, contract or name!")
                return

            name = to.lower()
            try:
                to = await self.resolve_name(xian, name)
            except LookupError:
                await message.edit_text(f"{con.ERROR} The name {name} could not be looked up. Try again later.")
                return

            if to is None:
                await message.edit_text(f"{con.ERROR} Nobody has the name {name}!")
                return

            recipient = f" to {name} (<code>{to}</code>)"

        if to.startswith('con_') and not await xian.get_contract_source(to):
            await message.edit_text(f"{con.ERROR} Contract doesn't exist!")
            return

        await message.edit_text(f"{con.WAIT} Sending {html.escape(ticker)}{recipient} ...")

        try:
            # Send token
            send = await xian.send(amount, to, token=contract)
            self.log.bind(**transaction_context(send)).debug("Transaction response received")
        except Exception as e:
            self.log.bind(**error_context(e), handler='send_callback').error('Send callback failed')
            await self.notify(e)
            await message.edit_text(f"{con.ERROR} {html.escape(error_text(e))}")
            return

        tx_hash = send.tx_hash

        if can_confirm_submission(send):
            async def tx_result(success: str, result: str):
                if success:
                    explorer_url = self.cfg_global.get('xian', 'explorer')
                    link = f'<a href="{explorer_url}/tx/{tx_hash}">View Transaction</a>'

                    await message.edit_text(
                        f"{con.MONEY} Sent <code>{amount}</code> {html.escape(ticker)}{recipient}\n{link}",
                        disable_web_page_preview=True
                    )
                else:
                    await message.edit_text(f"{con.STOP} {html.escape(str(result))}")

            await self.confirm_tx(xian, send, tx_result)
        else:
            await message.edit_text(f"{con.STOP} {html.escape(str(send.message))}")
