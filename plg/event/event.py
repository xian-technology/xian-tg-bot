import asyncio
import gc
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import websockets
from xian_py.transaction import decode_str

from logging_setup import error_context
from plugin import TGBFPlugin


@dataclass(frozen=True)
class TxEventResult:
    tx_hashes: list[str]
    success: bool
    result: Any


def _decode_event_result(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        return data
    if data in (None, ""):
        return {}
    decoded = decode_str(data)
    payload = json.loads(decoded)
    return payload if isinstance(payload, dict) else {}


def parse_tx_event_message(msg: str) -> TxEventResult | None:
    msg_json = json.loads(msg)

    event = msg_json.get('result')
    if not isinstance(event, dict) or 'events' not in event or 'data' not in event:
        return None

    tx_hash_from_event = msg_json['result']['events'].get('tx.hash', [])
    if not isinstance(tx_hash_from_event, list):
        tx_hash_from_event = [tx_hash_from_event]

    data = msg_json['result']['data']['value']['TxResult']['result']['data']
    decoded_data = _decode_event_result(data)
    status = decoded_data.get('status')
    result = decoded_data.get('result', 'None')

    success = True if status == 0 else False
    result_data = ' ' if result == 'None' else result

    return TxEventResult(
        tx_hashes=tx_hash_from_event,
        success=success,
        result=result_data,
    )


def is_websocket_open(ws: Any) -> bool:
    state = getattr(ws, "state", None)
    if state is None:
        return True

    state_name = getattr(state, "name", None)
    if state_name is not None:
        return state_name == "OPEN"

    return state == 1


async def subscribe_to_events(ws: websockets.ClientConnection, query: str) -> None:
    request_id = 0
    await ws.send(json.dumps({
        "jsonrpc": "2.0",
        "method": "subscribe",
        "id": request_id,
        "params": {"query": query},
    }))
    while True:
        response = json.loads(await ws.recv())
        if response.get("id") != request_id:
            continue
        if "error" in response:
            raise RuntimeError(f"Event subscription failed: {response['error']}")
        if response.get("result") == {}:
            return


class Event(TGBFPlugin):
    def __init__(self, tgb):
        super().__init__(tgb)
        # Key = Tx hash, Value = Callable - function to call
        self.execute: dict[str, Callable | None] = dict()
        # Store futures for transaction waiting
        self.futures: dict[str, asyncio.Future] = dict()
        # Store pending transactions during reconnection
        self.pending_tx: dict[str, tuple[str, Callable | None, bool, int]] = dict()
        self.event = ''
        # Connection status
        self.is_connected = False
        self.last_message = 0
        self.ws_task = None
        self.ws = None

    async def init(self):
        self.event = self.cfg.get('event')
        self.ws_task = asyncio.create_task(self.websocket_loop())
        # Start health check
        self.run_repeating(self.check_connection, interval=30)

    async def cleanup(self):
        if self.ws_task:
            self.ws_task.cancel()
            await asyncio.gather(self.ws_task, return_exceptions=True)
        if self.ws:
            await self.ws.close()
        self.is_connected = False
        await self.fail_all_pending("Event plugin stopped")

    async def check_connection(self, context):
        """Actively check connection health"""
        if self.is_connected and self.ws and is_websocket_open(self.ws):
            try:
                # Send a ping frame to verify connection
                async with asyncio.timeout(5):
                    pong_waiter = await self.ws.ping()
                    await pong_waiter
                self.log.debug("Health check: Connection is healthy")
            except (TimeoutError, websockets.exceptions.ConnectionClosed):
                self.log.warning("Health check: Connection failed, forcing reconnect...")
                self.is_connected = False
                if self.ws_task:
                    self.ws_task.cancel()
                self.ws_task = asyncio.create_task(self.websocket_loop())
        elif self.is_connected:
            self.log.warning("Health check: Connection already closed, pending reconnect")
            self.is_connected = False

    async def websocket_loop(self):
        retry_attempts = 0
        max_retries = self.cfg.get('max_retries', default=10)
        base_wait_time = self.cfg.get('base_wait_time', default=2)

        while True:
            try:
                self.log.info('Initiating websocket connection...')

                if self.cfg.get('ws_masternode'):
                    uri = self.cfg.get('ws_masternode')
                else:
                    uri = self.cfg_global.get('xian', 'node')

                    if uri.startswith('https://'):
                        uri = uri.replace('https://', 'wss://')
                    elif uri.startswith('http://'):
                        uri = uri.replace('http://', 'ws://')
                    else:
                        self.log.error("Unsupported URI scheme in node URL.")
                        return

                    uri += '/websocket'

                self.log.info("Connecting to configured node websocket")

                async with websockets.connect(
                    uri,
                    ping_interval=20,
                    ping_timeout=30,
                    close_timeout=5,
                ) as ws:
                    self.ws = ws
                    async with asyncio.timeout(10):
                        await self.on_open(ws)
                    self.is_connected = True
                    self.last_message = time.time()

                    # Resubscribe to any pending transactions
                    if self.pending_tx:
                        self.log.info(f"Resubscribing to {len(self.pending_tx)} pending transactions")
                        pending = list(self.pending_tx.items())
                        self.pending_tx.clear()
                        for tx_hash, (_, func, wait, timeout) in pending:
                            await self.track_tx(tx_hash, func, wait, timeout)

                    # Reset retry attempts on successful subscription
                    retry_attempts = 0

                    await self._receive_events(ws)
            except Exception as e:
                self.is_connected = False
                await self.on_error(e)
                gc.collect()

                retry_attempts += 1
                if retry_attempts > max_retries:
                    self.log.error('Max retries reached. Stopping websocket loop.')
                    # Fail all pending transactions
                    await self.fail_all_pending("Connection to node lost")
                    break

                # Exponential backoff, cap at 60 seconds
                wait_secs = min(base_wait_time * (2 ** (retry_attempts - 1)), 60)
                self.log.bind(**error_context(e), handler='websocket_loop').info('Websocket loop failed')
                await asyncio.sleep(wait_secs)

    async def _receive_events(self, ws: websockets.ClientConnection) -> None:
        try:
            async for message in ws:
                self.last_message = time.time()
                await self.on_message(ws, message)
        except websockets.ConnectionClosed as error:
            self.is_connected = False
            await self.on_close(ws, error.code, error.reason)
            for tx_hash, callback in self.execute.items():
                self.pending_tx.setdefault(tx_hash, (tx_hash, callback, False, 30))
        finally:
            self.is_connected = False

    async def fail_all_pending(self, reason="Connection failed"):
        """Fail all pending transactions with the given reason"""
        for tx_hash in list(self.execute.keys()):
            callback = self.execute[tx_hash]
            if callback:
                try:
                    if asyncio.iscoroutinefunction(callback):
                        await callback(success=False, result=reason)
                    else:
                        callback(success=False, result=reason)
                except Exception as e:
                    self.log.bind(**error_context(e), handler='fail_all_pending', tx_hash=tx_hash).error('Fail all pending failed')
            del self.execute[tx_hash]

        for tx_hash, future in list(self.futures.items()):
            if not future.done():
                future.set_result((False, reason))
            del self.futures[tx_hash]
        self.pending_tx.clear()

    async def on_message(self, ws, msg):
        self.log.info("Node websocket event received")

        try:
            tx_event = parse_tx_event_message(msg)
            if tx_event is None:
                return

            self.log.bind(transaction_count=len(tx_event.tx_hashes)).debug("Transaction event parsed")
            self.log.bind(pending_count=len(self.execute)).debug("Tracked transaction count")

            # Normalize all hashes to uppercase for comparison
            tx_hash_from_event_upper = [h.upper() for h in tx_event.tx_hashes]

            for tx_hash in list(self.execute.keys()):
                # Normalize to uppercase for comparison
                tx_hash_upper = tx_hash.upper()

                if tx_hash_upper in tx_hash_from_event_upper:
                    self.log.debug(f'Found matching transaction: {tx_hash}')

                    try:
                        self.log.bind(tx_hash=tx_hash, status=tx_event.success).debug("Transaction execution completed")

                        # If there's a callback function, execute it
                        if self.execute[tx_hash]:
                            callback = self.execute[tx_hash]

                            if asyncio.iscoroutinefunction(callback):
                                # If it's an async function, await it
                                self.log.debug(f'Executing async callback for {tx_hash}')
                                await callback(success=tx_event.success, result=tx_event.result)
                            else:
                                # If it's a regular function, just call it
                                self.log.debug(f'Executing sync callback for {tx_hash}')
                                callback(success=tx_event.success, result=tx_event.result)

                        # If there's a future for this transaction, set its result
                        if tx_hash in self.futures:
                            future = self.futures[tx_hash]
                            if not future.done():
                                self.log.debug(f'Setting future result for {tx_hash}')
                                future.set_result((tx_event.success, tx_event.result))
                            del self.futures[tx_hash]

                        del self.execute[tx_hash]
                    except Exception as e:
                        self.log.bind(**error_context(e), handler='on_message', tx_hash=tx_hash).error('On message failed')
        except Exception as e:
            self.log.bind(**error_context(e), handler='on_message').error('On message failed')

    async def on_error(self, error):
        self.log.bind(**error_context(error)).error("Node websocket failed")

    async def on_close(self, ws, status_code, msg):
        self.log.bind(close_code=status_code).info("Node websocket connection closed")
        self.is_connected = False

    async def on_open(self, ws):
        self.log.info("Websocket connection opened")
        await subscribe_to_events(ws, f"tm.event='{self.event}'")
        self.log.info("Event subscription accepted")

    async def track_tx(self,
                       tx_hash: str,
                       function_to_call: Callable | None = None,
                       wait: bool = False,
                       timeout: int = 30) -> tuple[bool, str] | None:
        """
        Register a callback function for a transaction and optionally wait for confirmation.

        Args:
            tx_hash: The transaction hash to track
            function_to_call: Optional callback function to call when transaction is confirmed
            wait: Whether to wait for transaction confirmation
            timeout: Maximum time to wait in seconds (only used if wait=True)

        Returns:
            If wait=True: Tuple of (success, result)
            If wait=False: None

        Raises:
            asyncio.TimeoutError: If wait=True and the transaction is not confirmed within the timeout
        """
        # If we're not connected, store for later resubscription
        if not self.is_connected:
            self.log.warning(f"Not connected! Adding tx {tx_hash} to pending list")
            self.pending_tx[tx_hash] = (tx_hash, function_to_call, wait, timeout)

            if wait:
                return (False, "Node connection unavailable")
            return None

        # Register the callback if provided
        if function_to_call:
            self.execute[tx_hash] = function_to_call
        elif wait:
            # If only waiting without a callback, create a dummy callback
            self.execute[tx_hash] = lambda success, result: None

        # If wait is requested, create a future and wait for it
        if wait:
            future = asyncio.Future()
            self.futures[tx_hash] = future

            try:
                self.log.debug(f'Waiting for transaction {tx_hash} with timeout {timeout}s')
                result = await asyncio.wait_for(future, timeout)
                self.log.bind(tx_hash=tx_hash).debug("Transaction wait completed")
                return result
            except TimeoutError:
                # Remove the future if timeout occurs
                self.log.debug(f'Timeout waiting for transaction {tx_hash}')
                if tx_hash in self.futures:
                    del self.futures[tx_hash]
                if tx_hash in self.execute:
                    del self.execute[tx_hash]
                raise
            except Exception as e:
                self.log.bind(**error_context(e), handler='track_tx', tx_hash=tx_hash).error('Track tx failed')
                if tx_hash in self.futures:
                    del self.futures[tx_hash]
                if tx_hash in self.execute:
                    del self.execute[tx_hash]
                raise

        return None

    def is_node_connected(self):
        """Return current connection status"""
        return self.is_connected

    async def force_reconnect(self):
        """Force a reconnection to the websocket"""
        self.log.info("Forcing reconnection to websocket")
        self.is_connected = False
        if self.ws:
            await self.ws.close()
        if self.ws_task:
            self.ws_task.cancel()
        self.ws_task = asyncio.create_task(self.websocket_loop())
