"""Authenticated encryption of user wallet keys at rest.

Each private key is sealed with XChaCha20-Poly1305 (libsodium via PyNaCl) under
a 32-byte key from ``XIAN_BOT_WALLET_KEY``. The user id is authenticated as
associated data, so a ciphertext copied to another user's row does not open.
Stored form: ``xc1:`` followed by hex(nonce || ciphertext).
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
_AAD = b"xian-tg-bot/wallet/v1/"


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
        nonce = random_bytes(crypto_aead_xchacha20poly1305_ietf_NPUBBYTES)
        sealed = crypto_aead_xchacha20poly1305_ietf_encrypt(
            private_key.encode("ascii"), _aad(user_id), nonce, self._key,
        )
        return PREFIX + (nonce + sealed).hex()

    def decrypt(self, user_id: int, stored: str) -> str:
        if not self.is_encrypted(stored):
            raise WalletKeyError(f"Wallet of user {user_id} is not encrypted")
        try:
            blob = bytes.fromhex(stored.removeprefix(PREFIX))
            nonce = blob[:crypto_aead_xchacha20poly1305_ietf_NPUBBYTES]
            sealed = blob[crypto_aead_xchacha20poly1305_ietf_NPUBBYTES:]
            return crypto_aead_xchacha20poly1305_ietf_decrypt(
                sealed, _aad(user_id), nonce, self._key,
            ).decode("ascii")
        except (ValueError, CryptoError) as exc:
            raise WalletKeyError(f"Cannot open wallet of user {user_id} with the configured key") from exc


def _aad(user_id: int) -> bytes:
    return _AAD + str(int(user_id)).encode("ascii")


def load_wallet_cipher() -> WalletCipher | None:
    key = read_secret(WALLET_KEY)
    return WalletCipher.from_hex(key) if key is not None else None


async def validate_wallet_storage(db_path: Path, cipher: WalletCipher) -> None:
    """Verify that every stored wallet opens with the configured key."""
    if not await asyncio.to_thread(db_path.is_file):
        return

    resolved_path = await asyncio.to_thread(db_path.resolve)
    async with aiosqlite.connect(resolved_path.as_uri() + "?mode=ro", uri=True) as con:
        async with con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'wallets'"
        ) as table:
            if await table.fetchone() is None:
                return

        async with con.execute("SELECT user_id, privkey FROM wallets") as rows:
            async for user_id, stored in rows:
                cipher.decrypt(user_id, stored)
