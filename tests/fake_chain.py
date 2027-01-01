"""A strict network in memory: committed state, nonces, a mempool and receipts.

It stands in for the node below the real SDK, so keys, signatures, hashes and amounts are the
real ones.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from xian_accounts.hybrid import COMPACT_TAG, OPENING_TAG, AccountRecord, parse_opening, verify
from xian_py import transaction as tr
from xian_py.exception import TransportError, TxTimeoutError
from xian_runtime_types.encoding import encode_wire

CHAIN_ID = "xian-test-1"
NODE = "http://node"
RATE = 500
POLICY = {"version": 2, "transition_chi": 4096}


def number(value: Any) -> Decimal:
    return Decimal(value["__fixed__"] if isinstance(value, dict) else str(value))


def plain(value: Decimal) -> str:
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


class Chain:
    def __init__(self, policy: dict | None = POLICY) -> None:
        self.policy = policy
        self.fee_mode: str | None = "paid_metered"
        self.quote_fees = False
        self.max_tx_chi = 200_000
        self.network = CHAIN_ID
        self.synced = True
        self.down = False
        self.running = True  # makes a block for every transaction it takes
        self.balances: dict[str, Decimal] = {}
        self.records: dict[str, dict] = {}
        self.legacy: set[str] = set()
        self.nonces: dict[str, int] = {}
        self.receipts: dict[str, bool] = {}
        self.pending: list[tr.PreparedTransaction] = []
        self.sent: list[dict] = []  # payloads of everything a client broadcast, repeats too
        self.executed: list[dict] = []
        self.before: Callable[[dict], Awaitable[None]] | None = None  # runs before a broadcast arrives
        self.after: Callable[[dict], Awaitable[None]] | None = None  # runs before its answer leaves
        self.hide_receipts = False

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Chain:
        for name in ("abci_query_async", "simulate_tx_async", "broadcast_tx_wait_async",
                     "get_tx_async", "wait_for_tx_async", "request_json_async"):
            monkeypatch.setattr(tr, name, getattr(self, name))
        return self

    def paid(self, address: str) -> Decimal:
        """What this address was sent in transfers that ran."""
        return sum((number(p["kwargs"]["amount"]) for p in self.executed
                    if p["function"] == "transfer" and p["kwargs"]["to"] == address), Decimal(0))

    # --- what a node answers ----------------------------------------------------

    def _up(self) -> None:
        if self.down:
            raise TransportError("Cannot connect to host 10.0.0.1:26657")

    async def request_json_async(self, method: str, url: str, **_: Any) -> dict:
        self._up()
        assert (method, url) == ("GET", f"{NODE}/status")
        return {"result": {"node_info": {"network": self.network},
                           "sync_info": {"catching_up": not self.synced, "latest_block_height": "9"}}}

    def _state(self, key: str) -> Any:
        name, _, rest = key.partition(":")
        return {
            "_accounts.policy": self.policy,
            "_accounts.records": self.records.get(rest),
            "_accounts.legacy": True if rest in self.legacy else None,
            "currency.balances": self.balances.get(rest),
            "chi_cost.S": RATE,
            "__fee_policy": None if self.fee_mode is None else {
                "tx_fee_mode": self.fee_mode,
                "max_tx_chi": self.max_tx_chi,
                "max_block_chi": 3_000_000,
            },
        }.get(name)

    async def abci_query_async(self, node_url: str, path: str, **_: Any) -> dict:
        self._up()
        if path.startswith("/get_next_nonce/"):
            return self._answer(self.nonces.get(path.rpartition("/")[2], -1) + 1)
        key = path.removeprefix("/get/")
        data = self._answer(self._state(key))
        data["result"]["response"].update(key=tr.b64encode(key.encode()).decode(), height="9")
        return data

    @staticmethod
    def _answer(value: Any) -> dict:
        if value is None:
            return {"result": {"response": {"code": 0, "value": "AA==", "info": None}}}
        if isinstance(value, dict):
            text, kind = encode_wire(value), "dict"
        else:
            text = plain(value) if isinstance(value, Decimal) else str(value)
            kind = {bool: "bool", int: "int", Decimal: "decimal"}[type(value)]
        encoded = tr.b64encode(text.encode()).decode()
        return {"result": {"response": {"code": 0, "value": encoded, "info": kind}}}

    def _fee(self, chi: int) -> Decimal:
        return Decimal(0) if self.fee_mode == "free_metered" else Decimal(chi) / RATE

    async def simulate_tx_async(self, node_url: str, payload: dict, **_: Any) -> dict:
        self._up()
        chi, sender = 324, payload["sender"]
        if payload["function"] == "transfer":
            free = self.balances.get(sender, Decimal(0)) - self._fee(chi)
            if number(payload["kwargs"]["amount"]) > free:
                return {"status": 1, "result": "AssertionError('Not enough coins to send.')", "chi_used": chi, "state": []}
        reply: dict[str, Any] = {"status": 0, "result": None, "chi_used": chi, "state": []}
        if self.quote_fees:
            reply.update(tx_fee_mode=self.fee_mode, max_tx_chi=self.max_tx_chi, chi_rate=str(RATE),
                         estimated_fee=plain(self._fee(chi)))
        return reply

    async def broadcast_tx_wait_async(self, node_url: str, tx: Any, **_: Any) -> dict:
        self._up()
        prepared = tr.prepare_transaction(tx)
        payload = json.loads(prepared.json_bytes)["payload"]
        self.sent.append(payload)
        if self.before:
            await self.before(payload)
        refusal = self._refusal(prepared, payload)
        if refusal is None:
            self.pending.append(prepared)
            if self.running:
                self.block()
        if self.after:
            await self.after(payload)
        answer = {"code": 0, "log": "", "hash": prepared.tx_hash, "codespace": ""}
        return {"result": answer | (refusal or {})}

    def _refusal(self, prepared: tr.PreparedTransaction, payload: dict) -> dict | None:
        waiting = [json.loads(p.json_bytes)["payload"] for p in self.pending]
        if any(p.tx_hash == prepared.tx_hash for p in self.pending):
            return {"code": 1, "codespace": "mempool", "log": "tx already exists in mempool"}
        if any((p["sender"], p["nonce"]) == (payload["sender"], payload["nonce"]) for p in waiting):
            return {"code": 2, "codespace": "mempool",
                    "log": "a transaction with this sender and nonce is already pending"}
        reason = self._invalid(prepared, payload)
        return {"code": 1, "log": f"TransactionException: {reason}"} if reason else None

    def _invalid(self, prepared: tr.PreparedTransaction, payload: dict) -> str | None:
        sender = payload["sender"]
        if payload["chain_id"] != self.network:
            return "Wrong chain"
        if payload["nonce"] <= self.nonces.get(sender, -1):
            return "Transaction nonce is invalid"
        if self.balances.get(sender, Decimal(0)) < self._fee(payload["chi_supplied"]):
            return "Transaction sender has too few chi for this transaction"
        if payload["contract"] == "_accounts":
            return self._invalid_transition(payload)
        return None if self.policy is None or self._signed(prepared, sender) else "Account authorization failed"

    def _signed(self, prepared: tr.PreparedTransaction, sender: str) -> bool:
        """With the keys that the network has, or with first keys that the transaction carries."""
        raw, known = prepared.submitted_bytes, self.records.get(sender)
        if raw.startswith(OPENING_TAG):
            record, signature, body = parse_opening(raw)  # checks that the address follows from the keys
            return known in (None, record.to_dict()) and verify(record.active, 0, body, signature, role="opening")
        if known is None or not raw.startswith(COMPACT_TAG):
            return False
        document = json.loads(prepared.json_bytes)
        body = tr.canonical_json(document["payload"]).encode()
        record = AccountRecord.from_dict(known)
        return verify(record.active, record.epoch, body, bytes.fromhex(document["metadata"]["auth"]["signature"]))

    def _invalid_transition(self, payload: dict) -> str | None:
        assert self.policy is not None
        sender = payload["sender"]
        if payload["chi_supplied"] < self.policy["transition_chi"]:
            return "insufficient registry chi budget"
        if sender in self.records:
            return "invalid account transition for current authority"
        open_for = self.policy.get("enrollment_open") and sender in self.legacy
        return None if open_for else "legacy enrollment is unavailable"

    # --- blocks -------------------------------------------------------------------

    def block(self) -> None:
        pending, self.pending = self.pending, []
        for prepared in pending:
            payload = json.loads(prepared.json_bytes)["payload"]
            if self._invalid(prepared, payload):
                continue  # evicted without a receipt
            sender, kwargs = payload["sender"], payload["kwargs"]
            self.nonces[sender] = payload["nonce"]
            self.balances[sender] -= self._fee(payload["chi_supplied"])
            if prepared.submitted_bytes.startswith(OPENING_TAG):
                self.records[sender] = parse_opening(prepared.submitted_bytes)[0].to_dict()
            success = True
            if payload["contract"] == "_accounts":
                self.records[sender] = kwargs["record"]
            elif payload["function"] == "transfer":
                amount = number(kwargs["amount"])
                success = amount <= self.balances[sender]
                if success:
                    self.balances[sender] -= amount
                    self.balances[kwargs["to"]] = self.balances.get(kwargs["to"], Decimal(0)) + amount
            self.receipts[prepared.tx_hash] = success
            if success:
                self.executed.append(payload)

    async def get_tx_async(self, node_url: str, tx_hash: str, **_: Any) -> dict:
        self._up()
        if self.hide_receipts or tx_hash not in self.receipts:
            return {"error": {"message": "Internal error", "data": f"tx ({tx_hash}) not found"}}
        code = 0 if self.receipts[tx_hash] else 1
        data = {"status": code, "result": None if code == 0 else "AssertionError('Not enough coins to send.')"}
        return {"result": {"hash": tx_hash, "height": "9", "tx": {}, "tx_result": {"code": code, "data": data}}}

    async def wait_for_tx_async(self, node_url: str, tx_hash: str, *, timeout_seconds: float, **_: Any) -> dict:
        clock = asyncio.get_running_loop().time
        end = clock() + timeout_seconds
        while "error" in (data := await self.get_tx_async(node_url, tx_hash)):
            if clock() >= end:
                raise TxTimeoutError(f"Timed out waiting for transaction {tx_hash}")
            await asyncio.sleep(0.01)
        return data
