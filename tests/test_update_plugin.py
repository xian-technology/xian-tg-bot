import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile, ZipInfo

import pytest
import telegram

from plg.update.safe_zip import safe_extract_plugin_zip
from plg.update.update import Update


def _write_zip(path: Path, entries: dict[str, str | bytes], *, symlink: str | None = None) -> None:
    with ZipFile(path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
        if symlink is not None:
            info = ZipInfo(symlink)
            info.external_attr = 0o120777 << 16
            archive.writestr(info, "target.py")


def test_safe_extract_plugin_zip_extracts_regular_members(tmp_path: Path) -> None:
    zip_path = tmp_path / "plugin.zip"
    destination = tmp_path / "plugin"
    _write_zip(zip_path, {"main.py": "print('ok')\n", "res/config.json": "{}"})

    with ZipFile(zip_path) as archive:
        safe_extract_plugin_zip(archive, destination)

    assert (destination / "main.py").read_text() == "print('ok')\n"
    assert (destination / "res" / "config.json").read_text() == "{}"


@pytest.mark.parametrize(
    "member_name",
    [
        "../escape.py",
        "/absolute.py",
        r"..\escape.py",
        "nested/../../escape.py",
    ],
)
def test_safe_extract_plugin_zip_rejects_path_traversal(
    tmp_path: Path, member_name: str
) -> None:
    zip_path = tmp_path / "plugin.zip"
    destination = tmp_path / "plugin"
    _write_zip(zip_path, {member_name: "bad"})

    with ZipFile(zip_path) as archive, pytest.raises(ValueError):
        safe_extract_plugin_zip(archive, destination)

    assert not (tmp_path / "escape.py").exists()


def test_safe_extract_plugin_zip_rejects_symlinks(tmp_path: Path) -> None:
    zip_path = tmp_path / "plugin.zip"
    destination = tmp_path / "plugin"
    _write_zip(zip_path, {"main.py": "ok"}, symlink="link.py")

    with ZipFile(zip_path) as archive, pytest.raises(ValueError):
        safe_extract_plugin_zip(archive, destination)


@pytest.mark.parametrize(("outcome", "said"), [
    ((True, "Plugin 'tip' enabled"), "Plugin 'tip' enabled"),
    ((False, "invalid syntax (<tip.py>, line 1)"), "invalid syntax (&lt;tip.py&gt;, line 1)"),
])
async def test_an_upload_reports_whether_the_plugin_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: tuple[bool, str], said: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plg/tip").mkdir(parents=True)
    plugin = object.__new__(Update)
    plugin._tgb = SimpleNamespace(plugins={"tip": object()}, enable_plugin=AsyncMock(return_value=outcome))
    message = AsyncMock(spec=telegram.Message)
    message.document = SimpleNamespace(file_name="tip.py")
    message.effective_attachment = AsyncMock()
    update = object.__new__(telegram.Update)
    update._frozen = False
    update.message = message

    await inspect.unwrap(Update.update_callback)(plugin, update, None)

    (text,), _ = message.reply_text.await_args
    assert said in text
    assert ("\N{WHITE HEAVY CHECK MARK}" in text) == outcome[0]


async def test_a_corrected_upload_replaces_one_that_did_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A broken upload leaves the plugin disabled, so it is not among the loaded ones.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plg/tip").mkdir(parents=True)
    plugin = object.__new__(Update)
    plugin._tgb = SimpleNamespace(plugins={}, enable_plugin=AsyncMock(return_value=(True, "enabled")))
    update = object.__new__(telegram.Update)
    update._frozen = False

    for file_name in ("tip.py", "other.py", "...py"):
        update.message = AsyncMock(spec=telegram.Message)
        update.message.document = SimpleNamespace(file_name=file_name)
        update.message.effective_attachment = AsyncMock()
        await inspect.unwrap(Update.update_callback)(plugin, update, None)

    plugin.tgb.enable_plugin.assert_awaited_once_with("tip")
