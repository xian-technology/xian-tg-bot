"""Authenticated encryption of user wallet keys at rest.

Each private key is sealed with XChaCha20-Poly1305 (libsodium via PyNaCl) under
a 32-byte key from ``XIAN_BOT_WALLET_KEY``. The user id is authenticated as
associated data, so a ciphertext copied to another user's row does not open.
Stored form: a prefix followed by hex(nonce || ciphertext). ``xc1:`` holds an
Ed25519 private key, ``xs1:`` the master seed of an account.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiosqlite
from nacl.bindings import (
    crypto_aead_xchacha20poly1305_ietf_decrypt,
    crypto_aead_xchacha20poly1305_ietf_encrypt,
    crypto_aead_xchacha20poly1305_ietf_KEYBYTES,
    crypto_aead_xchacha20poly1305_ietf_NPUBBYTES,
)
from nacl.exceptions import CryptoError
from nacl.utils import random as random_bytes

from credentials import WALLET_KEY, read_secret

PREFIX = "xc1:"
SEED_PREFIX = "xs1:"
_AAD = {PREFIX: b"xian-tg-bot/wallet/v1/", SEED_PREFIX: b"xian-tg-bot/account/v1/"}


class WalletKeyError(RuntimeError):
    """The wallet key is invalid or does not open a stored wallet."""


class WalletCipher:

    def __init__(self, key: bytes):
        if len(key) != crypto_aead_xchacha20poly1305_ietf_KEYBYTES:
            raise WalletKeyError("Wallet encryption key must be 32 bytes")
        self._key = key

    @classmethod
    def from_hex(cls, text: str) -> WalletCipher:
        try:
            return cls(bytes.fromhex(text))
        except ValueError as exc:
            raise WalletKeyError("Wallet encryption key must be 64 hex characters") from exc

    @staticmethod
    def is_encrypted(stored: str) -> bool:
        return stored.startswith(PREFIX)

    def encrypt(self, user_id: int, private_key: str) -> str:
        return self._seal(PREFIX, user_id, private_key)

    def decrypt(self, user_id: int, stored: str) -> str:
        return self._open(PREFIX, user_id, stored)

    def seal_seed(self, user_id: int, seed: str) -> str:
        return self._seal(SEED_PREFIX, user_id, seed)

    def open_seed(self, user_id: int, stored: str) -> str:
        return self._open(SEED_PREFIX, user_id, stored)

    def _seal(self, prefix: str, user_id: int, secret: str) -> str:
        nonce = random_bytes(crypto_aead_xchacha20poly1305_ietf_NPUBBYTES)
        sealed = crypto_aead_xchacha20poly1305_ietf_encrypt(
            secret.encode("ascii"), _aad(prefix, user_id), nonce, self._key,
        )
        return prefix + (nonce + sealed).hex()

    def _open(self, prefix: str, user_id: int, stored: str) -> str:
        if not stored.startswith(prefix):
            raise WalletKeyError(f"Wallet of user {user_id} is not encrypted")
        try:
            blob = bytes.fromhex(stored.removeprefix(prefix))
            nonce = blob[:crypto_aead_xchacha20poly1305_ietf_NPUBBYTES]
            sealed = blob[crypto_aead_xchacha20poly1305_ietf_NPUBBYTES:]
            return crypto_aead_xchacha20poly1305_ietf_decrypt(
                sealed, _aad(prefix, user_id), nonce, self._key,
            ).decode("ascii")
        except (ValueError, CryptoError) as exc:
            raise WalletKeyError(f"Cannot open wallet of user {user_id} with the configured key") from exc


def _aad(prefix: str, user_id: int) -> bytes:
    return _AAD[prefix] + str(int(user_id)).encode("ascii")


def load_wallet_cipher() -> WalletCipher | None:
    key = read_secret(WALLET_KEY)
    return WalletCipher.from_hex(key) if key is not None else None


async def validate_wallet_storage(db_path: Path, cipher: WalletCipher) -> None:
    """Verify that every stored wallet opens with the configured key."""
    if not await asyncio.to_thread(db_path.is_file):
        return

    resolved_path = await asyncio.to_thread(db_path.resolve)
    async with aiosqlite.connect(resolved_path.as_uri() + "?mode=ro", uri=True) as con:
        async with con.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as names:
            tables = {name async for name, in names}
        for table, column, opens in (("wallets", "privkey", cipher.decrypt), ("accounts", "seed", cipher.open_seed)):
            if table not in tables:
                continue
            async with con.execute(f"SELECT user_id, {column} FROM {table}") as rows:
                async for user_id, stored in rows:
                    opens(user_id, stored)
