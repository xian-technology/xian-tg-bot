"""Cursor pagination for BDS connection queries."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

FetchGraphql = Callable[..., Awaitable[dict[str, Any]]]


def _next_cursor(page: Any, seen: set[str], field: str) -> str | None:
    if not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool:
        raise ValueError(f"GraphQL returned an invalid cursor for {field}")
    if not page["hasNextPage"]:
        return None
    cursor = page.get("endCursor")
    if not isinstance(cursor, str) or not cursor or cursor in seen:
        raise ValueError(f"GraphQL returned an invalid cursor for {field}")
    return cursor


async def connection_nodes(
    fetch_graphql: FetchGraphql, query: str, field: str,
) -> AsyncIterator[dict[str, Any]]:
    after = None
    seen: set[str] = set()
    while True:
        response = await fetch_graphql(query, variables={"after": after})
        connection = response["data"][field]
        after = _next_cursor(connection.get("pageInfo"), seen, field)
        for node in connection["nodes"]:
            yield node
        if after is None:
            return
        seen.add(after)
