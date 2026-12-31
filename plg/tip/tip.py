import html

from telegram import Message, Update, User
from telegram.ext import CallbackContext, CommandHandler

import constants as con
from plugin import TGBFPlugin
from transactions import send_transfer, transfer_details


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

        recipient = await self._recipient(update.message)
        if recipient is None:
            return

        from_user_id = update.effective_user.id

        message = await update.message.reply_text(f"{con.WAIT} Preparing ...")

        args = context.args
        tokens = await self.get_plugin('tokens').get_tokens(from_user_id) if len(args) == 2 else []
        transfer = transfer_details(args, tokens)
        if isinstance(transfer, str):
            await message.edit_text(transfer)
            return
        contract, ticker, amount = transfer

        from_wallet = await self.get_wallet(from_user_id)
        xian = await self.get_xian(wallet=from_wallet)

        # Get address to which we want to tip
        to_address = (await self.get_wallet(recipient.id)).public_key

        await message.edit_text(f"{con.WAIT} Sending...")

        await send_transfer(
            self, xian, message, to=to_address, amount=amount, contract=contract,
            success_text=f"{html.escape(recipient.first_name)} received <code>{amount}</code> {html.escape(ticker)}",
        )

    async def _recipient(self, message: Message) -> User | None:
        reply = message.reply_to_message
        if not reply:
            await message.reply_text(f"{con.ERROR} Tip a user by replying to his message")
            return None
        if reply.from_user is None or reply.from_user.is_bot:
            await message.reply_text(
                f"{con.ERROR} Bots, anonymous admins and channels have no wallet to receive a tip"
            )
            return None
        return reply.from_user
