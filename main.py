import asyncio
import importlib
import os
import sys
from pathlib import Path
from types import ModuleType

import aiohttp
from dotenv import load_dotenv
from loguru import logger
from telegram.constants import ParseMode
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, Defaults
from xian_py.config import TransportConfig
from xian_py.nonce import NonceState

import constants as con
from config import ConfigError, ConfigManager
from credentials import TELEGRAM_TOKEN, WALLET_KEY, SecretError, read_secret
from kv_store import KeyValueStore
from logging_setup import configure_logging, error_context
from plugin import (
    PluginDependencyError,
    PluginLifecycleError,
    PluginManifest,
    TGBFPlugin,
)
from startup import StartupError, check_settings, single_instance
from wallet_crypto import (
    WalletCipher,
    WalletKeyError,
    load_wallet_cipher,
    validate_wallet_storage,
)
from web import DEFAULT_WEB_HOST, WebAppWrapper


class TelegramBot:
    def __init__(self):
        self.bot = None
        self.cfg = None
        self.web = None
        self.plugins = dict()
        self.plugin_manifests: dict[str, PluginManifest] = {}
        self._stopping = False
        self._xian_session: aiohttp.ClientSession | None = None
        # Nonce reservations per chain and sending wallet, shared by the
        # short-lived SDK clients of concurrent handlers (asyncio locks, so
        # tied to the bot's event loop).
        self.nonce_states: dict[tuple, NonceState] = {}
        # Networks known to take only new keys, by chain ID
        self.strict_chains: set[str] = set()
        # Old addresses known to have their new keys, by chain ID and address
        self.upgraded_addresses: set[tuple[str, str]] = set()
        self.upgrade_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.kv_stores: dict[Path, KeyValueStore] = {}
        self.wallet_cipher: WalletCipher | None = None

    async def prepare_wallet_storage(self) -> bool:
        """Load the wallet key and verify the encrypted wallet records.

        The bot does not start without the key: it would otherwise be unable
        to open existing wallets or would have to create unencrypted ones.
        """
        try:
            self.wallet_cipher = load_wallet_cipher()
            if self.wallet_cipher is None:
                logger.error(f"{WALLET_KEY} or {WALLET_KEY}_FILE must be set; refusing to start")
                return False
            await validate_wallet_storage(Path.cwd() / con.DIR_DAT / con.FILE_DAT, self.wallet_cipher)
        except (SecretError, WalletKeyError) as exc:
            logger.error(f"Wallet storage unavailable: {exc}")
            self.wallet_cipher = None
            return False
        return True

    async def get_xian_session(self) -> aiohttp.ClientSession:
        if self._xian_session is None or self._xian_session.closed:
            transport = TransportConfig()
            self._xian_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(
                total=transport.total_timeout_seconds,
                sock_connect=transport.connect_timeout_seconds,
                sock_read=transport.read_timeout_seconds,
            ))
        return self._xian_session

    async def close_xian_session(self):
        if self._xian_session is not None:
            await self._xian_session.close()
            self._xian_session = None
        self.nonce_states.clear()

    async def cancel_pending_tasks(self):
        """Cancel all pending tasks except the current one"""
        current_task = asyncio.current_task()
        pending = [task for task in asyncio.all_tasks()
                   if task is not current_task and not task.done()]

        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.bind(**error_context(e), handler='cancel_pending_tasks').debug('Cancel pending tasks failed')

    async def shutdown(self):
        """Graceful shutdown sequence"""
        if self._stopping:
            return

        self._stopping = True
        logger.info("Starting shutdown sequence")

        try:
            # First stop the bot application and updater
            if self.bot:
                logger.info("Stopping bot and updater...")
                try:
                    # Stop the bot application first
                    await self.bot.stop()
                    # Then stop the updater
                    if self.bot.updater:
                        await self.bot.updater.stop()
                    # Finally shutdown the application
                    await self.bot.shutdown()
                except Exception as e:
                    logger.bind(**error_context(e), handler='shutdown').debug('Shutdown failed')

                await asyncio.sleep(0.5)  # Give it time to clean up

            # Then stop the webserver
            if self.web:
                logger.info("Stopping webserver...")
                await self.web.stop()
                await asyncio.sleep(0.5)  # Give it time to clean up

            # Clean up plugins
            if self.plugins:
                logger.info("Cleaning up plugins...")
                plugin_names = list(self.plugins.keys())
                for name in plugin_names:
                    try:
                        await self.disable_plugin(name)
                    except Exception as e:
                        logger.bind(**error_context(e), handler='shutdown').error('Shutdown failed')

            # Cancel any remaining tasks
            logger.info("Canceling remaining tasks...")
            await self.cancel_pending_tasks()

            logger.info("Shutdown complete")
            await asyncio.sleep(1)  # Give final logs time to be written

        except Exception as e:
            logger.bind(**error_context(e), handler='shutdown').error('Shutdown failed')
        finally:
            await self.close_xian_session()
            logger.info("Shutdown coroutine finished")

    async def run(self, config: ConfigManager, token: str):
        """Main bot execution loop"""
        try:
            self.cfg = config

            if not await self.prepare_wallet_storage():
                return

            # Init bot
            self.bot = (
                Application.builder()
                .defaults(Defaults(parse_mode=ParseMode.HTML))
                .token(token)
                .build()
            )

            # Init webserver
            self.web = WebAppWrapper(
                res_path=con.DIR_RES,
                host=self.cfg.get('webserver_host', default=DEFAULT_WEB_HOST),
                port=self.cfg.get('webserver_port')
            )

            # Load all plugins
            await self.load_plugins()

            try:
                # Notify admin about bot start
                await self.bot.updater.bot.send_message(
                    chat_id=self.cfg.get('admin_tg_id'),
                    text=f'{con.ROBOT} Bot is up and running!'
                )
            except InvalidToken:
                logger.error('Invalid Telegram bot token')
                await self.shutdown()
                return
            except TelegramError as e:
                # E.g. the administrator has never written to the bot
                logger.bind(**error_context(e), handler='run').warning('Start message not delivered')

            try:
                async with self.bot:
                    logger.info("Initialize bot...")
                    await self.bot.initialize()
                    logger.info("Starting bot...")
                    await self.bot.start()
                    logger.info("Polling for updates...")
                    await self.bot.updater.start_polling(drop_pending_updates=True)
                    logger.info("Starting webserver...")
                    await self.web.run().serve()
            except Exception as e:
                logger.bind(**error_context(e), handler='run').error('Bot execution failed')
                await self.shutdown()

        except Exception as e:
            logger.bind(**error_context(e), handler='run').error('Bot execution failed')
            await self.shutdown()

    async def load_plugins(self):
        """Load all plugins from the 'plg' folder"""
        try:
            for name in plugin_names():
                logger.info(f"Plugin '{name}' loading...")
                await self.enable_plugin(name)
        except Exception as e:
            logger.bind(**error_context(e), handler='load_plugins').error('Load plugins failed')
            raise

    async def enable_plugin(self, name):
        """Load a single plugin"""
        # If already enabled, disable first
        await self.disable_plugin(name)

        try:
            module = await self._load_plugin_module(name)
            plugin_cls = self._resolve_plugin_class(module, name)
            plugin_instance: TGBFPlugin = await asyncio.to_thread(plugin_cls, self)

            manifest = plugin_instance.manifest
            missing_dependencies = [
                dependency for dependency in manifest.requires if dependency not in self.plugins
            ]
            if missing_dependencies:
                raise PluginDependencyError(
                    name, f"Missing dependencies: {', '.join(sorted(set(missing_dependencies)))}"
                )

            async with plugin_instance as plugin:
                self.plugins[name] = plugin
                self.plugin_manifests[name] = manifest
                msg = f"Plugin '{name}' enabled"
                logger.info(msg)
                return True, msg

        except PluginLifecycleError as exc:
            logger.bind(**error_context(exc), handler='enable_plugin').error('Plugin activation failed')
            return False, exc.message
        except Exception as e:
            logger.bind(**error_context(e), handler='enable_plugin').error('Plugin activation failed')
            return False, str(e)

    async def disable_plugin(self, name):
        """Remove a plugin and cleanup its resources"""
        if name in self.plugins:
            plugin = self.plugins[name]

            try:
                plugin.cancel_scheduled_jobs()
                # Run plugin's own cleanup method
                await plugin.cleanup()

                # Remove plugin handlers
                handlers = list(plugin.handlers)
                for group, handler in handlers:
                    try:
                        self.bot.remove_handler(handler, group)
                    except Exception as e:
                        logger.bind(**error_context(e), handler='disable_plugin').debug('Disable plugin failed')
                plugin.handlers.clear()

                # Remove plugin endpoints
                endpoints = list(plugin.endpoints)
                for endpoint in endpoints:
                    try:
                        self.web.remove_endpoint(endpoint)
                    except Exception as e:
                        logger.bind(**error_context(e), handler='disable_plugin').debug('Disable plugin failed')
                plugin.endpoints.clear()

                # Remove all plugin references
                try:
                    del sys.modules[f"{con.DIR_PLG}.{name}.{name}"]
                    del sys.modules[f"{con.DIR_PLG}.{name}"]
                    del self.plugins[name]
                    del plugin
                except Exception as e:
                    logger.bind(**error_context(e), handler='disable_plugin').debug('Disable plugin failed')

                msg = f"Plugin '{name}' disabled"
                logger.info(msg)
                self.plugin_manifests.pop(name, None)
                return True, msg

            except Exception as e:
                logger.bind(**error_context(e), handler='disable_plugin').error('Disable plugin failed')
                return False, str(e)

    async def _load_plugin_module(self, name: str) -> ModuleType:
        module_path = f"{con.DIR_PLG}.{name}.{name}"

        def _load() -> ModuleType:
            module = importlib.import_module(module_path)
            return importlib.reload(module)

        return await asyncio.to_thread(_load)

    @staticmethod
    def _resolve_plugin_class(module: ModuleType, name: str) -> type[TGBFPlugin]:
        class_name = "".join(part.capitalize() for part in name.split("_"))
        if not hasattr(module, class_name):
            raise PluginLifecycleError(name, f"Plugin class '{class_name}' not found in module")

        plugin_cls = getattr(module, class_name)
        if not issubclass(plugin_cls, TGBFPlugin):
            raise PluginLifecycleError(name, f"'{class_name}' is not a TGBFPlugin subclass")
        return plugin_cls


