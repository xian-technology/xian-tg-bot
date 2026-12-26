"""Chat users must not read the operator's node address, which can hold an access key."""

import aiohttp
import pytest
from xian_py.exception import AbciError, TransportError, XianException
from yarl import URL

from transactions import error_text

ADDRESS = "https://node.example/v1/secret-key"
RESPONSE = aiohttp.ClientResponseError(
    aiohttp.RequestInfo(URL(ADDRESS), "GET", {}, URL(ADDRESS)), (), status=500, message="Internal Server Error"
)


@pytest.mark.parametrize("error", [TransportError(RESPONSE), XianException(RESPONSE), RESPONSE, TimeoutError()])
def test_a_node_that_does_not_answer_is_named_without_its_address(error: Exception) -> None:
    assert error_text(error) == "The node did not answer. Try again later."


def test_other_errors_keep_their_words() -> None:
    assert error_text(AbciError("Not enough <coins>")) == "Not enough <coins>"
