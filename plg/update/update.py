import html
import shutil
from pathlib import Path
from zipfile import ZipFile

import telegram
from telegram.ext import CallbackContext, MessageHandler, filters

import constants as con
import utils as utl
from logging_setup import error_context
from plg.update.safe_zip import safe_extract_plugin_zip
from plugin import TGBFPlugin


class Update(TGBFPlugin):

    async def init(self):
        await self.add_handler(
            MessageHandler(
                filters.Document.ZIP | filters.Document.PY,
                self.update_callback,
                block=False
            )
        )

    @TGBFPlugin.owner(hidden=True)
    @TGBFPlugin.private(hidden=True)
    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def update_callback(self, update: telegram.Update, context: CallbackContext):
        """
        Update a plugin by uploading a file to the bot.

        If you provide a .ZIP file then the content will be extracted into
        the plugin with the same name as the file. For example the file
        'about.zip' will be extracted into the 'about' plugin folder.

        It's also possible to provide a .PY file. In this case the file will
        replace the plugin implementation with the same name. For example the
        file 'about.py' will replace the same file in the 'about' plugin.

        It is also possible to upload a previously created backup of a plugin
        that was created with the /backup command.

        Will only work in a private chat and only if user is bot admin.
        """

        if not isinstance(update, telegram.Update):
            return
        if not update.message:
            return

        name = update.message.document.file_name
        zipped = False

        try:
            if name.endswith(".py"):
                plugin_name = name.replace(".py", "")
            elif name.endswith(".zip"):
                zipped = True
                if utl.is_numeric(name[:13]):
                    plugin_name = name[14:].replace(".zip", "")
                else:
                    plugin_name = name.replace(".zip", "")
            else:
                self.log.warning(f"{con.ERROR} Wrong file format for update")
                return

            # Not the loaded plugins: a broken upload disables its plugin, and
            # the corrected file has to be accepted
            if plugin_name not in [entry.name for entry in con.DIR_PLG.iterdir() if entry.is_dir()]:
                return

            file = await update.message.effective_attachment.get_file()

            if zipped:
                Path.mkdir(con.DIR_TMP, parents=True, exist_ok=True)
                zip_path = con.DIR_TMP / name

                await file.download_to_drive(zip_path)

                with ZipFile(zip_path, 'r') as zip_file:
                    the_path = Path(con.DIR_PLG / plugin_name)
                    safe_extract_plugin_zip(zip_file, the_path)
            else:
                the_path = Path(con.DIR_PLG / plugin_name / name)
                await file.download_to_drive(the_path)

            enabled, result = await self.tgb.enable_plugin(plugin_name)

            shutil.rmtree(con.DIR_TMP, ignore_errors=True)

            await update.message.reply_text(f"{con.DONE if enabled else con.ERROR} {html.escape(result, quote=False)}")
        except Exception as e:
            self.log.bind(**error_context(e), handler='update_callback').error('Update callback failed')
            await update.message.reply_text(f"{con.ERROR} {html.escape(str(e))}")
