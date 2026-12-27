"""The archive of /backup has to open again, whatever the bot writes meanwhile."""

import asyncio
import inspect
import io
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TelegramError

from plg.backup.backup import Backup


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dat").mkdir()
    path = tmp_path / "dat/global.db"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE wallets(user_id INTEGER, note TEXT)")
        con.executemany("INSERT INTO wallets VALUES (?, ?)", [(number, "a" * 500) for number in range(500)])
    con.close()
    return path


async def backup(send: AsyncMock) -> AsyncMock:
    plugin = object.__new__(Backup)
    status = AsyncMock()
    message = SimpleNamespace(reply_text=AsyncMock(return_value=status))
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=1))
    context = SimpleNamespace(args=[], bot=SimpleNamespace(send_document=send))
    await inspect.unwrap(Backup.backup_callback)(plugin, update, context)
    return status


async def test_a_backup_made_during_a_write_opens_again(database: Path, tmp_path: Path) -> None:
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA cache_size=2")
    writer.execute("UPDATE wallets SET note = ?", ("b" * 900,))
    asyncio.get_running_loop().call_later(0.3, writer.commit)
    archive = io.BytesIO()

    async def keep(**kwargs: object) -> None:
        archive.write(kwargs["document"].read())
        assert "Not included" not in kwargs["caption"]

    status = await backup(AsyncMock(side_effect=keep))

    status.delete.assert_awaited_once()
    assert not list((tmp_path / "bck").iterdir())
    with zipfile.ZipFile(archive) as zf:
        assert zf.namelist() == ["dat/global.db"]
        zf.extractall(tmp_path / "restored")
    restored = sqlite3.connect(tmp_path / "restored/dat/global.db")
    assert restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert restored.execute("SELECT note, count(*) FROM wallets GROUP BY note").fetchall() == [("b" * 900, 500)]


async def test_a_backup_telegram_refuses_stays_on_disk(database: Path, tmp_path: Path) -> None:
    status = await backup(AsyncMock(side_effect=TelegramError("Request Entity Too Large")))

    [kept] = (tmp_path / "bck").glob("*.zip")
    assert f"bck/{kept.name}" in status.edit_text.await_args.args[0]


async def test_a_file_that_cannot_be_read_is_named(database: Path, tmp_path: Path) -> None:
    (tmp_path / "gone.json").symlink_to(tmp_path / "nothing")
    send = AsyncMock()

    await backup(send)

    assert "gone.json" in send.await_args.kwargs["caption"]
