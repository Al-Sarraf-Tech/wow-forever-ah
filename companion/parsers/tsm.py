"""TradeSkillMaster.lua -> TradeSkillMasterDB (prices only).

TradeSkillMaster keeps its settings and cached AuctionDB data in SavedVariables
tables keyed by scope strings::

    "<scope>@<scope name>@<key>"                e.g. "r@Realm@lastCompleteScan"
    "<scope>@<scope name>@internalData@<key>"   e.g. "f@Horde - Realm@internalData@csvAuctionDBScan"

Scopes: g global, p profile, r realm, f faction-realm, c character, s sync.
Only market price data is read:

* csvAuctionDBScan: CSV of the last AuctionDB scan (columns such as itemString,
  minBuyout, marketValue, numAuctions, quantity, optionally downloadTime),
  stored per realm or faction-realm.
* Tables keyed by item string whose rows carry minBuyout / marketValue /
  regionMarketValue / quantity fields.
* Region-wide market values (regionMarketValue), emitted as a separate
  "TSM Region" market.

Never read (personal data): anything in character scope (c@), accounting CSVs
(csvSales, csvBuys, csvIncome, csvExpense, csvExpired, csvCancelled), gold,
mail, bags/inventory, guild vaults, auction messages and per-character auction
prices. Older TSM3-style encoded (non-CSV) scanData strings are skipped.
"""
from __future__ import annotations

import csv
import io
import re
from typing import Any, Iterator

from .base import BaseParser, as_int, lua_list, norm_ts, register
from .lua_parser import LuaTable, parse_saved_variables

_ITEM_RE = re.compile(r"^(?:i:)?(\d+)(?::.*)?$")

_SCAN_KEYS = {"csvauctiondbscan", "auctiondbscan", "scandata"}
_REGION_KEYS = {"regionmarketvalue", "csvregionmarketvalue", "regionmv", "csvregionmv"}

_PRIVATE_HINTS = (
    "csvsales", "csvbuys", "csvincome", "csvexpense", "csvexpired", "csvcancelled",
    "gold", "mail", "bag", "inventory", "guild", "auctionmessages", "auctionprices",
    "character", "ledger", "money", "player",
)
_PRICE_FIELDS = ("minbuyout", "marketvalue", "marketvaluerecent", "regionmarketvalue", "quantity", "numauctions")


def _item_id(s: Any) -> str | None:
    if isinstance(s, bool) or s is None:
        return None
    if isinstance(s, (int, float)):
        return str(int(s)) if s > 0 else None
    m = _ITEM_RE.match(str(s).strip())
    if not m:
        return None
    iid = int(m.group(1))
    return str(iid) if iid > 0 else None


def _split_scope(key: Any) -> tuple[str, str, str] | None:
    if not isinstance(key, str):
        return None
    parts = key.split("@")
    if len(parts) < 3 or len(parts[0]) != 1:
        return None
    return parts[0], parts[1].strip(), parts[-1]


def _market_name(scope: str, name: str) -> str:
    """Normalize 'Horde - Realm' to 'Realm - Horde' (the style other parsers use)."""
    if scope == "g" or not name:
        return "TSM Region"
    m = re.match(r"^(Alliance|Horde|Neutral)\s*-\s*(.+)$", name, re.I)
    if m:
        return f"{m.group(2).strip()} - {m.group(1).title()}"
    return name


def _private(key_lower: str) -> bool:
    return any(h in key_lower for h in _PRIVATE_HINTS)


def _iter_scoped(node: Any, depth: int = 0) -> Iterator[tuple[str, str, str, Any]]:
    if not isinstance(node, LuaTable) or depth > 3:
        return
    for k, v in node.items():
        sc = _split_scope(k)
        if sc:
            yield sc[0], sc[1], sc[2], v
        elif isinstance(v, LuaTable) and isinstance(k, str) and not _private(k.lower()):
            yield from _iter_scoped(v, depth + 1)


_VARIANT_RE = re.compile(r"^(?:i:)?\d+:.+")


