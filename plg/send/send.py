import html

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_py.wallet import Wallet

import constants as con
from logging_setup import error_context, transaction_context
from plugin import TGBFPlugin
from transactions import can_confirm_submission, parse_amount


class Send(TGBFPlugin):

    async def resolve_name(self, xian, name: str) -> str | None:
        """Return the address registered for an XNS name, or None.

        A failed lookup reports its error as the simulation result, so only a
        successful lookup that yields a valid address may become a recipient.
        """
        try:
            lookup = await xian.simulate(
                self.cfg.get('xns_contract'),
                self.cfg.get('xns_function'),
                {"name": name},
            )
        except Exception as e:
            self.log.bind(**error_context(e), handler='resolve_name').warning('Name lookup failed')
            return None

        address = lookup.get("result")
        if lookup.get("status") != 0 or not isinstance(address, str) or not Wallet.is_valid_key(address):
            return None
        return address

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

        # Check if recipient is a contract
        if to.startswith('con_'):
            contract_data = await xian.get_contract_source(to)

            if not contract_data:
                msg = f"{con.ERROR} Contract doesn't exist!"
                await message.edit_text(msg)
                return

        # Otherwise the recipient must be an address or a registered XNS name
        elif not from_wallet.is_valid_key(to):
            to = await self.resolve_name(xian, to)

            if to is None:
                msg = f"{con.ERROR} Not a valid address, contract or XNS name!"
                await message.edit_text(msg)
                return

        await message.edit_text(f"{con.WAIT} Sending {html.escape(ticker)} ...")

        try:
            # Send token
            send = await xian.send(amount, to, token=contract)
            self.log.bind(**transaction_context(send)).debug("Transaction response received")
        except Exception as e:
            self.log.bind(**error_context(e), handler='send_callback').error('Send callback failed')
            await self.notify(e)
            await message.edit_text(f"{con.ERROR} {html.escape(str(e))}")
            return

        tx_hash = send.tx_hash

        if can_confirm_submission(send):
            async def tx_result(success: str, result: str):
                if success:
                    explorer_url = self.cfg_global.get('xian', 'explorer')
                    link = f'<a href="{explorer_url}/tx/{tx_hash}">View Transaction</a>'

                    await message.edit_text(
                        f"{con.MONEY} Sent <code>{amount}</code> {html.escape(ticker)}\n{link}",
                        disable_web_page_preview=True
                    )
                else:
                    await message.edit_text(f"{con.STOP} {html.escape(str(result))}")

            await self.confirm_tx(xian, send, tx_result)
        else:
            await message.edit_text(f"{con.STOP} {html.escape(str(send.message))}")
