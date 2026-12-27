from __future__ import annotations

import asyncio
import html
import inspect
import os
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar

import aiohttp
import aiosqlite
from loguru import logger
from telegram import Chat, Message, Update
from telegram.constants import ChatAction, ChatID
from telegram.ext import BaseHandler, CallbackContext, CallbackQueryHandler, Job
from xian_py import NonceReservationError, XianAsync, XianClientConfig
from xian_py.exception import TransportError
from xian_py.hybrid import committed_policy_version
from xian_py.models import TransactionSubmission
from xian_py.nonce import NonceState
from xian_py.wallet import Wallet

import constants as c
import utils as utl
from account_keys import (
    NEW,
    AccountError,
    StoredAccount,
    UserWallet,
    can_keep,
    create_account,
    has_new_keys,
)
from config import ConfigError, ConfigManager
from custody import pinned_strict, require_synced, user_wallet, verify_hybrid_wallet
from kv_store import KeyValueStore
from logging_setup import error_context, update_context
from transactions import confirm_submission
from upgrade import RefusedError, Upgrade

if TYPE_CHECKING:
    from main import TelegramBot


# The message with the command that runs now, for a word in between. Every
# command runs in its own task and so sees its own message.
current_message: ContextVar[Any] = ContextVar("current_message")


