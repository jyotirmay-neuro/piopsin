"""Which computer this is."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

DEVICE_TREE = Path("/proc/device-tree")

_BOARDS = (
    (r"Raspberry Pi 3 Model B Plus", "Pi3B+"), (r"Raspberry Pi 3 Model A Plus", "Pi3A+"),
    (r"Raspberry Pi 3 Model B", "Pi3B"), (r"Raspberry Pi Zero 2", "PiZero2"), (r"Raspberry Pi 4 ", "Pi4"),
    (r"Raspberry Pi 400", "Pi400"), (r"Raspberry Pi 500", "Pi500"), (r"Raspberry Pi 5 ", "Pi5"),
    (r"Raspberry Pi Compute Module 3 Plus", "CM3+"), (r"Raspberry Pi Compute Module (\w+)", r"CM\1"),
)


def _read(path: Path) -> str:
    try:
        return path.read_bytes().rstrip(b"\0").decode(errors="replace").strip()
    except OSError:
        return ""


def board_code(model: str) -> str:
    """Short name of a board from the text in its device tree: "Pi3B+"."""
    for pattern, code in _BOARDS:
        m = re.search(pattern, model + " ")
        if m:
            return m.expand(code)
    return "Linux"


def board(tree: Path = DEVICE_TREE) -> str:
    return board_code(_read(tree / "model"))


def serial(tree: Path = DEVICE_TREE, machine_id: Path = Path("/etc/machine-id")) -> str:
    """Eight characters that stay the same when the SD card is written anew: the end of the board's own serial number."""
    number = _read(tree / "serial-number")
    if re.fullmatch(r"[0-9a-fA-F]{8,}", number) and set(number) != {"0"}:
        return number[-8:].upper()
    return hashlib.sha256((_read(machine_id) or "unknown").encode()).hexdigest()[:8].upper()
