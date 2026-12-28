import html

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from xian_py.exception import TransportError

import constants as con
from logging_setup import error_context
from plugin import TGBFPlugin
from transactions import error_text


class Error(TGBFPlugin):

    async def init(self):
        self.tgb.bot.add_error_handler(self.init_callback)

    async def init_callback(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Correlate failures without forwarding wallet data, updates, or exception payloads."""
        incident = error_context(context.error, update)
        self.log.bind(**incident).error("Update handler failed")
        details = "\n".join(f"{key}={value}" for key, value in incident.items())
        message = f"{con.ALERT} Update handler failed\n<pre>{html.escape(details)}</pre>"
        await context.bot.send_message(
            chat_id=self.cfg_global.get('admin_tg_id'), text=message, parse_mode=ParseMode.HTML
        )

        # Many plugins read all messages, but only a command or a button expects an answer
        if isinstance(update, Update) and update.effective_message:
            if update.callback_query or (update.effective_message.text or '').startswith('/'):
                # What was sent and lost its answer never ends here, see SharedXian
                away = isinstance(context.error, TransportError)
                answer = error_text(context.error) if away else "Something went wrong. Please check the result before you try again."
                await update.effective_message.reply_text(f"{con.ERROR} {answer}")
