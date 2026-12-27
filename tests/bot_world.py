"""One bot, one strict network in memory and one operator, for tests of accounts."""

import inspect
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from account_keys import AccountError
from main import TelegramBot
from plg.accounts.accounts import Accounts
from plugin import current_message
from tests.fake_chain import Chain
from transactions import confirm_submission

FEE = Decimal("8.192")
FRIEND = "ab" * 32
PASSWORD = "operator test password"
SETTINGS = {"pay": True, "per_day": 20, "reserve": 50, "min_balance": 1}


class World:
    """One bot, one strict network, and an operator with 1,000 XIAN."""

    def __init__(self, bot: TelegramBot, chain: Chain, folder: Path) -> None:
        self.bot, self.chain, self.folder = bot, chain, folder
        self.settings = dict(SETTINGS)
        self.replies: list[str] = []
        self.alerts: list[str] = []
        self.accounts: Accounts
        self.operator = ""

    async def start(self) -> None:
        """The bot starts, again: everything it knew in memory is gone."""
        self.bot.registered_accounts.clear()
        self.bot.nonce_states.clear()
        accounts = Accounts(self.bot)
        accounts._cfg = SimpleNamespace(get=self.settings.get)
        accounts.add_handler = AsyncMock()
        accounts.get_dat_path = lambda plugin=None: self.folder / "plugin"

        async def alert(message: Any) -> bool:
            if isinstance(message, AccountError):
                return False
            self.alerts.append(str(message))
            return True

        accounts.notify = alert
        self.accounts = self.bot.plugins["accounts"] = await accounts.__aenter__()

    async def address(self, user: int) -> str:
        return (await self.accounts.get_wallet(user)).public_key

    async def tip(self, user: int, amount: str) -> str:
        """Somebody sends XIAN to this user."""
        address = await self.address(user)
        self.chain.balances[address] = self.chain.balances.get(address, Decimal(0)) + Decimal(amount)
        return address

    async def send(self, user: int, amount: str = "1") -> tuple[bool | None, Any]:
        """What /send does: a wallet, a client, a transfer, its confirmation."""
        reply = AsyncMock(side_effect=lambda text: self.replies.append(text))
        current_message.set(SimpleNamespace(reply_text=reply))
        client = await self.accounts.get_xian(wallet=await self.accounts.get_wallet(user))
        return await confirm_submission(client, await client.send(amount, FRIEND))

    def payments(self) -> list[dict]:
        return [p for p in self.chain.executed
                if (p["sender"], p["contract"], p["function"]) == (self.operator, "currency", "transfer")]


class Crash(BaseException):
    pass


def crash_at(world: World, function: str, moment: str, error: BaseException) -> None:
    async def stop(payload: dict) -> None:
        if payload["function"] == function and (function != "transfer" or payload["sender"] == world.operator):
            setattr(world.chain, moment, None)
            raise error

    setattr(world.chain, moment, stop)


async def overview(world: World, *args: str) -> str:
    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    await inspect.unwrap(Accounts.accounts_callback)(world.accounts, update, SimpleNamespace(args=list(args)))
    return reply.await_args_list[-1].args[0]
