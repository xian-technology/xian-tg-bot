import asyncio
import gc
import json
from decimal import Decimal

import websockets
from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_py.transaction import decode_str

import constants as con
import utils as utl
from logging_setup import error_context
from plugin import TGBFPlugin
from transactions import trade_amount


class Buybot(TGBFPlugin):
    """Plugin for monitoring and displaying DEX transactions"""

    websocket_task: asyncio.Task[None] | None = None

    async def init(self):
        # Load configuration with proper defaults to avoid None values
        self.watched_chats = self.cfg.get("watched_chats") or []
        self.watched_contracts = self.cfg.get("watched_contracts") or ["con_dex_v2"]
        self.watched_functions = self.cfg.get("watched_functions") or [
            "swapExactTokenForTokenSupportingFeeOnTransferTokens",
            "swapExactTokenForToken",
            "swapTokenForExactToken"
        ]

        # Cache for token symbols and pair information
        self.token_symbols_cache = {}
        self.pair_info_cache = {}

        # Add command handler for managing the buybot
        await self.add_handler(CommandHandler(self.handle, self.buybot_callback, block=False))

        # Start websocket connection for event listening
        self.websocket_task = asyncio.create_task(self.websocket_loop())

    async def cleanup(self) -> None:
        if self.websocket_task is not None:
            self.websocket_task.cancel()
            await asyncio.gather(self.websocket_task, return_exceptions=True)
            self.websocket_task = None

    @TGBFPlugin.logging()
    @TGBFPlugin.send_typing()
    @TGBFPlugin.owner()
    async def buybot_callback(self, update: Update, context: CallbackContext):
        """Handle buybot command to manage settings"""
        if not update.message:
            return

        # Ensure our lists are initialized
        if self.watched_chats is None:
            self.watched_chats = []
        if self.watched_contracts is None:
            self.watched_contracts = ["con_dex_v2"]
        if self.watched_functions is None:
            self.watched_functions = ["swapExactTokenForTokenSupportingFeeOnTransferTokens",
                                      "swapExactTokenForToken",
                                      "swapTokenForExactToken"]

        if not context.args:
            await update.message.reply_text(await self.get_info())
            return

        subcommand = context.args[0].lower()

        # Get current chat_id and thread_id if in a topic
        chat_id = update.effective_chat.id
        thread_id = update.message.message_thread_id

        if subcommand == 'start':
            # Parse optional minimum value
            min_value = None
            if len(context.args) > 1:
                try:
                    min_value = float(context.args[1])
                    if min_value <= 0:
                        await update.message.reply_text(f"{con.ERROR} Minimum value must be greater than 0")
                        return
                except ValueError:
                    await update.message.reply_text(f"{con.ERROR} Invalid minimum value. Please provide a number.")
                    return

            # Create a chat entry that includes chat_id, thread_id (if in topic), and min_value (if specified)
            chat_entry = {"chat_id": chat_id}
            if thread_id:
                chat_entry["thread_id"] = thread_id
            if min_value is not None:
                chat_entry["min_value"] = min_value

            # Check if chat is already in the watched chats
            is_watched = False
            existing_index = -1
            for i, existing_entry in enumerate(self.watched_chats):
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        is_watched = True
                        existing_index = i
                        break

            # Add or update current chat/thread in watched chats
            if not is_watched:
                self.watched_chats.append(chat_entry)
                min_text = f" (min: {min_value} XIAN)" if min_value else ""
                await update.message.reply_text(f"{con.DONE} Buy-bot started in this " +
                                                ("topic" if thread_id else "chat") + min_text)
                self.cfg.set(self.watched_chats, "watched_chats")
            else:
                # Update existing entry with new min_value if provided
                if min_value is not None:
                    self.watched_chats[existing_index]["min_value"] = min_value
                    self.cfg.set(self.watched_chats, "watched_chats")
                    await update.message.reply_text(f"{con.DONE} Updated minimum value to {min_value} XIAN for this " +
                                                    ("topic" if thread_id else "chat"))
                else:
                    await update.message.reply_text(f"{con.INFO} Buy-bot already active in this " +
                                                    ("topic" if thread_id else "chat"))

        elif subcommand == 'stop':
            # Find and remove the current chat/thread from watched chats
            removed = False
            for i, existing_entry in enumerate(self.watched_chats.copy()):
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        self.watched_chats.pop(i)
                        removed = True
                        break

            if removed:
                await update.message.reply_text(f"{con.DONE} Buy-bot stopped in this " +
                                                ("topic" if thread_id else "chat"))
                self.cfg.set(self.watched_chats, "watched_chats")
            else:
                await update.message.reply_text(f"{con.INFO} Buy-bot not active in this " +
                                                ("topic" if thread_id else "chat"))

        elif subcommand == 'setmin' and len(context.args) > 1:
            # Set minimum value for current chat/thread
            try:
                min_value = float(context.args[1])
                if min_value <= 0:
                    await update.message.reply_text(f"{con.ERROR} Minimum value must be greater than 0")
                    return
            except ValueError:
                await update.message.reply_text(f"{con.ERROR} Invalid minimum value. Please provide a number.")
                return

            # Find and update the current chat/thread
            updated = False
            for i, existing_entry in enumerate(self.watched_chats):
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        self.watched_chats[i]["min_value"] = min_value
                        updated = True
                        break

            if updated:
                self.cfg.set(self.watched_chats, "watched_chats")
                await update.message.reply_text(f"{con.DONE} Set minimum value to {min_value} XIAN for this " +
                                                ("topic" if thread_id else "chat"))
            else:
                await update.message.reply_text(f"{con.ERROR} Buy-bot not active in this " +
                                                ("topic" if thread_id else "chat") + ". Use 'start' first.")

        elif subcommand == 'getmin':
            # Get minimum value for current chat/thread
            min_value = None
            for existing_entry in self.watched_chats:
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        min_value = existing_entry.get("min_value")
                        break

            if min_value is not None:
                await update.message.reply_text("Minimum value for this " +
                                                ("topic" if thread_id else "chat") + f": {min_value} XIAN")
            else:
                await update.message.reply_text("No minimum value set for this " +
                                                ("topic" if thread_id else "chat"))

        elif subcommand == 'status':
            # Check if this chat/thread is being watched
            is_active = False
            min_value = None
            for existing_entry in self.watched_chats:
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        is_active = True
                        min_value = existing_entry.get("min_value")
                        break

            status = f"{con.GREEN} Active" if is_active else f"{con.RED} Inactive"
            contracts = ", ".join(self.watched_contracts)
            functions = ", ".join(f for f in self.watched_functions)
            min_text = f"\nMinimum Value: {min_value} XIAN" if min_value is not None else "\nMinimum Value: Not set"

            msg = (
                f"<b>Buy-Bot Status</b>\n\n"
                f"Status: {status}{min_text}\n"
                f"Watched Contracts: <code>{contracts}</code>\n"
                f"Watched Functions: <code>{functions}</code>\n"
                f"Total Active Chats: {len(self.watched_chats)}"
            )
            await update.message.reply_text(msg)

        # Rest of the method remains the same
        elif subcommand == 'add' and len(context.args) > 1:
            # Add contract or function to watch
            item_type = context.args[1].lower()
            if item_type == 'contract' and len(context.args) > 2:
                contract = context.args[2]
                if contract not in self.watched_contracts:
                    self.watched_contracts.append(contract)
                    self.cfg.set(self.watched_contracts, "watched_contracts")
                    await update.message.reply_text(f"{con.DONE} Added contract {contract} to watchlist")
                else:
                    await update.message.reply_text(f"{con.INFO} Contract {contract} already in watchlist")
            elif item_type == 'function' and len(context.args) > 2:
                function = context.args[2]
                if function not in self.watched_functions:
                    self.watched_functions.append(function)
                    self.cfg.set(self.watched_functions, "watched_functions")
                    await update.message.reply_text(f"{con.DONE} Added function {function} to watchlist")
                else:
                    await update.message.reply_text(f"{con.INFO} Function {function} already in watchlist")
            else:
                await update.message.reply_text(await self.get_info())

        elif subcommand == 'remove' and len(context.args) > 1:
            # Remove contract or function from watch
            item_type = context.args[1].lower()
            if item_type == 'contract' and len(context.args) > 2:
                contract = context.args[2]
                if contract in self.watched_contracts:
                    self.watched_contracts.remove(contract)
                    self.cfg.set(self.watched_contracts, "watched_contracts")
                    await update.message.reply_text(f"{con.DONE} Removed contract {contract} from watchlist")
                else:
                    await update.message.reply_text(f"{con.INFO} Contract {contract} not in watchlist")
            elif item_type == 'function' and len(context.args) > 2:
                function = context.args[2]
                if function in self.watched_functions:
                    self.watched_functions.remove(function)
                    self.cfg.set(self.watched_functions, "watched_functions")
                    await update.message.reply_text(f"{con.DONE} Removed function {function} from watchlist")
                else:
                    await update.message.reply_text(f"{con.INFO} Function {function} not in watchlist")
            else:
                await update.message.reply_text(await self.get_info())

        elif subcommand == 'addtoken' and len(context.args) > 1:
            # Add token filter for current chat/thread
            token_symbol = context.args[1].upper()

            # Find and update the current chat/thread
            updated = False
            for i, existing_entry in enumerate(self.watched_chats):
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        # Add to existing token list or create new one
                        if "allowed_tokens" not in self.watched_chats[i]:
                            self.watched_chats[i]["allowed_tokens"] = []
                        if token_symbol not in self.watched_chats[i]["allowed_tokens"]:
                            self.watched_chats[i]["allowed_tokens"].append(token_symbol)
                            updated = True
                        break

            if updated:
                self.cfg.set(self.watched_chats, "watched_chats")
                await update.message.reply_text(f"{con.DONE} Added {token_symbol} to allowed tokens for this " +
                                                ("topic" if thread_id else "chat"))
            else:
                await update.message.reply_text(f"{con.ERROR} Buy-bot not active in this " +
                                                ("topic" if thread_id else "chat") + ". Use 'start' first.")

        elif subcommand == 'removetoken' and len(context.args) > 1:
            # Remove token filter for current chat/thread
            token_symbol = context.args[1].upper()

            # Find and update the current chat/thread
            updated = False
            for i, existing_entry in enumerate(self.watched_chats):
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        allowed_tokens = self.watched_chats[i].get("allowed_tokens", [])
                        if token_symbol in allowed_tokens:
                            allowed_tokens.remove(token_symbol)
                            updated = True
                        break

            if updated:
                self.cfg.set(self.watched_chats, "watched_chats")
                await update.message.reply_text(f"{con.DONE} Removed {token_symbol} from allowed tokens for this " +
                                                ("topic" if thread_id else "chat"))
            else:
                await update.message.reply_text(f"{con.INFO} {token_symbol} was not in the allowed tokens list")

        elif subcommand == 'listtokens':
            # List allowed tokens for current chat/thread
            allowed_tokens = None
            for existing_entry in self.watched_chats:
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        allowed_tokens = existing_entry.get("allowed_tokens")
                        break

            if allowed_tokens:
                token_list = ", ".join(allowed_tokens)
                await update.message.reply_text("Allowed tokens for this " +
                                                ("topic" if thread_id else "chat") + f": {token_list}")
            else:
                await update.message.reply_text("No token filtering active - showing all tokens for this " +
                                                ("topic" if thread_id else "chat"))

        elif subcommand == 'clearfilter':
            # Remove all token filtering for current chat/thread
            updated = False
            for i, existing_entry in enumerate(self.watched_chats):
                if isinstance(existing_entry, dict) and existing_entry.get("chat_id") == chat_id:
                    if existing_entry.get("thread_id") == thread_id:
                        if "allowed_tokens" in self.watched_chats[i]:
                            del self.watched_chats[i]["allowed_tokens"]
                            updated = True
                        break

            if updated:
                self.cfg.set(self.watched_chats, "watched_chats")
                await update.message.reply_text(f"{con.DONE} Cleared token filter - now showing all tokens for this " +
                                                ("topic" if thread_id else "chat"))
            else:
                await update.message.reply_text(f"{con.INFO} No token filter was active for this " +
                                                ("topic" if thread_id else "chat"))

        else:
            await update.message.reply_text(await self.get_info())

    async def websocket_loop(self):
        """Establish WebSocket connection to listen for DEX events"""
        retry_attempts = 0
        max_retries = 5
        base_wait_time = 1

        while True:
            try:
                self.log.info('Initiating buybot websocket connection...')

                # Get node URL from global config
                uri = self.cfg_global.get('xian', 'node')

                if uri.startswith('https://'):
                    uri = uri.replace('https://', 'wss://')
                elif uri.startswith('http://'):
                    uri = uri.replace('http://', 'ws://')
                else:
                    self.log.error("Unsupported URI scheme in node URL.")
                    return

                uri += '/websocket'

                async with websockets.connect(uri) as ws:
                    await self.on_open(ws)
                    try:
                        async for message in ws:
                            await self.on_message(message)
                            # Reset retry attempts on successful message
                            retry_attempts = 0
                    except websockets.ConnectionClosed as e:
                        self.log.bind(**error_context(e), handler='websocket_loop').warning('Websocket loop failed')
            except Exception as e:
                self.log.bind(**error_context(e), handler='websocket_loop').error('Websocket loop failed')
                gc.collect()

                retry_attempts += 1
                if retry_attempts > max_retries:
                    self.log.error('Max retries reached. Stopping buybot websocket loop.')
                    break

                # Exponential backoff, cap at 60 seconds
                wait_secs = min(base_wait_time * (2 ** (retry_attempts - 1)), 60)
                self.log.bind(**error_context(e), handler='websocket_loop').info('Websocket loop failed')
                await asyncio.sleep(wait_secs)

    async def on_open(self, ws):
        """Handle WebSocket connection open"""
        self.log.info("Buybot websocket connection opened")

        # Subscribe to Tx events
        subscribe_message = {
            "jsonrpc": "2.0",
            "method": "subscribe",
            "id": 0,
            "params": {
                "query": "tm.event='Tx'"
            }
        }

        await ws.send(json.dumps(subscribe_message))
        self.log.info("Sent subscription message for Tx events")

    async def on_message(self, msg):
        """Process incoming WebSocket messages"""
        try:
            # Parse the message
            msg_json = json.loads(msg)

            if not msg_json.get('result'):
                return

            # Process transaction data
            await self.process_transaction(msg_json['result'])

        except Exception as e:
            self.log.bind(**error_context(e), handler='on_message').error('On message failed')
            await self.notify(e)

    async def process_transaction(self, tx_data):
        """Notify from the successful, committed swap amounts."""
        try:
            tx = tx_data.get("data", {}).get("value", {}).get("TxResult", {}).get("result", {})
            if "data" not in tx or tx.get("code", 0) != 0:
                return
            receipt = json.loads(decode_str(tx["data"]))
            if not isinstance(receipt, dict) or receipt.get("status") != 0:
                return

            hashes = tx_data.get("events", {}).get("tx.hash", [])
            tx_hash = next(iter(hashes), None) if isinstance(hashes, list) else hashes
            for event in receipt.get("events", []):
                if await self._notify_swap_event(event, tx_hash):
                    return

            await self._notify_legacy_call(receipt, tx_hash)
        except Exception as error:
            self.log.bind(**error_context(error), handler="process_transaction").error(
                "Process transaction failed"
            )
            await self.notify(error)

    async def _notify_swap_event(self, event, tx_hash):
        if event.get("caller") not in self.watched_contracts or event.get("event") != "Swap":
            return False
        indexed = event.get("data_indexed", {})
        pair_id = indexed.get("pair")
        recipient = indexed.get("to")
        # Intermediate routes can send their output to another pair ID.
        if type(pair_id) is not int or not isinstance(recipient, str):
            return False
        amounts = self._swap_amounts(event.get("data", {}))
        if amounts is None:
            return False
        pair = await self.get_pair_tokens(pair_id)
        if pair is None:
            return False
        source_index, amount_in, amount_out = amounts
        await self.send_dex_notification(
            pair, pair[source_index], amount_in, amount_out, recipient, tx_hash,
        )
        return True

    async def _notify_legacy_call(self, receipt, tx_hash):
        contract = receipt.get("contract")
        if (
            isinstance(contract, dict)
            and contract.get("name") in self.watched_contracts
            and receipt.get("function") in self.watched_functions
        ):
            arguments = receipt.get("kwargs", {})
            pair = await self.get_pair_tokens(arguments.get("pair"))
            if pair:
                await self.send_dex_notification(
                    pair, arguments.get("src"), trade_amount(arguments.get("amountIn", 0)),
                    trade_amount(arguments.get("amountOutMin", 0)),
                    arguments.get("to", "Unknown"), tx_hash,
                )

    @staticmethod
    def _swap_amounts(data):
        in0 = trade_amount(data.get("amount0In", 0))
        in1 = trade_amount(data.get("amount1In", 0))
        out0 = trade_amount(data.get("amount0Out", 0))
        out1 = trade_amount(data.get("amount1Out", 0))
        if in0 > 0 and out1 > 0 and in1 == out0 == 0:
            return 0, in0, out1
        if in1 > 0 and out0 > 0 and in0 == out1 == 0:
            return 1, in1, out0
        return None

    async def get_token_symbol(self, contract_address):
        """Get token symbol with caching for better performance"""
        if contract_address in self.token_symbols_cache:
            return self.token_symbols_cache[contract_address]

        # Special case for currency contract
        if contract_address.lower() == "currency":
            self.token_symbols_cache[contract_address] = "XIAN"
            return "XIAN"

        try:
            # Get token symbol from blockchain
            xian = await self.get_xian()
            ticker = await xian.get_state(
                contract_address,
                'metadata',
                'token_symbol'
            )

            if ticker:
                # Cache the result
                self.token_symbols_cache[contract_address] = ticker
                return ticker

            # Fallback to formatted contract name
            fallback = contract_address.replace("con_", "").upper()
            self.token_symbols_cache[contract_address] = fallback
            return fallback

        except Exception as e:
            self.log.bind(**error_context(e), handler='get_token_symbol').debug('Get token symbol failed')
            fallback = contract_address.replace("con_", "").upper()
            return fallback

    async def get_pair_tokens(self, pair_id):
        """Get token contracts for a pair by querying the blockchain directly"""
        if pair_id in self.pair_info_cache:
            return self.pair_info_cache[pair_id]

        try:
            xian = await self.get_xian()

            # Query the pair contract to get token0 and token1
            token0 = await xian.get_state('con_pairs', 'pairs', str(pair_id), 'token0')
            token1 = await xian.get_state('con_pairs', 'pairs', str(pair_id), 'token1')

            if token0 and token1:
                # Get symbols for both tokens
                symbol0 = await self.get_token_symbol(token0)
                symbol1 = await self.get_token_symbol(token1)

                pair_info = (token0, token1, symbol0, symbol1)
                # Cache the result
                self.pair_info_cache[pair_id] = pair_info
                return pair_info

        except Exception as e:
            self.log.bind(**error_context(e), handler='get_pair_tokens').debug('Get pair tokens failed')

        return None

    async def get_pair_info(self, pair_id):
        """Get information about a trading pair - now uses blockchain lookup"""
        return await self.get_pair_tokens(pair_id)

    async def get_token_for_pair(self, pair_id, is_source=True):
        """Get token contract for a pair ID - now uses blockchain lookup"""
        pair_info = await self.get_pair_tokens(pair_id)

        if pair_info:
            token0, token1, _, _ = pair_info
            return token0 if is_source else token1

        return "Unknown"

    @staticmethod
    def _buy_direction(pair, source):
        token0, token1, symbol0, symbol1 = pair
        if source == token0:
            target, spent_token, got_token = token1, symbol0, symbol1
        elif source == token1:
            target, spent_token, got_token = token0, symbol1, symbol0
        else:
            return None

        is_xusdc_pair = {source, target} == {"currency", "con_usdc"}
        is_buy = target == "currency" if is_xusdc_pair else source == "currency"
        if is_buy:
            return is_xusdc_pair, spent_token, got_token
        return None

    async def send_dex_notification(self, pair, source, amount_in, amount_out, buyer_addr, tx_hash):
        """Send a buy alert for the resolved pair and direction."""
        try:
            direction = self._buy_direction(pair, source)
            if direction is None or amount_in <= 0 or amount_out <= 0:
                return
            is_xusdc_pair, spent_token, got_token = direction

            xian_amount = amount_out if is_xusdc_pair else amount_in
            price = utl.format_float(amount_in / amount_out)
            price_text = f"💲 Price: <code>{price}</code> {spent_token} per {got_token}"
            # Scale by the actual stable-token amount where it is available.
            usd_value = amount_in if is_xusdc_pair else xian_amount * Decimal("0.045")
            emoji_line = "🟢" * min(20, max(1, int(usd_value / 5)))

            title = f"{got_token} Buy!"
            short_address = buyer_addr[:4] + "..." + buyer_addr[-4:] if len(buyer_addr) > 10 else buyer_addr
            spent_text = f"💸 Spent <code>{amount_in:f}</code> {spent_token}"
            got_text = f"💰 Got <code>{amount_out:f}</code> {got_token}"

            # Get links
            explorer_url = self.cfg_global.get('xian', 'explorer')
            tx_link = f"{explorer_url}/tx/{tx_hash}"
            address_link = f"{explorer_url}/addresses/{buyer_addr}"

            # Build the message with price
            message = (
                f"<b>{title}</b>\n"
                f"{emoji_line}\n\n"
                f"{spent_text}\n"
                f"{got_text}\n"
            )

            # Add price information if available
            if price_text:
                message += f"{price_text}\n"

            message += f"\n👤 <a href='{address_link}'>Trader ({short_address})</a> / <a href='{tx_link}'>TX</a>"

            await self._send_buy_alert(message, got_token, xian_amount)

        except Exception as e:
            self.log.bind(**error_context(e), handler='send_dex_notification').error('Send dex notification failed')
            await self.notify(e)

    async def _send_buy_alert(self, message, got_token, xian_amount):
        for chat in self.watched_chats or []:
            try:
                minimum = chat.get("min_value")
                if minimum is not None and xian_amount < trade_amount(minimum):
                    continue
                allowed_tokens = chat.get("allowed_tokens")
                if allowed_tokens is not None and got_token not in allowed_tokens:
                    continue
                await self.tgb.bot.updater.bot.send_message(
                    chat_id=chat.get("chat_id"),
                    text=message,
                    message_thread_id=chat.get("thread_id"),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Exception as error:
                self.log.bind(**error_context(error), handler="_send_buy_alert").error(
                    "Send dex notification failed"
                )
