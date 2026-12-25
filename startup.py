"""Checks before the bot runs: complete settings and only one bot per data directory."""

import fcntl
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from config import ConfigManager
from credentials import TELEGRAM_TOKEN


class StartupError(RuntimeError):
    """The bot must not start; the message says why."""


def is_url(value: Any) -> bool:
    return isinstance(value, str) and urlsplit(value).scheme in ("http", "https") and bool(urlsplit(value).netloc)


def is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Setting: (check, what it has to be, whether it may be left out)
SETTINGS = {
    ("admin_tg_id",): (lambda value: type(value) is int, "a Telegram user ID", False),
    ("webserver_host",): (is_text, "a host name or address", True),
    ("webserver_port",): (lambda value: type(value) is int and 0 < value < 65536, "a port number", False),
    ("xian", "node"): (is_url, "an http(s) URL", False),
    ("xian", "graph_ql"): (is_url, "an http(s) URL", False),
    ("xian", "explorer"): (is_url, "an http(s) URL", False),
    ("xian", "chain_id"): (is_text, "a chain ID", True),
}


def check_settings(config: ConfigManager, token: str | None) -> None:
    problems = []
    if not re.fullmatch(r"\d+:[\w-]+", token or ""):
        problems.append(f"{TELEGRAM_TOKEN} must be the bot token from Telegram")
    for path, (valid, expected, optional) in SETTINGS.items():
        value = config.get(*path)
        if not valid(value) and not (optional and value is None):
            problems.append(f"{'.'.join(path)} in {config.path} must be {expected}")
    if problems:
        raise StartupError("; ".join(problems))


@contextmanager
def single_instance(directory: Path) -> Iterator[None]:
    """Hold the wallets' directory; two bots would both execute the same command."""
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "bot.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StartupError(f"another bot is already running with the data in {directory}") from exc
        yield
