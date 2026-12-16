"""Plugin .kv files are UTF-8 JSON objects, including files written by PickleDB."""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any


class KeyValueStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()

    def read(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            raise ValueError(f"Expected a JSON object in {self.path}")
        return data

    @contextmanager
    def _edit(self) -> Iterator[dict[str, Any]]:
        # Keep the entire update in one worker so cancelling the awaiting task
        # cannot release the lock while the file is still being written.
        with self._lock:
            data = self.read()
            yield data
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete_on_close=False
            ) as tmp:
                json.dump(data, tmp, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, self.path)

    def set(self, key: str, value: Any) -> bool:
        with self._edit() as data:
            data[str(key)] = value
        return True

    def delete(self, key: str, is_prefix: bool) -> bool | None:
        with self._edit() as data:
            if not is_prefix:
                return data.pop(str(key), None) is not None
            for name in list(data):
                if name.startswith(key):
                    del data[name]
        return None
