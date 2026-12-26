import asyncio
import html
import os
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import CallbackContext, CallbackQueryHandler, CommandHandler
from xian_py import XianAsync

import constants as con
import utils as utl
from logging_setup import error_context, transaction_context
from plugin import TGBFPlugin
from transactions import can_confirm_submission, error_text, parse_amount

PENDING = "pending_"
# A deposit that has not reached the contract after a day will not come anymore
FORGET_AFTER_SECONDS = 86_400


class Lottery(TGBFPlugin):
    # The command and the regular check must not both post one lottery
    announcing = asyncio.Lock()

    async def init(self):
        await self.add_handler(CommandHandler(
            self.handle,
            self.lottery_callback,
            block=False)
        )
        await self.add_handler(CallbackQueryHandler(
            self.lottery_action_callback,
            pattern=f"^{self.name}_",
            block=False)
        )
        self.run_repeating(self.announce_pending, 60)

    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def lottery_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        if len(context.args) not in (1, 2):
            await update.message.reply_text(
                await self.get_info()
            )
            return

        user_id = update.message.from_user.id
        wallet = await self.get_wallet(user_id)
        xian = await self.get_xian(wallet=wallet)

        if context.args == ["show"]:
            await self.show_running(update.message, xian, wallet.public_key)
            return

        lottery_contract = self.cfg.get("contract")
        lottery_id = update.message.id
        token_contract = ""
        amount = 0

        # Contract/ticker and amount provided
        if len(context.args) == 2:
            token_or_contract = context.args[0]
            amount = context.args[1]

            # Check if it's a contract (starts with 'con_' or is 'currency')
            if token_or_contract == 'currency' or token_or_contract.startswith('con_'):
                token_contract = token_or_contract
            else:
                # It's a ticker, need to find the contract
                ticker = token_or_contract.upper()
                tokens = await self.get_plugin('tokens').get_tokens(user_id)

                # Find contract for this ticker
                found_contract = None
                for token in tokens:
                    if token[2].upper() == ticker:
                        found_contract = token[1]
                        break

                if not found_contract:
                    await update.message.reply_text(
                        f"{con.ERROR} No token contract found for ticker <code>{ticker}</code>. "
                        f"Please adjust your token list with /tokens"
                    )
                    return

                token_contract = found_contract

        # Only amount provided
        elif len(context.args) == 1:
            token_contract = 'currency'
            amount = context.args[0]

        # Validate contract (should always be valid now)
        if token_contract != 'currency' and not token_contract.startswith('con_'):
            await update.message.reply_text(
                f"{con.ERROR} Contract needs to be 'currency' or start with 'con_'"
            )
            return

        # Validate amount
        try:
            amount = parse_amount(amount)

            if amount <= 0:
                raise ValueError('Amount can not be negative')

            if amount == amount.to_integral_value():
                amount = int(amount)
        except Exception as e:
            await update.message.reply_text(
                f"{con.ERROR} {html.escape(error_text(e))}"
            )
            return

        try:
            approved_amount = await xian.get_approved_amount(lottery_contract, token=token_contract)
            self.log.debug("Token allowance checked")
        except Exception as e:
            self.log.bind(**error_context(e), handler='lottery_callback').error('Lottery callback failed')
            await self.notify(e)
            await update.message.reply_text(f"{con.ERROR} {html.escape(error_text(e))}")
            return

        if approved_amount < amount:
            try:
                # Approve exactly the deposit
                approve = await xian.approve(lottery_contract, token=token_contract, amount=amount)
                self.log.bind(**transaction_context(approve)).debug("Transaction response received")
            except Exception as e:
                self.log.bind(**error_context(e), handler='lottery_callback').error('Lottery callback failed')
                await self.notify(e)
                await update.message.reply_text(f"{con.ERROR} {html.escape(error_text(e))}")
                return

            if can_confirm_submission(approve):
                try:
                    success, result = await self.confirm_tx(xian, approve)
                    if not success:
                        await update.message.reply_text(f"{con.ERROR} Approval failed: {html.escape(str(result))}")
                        return
                except TimeoutError:
                    await update.message.reply_text(f"{con.ERROR} Approval transaction timeout")
                    return
            else:
                await update.message.reply_text(f"{con.ERROR} {html.escape(str(approve.message))}")
                return

        ticker = await xian.get_state(token_contract, 'metadata', 'token_symbol')
        pending_key = await self.remember(update.message, wallet.public_key, amount, ticker or token_contract)

        kwargs = {
            'lottery_id': lottery_id,
            'token_contract': token_contract,
            'total_amount': amount
        }

        try:
            # Execute contract to start lottery
            send = await xian.send_tx(lottery_contract, 'lottery_start', kwargs)
            self.log.bind(**transaction_context(send)).debug("Transaction response received")
        except Exception as e:
            self.log.bind(**error_context(e), handler='lottery_callback').error('Lottery callback failed')
            await self.notify(e)
            await update.message.reply_text(f"{con.ERROR} {html.escape(error_text(e))}")
            return

        success, result = await self.confirm_tx(xian, send)
        if success:
            url = f"{self.cfg_global.get('xian', 'explorer')}/tx/{send.tx_hash}"
            await self.announce(xian, pending_key, f'<a href="{url}">View Transaction on Explorer</a>')
            return
        if success is False:
            await self.kv_del(pending_key)
        await update.message.reply_text(f"{con.ERROR} {html.escape(str(result))}")

    async def remember(self, message: Message, creator_address: str, amount, token: str) -> str:
        """Note a lottery before its deposit is sent; only its message has the button that ends it."""
        from_user = message.from_user
        creator = "@" + from_user.username if from_user.username else from_user.first_name
        creator = html.escape(creator)
        creator = creator if creator.startswith('@') else f'<code>{creator}</code>'

        key = f'{PENDING}{message.chat_id}_{message.id}'
        await self.kv_set(key, {
            'lottery_id': message.id,
            'chat_id': message.chat_id,
            'creator': creator_address,
            'since': time.time(),
            'text': (f'{con.LUCK} <b>New Lottery started!</b>\n\n'
                     f'<code>LotteryID:</code> <code>{message.id}</code>\n'
                     f'<code>From User:</code> {creator}\n'
                     f'<code>Deposited:</code> <code>{amount}</code> <code>{html.escape(str(token))}</code>\n'
                     f'<code>User Pool:</code> <code>0</code>\n\n'
                     f'By pressing the button "Participate!" you take part in the lottery '
                     f'and have a chance to win the deposited amount!'),
        })
        return key

    async def announce(self, xian: XianAsync, key: str, link: str = ''):
        """Post a lottery that the contract holds, or forget one that never started."""
        async with self.announcing:
            pending = await self.kv_get(key)
            if pending is None:
                return  # Posted in the meantime
            active = await self.is_active(xian, pending)
            if active:
                await self.post(pending, link)
            if active or time.time() - pending['since'] > FORGET_AFTER_SECONDS:
                await self.kv_del(key)

    async def is_active(self, xian: XianAsync, pending: dict) -> bool:
        # Message numbers repeat between chats, so the creator has to match, too
        contract, lottery_id = self.cfg.get("contract"), pending['lottery_id']
        return (await xian.get_state(contract, 'data', lottery_id, 'state') == 'ACTIVE'
                and await xian.get_state(contract, 'data', lottery_id, 'creator') == pending['creator'])

    async def post(self, pending: dict, link: str):
        lottery_id = pending['lottery_id']
        await self.kv_set(str(lottery_id), pending['text'])
        with open(os.path.join(self.get_res_path(), "banner.jpg"), "rb") as banner:
            await self.tgb.bot.bot.send_photo(
                chat_id=pending['chat_id'],
                photo=banner,
                caption=f"{pending['text']}\n\n{link}".strip(),
                reply_markup=self.lottery_buttons(lottery_id)
            )

    async def show_running(self, message: Message, xian: XianAsync, creator: str):
        """Post the creator's running lotteries again, for when their message is gone."""
        found = False
        for key in await self.kv_all():
            if not key.isdecimal():
                continue
            lottery = {'lottery_id': int(key), 'chat_id': message.chat_id, 'creator': creator}
            if await self.is_active(xian, lottery):
                await self.post({**lottery, 'text': await self.kv_get(key)}, '')
                found = True
        if not found:
            await message.reply_text(f"{con.ERROR} You have no running lottery")

    async def announce_pending(self, _context: CallbackContext = None):
        keys = [key for key in await self.kv_all() if key.startswith(PENDING)]
        if not keys:
            return
        xian = await self.get_xian()
        for key in keys:
            try:
                await self.announce(xian, key)
            except Exception as e:
                self.log.bind(**error_context(e), handler='announce_pending').error('Lottery message failed')

    def lottery_buttons(self, lottery_id: int):
        menu = utl.build_menu(
            [InlineKeyboardButton(
                f"{con.DONE} Participate!",
                callback_data=f'{self.name}_{lottery_id}_add'
            ),
                InlineKeyboardButton(
                    f"{con.FINISH} End (only creator)",
                    callback_data=f'{self.name}_{lottery_id}_end'
                )], 2
        )
        return InlineKeyboardMarkup(menu)

    def lottery_end_button(self, url: str):
        menu = utl.build_menu(
            [InlineKeyboardButton(
                f"{con.MONEY} Lottery ended! View winner {con.MONEY}",
                url=url
            )]
        )
        return InlineKeyboardMarkup(menu)

    async def lottery_action_callback(self, update: Update, context: CallbackContext):
        if not update.callback_query.data.startswith(self.name):
            return

        callback_data = update.callback_query.data.split('_')
        lottery_id = int(callback_data[1])
        lottery_command = callback_data[2]

        lottery_contract = self.cfg.get("contract")

        user = update.effective_user
        wallet = await self.get_wallet(user.id)
        xian = await self.get_xian(wallet=wallet)

        username = f'@{user.username}' if user.username else user.first_name

        # Save wallet address and username / first name
        # Since we don't have that combination of data otherwise
        await self.kv_set(wallet.public_key, username)

        # PARTICIPATE in lottery
        if lottery_command == 'add':
            try:
                send = await xian.send_tx(
                    lottery_contract,
                    'lottery_register',
                    {'lottery_id': lottery_id}
                )
                self.log.bind(**transaction_context(send)).debug("Transaction response received")

                tx_hash = send.tx_hash
                explorer_url = self.cfg_global.get('xian', 'explorer')
                link = f'<a href="{explorer_url}/tx/{tx_hash}">View Transaction</a>'

                async def tx_result(success: str, result: str):
                    if success:
                        reply_msg = await update.callback_query.message.reply_text(
                            f'{con.HEART_GREEN} User {html.escape(username)} participates in the lottery. {link}',
                            disable_web_page_preview=True
                        )
                        await self.remove_msg_after(reply_msg, after_secs=10)

                        old_msg = await self.kv_get(str(lottery_id))
                        new_msg = self.update_user_pool(old_msg)
                        await self.kv_set(str(lottery_id), new_msg)

                        await update.callback_query.message.edit_caption(
                            new_msg,
                            reply_markup=self.lottery_buttons(lottery_id)
                        )
                    else:
                        error_msg = await update.callback_query.message.reply_text(
                            f'{con.ERROR} Could not add {html.escape(username)} to the lottery: '
                            f'<code>{html.escape(str(result))}</code>.',
                            disable_web_page_preview=True
                        )
                        await self.remove_msg_after(error_msg, after_secs=10)

                        return

                if can_confirm_submission(send):
                    await context.bot.answer_callback_query(
                        update.callback_query.id,
                        f"{con.STARS} Transaction sent..."
                    )
                    await self.confirm_tx(xian, send, tx_result)
                else:
                    error_msg = await update.callback_query.message.reply_text(
                        f'{con.ERROR} Could not add {html.escape(username)} to the lottery: '
                        f'<code>{html.escape(str(send.message))}</code>.',
                        disable_web_page_preview=True
                    )
                    await self.remove_msg_after(error_msg, after_secs=10)

                    await context.bot.answer_callback_query(
                        update.callback_query.id,
                        f"{con.ERROR} Something went wrong..."
                    )
            except Exception as e:
                self.log.bind(**error_context(e), handler='lottery_action_callback').error('Lottery action callback failed')
                await self.notify(e)
                await context.bot.answer_callback_query(
                    update.callback_query.id,
                    f"{con.ERROR} {error_text(e)[:180]}"
                )

        # END lottery
        elif lottery_command == 'end':
            try:
                send = await xian.send_tx(
                    lottery_contract,
                    'lottery_end',
                    {'lottery_id': lottery_id}
                )
                self.log.bind(**transaction_context(send)).debug("Transaction response received")

                tx_hash = send.tx_hash
                explorer_url = self.cfg_global.get('xian', 'explorer')
                link = f'<a href="{explorer_url}/tx/{tx_hash}">View Transaction</a>'

                async def tx_result(success: str, result: str):
                    if success:
                        result = result.replace("'", '')
                        winner_address = result.replace('Winner ', '')
                        winner_username = await self.kv_get(winner_address)

                        if winner_username:
                            winner = html.escape(winner_username)
                        else:
                            winner = '<code>' + html.escape(winner_address[:6]) + '...' + '</code>'

                        await update.callback_query.message.reply_text(
                            f'{con.HEART} Lottery ended and {winner} won! {link}',
                            disable_web_page_preview=True
                        )
                        await update.callback_query.message.edit_reply_markup(
                            reply_markup=self.lottery_end_button(
                                f"{explorer_url}/tx/{tx_hash}"
                            )
                        )
                    else:
                        error_msg = await update.callback_query.message.reply_text(
                            f'{con.ERROR} Could not end the lottery: '
                            f'<code>{html.escape(str(result))}</code>.',
                            disable_web_page_preview=True
                        )
                        await self.remove_msg_after(error_msg, after_secs=10)

                        return

                if can_confirm_submission(send):
                    await context.bot.answer_callback_query(
                        update.callback_query.id,
                        f"{con.STARS} Transaction sent..."
                    )
                    await self.confirm_tx(xian, send, tx_result)
                else:
                    error_msg = await update.callback_query.message.reply_text(
                        f'{con.ERROR} Could not end the lottery: '
                        f'<code>{html.escape(str(send.message))}</code>.',
                        disable_web_page_preview=True
                    )
                    await self.remove_msg_after(error_msg, after_secs=10)

                    await context.bot.answer_callback_query(
                        update.callback_query.id,
                        f"{con.ERROR} Something went wrong..."
                    )
                    return
            except Exception as e:
                self.log.bind(**error_context(e), handler='lottery_action_callback').error('Lottery action callback failed')
                await self.notify(e)
                await context.bot.answer_callback_query(
                    update.callback_query.id,
                    f"{con.ERROR} {error_text(e)[:180]}"
                )

        # Unknown button command
        else:
            await context.bot.answer_callback_query(
                update.callback_query.id,
                f"{con.ERROR} Something went wrong..."
            )
            return

    # Function to update the "User Pool" value
    def update_user_pool(self, msg):
        # Regex to match the "User Pool" value
        pattern = r'(<code>User Pool:</code> <code>)(\d+)(</code>)'

        # Function to increment the matched value
        def replacer(match):
            current_value = int(match.group(2))  # Extract the integer value
            new_value = current_value + 1  # Increment it by 1
            return f'{match.group(1)}{new_value}{match.group(3)}'  # Reconstruct the string

        # Replace the old value with the updated value
        updated_msg = re.sub(pattern, replacer, msg)
        return updated_msg