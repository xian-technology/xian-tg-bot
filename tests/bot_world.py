"""One bot and one strict network in memory, for tests of accounts."""

import inspect
from decimal import Decimal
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


class World:
    def __init__(self, bot: TelegramBot, chain: Chain) -> None:
        self.bot, self.chain = bot, chain
        self.replies: list[str] = []
        self.alerts: list[str] = []
        self.accounts: Accounts

    async def start(self) -> None:
        """The bot starts, again: everything it knew in memory is gone."""
        self.bot.upgraded_addresses.clear()
        self.bot.nonce_states.clear()
        accounts = Accounts(self.bot)
        accounts.add_handler = AsyncMock()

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


class Crash(BaseException):
    pass


def crash_at(world: World, function: str, moment: str, error: BaseException) -> None:
    async def stop(payload: dict) -> None:
        if payload["function"] == function:
            setattr(world.chain, moment, None)
            raise error

    setattr(world.chain, moment, stop)


async def overview(world: World, *args: str) -> str:
    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    await inspect.unwrap(Accounts.accounts_callback)(world.accounts, update, SimpleNamespace(args=list(args)))
    return reply.await_args_list[-1].args[0]
