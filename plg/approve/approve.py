import html

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler

import constants as con
from logging_setup import error_context
from plugin import TGBFPlugin
from transactions import can_confirm_submission, error_text, parse_amount


class Approve(TGBFPlugin):

    async def init(self):
        await self.add_handler(CommandHandler("approve_contract", self.approve_callback, block=False))

    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def approve_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        if not context.args or len(context.args) != 3:
            await update.message.reply_text(
                await self.get_info()
            )
            return

        contract = context.args[0]
        token = context.args[1]
        amount = context.args[2]

        try:
            # Validate amount
            amount = parse_amount(amount)
        except:
            msg = f"{con.ERROR} Amount is not valid"
            await update.message.reply_text(msg)
            return

        message = await update.message.reply_text(f"{con.WAIT} Approving contract...")

        wallet = await self.get_wallet(update.effective_user.id)
        xian = await self.get_xian(wallet=wallet)

        try:
            # Approve contract
            approve = await xian.approve(contract, token=token, amount=amount)
        except Exception as e:
            self.log.bind(**error_context(e), handler='approve_callback').error('Approve callback failed')
            await self.notify(e)
            await message.edit_text(f"{con.ERROR} {html.escape(error_text(e))}")
            return

        tx_hash = approve.tx_hash

        if can_confirm_submission(approve):
            async def tx_result(success: str, result: str):
                if success:
                    explorer_url = self.cfg_global.get('xian', 'explorer')
                    link = f'<a href="{explorer_url}/tx/{tx_hash}">View Transaction</a>'

                    await message.edit_text(
                        f"{con.DONE} Contract approved\n{link}",
                        disable_web_page_preview=True
                    )
                else:
                    await message.edit_text(f"{con.STOP} {html.escape(str(result))}")

            await self.confirm_tx(xian, approve, tx_result)
        else:
            await message.edit_text(f"{con.STOP} {html.escape(str(approve.message))}")