def plugin_names() -> list[str]:
    """Folders with a plugin: not __pycache__, nor what is left of a plugin that was removed"""
    return [source.parent.name for source in con.DIR_PLG.glob("*/*.py") if source.stem == source.parent.name]


def run() -> int:
    # Load data from .env file
    load_dotenv()

    # Read parameters from .env file
    log_level = os.getenv('LOG_LEVEL', 'INFO')
    log_into_file = os.getenv('LOG_INTO_FILE', 'true').lower() == 'true'

    configure_logging(log_level, log_into_file)

    bot = TelegramBot()
    try:
        token = read_secret(TELEGRAM_TOKEN)
        config = ConfigManager(con.DIR_CFG / con.FILE_CFG)
        check_settings(config, token)
        with single_instance(con.DIR_DAT):
            asyncio.run(bot.run(config, token))
    except (SecretError, ConfigError, StartupError) as exc:
        logger.error(f"The bot cannot start: {exc}")
        return 1
    except KeyboardInterrupt:
        logger.info("Interrupted by user, shutting down...")
        try:
            asyncio.run(bot.shutdown())
        except RuntimeError:
            # Event loop may already be closed; best effort log
            logger.debug("Event loop already closed during shutdown")

    finally:
        logger.remove()
    return 0


if __name__ == "__main__":
    sys.exit(run())
