"""Accounts that the bot makes for its users on a strict network.

One master seed gives all keys of an account, and the address follows from the keys. So an
address exists, and can receive, before the network knows the account. It can spend after its
registration (`registration.py`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from xian_py.account_master import account_backup_from_master, create_account_master
from xian_py.hybrid import AccountTransitionDraft, HybridWallet
from xian_py.transaction import PreparedTransaction, prepare_transaction

from wallet_crypto import WalletCipher, WalletKeyError

NEW = "new"  # the address follows from the keys


class AccountError(RuntimeError):
    """Tells users why their account cannot spend yet. It is no fault of the bot."""


@dataclass(frozen=True, slots=True)
class StoredAccount:
    """A row of the table `accounts`. The seed stays sealed."""

    chain_id: str
    user_id: int
    origin: str
    address: str
    seed: str

    def master(self, cipher: WalletCipher) -> dict[str, Any]:
        """The keys of this account. Never log, send or store the result."""
        master = _master(self.chain_id, cipher.open_seed(self.user_id, self.seed))
        if master["sender"] != self.address:
            raise WalletKeyError(f"Wallet of user {self.user_id} does not match its address")
        return master


class AccountWallet(HybridWallet):
    """Signs for a user's account. It has the keys for spending, not those for recovery."""

    def __init__(self, stored: StoredAccount, cipher: WalletCipher):
        super().__init__(account_backup_from_master(stored.master(cipher), "active"))
        self.stored = stored


def _master(chain_id: str, seed: str | None = None) -> dict[str, Any]:
    return create_account_master(chain_id, seed=seed, policy_version=2)


def create_account(chain_id: str, user_id: int, cipher: WalletCipher) -> StoredAccount:
    master = _master(chain_id)
    return StoredAccount(
        chain_id, user_id, NEW, master["sender"], cipher.seal_seed(user_id, master["master_seed"]),
    )


class _StoredDraft(AccountTransitionDraft):
    """New keys that may sign their registration, because they were read from the database."""

    ready = True

    def __init__(self, master: Mapping[str, Any]):
        self.active = account_backup_from_master(master, "active")
        self.recovery = account_backup_from_master(master, "recovery")


def sign_registration(master: Mapping[str, Any], nonce: int, chi: int) -> PreparedTransaction:
    draft = _StoredDraft(master)
    payload = {
        "chain_id": master["chain_id"],
        "sender": master["sender"],
        "contract": "_accounts",
        "function": "create",
        "nonce": nonce,
        "chi_supplied": chi,
        "kwargs": {"record": master["record"]},
    }
    return prepare_transaction(draft.sign(payload))


async def is_registered(client: Any) -> bool:
    """Whether the network knows the account of `client.wallet`, with these keys."""
    record = await client.get_state("_accounts", "records", client.wallet.public_key)
    if record is None:
        return False
    if record != client.wallet.public_record:
        raise RuntimeError("The network knows this address with other keys than the bot")
    return True