def _is_variant(s: Any) -> bool:
    return isinstance(s, str) and _VARIANT_RE.match(s.strip()) is not None


def _num(v: Any) -> int | None:
    n = as_int(v)
    return n if n is not None and n > 0 else None


def _blank() -> dict[str, Any]:
    return {"name": None, "min": None, "mkt": None, "qty": None, "cnt": None, "seen": None, "h": []}


def _put(items: dict[str, Any], iid: str, *, min_: int | None = None, mkt: int | None = None,
         qty: int | None = None, cnt: int | None = None, seen: int | None = None) -> None:
    if min_ is None and mkt is None:
        return
    cur = items.get(iid)
    if cur is None:
        cur = items[iid] = _blank()
    if min_ is not None:
        cur["min"] = min_
    if mkt is not None:
        cur["mkt"] = mkt
    if qty is not None:
        cur["qty"] = qty
    if cnt is not None:
        cur["cnt"] = cnt
    if seen is not None:
        if cur["seen"] is not None and seen < cur["seen"]:
            return
        cur["seen"] = seen
        row = [seen, cur["mkt"], cur["min"], cur["qty"], cur["cnt"]]
        if row not in cur["h"]:
            cur["h"].append(row)
            cur["h"].sort(key=lambda x: x[0])


def _is_numberish(h: str) -> bool:
    h = h.strip()
    return bool(h) and (h.replace(".", "", 1).isdigit() or _ITEM_RE.match(h) is not None
                        or h.lower().startswith(("i:", "p:")))


def _parse_csv_scan(text: str) -> tuple[list[dict[str, str]], int | None]:
    lines = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
    download = None
    if not lines:
        return [], None
    m = re.match(r"^(?:downloadTime\s*[=:]\s*)?(\d{9,13})$", lines[0].strip(), re.I)
    if m:
        download = norm_ts(m.group(1))
        lines = lines[1:]
        if not lines:
            return [], download
    first = [h.strip() for h in next(csv.reader([lines[0]]))]
    if all(_is_numberish(h) for h in first):  # headerless
        n = len(first)
        if n >= 6 and first[0].isdigit() and len(first[0]) >= 9:
            header = ["downloadtime", "itemstring", "minbuyout", "marketvalue", "numauctions", "quantity"]
        elif n >= 5:
            header = ["itemstring", "minbuyout", "marketvalue", "numauctions", "quantity"]
        elif n == 4:
            header = ["itemstring", "minbuyout", "marketvalue", "numauctions"]
        elif n == 3:
            header = ["itemstring", "minbuyout", "marketvalue"]
        else:
            header = ["itemstring", "marketvalue"]
        body = lines
    else:
        header = [h.lower() for h in first]
        body = lines[1:]
    rows: list[dict[str, str]] = []
    for rec in csv.reader(io.StringIO("\n".join(body))):
        if rec:
            rows.append({header[i]: rec[i].strip() for i in range(min(len(header), len(rec)))})
    return rows, download


def _rows_into(items: dict[str, Any], rows: list[dict[str, Any]], download: int | None, region: bool) -> None:
    for r in rows:
        raw = r.get("itemstring") or r.get("itemid") or r.get("item")
        iid = _item_id(raw)
        if iid is None:
            continue
        variant = _is_variant(raw)
        if variant and iid in items and items[iid].get("_base"):
            continue  # keep the plain item's price over suffix/variant rows
        seen = norm_ts(r.get("downloadtime") or r.get("time") or r.get("lastscan")) or download
        if region:
            _put(items, iid, mkt=_num(r.get("regionmarketvalue")) or _num(r.get("marketvalue")), seen=seen)
            continue
        min_ = _num(r.get("minbuyout"))
        mkt = _num(r.get("marketvalue")) or _num(r.get("marketvaluerecent"))
        if mkt is None and min_ is None:
            mkt = _num(r.get("regionmarketvalue"))
        cnt = as_int(r.get("numauctions"))
        _put(items, iid, min_=min_, mkt=mkt, qty=_num(r.get("quantity")),
             cnt=cnt if cnt is not None and cnt >= 0 else None, seen=seen)
        if not variant and iid in items:
            items[iid]["_base"] = True


