"""What is known about camera sensors beyond what the system reports: one TOML file each.

A sensor without a file still works; it gets a generic profile without trigger."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


@dataclass(frozen=True)
class Profile:
    model: str
    title: str
    ids: tuple[str, ...]
    shutter: str = "unknown"
    base_size: tuple[int, int] | None = None
    modules: str = ""
    trigger: dict[str, Any] = field(default_factory=dict)


def load_all() -> list[Profile]:
    out = []
    for entry in sorted(files(__name__).iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".toml"):
            d = tomllib.loads(entry.read_text(encoding="utf-8"))
            out.append(Profile(model=d["model"], title=d["title"], ids=tuple(d["ids"]), shutter=d["shutter"],
                               base_size=tuple(d["base_size"]), modules=d.get("modules", ""),
                               trigger=d.get("trigger", {})))
    return out


def find(sensor_id: str) -> Profile:
    """The profile for a sensor as the camera system names it ("imx296", "imx708_wide")."""
    name = sensor_id.lower()
    for p in load_all():
        if name in p.ids:
            return p
    return Profile(model=name.split("_")[0].upper(), title=name, ids=(name,))
