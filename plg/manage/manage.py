from telegram import Chat, Update
from telegram.error import ChatMigrated
from telegram.ext import CallbackContext, MessageHandler, filters

import constants as con
from logging_setup import error_context
from plugin import TGBFPlugin


class Manage(TGBFPlugin):

    async def init(self):
        await self.add_handler(MessageHandler(filters.ALL, self.manage_callback, block=False))

    async def manage_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return
        if update.message.chat.type == Chat.PRIVATE:
            return

        thread_id = self.cfg.get('thread_id')
        allowed_users = self.cfg.get('allowed_user_list')
        # Outside a topic the thread of a message is None too, so without a topic
        # in the settings this plugin would delete every message there.
        if thread_id is None or allowed_users is None:
            return

        usr = update.effective_user
        msg = update.effective_message
        if not usr or msg.message_thread_id != thread_id or usr.id in allowed_users:
            return
        if await self._may_always_post(context, update.effective_chat.id, usr.id):
            return

        try:
            # Educate user
            info_msg = await msg.reply_text(
                f"{con.ERROR} You are not allowed to post in this thread!"
            )

            # Remove user message
            await msg.delete()

            # Remove bot message
            remove_after = self.cfg.get('remove_after_secs')
            await self.remove_msg_after(info_msg, after_secs=remove_after)
        except Exception as e:
            incident = error_context(e, update)
            self.log.bind(**incident).error("Message deletion failed")
            await self.notify(f"Message deletion failed; incident_id={incident['incident_id']}")

    async def _may_always_post(self, context: CallbackContext, chat_id: int, user_id: int) -> bool:
        """Whether the user is an admin of the group, or nobody can say"""
        try:
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
            except ChatMigrated as e:
                # The group became a supergroup
                member = await context.bot.get_chat_member(e.new_chat_id, user_id)
        except Exception as e:
            self.log.bind(**error_context(e), handler='manage_callback').error('Manage callback failed')
            await self.notify(e)
            return True
        return member.status in ['administrator', 'creator']
