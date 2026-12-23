"""GoonbergShare.lua -> GoonbergShareDB (the prices-only export written by /goon share).

Shape: { v = 1, built = <t>, realms = { ["<market>"] = { items = { [itemID] = { h = {...} } } } } }
where h is a flat repeating sequence t, price, qty, sold, ... (or rows of arrays).

GoonbergTerminal.lua is deliberately NOT supported: it holds personal data.
"""
from __future__ import annotations

from typing import Any

from .base import BaseParser, as_int, lua_list, norm_ts, register
from .lua_parser import LuaTable, parse_saved_variables

STRIDE_CANDIDATES = (4, 5, 3)


def _rows_from_history(h: Any) -> list[list]:
    vals = lua_list(h)
    if not vals:
        return []
    if all(isinstance(v, (LuaTable, list)) for v in vals):
        rows = []
        for v in vals:
            r = lua_list(v)
            if len(r) >= 2:
                rows.append(r)
        return rows
    nums = [as_int(v) for v in vals]
    # flat layout: pick the stride that yields plausible unix timestamps in column 0
    for stride in STRIDE_CANDIDATES:
        if len(nums) % stride:
            continue
        rows = [nums[i:i + stride] for i in range(0, len(nums), stride)]
        if rows and all(r[0] and (r[0] > 10**8) for r in rows):
            return rows
    # fallback: assume 4
    return [nums[i:i + 4] for i in range(0, len(nums) - len(nums) % 4, 4)]


class GoonbergShareParser(BaseParser):
    name = "goonberg_share"
    filenames = ("GoonbergShare.lua",)
    globals = ("GoonbergShareDB",)

    def parse_text(self, text: str) -> dict[str, Any]:
        db = parse_saved_variables(text).get("GoonbergShareDB")
        if not isinstance(db, LuaTable):
            raise ValueError("GoonbergShareDB not found")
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
                        if iid_i is None:
                            continue
                        h = it.get("h") if isinstance(it, LuaTable) else it
                        rows = []
                        for r in _rows_from_history(h):
                            t = norm_ts(r[0])
                            price = as_int(r[1]) if len(r) > 1 else None
                            if t is None or price is None or price <= 0:
                                continue
                            qty = as_int(r[2]) if len(r) > 2 else None
                            rows.append([t, price, price, qty, None])
                        rows.sort(key=lambda x: x[0])
                        if not rows:
                            continue
                        last = rows[-1]
                        items[str(iid_i)] = {
                            "name": None, "min": last[2], "mkt": last[1],
                            "qty": last[3], "cnt": None, "seen": last[0], "h": rows,
                        }
                if items:
                    markets[market] = {"items": items}
        return {"source": self.name, "built": norm_ts(db.get("built")), "markets": markets}


register(GoonbergShareParser())
