"""Parser registry for SavedVariables formats.

Normalized snapshot returned by every parser::

    {
      "source": "forever_ah",
      "built": 1798000000,               # unix seconds or None
      "markets": {
        "US PvP - Horde": {
          "items": {
            "2589": {"name": "Linen Cloth" | None, "min": int|None, "mkt": int|None,
                      "qty": int|None, "cnt": int|None, "seen": int,
                      "h": [[t, mkt, min, qty, cnt], ...]}
          }
        }
      }
    }

All prices are integer copper *per unit*. To add support for another addon
(e.g. TradeSkillMaster), drop a new module in this package that subclasses
BaseParser and calls register(MyParser()).
"""
from __future__ import annotations

import hashlib
import importlib
import os
import pkgutil
from pathlib import Path
from typing import Any

from .lua_parser import LuaTable, parse_saved_variables

PRIVATE_FILES = {"goonbergterminal.lua"}  # contains personal data; never read


class BaseParser:
    name = "base"
    filenames: tuple[str, ...] = ()
    globals: tuple[str, ...] = ()

    def matches(self, path: Path, text: str | None = None) -> bool:
        fn = path.name.lower()
        if fn in PRIVATE_FILES:
            return False
        if fn in {f.lower() for f in self.filenames}:
            return True
        if text is None:
            return False
        return any((g + " ") in text or (g + "=") in text for g in self.globals)

    def parse_text(self, text: str) -> dict[str, Any]:
        raise NotImplementedError

    def parse_file(self, path: Path) -> dict[str, Any]:
        if path.name.lower() in PRIVATE_FILES:
            raise ValueError(f"{path.name} holds personal data and is never read")
        text = path.read_text(encoding="utf-8", errors="replace")
        snap = self.parse_text(text)
        snap["source"] = self.name
        return snap


_REGISTRY: list[BaseParser] = []


def register(p: BaseParser) -> BaseParser:
    if all(x.name != p.name for x in _REGISTRY):
        _REGISTRY.append(p)
    return p


def load_all() -> list[BaseParser]:
    pkg_dir = os.path.dirname(__file__)
    for m in pkgutil.iter_modules([pkg_dir]):
        if m.name not in ("lua_parser", "base"):
            importlib.import_module(f"{__package__}.{m.name}")
    return list(_REGISTRY)


def detect(path: Path) -> BaseParser | None:
    if path.name.lower() in PRIVATE_FILES:
        return None
    parsers = load_all()
    for p in parsers:
        if path.name.lower() in {f.lower() for f in p.filenames}:
            return p
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:2_000_000]
    except OSError:
        return None
    for p in parsers:
        if p.matches(path, head):
            return p
    return None


# ---------------------------------------------------------------- helpers
def as_int(v: Any) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return int(round(v))
    if isinstance(v, str):
        try:
            return int(round(float(v)))
        except ValueError:
            return None
    return None


def lua_list(v: Any) -> list:
    if isinstance(v, LuaTable):
        return v.array()
    if isinstance(v, list):
        return v
    return []


def norm_ts(t: Any) -> int | None:
    t = as_int(t)
    if t is None or t <= 0:
        return None
    if t > 10**12:  # milliseconds
        t //= 1000
    return t


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_history(rows: list, width_min: int = 2) -> list[list]:
    out = []
    for r in rows:
        vals = lua_list(r)
        if len(vals) < width_min:
            continue
        t = norm_ts(vals[0])
        if t is None:
            continue
        out.append([t] + [as_int(x) for x in vals[1:]])
    out.sort(key=lambda x: x[0])
    return out
