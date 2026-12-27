"""con_multisend must spend from the account that calls it, never from the signer behind it."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

SOURCE = Path(__file__).resolve().parents[1] / "plg/rain/res/con_multisend.py"


def run_send(*, caller: str, signer: str) -> list[Any]:
    token = Mock()
    names: dict[str, Any] = {
        "importlib": SimpleNamespace(import_module=lambda _name: token),
        "export": lambda function: function,
        "decimal": int,
        "ctx": SimpleNamespace(caller=caller, signer=signer),
    }
    exec(SOURCE.read_text(), names)
    names["send"](["bob", "carol"], 5, "con_token")
    return [(c.kwargs["main_account"], c.kwargs["to"], c.kwargs["amount"]) for c in token.transfer_from.call_args_list]


def test_a_contract_cannot_spend_the_allowance_of_the_user_who_called_it() -> None:
    assert run_send(caller="con_trap", signer="alice") == [("con_trap", "bob", 5), ("con_trap", "carol", 5)]


def test_a_user_pays_from_their_own_account() -> None:
    assert run_send(caller="alice", signer="alice") == [("alice", "bob", 5), ("alice", "carol", 5)]
