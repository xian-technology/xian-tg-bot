import asyncio
import html
import os
import sqlite3
import time
import zipfile
from contextlib import closing
from pathlib import Path

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler

import constants as con
from credentials import secret_files
from logging_setup import error_context
from plugin import TGBFPlugin


def add_file(archive: zipfile.ZipFile, path: Path, name: Path) -> None:
    if path.suffix != ".db":
        archive.write(path, name)
        return
    # A plain copy can mix two states of a database that the bot writes to
    with closing(sqlite3.connect(path, timeout=30)) as database:
        archive.writestr(str(name), database.serialize(), zipfile.ZIP_DEFLATED)


def account_files() -> set[Path]:
    """Encrypted accounts of the operator"""
    names = ("XIAN_BOT_FAUCET_ACTIVE_BACKUP_FILE", "XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE")
    return {Path(os.environ[name]).resolve() for name in names if os.environ.get(name)}


class Backup(TGBFPlugin):

    async def init(self):
        await self.add_handler(CommandHandler(self.handle, self.backup_callback, block=False))

    def should_exclude(self, path: str, name: str) -> bool:
        """Helper to determine if a path should be excluded from backup"""
        # Check if path contains these directory names anywhere in the path
        path_exclusions = {
            'site-packages',
            'virtualenvs',
            '.git',
            '.idea',
            '.vscode',
            '__pycache__',
            'venv',
            'node_modules',
            'bck',  # Exclude backup directory itself
            'log',  # Exclude log directory
            'tmp'  # Exclude temp directory
        }

        # Check filename/dirname exclusions
        name_exclusions = {
            '.env',
            '.pyc',
            '.pyo',
            '.pyd',
            '.so',
            '.dll',
            '.dylib',
            '.DS_Store',
            '.db-journal',  # Belongs to a write under way and would undo parts of the copy
            '.zip'  # Exclude ZIP files to prevent recursive backups
        }

        # Never ship secret files (e.g. the wallet encryption key); without
        # them the encrypted wallets in the database cannot be opened
        location = Path(path).resolve()
        custody_dir = os.getenv("XIAN_BOT_ACTIVE_BACKUP_DIR")
        if custody_dir and location.is_relative_to(Path(custody_dir).resolve()):
            return True
        if location in secret_files() | account_files():
            return True

        # Excluded directories are matched by their own name; the backup walk
        # prunes them top-down, so nothing below them is ever visited. The
        # absolute path is not searched, because directories above the backup
        # root (e.g. a checkout under /tmp) must not exclude the whole tree.
        if name in path_exclusions:
            return True

        # Check name exclusions
        if name.startswith('.') or name.startswith('~'):
            return True

        if any(name.endswith(excl) for excl in name_exclusions):
            return True

        return False

    def write_archive(self, filepath: Path, base_dir: Path) -> tuple[int, list[str]]:
        """Return the number of files in the archive and the names of those that could not be read"""
        file_count, skipped = 0, []
        with zipfile.ZipFile(filepath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(base_dir, topdown=True):
                root_path = Path(root)

                # Filter directories in-place
                dirs[:] = [d for d in dirs if not self.should_exclude(str(root_path / d), d)]

                for file in files:
                    file_path = root_path / file
                    if self.should_exclude(str(file_path), file):
                        continue
                    arcname = file_path.relative_to(base_dir)
                    try:
                        add_file(zf, file_path, arcname)
                    except Exception as e:
                        self.log.bind(**error_context(e), handler='write_archive').error('File not in backup')
                        skipped.append(str(arcname))
                    else:
                        file_count += 1
        return file_count, skipped

    @TGBFPlugin.owner(hidden=True)
    @TGBFPlugin.private(hidden=True)
    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    async def backup_callback(self, update: Update, context: CallbackContext):
        if not update.message:
            return

        # Validate command argument
        command = ""
        if len(context.args) == 1:
            command = context.args[0].lower().strip()
            if not self.is_enabled(command):
                await update.message.reply_text(f"{con.ERROR} Plugin '{command}' not available")
                return

        # Send initial status
        status_message = await update.message.reply_text(f"{con.WAIT} Creating backup...")

        try:
            # Prepare backup path
            Path.mkdir(con.DIR_BCK, exist_ok=True)
            filename = f"{time.strftime('%Y%m%d%H%M%S')}{command}.zip"
            filepath = Path(con.DIR_BCK) / filename

            # Determine base directory
            base_dir = Path(con.DIR_PLG) / command if command else Path.cwd()
            self.log.debug(f"Starting backup of {base_dir} to {filepath}")

            try:
                # In a thread, so that the bot can finish what it is writing
                file_count, skipped = await asyncio.to_thread(self.write_archive, filepath, base_dir)
            except Exception as e:
                self.log.bind(**error_context(e), handler='backup_callback').error('Backup callback failed')
                await status_message.edit_text(f"{con.ERROR} Failed to create ZIP: {html.escape(str(e))}")
                filepath.unlink(missing_ok=True)
                return

            self.log.debug(f"ZIP creation completed with {file_count} files")

            # Update status before sending
            await status_message.edit_text(f"{con.WAIT} Sending backup file ({file_count} files)...")

            # Send file
            self.log.debug("Starting file upload to Telegram...")
            try:
                with open(filepath, 'rb') as f:
                    await context.bot.send_document(
                        chat_id=update.effective_user.id,
                        caption=(
                            f"{con.DONE} App backup created with {file_count} files"
                            + (f"\n{con.WARNING} Not included: {html.escape(', '.join(skipped)[:500])}" if skipped else "")
                            + ("\nKeep verified hybrid active and offline recovery backups separately; "
                               "this app archive is not a complete custody backup."
                               if os.environ.get("XIAN_BOT_ACTIVE_BACKUP_DIR") else "")
                        ),
                        document=f,
                        filename=filename,
                        read_timeout=30,  # Lower timeouts to fail faster if stuck
                        write_timeout=30,
                        connect_timeout=30,
                        pool_timeout=30
                    )
                self.log.debug("File successfully sent to Telegram")

            except Exception as e:
                self.log.bind(**error_context(e), handler='backup_callback').error('Backup callback failed')
                await status_message.edit_text(
                    f"{con.ERROR} Could not send backup file: {html.escape(str(e))}\n"
                    f"The backup was created at: {filepath}"
                )
                return

            filepath.unlink()
            self.log.debug("Backup file cleaned up")

            # Success - remove status message
            await status_message.delete()

        except Exception as e:
            self.log.bind(**error_context(e), handler='backup_callback').error('Backup callback failed')
            await status_message.edit_text(f"{con.ERROR} Backup failed: {html.escape(str(e))}")
