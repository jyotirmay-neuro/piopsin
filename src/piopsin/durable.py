"""Files that survive a power cut.

`atomic_write` replaces a file so that after a power cut it holds either the old or the new content, never a mix.
`TwoCopyStore` adds a second line of defence for storage that lies about having written: two generations are kept,
each with a checksum, and loading falls back to the older one when the newer one is damaged.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any


def fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def seal(value: dict[str, Any]) -> bytes:
    """JSON with its own checksum."""
    body = json.dumps(value, sort_keys=True, indent=1)
    return f"{hashlib.sha256(body.encode()).hexdigest()}\n{body}\n".encode()


def unseal(data: bytes) -> dict[str, Any] | None:
    """The sealed value, or None when the data is damaged."""
    try:
        digest, body = data.decode().split("\n", 1)
        body = body.removesuffix("\n")
        if hashlib.sha256(body.encode()).hexdigest() != digest:
            return None
        value = json.loads(body)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class TwoCopyStore:
    """A small dictionary on disk in two generations, `<name>.0` and `<name>.1`.

    `writable` is entered around every write; on the appliance it remounts the settings partition read-write for
    just that moment."""

    def __init__(self, folder: Path | str, name: str,
                 writable: Callable[[], AbstractContextManager] = nullcontext):
        self.paths = [Path(folder) / f"{name}.{i}" for i in (0, 1)]
        self._writable = writable

    def _read(self) -> list[tuple[int, int, dict]]:
        """(generation, slot, value) for every intact copy, newest first."""
        found = []
        for slot, path in enumerate(self.paths):
            try:
                value = unseal(path.read_bytes())
            except OSError:
                continue
            if value is not None and isinstance(value.get("generation"), int) and isinstance(value.get("data"), dict):
                found.append((value["generation"], slot, value["data"]))
        return sorted(found, key=lambda f: f[0], reverse=True)

    def load(self) -> dict[str, Any] | None:
        copies = self._read()
        return copies[0][2] if copies else None

    def save(self, data: dict[str, Any]) -> None:
        copies = self._read()
        generation, slot = (copies[0][0] + 1, 1 - copies[0][1]) if copies else (1, 0)
        with self._writable():
            atomic_write(self.paths[slot], seal({"generation": generation, "data": data}))
