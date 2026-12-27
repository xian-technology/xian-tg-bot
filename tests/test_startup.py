"""The bot starts completely or says in one line why it does not."""

import json
import multiprocessing
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from loguru import logger
from telegram.error import Forbidden, TimedOut
from telegram.ext import Application, ExtBot, Updater

import constants as con
import main
from config import ConfigManager

TOKEN = "123456:offline-Test-Token"
SETTINGS = {
    "admin_tg_id": 1,
    "webserver_host": "127.0.0.1",
    "webserver_port": 5001,
    "xian": {
        "node": "http://127.0.0.1:26657",
        "graph_ql": "http://127.0.0.1:5000/graphql",
        "explorer": "http://127.0.0.1:8080",
        "chain_id": "xian-local-1",
    },
}


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    monkeypatch.setattr(main, "configure_logging", lambda *_args: None)
    monkeypatch.setenv("TG_TOKEN", TOKEN)
    monkeypatch.delenv("TG_TOKEN_FILE", raising=False)
    started: list[str] = []

    async def bot_run(_self: Any, _config: ConfigManager, token: str) -> None:
        started.append(token)

    monkeypatch.setattr(main.TelegramBot, "run", bot_run)

    def run(settings: Any = SETTINGS) -> tuple[Any, list[str], str]:
        (tmp_path / "cfg").mkdir(exist_ok=True)
        text = settings if isinstance(settings, str) else json.dumps(settings)
        (tmp_path / "cfg/global.json").write_text(text)
        lines: list[str] = []
        sink = logger.add(lines.append, format="{message}")
        try:
            code = main.run()
        finally:
            try:
                logger.remove(sink)
            except ValueError:
                pass  # the bot removed every sink when it stopped
        return code, started, "".join(lines)

    return run


def changed(*path: str, value: Any) -> dict[str, Any]:
    settings = json.loads(json.dumps(SETTINGS))
    target = settings
    for key in path[:-1]:
        target = target[key]
    if value is None:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return settings


def test_the_bot_starts_with_complete_settings(start: Any) -> None:
    code, started, _ = start()
    assert not code
    assert started == [TOKEN]


@pytest.mark.parametrize("token", [None, "", "  ", "no-token", "123456:"])
def test_a_missing_or_impossible_token_is_named(start: Any, monkeypatch: pytest.MonkeyPatch, token: str | None) -> None:
    if token is None:
        monkeypatch.delenv("TG_TOKEN")
    else:
        monkeypatch.setenv("TG_TOKEN", token)
    code, started, log = start()
    assert (code, started) == (1, [])
    assert "TG_TOKEN" in log
    assert "no-token" not in log


def test_the_token_can_come_from_a_file(start: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "token").write_text(TOKEN + "\n")
    monkeypatch.delenv("TG_TOKEN")
    monkeypatch.setenv("TG_TOKEN_FILE", str(tmp_path / "token"))
    assert start()[1] == [TOKEN]


@pytest.mark.parametrize(("path", "value"), [
    (("admin_tg_id",), None),
    (("admin_tg_id",), "@owner"),
    (("webserver_port",), None),
    (("webserver_port",), 70000),
    (("webserver_host",), ""),
    (("xian", "node"), None),
    (("xian", "node"), "127.0.0.1:26657"),
    (("xian", "graph_ql"), ""),
    (("xian", "explorer"), 5),
    (("xian", "chain_id"), 5),
    (("xian",), "http://127.0.0.1"),
])
def test_an_unusable_setting_is_named(start: Any, path: tuple[str, ...], value: Any) -> None:
    code, started, log = start(changed(*path, value=value))
    assert (code, started) == (1, [])
    assert ".".join(path) in log


@pytest.mark.parametrize("path", [("xian", "chain_id"), ("webserver_host",)])
def test_settings_with_a_default_may_be_left_out(start: Any, path: tuple[str, ...]) -> None:
    assert start(changed(*path, value=None))[1] == [TOKEN]


@pytest.mark.parametrize("text", ["{", "[]"])
def test_an_unreadable_file_is_named(start: Any, text: str) -> None:
    code, started, log = start(text)
    assert (code, started) == (1, [])
    assert "global.json" in log


def hold_data_directory(directory: Path, ready: Any, stop: Any) -> None:
    from startup import single_instance

    with single_instance(directory):
        ready.set()
        stop.wait(30)


def test_a_second_bot_on_the_same_wallets_does_not_start(start: Any, tmp_path: Path) -> None:
    spawn = multiprocessing.get_context("spawn")
    ready, stop = spawn.Event(), spawn.Event()
    first = spawn.Process(target=hold_data_directory, args=(tmp_path / con.DIR_DAT, ready, stop))
    first.start()
    try:
        assert ready.wait(60)
        code, started, log = start()
        assert (code, started) == (1, [])
        assert "already running" in log

        first.kill()  # a crash must not leave the bot locked out
        first.join()
        assert start()[1] == [TOKEN]
    finally:
        first.kill()
        first.join()


def test_a_setting_is_saved_when_the_temporary_folder_is_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A rename from another file system fails, and /tmp often is one.
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "not-here"))
    config = ConfigManager(tmp_path / "cfg/global.json")
    config.set("chain", "xian", "chain_id")
    assert ConfigManager(config.path).get("xian", "chain_id") == "chain"


def test_the_shipped_settings_name_no_administrator() -> None:
    shipped = json.loads((Path(__file__).parents[1] / "cfg/global.json").read_text())
    assert shipped["admin_tg_id"] is None


@pytest.mark.parametrize("error", [Forbidden("bot can't initiate conversation with a user"), TimedOut()])
async def test_the_bot_runs_although_the_start_message_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XIAN_BOT_WALLET_KEY", "11" * 32)
    (tmp_path / "cfg").mkdir()
    (tmp_path / "plg").mkdir()
    (tmp_path / "cfg/global.json").write_text(json.dumps(SETTINGS))
    monkeypatch.setattr(ExtBot, "send_message", AsyncMock(side_effect=error))
    for method in ("initialize", "start", "stop", "shutdown"):
        monkeypatch.setattr(Application, method, AsyncMock())
    polling, serving = AsyncMock(), AsyncMock()
    monkeypatch.setattr(Updater, "start_polling", polling)
    monkeypatch.setattr("uvicorn.Server.serve", serving)

    await main.TelegramBot().run(ConfigManager(tmp_path / "cfg/global.json"), TOKEN)

    polling.assert_awaited_once()
    serving.assert_awaited_once()
