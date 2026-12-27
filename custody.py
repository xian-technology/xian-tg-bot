"""Load a user's existing address from explicitly configured encrypted custody."""

import os
from pathlib import Path

from xian_py.hybrid import parse_policy_version
from xian_py.signers import load_signing_wallet


def user_wallet(address: str, private_key: str | None, chain_id: str | None):
    directory = os.environ.get("XIAN_BOT_ACTIVE_BACKUP_DIR")
    backup = None
    if directory:
        if len(address) != 64 or any(c not in "0123456789abcdef" for c in address):
            raise ValueError("invalid custody address")
        backup = Path(directory) / (address + ".json")
    return load_signing_wallet(
        private_key=None if backup else private_key,
        active_backup_file=backup,
        policy_version=os.environ.get("XIAN_ACCOUNT_POLICY_VERSION") if backup else None,
        backup_password=os.environ.get("XIAN_BOT_BACKUP_PASSWORD") if backup else None,
        expected_address=address,
        chain_id=chain_id,
    )


def pinned_strict() -> bool:
    """Whether the operator confirmed that the bot's network takes only new keys."""
    version = os.environ.get("XIAN_ACCOUNT_POLICY_VERSION")
    return version is not None and parse_policy_version(version) == 2


async def require_synced(client, chain_id):
    status = await client.get_node_status()
    if status.network != chain_id or status.catching_up is not False:
        raise RuntimeError(f"This needs a synced node of the network {chain_id}")


async def verify_hybrid_wallet(client, wallet):
    """Require the current spending authority before returning a custody address."""
    await require_synced(client, wallet.chain_id)
    policy = await client.get_state("_accounts", "policy")
    record = await client.get_state("_accounts", "records", wallet.public_key)
    wallet = wallet.with_committed_policy(policy, record)
    if record is None and not wallet.opens:
        raise RuntimeError("The network has no account record of this address")
    return wallet.for_record(record)