class SharedXian(XianAsync):
    """Reserve nonces from the bot-wide state of the sending wallet.

    Handlers each get a short-lived client, so concurrent payouts from one
    wallet must share its reservations to get distinct nonces. A lost
    broadcast quarantines the wallet's next nonce; rather than block every
    later payout until a restart, the refused request drops that state and
    the next request starts from the committed nonce, which at most one of
    the lost and the new transaction can use.

    ``upgrade`` runs before a user's account signs: an old address needs its
    new keys first.
    """

    def __init__(self, *args: Any, nonce_states: dict[tuple, NonceState],
                 upgrade: Callable[..., Awaitable[None]] | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._shared_states = nonce_states
        self._upgrade = upgrade

    def _nonce_state(self, chain_id: str | None = None) -> NonceState:
        key = (chain_id or self.chain_id, self.wallet.public_key)
        return self._shared_states.setdefault(key, NonceState())

    async def send_tx(self, contract: str, function: str, kwargs: dict, *args: Any, **options: Any) -> TransactionSubmission:
        if self._upgrade and isinstance(self.wallet, UserWallet):
            await self._upgrade(self, (contract, function, kwargs))
        try:
            return await super().send_tx(contract, function, kwargs, *args, **options)
        except NonceReservationError:
            self._shared_states.pop((self.chain_id, self.wallet.public_key), None)
            raise
        except TransportError as e:
            if "tx_hash" not in e.details:
                raise  # never broadcast
            # The node may have taken it. Only the receipt can tell, so this
            # is a submission to confirm and not a failure to try again.
            return TransactionSubmission.from_dict({**e.details, "submitted": True, "admission": "unknown"})


# Telegram reports every anonymous admin, every message sent as a channel and
# every forwarded channel post under one user id each. A wallet for such an id
# could be spent by any stranger who posts that way.
SHARED_SENDERS = frozenset(ChatID)


class SharedSenderError(PermissionError):
    """The sender's user id does not identify one person."""

    def __init__(self):
        super().__init__("Messages by anonymous admins or on behalf of a channel have no wallet of their own")


@dataclass(slots=True, frozen=True)
class PluginManifest:
    """Declarative metadata describing a plugin."""

    name: str | None = None
    description: str | None = None
    category: str | None = None
    requires: tuple[str, ...] = field(default_factory=tuple)
    version: str | None = None
    exposed_routes: tuple[str, ...] = field(default_factory=tuple)

    def materialize(self, plugin: "TGBFPlugin") -> "PluginManifest":
        """Fill in missing fields using runtime data from ``plugin``."""
        requires = self.requires or getattr(type(plugin), "requires", tuple())
        return PluginManifest(
            name=(self.name or plugin.name),
            description=self.description or plugin.description,
            category=self.category or plugin.category,
            requires=tuple(dict.fromkeys(dep.lower() for dep in requires if dep)),
            version=self.version,
            exposed_routes=tuple(dict.fromkeys(self.exposed_routes)),
        )


class PluginLifecycleError(RuntimeError):
    """Base error for plugin lifecycle failures."""

    def __init__(self, plugin: str, message: str):
        super().__init__(f"[{plugin}] {message}")
        self.plugin = plugin
        self.message = message


class PluginDependencyError(PluginLifecycleError):
    """Raised when plugin dependencies are not satisfied."""


class TGBFPlugin:
    log = logger
    MANIFEST: ClassVar[PluginManifest | None] = None
    requires: ClassVar[tuple[str, ...]] = tuple()

    def __init__(self, tgb: TelegramBot):
        # Parent that instantiated this plugin
        self._tgb = tgb

        # Set class name as name of this plugin
        self._name = type(self).__name__.lower()

        # All bot handlers for this plugin
        self._handlers: list[tuple[int, BaseHandler]] = []

        # Handler group of this plugin alone, set with its first handler
        self._group: int | None = None

        # All endpoints of this plugin
        self._endpoints: dict[str, Callable] = dict()
        self._scheduled_job_ids: set[str] = set()

        # Access to global config
        self._cfg_global = self._tgb.cfg

        # Access to plugin config
        try:
            self._cfg = ConfigManager(self.get_cfg_path() / self.get_cfg_name())
        except ConfigError as exc:
            raise PluginLifecycleError(self.name, f"Unable to load configuration: {exc}") from exc

        self._manifest_cache: PluginManifest | None = None

    async def __aenter__(self):
        """ Executes init() method. Make sure to return 'self' if you override it """
        await self.init()

        # Create global db tables for wallets
        for table in ("wallets", "accounts"):
            if not await self.table_exists_global(table):
                await self.exec_sql_global(await self.get_resource_global(f"create_{table}.sql"))

        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        """ This method gets executed after the plugin is loaded """
        pass

    async def init(self):
        method = inspect.currentframe().f_code.co_name
        raise NotImplementedError(f"Method '{method}' not implemented")

    async def cleanup(self):
        """ Overwrite this method if you want to clean something up
         before the plugin will be disabled """
        pass

    @property
    def tgb(self) -> TelegramBot:
        return self._tgb

    @property
    def name(self) -> str:
        """ Return the name of the current plugin """
        return self._name

    @property
    def handle(self) -> str:
        """ Return the command string that triggers the plugin """
        handle = self.cfg.get("handle")
        return handle.lower() if handle else self.name

    @property
    def category(self) -> str:
        """ Return the category of the plugin for the 'help' command """
        return self.cfg.get("category")

    @property
    def description(self) -> str:
        """ Return the description of the plugin """
        return self.cfg.get("description")

    @property
    def aliases(self) -> str:
        """ Return a list of aliases for this command """
        return self.cfg.get("aliases")

    @property
    def plugins(self) -> dict:
        """ Return a dict with all plugins: key = plugin name, value = plugin """
        return self.tgb.plugins

    @property
    def jobs(self) -> tuple[Job, ...]:
        """ Return a tuple with all currently active jobs """
        return self.tgb.bot.job_queue.jobs()

    @property
    def cfg_global(self) -> ConfigManager:
        """ Return the global configuration """
        return self._cfg_global

    @property
    def cfg(self) -> ConfigManager:
        """ Return the configuration for this plugin """
        return self._cfg

    @property
    def handlers(self) -> list[tuple[int, BaseHandler]]:
        """ Return a list of bot handlers for this plugin """
        return self._handlers

    @property
    def endpoints(self) -> dict[str, Callable]:
        """ Return a list of bot endpoints for this plugin """
        return self._endpoints

    @property
    def manifest(self) -> PluginManifest:
        """Return the resolved manifest for this plugin instance."""
        if self._manifest_cache is None:
            template = getattr(type(self), "MANIFEST", None)
            manifest = template.materialize(self) if isinstance(template, PluginManifest) else None

            if manifest is None:
                manifest = PluginManifest(
                    name=self.name,
                    description=self.description,
                    category=self.category,
                    requires=tuple(dict.fromkeys(dep.lower() for dep in getattr(type(self), "requires", tuple()) if dep)),
                )

            self._manifest_cache = manifest
        return self._manifest_cache

    async def add_handler(self, handler: BaseHandler, group: int = None):
        """ Will add bot handlers to this plugins list of handlers
         and also add them to the bot dispatcher """

        if group is None:
            if isinstance(handler, CallbackQueryHandler) and handler.pattern:
                group = 0
            else:
                # Only one handler of a group gets an update, so plugins must
                # not share one with a plugin that reads every message
                if self._group is None:
                    self._group = max(self.tgb.bot.handlers, default=0) + 1
                group = self._group

        self.tgb.bot.add_handler(handler, group)
        self.handlers.append((group, handler))

        self.log.info(f"Plugin '{self.name}': {type(handler).__name__} added to group {group}")

    async def remove_handler(self, handler: BaseHandler):
        """ Removed the given handler from the bot """

        for index, (g, h) in enumerate(self.handlers):
            if h == handler:
                self.tgb.bot.remove_handler(h, g)
                del self.handlers[index]
                break

        self.log.info(f"Plugin '{self.name}': {type(handler).__name__} removed")

    async def add_endpoint(self, name: str, action):
        """ Adds a webserver endpoint """

        self.tgb.web.add_endpoint(name, action)
        self.endpoints[name] = action

        self.log.info(f"Plugin '{self.name}': Endpoint '{name}' added")

    async def remove_endpoint(self, name: str):
        """ Remove an existing endpoint from webserver """

        self.tgb.web.remove_endpoint(name)
        del self.endpoints[name]

        self.log.info(f"Plugin '{self.name}': Endpoint '{name}' removed")

    # TODO: If not in private, remove after certain time
    async def get_info(self, replace: dict = None):
        """
        Return info about the command. Default resource '<plugin>.txt'
        will be loaded from the resource folder and if you provide a
        dict with '<placeholder>,<value>' entries then placeholders in
        the resource will be replaced with the corresponding <value>.

        The placeholders need to be wrapped in double curly brackets
        """

        usage = await self.get_resource(f"{self.name}.html")

        if usage:
            usage = usage.replace("{{handle}}", self.handle)

            if replace:
                for placeholder, value in replace.items():
                    usage = usage.replace(placeholder, str(value))

            return usage

        await self.notify(f'No usage info for plugin <b>{self.name}</b>')
        return f'{c.ERROR} Could not retrieve usage info'

    async def get_img(self, filename: str = None) -> BinaryIO | None:
        """ If 'filename' is supplied then the content of the file from
        the 'res' directory of the plugin will be returned. If it's
        empty then content of file <plugin_name>.png will be returned. """

        if not filename:
            filename = f'{self.name}.png'

        filepath = self.get_res_path() / filename

        if not filepath.is_file():
            await self.notify(f'File not found: {filepath}')
            return None

        return open(filepath, "rb")

    async def get_resource_global(self, filename):
        """ Return the content of the given file
        from the global resource directory """

        path = Path(Path.cwd() / c.DIR_RES / filename)
        return await self._get_resource_content(path)

    async def get_resource(self, filename, plugin=None):
        """ Return the content of the given file from
        the resource directory of the given plugin """

        path = os.path.join(self.get_res_path(plugin), filename)
        return await self._get_resource_content(path)

    async def _get_resource_content(self, path):
        """ Return the content of the file in the given path """

        try:
            with open(path, encoding="utf8") as f:
                return f.read()
        except Exception as e:
            self.log.bind(**error_context(e), handler='_get_resource_content').error('Resource content read failed')
            await self.notify(e)

    def run_repeating(self, callback, interval, first=0, last=None, data=None, name=None):
        """ Executes the provided callback function indefinitely.
        It will be executed every 'interval' (seconds) time. The
        created job will be returned by this method. If you want
        to stop the job, execute 'schedule_removal()' on it.

        The job will be added to the job queue and the default
        name of the job (if no 'name' provided) will be the name
        of the plugin plus some random data"""

        name = name if name else (self.name + "_" + utl.random_id())

        job = self.tgb.bot.job_queue.run_repeating(
            callback,
            interval,
            first=first,
            last=last,
            data=data,
            name=name)
        return self._track_scheduled_job(job)

    def run_once(self, callback, when, data=None, name=None):
        """ Executes the provided callback function only one time.
        It will be executed at the provided 'when' time. The
        created job will be returned by this method. If you want
        to stop the job before it gets executed, execute
        'schedule_removal()' on it.

        The job will be added to the job queue and the default
        name of the job (if no 'name' provided) will be the name
        of the plugin """

        job = self.tgb.bot.job_queue.run_once(
            callback,
            when,
            data=data,
            name=name if name else (self.name + "_" + utl.random_id()))
        return self._track_scheduled_job(job)

    def _track_scheduled_job(self, job: Job) -> Job:
        # One-shot jobs disappear from the queue after they finish.
        self._scheduled_job_ids.intersection_update(scheduled.id for scheduled in self.jobs)
        self._scheduled_job_ids.add(job.id)
        return job

    def cancel_scheduled_jobs(self) -> None:
        for job in self.jobs:
            if job.id in self._scheduled_job_ids:
                job.schedule_removal()
        self._scheduled_job_ids.clear()

    async def _get_kv(self, plugin: str, db_name: str) -> KeyValueStore:
        plugin = plugin or self.name
        if not db_name:
            db_name = plugin + ".kv"
        elif not db_name.lower().endswith(".kv"):
            db_name += ".kv"
        path = await asyncio.to_thread((self.get_dat_path(plugin=plugin) / db_name).resolve)
        return self.tgb.kv_stores.setdefault(path, KeyValueStore(path))

    async def kv_set(self, key, value, plugin="", db_name=""):
        store = await self._get_kv(plugin, db_name)
        return await asyncio.to_thread(store.set, key, value)

    async def kv_get(self, key, plugin="", db_name=""):
        store = await self._get_kv(plugin, db_name)
        return (await asyncio.to_thread(store.read)).get(str(key))

    async def kv_all(self, plugin="", db_name=""):
        store = await self._get_kv(plugin, db_name)
        return list(await asyncio.to_thread(store.read))

    async def kv_del(self, key, plugin="", db_name="", is_prefix: bool = False):
        store = await self._get_kv(plugin, db_name)
        return await asyncio.to_thread(store.delete, key, is_prefix)

    async def fetch_graphql(
            self,
            query: str,
            variables: dict = None,
            endpoint: str = None,
            headers: dict = None,
            timeout: float = 30.0
    ) -> dict:
        """
        Execute a GraphQL query and return the results.

        Args:
            query: The GraphQL query string
            variables: Optional variables for the query
            endpoint: GraphQL endpoint URL (falls back to config if not provided)
            headers: Optional additional headers
            timeout: Request timeout in seconds

        Returns:
            Dict containing the GraphQL response

        Raises:
            Exception: When the query fails
        """
        variables = variables or {}
        endpoint = endpoint or self.cfg_global.get('xian', 'graph_ql')

        # Prepare default headers
        default_headers = {'Content-Type': 'application/json'}
        if headers:
            default_headers.update(headers)

        payload = {
            'query': query,
            'variables': variables
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                        endpoint,
                        json=payload,
                        headers=default_headers,
                        timeout=aiohttp.ClientTimeout(total=timeout)
                ) as response:
                    result = await response.json()

                    # Check for HTTP error status
                    if response.status != 200:
                        raise Exception(f"GraphQL query failed with status code {response.status}")

                    # Check for GraphQL errors
                    if 'errors' in result:
                        raise Exception("GraphQL query returned errors")

                    return result

        except Exception as e:
            self.log.bind(**error_context(e), handler='fetch_graphql').error('GraphQL request failed')
            raise

    async def exec_sql_global(self, sql, *args, db_name=""):
        """ Execute raw SQL statement on the global
        database and return the result

        param: sql = the SQL query
        param: *args = arguments for the SQL query
        param: db_name = name of the database file

        Following data will be returned
        If error happens:
        {"success": False, "data": None}

        If no data available:
        {"success": True, "data": None}

        If database disabled:
        {"success": False, "data": "Database disabled"} """

        if db_name:
            if not db_name.lower().endswith(".db"):
                db_name += ".db"
        else:
            db_name = c.FILE_DAT

        db_path = Path.cwd() / c.DIR_DAT / db_name
        return await self._exec_on_db(db_path, sql, *args)

    async def exec_sql(self, sql, *args, plugin="", db_name=""):
        """ Execute raw SQL statement on database for given
        plugin and return the result.

        param: sql = the SQL query
        param: *args = arguments for the SQL query
        param: plugin = name of plugin that DB belongs too
        param: db_name = name of DB in case it's not the
        default (the name of the plugin)

        Following data will be returned
        If error happens:
        {"success": False, "data": None}

        If no data available:
        {"success": True, "data": None}

        If database disabled:
        {"success": False, "data": "Database disabled"} """

        if db_name:
            if not db_name.lower().endswith(".db"):
                db_name += ".db"
        else:
            if plugin:
                db_name = plugin + ".db"
            else:
                db_name = self.name + ".db"

        plugin = plugin if plugin else self.name
        db_path = Path(self.get_dat_path(plugin=plugin) / db_name)

        return await self._exec_on_db(db_path, sql, *args)

    async def _exec_on_db(self, db_path: Path, sql: str, *args) -> dict[str, Any]:
        """ Open database connection and execute SQL statement """

        res = {"data": None, "success": None}

        verb = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else "EMPTY"
        query_type = verb if verb in {"SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP"} else "OTHER"
        self.log.bind(query_type=query_type, arg_count=len(args)).debug("Executing database statement")

        try:
            # Create directory if it doesn't exist
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

            async with aiosqlite.connect(db_path, timeout=5) as con:
                cur = await con.cursor()
                await cur.execute(sql, args)
                res["data"] = await cur.fetchall()
                await con.commit()
                res["success"] = True
        except Exception as e:
            res["data"] = str(e)
            res["success"] = False
            incident = error_context(e)
            self.log.bind(**incident).error("Database statement failed")
            await self.notify(f"Database statement failed; incident_id={incident['incident_id']}")

        return res

    async def table_exists_global(self, table_name, db_name="") -> bool:
        """ Return TRUE if given table exists in global database, otherwise FALSE """

        if db_name:
            if not db_name.lower().endswith(".db"):
                db_name += ".db"
        else:
            db_name = c.FILE_DAT

        db_path = Path(Path.cwd() / c.DIR_DAT / db_name)
        return await self._db_table_exists(db_path, table_name)

    async def table_exists(self, table_name, plugin=None, db_name=None) -> bool:
        """ Return TRUE if given table exists in given plugin, otherwise FALSE """

        if db_name:
            if not db_name.lower().endswith(".db"):
                db_name += ".db"
        else:
            if plugin:
                db_name = plugin + ".db"
            else:
                db_name = self.name + ".db"

        plugin = plugin if plugin else self.name
        db_path = Path(self.get_dat_path(plugin=plugin) / db_name)

        return await self._db_table_exists(db_path, table_name)

    async def _db_table_exists(self, db_path, table_name) -> bool:
        """ Open connection to database and check if given table exists """

        if not db_path.is_file():
            return False

        exists = False
        statement = await self.get_resource_global("table_exists.sql")

        try:
            async with aiosqlite.connect(db_path) as con:
                cur = await con.cursor()
                await cur.execute(statement, [table_name])
                result = await cur.fetchone()
                if result:
                    exists = True
        except Exception as e:
            self.log.bind(**error_context(e), handler='_db_table_exists').error('Database table check failed')
            await self.notify(e)

        return exists

    def get_res_path(self, plugin=None) -> Path:
        """ Return path of resource directory for given plugin """
        plugin = plugin if plugin else self.name
        return Path(c.DIR_PLG, plugin, c.DIR_RES)

    def get_cfg_path(self, plugin=None) -> Path:
        """ Return path of configuration directory for the given plugin """
        plugin = plugin if plugin else self.name
        return Path(c.DIR_PLG / plugin / c.DIR_CFG)

    def get_cfg_name(self, plugin=None) -> Path:
        """ Return name of configuration file for given plugin """
        plugin = plugin if plugin else self.name
        return Path(plugin).with_suffix(c.CFG_EXT)

    def get_dat_path(self, plugin=None) -> Path:
        """ Return path of data directory for given plugin """
        plugin = plugin if plugin else self.name
        return Path(c.DIR_PLG, plugin, c.DIR_DAT)

    def get_plugin(self, plugin_name):
        """ Return the plugin with the given name """
        if plugin_name in self.plugins:
            return self.plugins[plugin_name]

    def is_enabled(self, plugin_name) -> bool:
        """ Return TRUE if the given plugin is enabled or FALSE otherwise """
        return plugin_name in self.plugins

    def is_private(self, message: Message) -> bool:
        """ Check if message was sent in a private chat or not """
        return message.chat.type == Chat.PRIVATE

    async def remove_msg_after(self, *messages: Message, after_secs):
        """ Remove a Telegram message after a given time """

        async def remove_msg_job(context: CallbackContext):
            param_lst = str(context.job.data).split("_")
            chat_id = param_lst[0]
            msg_id = int(param_lst[1])

            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
            except Exception as e:
                self.log.bind(**error_context(e), handler='remove_msg_job').error('Remove msg job failed')

        for message in messages:
            self.run_once(
                remove_msg_job,
                datetime.utcnow() + timedelta(seconds=after_secs),
                data=f"{message.chat_id}_{message.message_id}")

    async def notify(self, msg: str | Exception) -> bool:
        """ Admin in global config will get a message with the given text.
         Primarily used for exceptions but can be used with other inputs too. """

        if isinstance(msg, AccountError):
            return False  # the user's matter

        if isinstance(msg, Exception):
            incident = error_context(msg)
            self.log.bind(**incident).error("Plugin operation failed")
            msg = html.escape("Plugin operation failed; " + " ".join(f"{key}={value}" for key, value in incident.items()))

        admin = self.cfg_global.get('admin_tg_id')

        try:
            await self.tgb.bot.updater.bot.send_message(admin, f"{c.ALERT} {msg}")
        except Exception as e:
            self.log.bind(**error_context(e)).error("Admin notification delivery failed")
            return False

        return True

    @classmethod
    def logging(cls):
        """ Decorator for logging out 'update' object from bot """

        def decorator(func):
            @wraps(func)
            async def _logging(self, update: Update, context: CallbackContext, **kwargs):
                TGBFPlugin.log.bind(**update_context(update, func.__name__)).debug("Handling update")
                current_message.set(getattr(update, "effective_message", None))

                try:
                    if asyncio.iscoroutinefunction(func):
                        return await func(self, update, context, **kwargs)
                    else:
                        return func(self, update, context, **kwargs)
                except SharedSenderError as e:
                    await update.effective_message.reply_text(f"{c.ERROR} {e}")

            return _logging
        return decorator

    @classmethod
    def private(cls, hidden: bool = False, remove_after: int = 10):
        """ Decorator for methods that need to be run in a private chat with the bot """

        def decorator(func):
            @wraps(func)
            async def _private(self, update: Update, context: CallbackContext, **kwargs):
                if (await context.bot.get_chat(update.effective_chat.id)).type == Chat.PRIVATE:
                    if asyncio.iscoroutinefunction(func):
                        return await func(self, update, context, **kwargs)
                    else:
                        return func(self, update, context, **kwargs)

                if (not hidden) and update.message:
                    name = context.bot.username if context.bot.username else context.bot.name
                    msg = f"{c.ERROR} Use this command in a chat with the bot @{name}"
                    reply = await update.message.reply_text(msg)

                    if remove_after:
                        await self.remove_msg_after(update.message, reply, after_secs=remove_after)

            return _private
        return decorator

    @classmethod
    def public(cls, hidden: bool = False):
        """ Decorator for methods that need to be run in a public group """

        def decorator(func):
            @wraps(func)
            async def _public(self, update: Update, context: CallbackContext, **kwargs):
                if (await context.bot.get_chat(update.effective_chat.id)).type != Chat.PRIVATE:
                    if asyncio.iscoroutinefunction(func):
                        return await func(self, update, context, **kwargs)
                    else:
                        return func(self, update, context, **kwargs)

                if (not hidden) and update.message:
                    msg = f"{c.ERROR} Can only be used in a public chat"
                    await update.message.reply_text(msg)

            return _public
        return decorator

    @classmethod
    def owner(cls, hidden: bool = False):
        """
        Decorator that executes the method only if the user is a bot admin.

        The user ID that triggered the command has to be in 'admin_tg_id'
        of the global config file 'global.json' or in the ["admins"] list
        of the currently used plugin config file.
        """

        def decorator(func):
            @wraps(func)
            async def _owner(self, update: Update, context: CallbackContext, **kwargs):
                user_id = update.effective_user.id

                plg_admins = self.cfg.get("admins")
                plg_admins = plg_admins if isinstance(plg_admins, list) else []

                global_admin = self.cfg_global.get("admin_tg_id")

                if user_id in plg_admins or user_id == global_admin:
                    if asyncio.iscoroutinefunction(func):
                        return await func(self, update, context, **kwargs)
                    else:
                        return func(self, update, context, **kwargs)

                if (not hidden) and update.message:
                    msg = f"{c.ERROR} Can only be used by the owner"
                    await update.message.reply_text(msg)

            return _owner
        return decorator

    @classmethod
    def dependency(cls):
        """ Decorator that executes a method only if the mentioned
        plugins in the config file of the current plugin are enabled """

        def decorator(func):
            @wraps(func)
            async def _dependency(self, update: Update, context: CallbackContext, **kwargs):
                dependencies = self.cfg.get("dependency")
                dependencies = dependencies if isinstance(dependencies, list) else []

                for dependency in dependencies:
                    if dependency.lower() not in self.plugins:
                        msg = f"{c.ERROR} Plugin '{self.name}' is missing dependency '{dependency}'"
                        await update.message.reply_text(msg)
                        return

                if asyncio.iscoroutinefunction(func):
                    return await func(self, update, context, **kwargs)
                else:
                    return func(self, update, context, **kwargs)

            return _dependency
        return decorator

    @classmethod
    def send_typing(cls):
        """ Decorator for sending typing notification in the Telegram chat """

        def decorator(func):
            @wraps(func)
            async def _send_typing(self, update, context, **kwargs):
                # Make sure that edited messages will not trigger any functionality
                if not update.edited_message:
                    try:
                        await context.bot.send_chat_action(
                            chat_id=update.effective_chat.id,
                            action=ChatAction.TYPING)
                    except:
                        pass

                if asyncio.iscoroutinefunction(func):
                    return await func(self, update, context, **kwargs)
                else:
                    return func(self, update, context, **kwargs)

            return _send_typing
        return decorator

    @classmethod
    def blacklist(cls, hidden: bool = False, dm: bool = False):
        """ Decorator to check whether a command can be executed in the given
         chat or not. If the current chat ID is part of the 'blacklist' list
         in the plugins config file then the command will not be executed. """

        def decorator(func):
            @wraps(func)
            async def _blacklist(self, update: Update, context: CallbackContext, **kwargs):
                group_id = update.effective_chat.id
                thread_id = update.effective_message.message_thread_id

                blacklist = self.cfg.get("blacklist")
                blacklist = blacklist if blacklist else []

                try:
                    is_blacklisted = any(
                        entry["group"] == group_id and
                        ("thread" not in entry or entry["thread"] == thread_id)
                        for entry in blacklist
                    )

                    if not is_blacklisted or (dm and (await context.bot.get_chat(group_id)).type == Chat.PRIVATE):
                        if asyncio.iscoroutinefunction(func):
                            return await func(self, update, context, **kwargs)
                        return func(self, update, context, **kwargs)
                    elif not hidden:
                        name = context.bot.username or context.bot.name
                        msg = self.cfg.get("blacklist_msg").replace("{{name}}", name)
                        reply = await update.message.reply_text(msg, disable_web_page_preview=True)
                        await self.remove_msg_after(update.message, reply, after_secs=5)
                except:
                    pass

            return _blacklist
        return decorator

    @classmethod
    def whitelist(cls, hidden: bool = False, dm: bool = True):
        """ Decorator to check whether a command can be executed in the given
         chat or not. If the current chat ID is part of the 'whitelist' list
         in the plugins config file then the command will be executed. """

        def decorator(func):
            @wraps(func)
            async def _whitelist(self, update: Update, context: CallbackContext, **kwargs):
                group_id = update.effective_chat.id
                thread_id = update.effective_message.message_thread_id

                whitelist = self.cfg.get("whitelist")
                whitelist = whitelist if whitelist else []

                try:
                    is_whitelisted = any(
                        entry["group"] == group_id and
                        ("thread" not in entry or entry["thread"] == thread_id)
                        for entry in whitelist
                    )

                    if not is_whitelisted and dm:
                        if (await context.bot.get_chat(group_id)).type == Chat.PRIVATE:
                            is_whitelisted = True

                    if is_whitelisted:
                        if asyncio.iscoroutinefunction(func):
                            return await func(self, update, context, **kwargs)
                        return func(self, update, context, **kwargs)
                    elif not hidden:
                        name = context.bot.username or context.bot.name
                        msg = self.cfg.get("whitelist_msg").replace("{{name}}", name)
                        reply = await update.message.reply_text(msg, disable_web_page_preview=True)
                        await self.remove_msg_after(update.message, reply, after_secs=5)
                except:
                    pass

            return _whitelist
        return decorator

    async def _strict_network(self, node: str | None, chain_id: str | None) -> XianAsync | None:
        """The client of a network that takes only new keys, None for one that takes old keys."""
        must_be_strict = node is None and pinned_strict()
        if not (must_be_strict or node or self.cfg_global.get("xian", "node")):
            return None
        client = await self.get_xian(node, chain_id)
        # No network goes back to old keys, so the node has to say it only once.
        if client.chain_id in self.tgb.strict_chains:
            return client
        policy = await client.get_state("_accounts", "policy")
        if policy is None or committed_policy_version(policy) != 2:
            if must_be_strict:
                raise RuntimeError("XIAN_ACCOUNT_POLICY_VERSION is 2, but the network of the node takes old keys")
            return None
        await require_synced(client, client.chain_id)
        self.tgb.strict_chains.add(client.chain_id)
        return client

    async def get_wallet(self, user_id, db_name="global.db", node: str = None, chain_id: str = None):
        """ Return the wallet of the user on the given network, by default the bot's.
        If none exists then it will be created, which costs nothing. Its keys
        are stored encrypted (see wallet_crypto). """

        if user_id in SHARED_SENDERS:
            raise SharedSenderError()

        if getattr(self.tgb, "wallet_cipher", None) is None:
            raise RuntimeError("Wallet encryption key is not configured")

        # Check if user already has a wallet
        sql = await self.get_resource_global("select_wallet.sql")
        res = await self.exec_sql_global(sql, user_id, db_name=db_name)
        if not res["success"]:
            raise RuntimeError("Wallet lookup failed")
        row = res["data"][0] if res["data"] else None

        backup_dir = os.getenv("XIAN_BOT_ACTIVE_BACKUP_DIR")
        if row and backup_dir:
            wallet = user_wallet(row[1], None, self.cfg_global.get("xian", "chain_id"))
            return await verify_hybrid_wallet(await self.get_xian(), wallet)

        network = await self._strict_network(node, chain_id)
        if network is not None:
            return await self._get_account(user_id, network, row, db_name)
        if backup_dir:
            raise RuntimeError("Provision a hybrid account and its active backup before use")
        return await self._get_old_wallet(user_id, row, db_name)

    async def _get_old_wallet(self, user_id: int, row: tuple | None, db_name: str) -> Wallet:
        """ The Ed25519 wallet of a user, for networks that take such keys """

        cipher = self.tgb.wallet_cipher
        if row:
            return user_wallet(row[1], cipher.decrypt(user_id, row[2]), self.cfg_global.get("xian", "chain_id"))

        # Create new wallet
        wallet = Wallet()

        # Save wallet to database
        saved = await self.exec_sql_global(
            await self.get_resource_global("insert_wallet.sql"),
            user_id,
            wallet.public_key,
            cipher.encrypt(user_id, wallet.private_key),
            db_name=db_name)
        if not saved["success"]:
            raise RuntimeError("Wallet creation failed")

        # A simultaneous first request may have inserted another key. Return
        # only the canonical persisted identity, never the losing candidate.
        sql = await self.get_resource_global("select_wallet.sql")
        persisted = await self.exec_sql_global(sql, user_id, db_name=db_name)
        if not persisted["success"] or not persisted["data"]:
            raise RuntimeError("Wallet lookup failed after creation")
        wallet = Wallet(cipher.decrypt(user_id, persisted["data"][0][2]))

        self.log.info(f'Address {wallet.public_key} created for user ID {user_id}')
        return wallet

    async def _stored_account(self, user_id: int, chain_id: str, db_name: str) -> StoredAccount | None:
        sql = await self.get_resource_global("select_account.sql")
        found = await self.exec_sql_global(sql, chain_id, user_id, db_name=db_name)
        if not found["success"]:
            raise RuntimeError("Wallet lookup failed")
        return StoredAccount(chain_id, user_id, *found["data"][0]) if found["data"] else None

    async def _get_account(self, user_id: int, client: XianAsync, old: tuple | None, db_name: str) -> UserWallet:
        """ The account of a user on a strict network """

        cipher = self.tgb.wallet_cipher
        stored = await self._stored_account(user_id, client.chain_id, db_name)
        if stored and (stored.origin == NEW or (client.chain_id, stored.address) in self.tgb.upgraded_addresses):
            return UserWallet(stored, cipher)

        old_address = await self._kept_address(client, user_id, stored, old)
        if stored is None or old_address is None:
            stored = await self._store_account(create_account(client.chain_id, user_id, cipher, old_address), db_name)
        return UserWallet(stored, cipher)

    async def _kept_address(self, client: XianAsync, user_id: int, stored: StoredAccount | None, old: tuple | None) -> str | None:
        """ The old address of a user if it goes on: it has the keys of the bot already, or the network lists
        it. None if there is none, if its user upgraded it elsewhere, or if the upgrade is closed. """

        address = self._old_address(user_id, old) if old else None
        if stored and stored.address != address:
            raise RuntimeError(f"Wallet of user {user_id} does not match its address")
        record = UserWallet(stored, self.tgb.wallet_cipher).public_record if stored else None
        return address if address and await can_keep(client, address, record) else None

    def _old_address(self, user_id: int, row: tuple) -> str:
        address = Wallet(self.tgb.wallet_cipher.decrypt(user_id, row[2])).public_key
        if address != row[1]:
            raise RuntimeError(f"Wallet of user {user_id} does not match its address")
        return address

    async def _store_account(self, made: StoredAccount, db_name: str) -> StoredAccount:
        """ Return only what was stored and read back, so nobody pays to an address without keys """

        saved = await self.exec_sql_global(
            await self.get_resource_global("insert_account.sql"),
            made.chain_id, made.user_id, made.origin, made.address, made.seed, db_name=db_name)
        if not saved["success"]:
            raise RuntimeError("Wallet creation failed")
        stored = await self._stored_account(made.user_id, made.chain_id, db_name)
        if stored is None or stored.origin != made.origin:
            raise RuntimeError("Wallet lookup failed after creation")
        self.log.info(f'Address {stored.address} stored for user ID {made.user_id}')
        return stored

    async def get_xian(self, node: str = None, chain_id: str = None, wallet: Wallet = None) -> XianAsync:
        """ Return a Xian Network node instance """

        global_node = self.cfg_global.get('xian', 'node')
        if node is None:
            node = global_node
        if chain_id is None and node == global_node:
            chain_id = self.cfg_global.get('xian', 'chain_id')

        xian = SharedXian(
            node, chain_id, wallet, session=await self.tgb.get_xian_session(),
            config=XianClientConfig(vm_profile="xian_vm_v2"), nonce_states=self.tgb.nonce_states,
            upgrade=self.upgrade_address,
        )

        if chain_id is None:
            await xian.ensure_chain_id()
            if global_node == node:
                self.cfg_global.set(xian.chain_id, 'xian', 'chain_id')

        return xian

    async def upgrade_address(self, client: XianAsync, call: tuple[str, str, dict] | None) -> None:
        """ Make sure that an old address has its new keys before it signs this call, None if the
        operator upgrades it. Every other account just sends: its first transaction carries the keys """

        account, key = client.wallet.stored, (client.chain_id, client.wallet.public_key)
        if account.origin == NEW:
            return
        async with self.tgb.upgrade_locks.setdefault(key, asyncio.Lock()):
            if key in self.tgb.upgraded_addresses:
                return
            if not await has_new_keys(client):
                await self._upgrade_address(client, account, call)
            self.tgb.upgraded_addresses.add(key)

    async def _upgrade_address(self, client: XianAsync, account: StoredAccount, call: tuple[str, str, dict] | None) -> None:
        cipher = self.tgb.wallet_cipher
        wallet = await self.exec_sql_global(await self.get_resource_global("select_wallet.sql"), account.user_id)
        if not wallet["success"]:
            raise RuntimeError("Wallet lookup failed")
        old_key = cipher.decrypt(account.user_id, wallet["data"][0][2])
        try:
            await Upgrade(client, call).run(account.master(cipher), old_key, self._tell)
        except RefusedError as e:
            await self.notify(html.escape(e.operator_text))
            raise

    async def _tell(self, text: str) -> None:
        """ Say a word to whoever sent the command that runs now """

        message = current_message.get(None)
        if message is None:
            return
        try:
            await message.reply_text(text)
        except Exception as e:
            self.log.bind(**error_context(e), handler='_tell').warning('Message not delivered')

    async def confirm_tx(self, client: XianAsync, submission: TransactionSubmission,
                         callback: Callable | None = None) -> tuple[bool | None, Any]:
        result = await confirm_submission(client, submission)
        if callback:
            callback_result = callback(success=result[0], result=result[1])
            if inspect.isawaitable(callback_result):
                await callback_result
        return result
