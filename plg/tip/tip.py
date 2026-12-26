import html

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler

import constants as con
from logging_setup import error_context, transaction_context
from plugin import TGBFPlugin
from transactions import can_confirm_submission, error_text, parse_amount


class Tip(TGBFPlugin):

    async def init(self):
        await self.add_handler(CommandHandler(self.handle, self.tip_callback, block=False))

    @TGBFPlugin.public()
    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def tip_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        if len(context.args) not in (1, 2):
            await update.message.reply_text(
                await self.get_info()
            )
            return

        reply = update.message.reply_to_message

        if not reply:
            msg = f"{con.ERROR} Tip a user by replying to his message"
            await update.message.reply_text(msg)
            return

        if reply.from_user.is_bot:
            await update.message.reply_text(
                f"{con.ERROR} Bots, anonymous admins and channels have no wallet to receive a tip"
            )
            return

        contract = None
        ticker = None
        amount = None

        to_user_id = reply.from_user.id
        from_user_id = update.effective_user.id

        message = await update.message.reply_text(f"{con.WAIT} Preparing ...")

        # Tipping XIAN
        if len(context.args) == 1:
            contract = 'currency'
            ticker = 'XIAN'
            amount = context.args[0]

        # Tipping token
        elif len(context.args) == 2:
            tokens = await self.get_plugin('tokens').get_tokens(from_user_id)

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

        if not contract:
            await message.edit_text(
                f'{con.ERROR} Unknown contract. Make sure you added this token to '
                f'your token list first with <code>/tokens add contract_name</code>'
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

        from_wallet = await self.get_wallet(from_user_id)
        xian = await self.get_xian(wallet=from_wallet)

        # Get address to which we want to tip
        to_address = (await self.get_wallet(to_user_id)).public_key

        await message.edit_text(f"{con.WAIT} Sending...")

        try:
            # Send token
            send = await xian.send(amount, to_address, token=contract)
            self.log.bind(**transaction_context(send)).debug("Transaction response received")
        except Exception as e:
            self.log.bind(**error_context(e), handler='tip_callback').error('Tip callback failed')
            await self.notify(e)
            await message.edit_text(f"{con.ERROR} {html.escape(error_text(e))}")
            return

        tx_hash = send.tx_hash

        if can_confirm_submission(send):
            async def tx_result(success: str, result: str):
                if success:
                    explorer_url = self.cfg_global.get('xian', 'explorer')
                    link = f'<a href="{explorer_url}/tx/{tx_hash}">View Transaction</a>'

                    to_user = reply.from_user.first_name

                    await message.edit_text(
                        f"{con.MONEY} {html.escape(to_user)} received <code>{amount}</code> {html.escape(ticker)}\n{link}",
                        disable_web_page_preview=True
                    )
                else:
                    await message.edit_text(f"{con.STOP} {html.escape(str(result))}")

            await self.confirm_tx(xian, send, tx_result)
        else:
            await message.edit_text(f"{con.STOP} {html.escape(str(send.message))}")
