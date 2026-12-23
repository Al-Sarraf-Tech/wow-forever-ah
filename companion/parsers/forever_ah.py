"""ForeverAHScanner.lua -> ForeverAHScannerDB."""
from __future__ import annotations

from typing import Any

from .base import BaseParser, as_int, clean_history, lua_list, norm_ts, register
from .lua_parser import LuaTable, parse_saved_variables


class ForeverAHParser(BaseParser):
    name = "forever_ah"
    filenames = ("ForeverAHScanner.lua",)
    globals = ("ForeverAHScannerDB",)

    def parse_text(self, text: str) -> dict[str, Any]:
        db = parse_saved_variables(text).get("ForeverAHScannerDB")
        if not isinstance(db, LuaTable):
            raise ValueError("ForeverAHScannerDB not found")
        markets: dict[str, Any] = {}
        realms = db.get("realms")
        if isinstance(realms, LuaTable):
            for market, m in realms.items():
                if not isinstance(market, str) or not isinstance(m, LuaTable):
                    continue
                items_in = m.get("items")
                items: dict[str, Any] = {}
                if isinstance(items_in, LuaTable):
                    for iid, it in items_in.items():
                        iid_i = as_int(iid)
                        if iid_i is None or not isinstance(it, LuaTable):
                            continue
                        hist = []
                        for row in clean_history(lua_list(it.get("h"))):
                            row = (row + [None] * 5)[:5]
                            hist.append(row)
                        seen = norm_ts(it.get("seen")) or (hist[-1][0] if hist else None)
                        if seen is None:
                            continue
                        name = it.get("name")
                        items[str(iid_i)] = {
                            "name": name if isinstance(name, str) else None,
                            "min": as_int(it.get("min")),
                            "mkt": as_int(it.get("mkt")),
                            "qty": as_int(it.get("qty")),
                            "cnt": as_int(it.get("cnt")),
                            "seen": seen,
                            "h": hist,
                        }
                if items:
                    markets[market] = {"items": items}
        return {"source": self.name, "built": norm_ts(db.get("built")), "markets": markets}


register(ForeverAHParser())
