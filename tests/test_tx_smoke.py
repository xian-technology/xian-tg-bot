import json
from base64 import b64encode

from scripts.tx_smoke import parse_tx_event


def message(tx_hash: str | list[str], *, status: int = 0, result: str = "None") -> str:
    data = b64encode(json.dumps({"status": status, "result": result}).encode()).decode()
    return json.dumps({
        "result": {
            "events": {"tx.hash": tx_hash},
            "data": {"value": {"TxResult": {"result": {"data": data}}}},
        }
    })


def test_a_transaction_event_names_its_hash_and_outcome() -> None:
    paid = parse_tx_event(message(["ABC123"]))
    assert paid is not None
    assert (paid.tx_hashes, paid.success) == (["ABC123"], True)

    failed = parse_tx_event(message("abc123", status=1, result="insufficient balance"))
    assert failed is not None
    assert (failed.tx_hashes, failed.success, failed.result) == (["abc123"], False, "insufficient balance")


def test_an_answer_to_the_subscription_is_not_a_transaction() -> None:
    assert parse_tx_event('{"id": 0, "result": {}}') is None
    assert parse_tx_event('{"id": 0, "result": {"query": "xian.event=\'Tx\'"}}') is None
