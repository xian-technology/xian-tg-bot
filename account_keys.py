"""Accounts that the bot makes for its users on a strict network.

One master seed gives all keys of an account, and the address follows from the keys. So an
address exists as soon as its seed does: it can receive, and its first transaction carries the
keys. Only an old Ed25519 address that the network lists needs a registration (`upgrade.py`).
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
UPGRADE = "upgrade"  # an old Ed25519 address that the network lists gets the keys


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
        sender = self.address if self.origin == UPGRADE else None
        master = _master(self.chain_id, cipher.open_seed(self.user_id, self.seed), sender)
        if master["sender"] != self.address:
            raise WalletKeyError(f"Wallet of user {self.user_id} does not match its address")
        return master


class UserWallet(HybridWallet):
    """Signs for a user's account. It has the keys for spending, not those for recovery."""

    def __init__(self, stored: StoredAccount, cipher: WalletCipher):
        super().__init__(account_backup_from_master(stored.master(cipher), "active"))
        self.stored = stored


def _master(chain_id: str, seed: str | None = None, sender: str | None = None) -> dict[str, Any]:
    return create_account_master(chain_id, sender, seed=seed, policy_version=2, version=1 if sender else 3)


def create_account(
    chain_id: str, user_id: int, cipher: WalletCipher, old_address: str | None = None,
) -> StoredAccount:
    """New keys for an old address that can upgrade, or for an address of their own."""
    master = _master(chain_id, sender=old_address)
    return StoredAccount(
        chain_id, user_id, UPGRADE if old_address else NEW, master["sender"], cipher.seal_seed(user_id, master["master_seed"]),
    )


class _StoredDraft(AccountTransitionDraft):
    """New keys that may sign their registration, because they were read from the database."""

    ready = True

    def __init__(self, master: Mapping[str, Any]):
        self.active = account_backup_from_master(master, "active")
        self.recovery = account_backup_from_master(master, "recovery")


def sign_upgrade(master: Mapping[str, Any], nonce: int, chi: int, old_key: str) -> PreparedTransaction:
    """Give an old address the new keys, with its Ed25519 key."""
    payload = {
        "chain_id": master["chain_id"],
        "sender": master["sender"],
        "contract": "_accounts",
        "function": "enroll",
        "nonce": nonce,
        "chi_supplied": chi,
        "kwargs": {"record": master["record"]},
    }
    return prepare_transaction(_StoredDraft(master).sign(payload, old_key))


async def has_new_keys(client: Any) -> bool:
    """Whether the network knows the old address of `client.wallet` with these keys."""
    record = await client.get_state("_accounts", "records", client.wallet.public_key)
    if record is None:
        return False
    if record != client.wallet.public_record:
        raise RuntimeError("The network knows this address with other keys than the bot")
    return True


async def upgrades_open(client: Any) -> bool:
    policy = await client.get_state("_accounts", "policy")
    return policy is not None and policy.get("enrollment_open") is True


async def can_keep(client: Any, address: str, record: dict[str, Any] | None) -> bool:
    """Whether an old address can go on: it has the keys of `record`, or can still get new ones.

    A record appears once and the window closes once. So a node that is behind may say that an
    address can upgrade when it no longer can, but never the opposite.
    """
    known = await client.get_state("_accounts", "records", address)
    if known is not None:
        return known == record
    return await upgrades_open(client) and await client.get_state("_accounts", "legacy", address) is True
