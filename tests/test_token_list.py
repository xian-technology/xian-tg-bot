"""Every command that resolves tickers sees the native currency."""

import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from config import ConfigManager


async def test_user_commands_store_only_usable_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plg.tokens.tokens import Tokens

    plugin = Tokens(SimpleNamespace(cfg=ConfigManager(tmp_path / "global.json")))
    monkeypatch.setattr(plugin, "get_dat_path", lambda plugin=None: tmp_path)
    assert (await plugin.exec_sql(await plugin.get_resource("create_tokens.sql")))["success"]
    callback = inspect.unwrap(Tokens.tokens_callback)
    message = SimpleNamespace(from_user=SimpleNamespace(id=42), reply_text=AsyncMock())
    update = SimpleNamespace(message=message)
    symbols = {"con_one": "One", "con_two": "Two", "con_bad": 5}
    client = SimpleNamespace(get_state=AsyncMock(side_effect=lambda token, *_: symbols.get(token)))
    monkeypatch.setattr(plugin, "get_xian", AsyncMock(return_value=client))
    monkeypatch.setattr(plugin, "get_info", AsyncMock(return_value="usage"))
    monkeypatch.setattr(plugin, "_cfg", {"default_decimals": 4, "core_tokens": ["con_two"]})

    async def catalog() -> Any:
        for name in [*symbols, "con_missing"]:
            yield name

    monkeypatch.setattr(plugin, "_catalog_contracts", catalog)

    async def command(*args: str) -> str:
        message.reply_text.reset_mock()
        await callback(plugin, update, SimpleNamespace(args=list(args)))
        return str(message.reply_text.await_args.args[0])

    assert "usage" == await command()
    assert "usage" == await command("invalid")
    assert "usage" == await command("invalid", "currency:2")
    assert "usage" == await command("ticker", "currency")
    assert "unknown" in await command("decimals", "con_missing:2")
    assert "valid contract" in await command("add", "unknown")
    assert "valid contract" in await command("add", "currency_extra")
    # Older versions accepted any contract starting with "currency".
    sql = await plugin.get_resource("insert_token.sql")
    assert (await plugin.exec_sql(sql, 42, "currency_extra", "OLD", 4))["success"]
    assert "removed!" in await command("remove", "currency_extra")
    assert "added!" in await command("add", "CON_ONE")
    assert "already added" in await command("add", "con_one")
    assert "Unknown" in await command("add", "con_missing")
    assert "recommended" in await command("add-core")
    listed = await command("list")
    assert "TWO" in listed and "con_two" in listed
    assert "removed!" in await command("remove", "con_two")
    assert "unknown" in await command("remove", "con_two")
    assert "added!" in await command("add-all")
    assert {row[1] for row in await plugin.get_tokens(42)} == {"currency", "con_one", "con_two"}
    assert "removed!" in await command("remove-all")
    assert [row[1] for row in await plugin.get_tokens(42)] == ["currency"]
    assert "Unknown" in await command("add", "con_bad")


async def test_display_preferences_survive_invalid_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plg.tokens.tokens import Tokens

    plugin = Tokens(SimpleNamespace(cfg=ConfigManager(tmp_path / "global.json")))
    monkeypatch.setattr(plugin, "get_dat_path", lambda plugin=None: tmp_path)
    assert (await plugin.exec_sql(await plugin.get_resource("create_tokens.sql")))["success"]
    callback = inspect.unwrap(Tokens.tokens_callback)
    message = SimpleNamespace(from_user=SimpleNamespace(id=42), reply_text=AsyncMock())
    update = SimpleNamespace(message=message)

    async def setting(name: str, value: str) -> str:
        message.reply_text.reset_mock()
        await callback(plugin, update, SimpleNamespace(args=[name, f"currency:{value}"]))
        message.reply_text.assert_awaited_once()
        return str(message.reply_text.await_args.args[0])

    for precision in ("0", "30"):
        assert "updated" in await setting("decimals", precision)
        assert (await plugin.get_tokens(42))[0][3] == int(precision)
    for invalid in ("-1", "31", "no", "1:2", "999999999999999999999999"):
        assert "updated" not in await setting("decimals", invalid)
        assert (await plugin.get_tokens(42))[0][3] == 30

    assert "updated" in await setting("ticker", "native")
    for invalid in ("", "a:b"):
        assert "Invalid ticker" in await setting("ticker", invalid)
        assert (await plugin.get_tokens(42))[0][2] == "native"


async def test_new_user_token_list_resolves_native_currency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plg.tokens.tokens import Tokens

    plugin = Tokens(SimpleNamespace(cfg=ConfigManager(tmp_path / "global.json")))
    monkeypatch.setattr(plugin, "get_dat_path", lambda plugin=None: tmp_path)
    assert (await plugin.exec_sql(await plugin.get_resource("create_tokens.sql")))["success"]

    # /buy and /sell trade against XIAN before the user ever ran /balance
    tokens = await plugin.get_tokens(42)

    assert [(token[1], token[2]) for token in tokens] == [("currency", "XIAN")]
    assert await plugin.get_tokens(42) == tokens


async def test_token_catalog_visits_all_cursor_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plg.tokens.tokens import Tokens

    calls: list[tuple[str, dict[str, str | None]]] = []

    async def resource(self: Tokens, name: str) -> str:
        return name

    async def fetch_graphql(
        self: Tokens, query: str, variables: dict[str, str | None]
    ) -> dict[str, Any]:
        calls.append((query, variables))
        first = variables["after"] is None
        return {
            "data": {
                "allContracts": {
                    "nodes": [{"name": "currency" if first else "con_token"}],
                    "pageInfo": {"hasNextPage": first, "endCursor": "second"},
                }
            }
        }

    monkeypatch.setattr(Tokens, "get_resource", resource)
    monkeypatch.setattr(Tokens, "fetch_graphql", fetch_graphql)
    plugin = Tokens(SimpleNamespace(cfg=ConfigManager(tmp_path / "global.json")))

    assert [name async for name in plugin._catalog_contracts()] == ["currency", "con_token"]
    assert calls == [
        ("get_all_tokens.gql", {"after": None}),
        ("get_all_tokens.gql", {"after": "second"}),
    ]


@pytest.mark.parametrize(
    "cursor,more",
    [("first", True), ("second", True), ("", True), (7, True), ("third", 0), ("third", "false")],
)
async def test_token_catalog_stops_before_revisiting_a_cursor(cursor: object, more: object) -> None:
    from graphql_paging import connection_nodes

    pages = [("first", True), ("second", True), (cursor, more)]

    async def fetch(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        token, has_next = pages.pop(0)
        connection = {
            "pageInfo": {"hasNextPage": has_next, "endCursor": token},
            "nodes": [{"name": token}],
        }
        return {"data": {"allContracts": connection}}

    received = []
    with pytest.raises(ValueError, match="cursor"):
        async for node in connection_nodes(fetch, "catalog", "allContracts"):
            received.append(node["name"])
    assert received == ["first", "second"]