def _table_into(items: dict[str, Any], tbl: LuaTable, download: int | None, region: bool) -> None:
    for k, v in tbl.items():
        iid = _item_id(k)
        if iid is None:
            continue
        if isinstance(v, LuaTable):
            low = {str(kk).lower(): vv for kk, vv in v.items()}
            seen = norm_ts(low.get("downloadtime") or low.get("time") or low.get("lastscan")) or download
            _rows_into(items, [dict(low, itemstring=iid, **({"downloadtime": seen} if seen else {}))],
                       download, region)
        else:
            _put(items, iid, mkt=_num(v), seen=download)


def _looks_price_table(tbl: LuaTable) -> bool:
    for k, v in tbl.items():
        if _item_id(k) is None:
            continue
        if isinstance(v, LuaTable):
            if any(str(kk).lower() in _PRICE_FIELDS for kk in v.keys()):
                return True
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            return True
    return False


class TSMParser(BaseParser):
    name = "tsm"
    filenames = ("TradeSkillMaster.lua",)
    globals = ("TradeSkillMasterDB",)

    def parse_text(self, text: str) -> dict[str, Any]:
        db = parse_saved_variables(text).get("TradeSkillMasterDB")
        if not isinstance(db, LuaTable):
            raise ValueError("TradeSkillMasterDB not found")

        entries = list(_iter_scoped(db))
        scan_times: dict[tuple[str, str], int] = {}
        for scope, sname, key, val in entries:
            if scope == "c":
                continue
            if key.lower() in ("lastcompletescan", "lastauctiondbscan", "lastscan"):
                t = norm_ts(val)
                if t:
                    scan_times[(scope, sname)] = t

        markets: dict[str, dict[str, Any]] = {}
        for scope, sname, key, val in entries:
            if scope == "c":
                continue
            kl = key.lower()
            if _private(kl):
                continue
            is_region = kl in _REGION_KEYS or (scope == "g" and "region" in kl and "market" in kl)
            is_scan = kl in _SCAN_KEYS or ("auctiondb" in kl and "scan" in kl)
            if not (is_region or is_scan):
                continue
            if is_region:
                market = f"TSM Region ({sname})" if sname else "TSM Region"
            else:
                market = _market_name(scope, sname)
            download = scan_times.get((scope, sname))
            items = markets.setdefault(market, {})
            self._consume(items, val, download, is_region)

        built: int | None = max(scan_times.values()) if scan_times else None
        out: dict[str, Any] = {}
        for mk, items in markets.items():
            items = {k: {kk: vv for kk, vv in v.items() if kk != "_base"}
                     for k, v in items.items() if v["min"] is not None or v["mkt"] is not None}
            if not items:
                continue
            for v in items.values():
                if v["seen"]:
                    built = max(built or 0, v["seen"])
            out[mk] = {"items": items}
        return {"source": self.name, "built": built, "markets": out}

    @staticmethod
    def _consume(items: dict[str, Any], val: Any, download: int | None, region: bool) -> None:
        if isinstance(val, str):
            if "," in val:
                rows, dl = _parse_csv_scan(val)
                _rows_into(items, rows, dl or download, region)
            return
        if not isinstance(val, LuaTable):
            return
        low = {str(kk).lower(): vv for kk, vv in val.items()}
        dl = norm_ts(low.get("downloadtime")) or download
        inner = low.get("data", low.get("items"))
        target = inner if isinstance(inner, (LuaTable, str)) else val
        if isinstance(target, str):
            if "," in target:
                rows, dl2 = _parse_csv_scan(target)
                _rows_into(items, rows, dl2 or dl, region)
            return
        if not isinstance(target, LuaTable):
            return
        arr = lua_list(target)
        if arr and all(isinstance(x, LuaTable) for x in arr):
            rows = [{str(kk).lower(): vv for kk, vv in x.items()} for x in arr]
            _rows_into(items, rows, dl, region)
        elif _looks_price_table(target):
            _table_into(items, target, dl, region)


register(TSMParser())

