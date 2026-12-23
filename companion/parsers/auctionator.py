"""Auctionator.lua -> AUCTIONATOR_PRICE_DATABASE (+ AUCTIONATOR_PRICING_HISTORY).

Supported layouts
-----------------
* Legacy Auctionator (dbversion 2): AUCTIONATOR_PRICE_DATABASE[realm][key] = price
  with optional AUCTIONATOR_PRICING_HISTORY[realm][key] = {is = "YYYYMMDD:price:avail;..."}.
* Auctionator 8.3+ (dbversion 6/7): [realm][key] = {m=, l=, h=, a=}; dbversion 7 stores
  the realm table as one CBOR string.
* Auctionator v360 (dbversion 8, "key serialized"): the realm table is split into parts
  of about 10,000 entries, each part CBOR-serialized into a Lua string::

      AUCTIONATOR_PRICE_DATABASE = {
        ["__dbversion"] = 8,
        ["<realm>"] = { "<cbor part 1>", "<cbor part 2>", ..., ["serialized"] = true },
      }

  Each decoded entry is dbKey -> {m=, l=, h=, a=}:
    m  last seen minimum buyout (copper per unit)
    l  {[day] = lowest min-buyout seen that day}
    h  {[day] = highest min-buyout seen that day}
    a  {[day] = highest quantity available seen that day}
  day counts days since 2020-01-01 (Auctionator SCAN_DAY_0). dbKeys are the item id
  ("2589"), "gr:<itemId>:<suffixIndex>" for Forever gear with a random suffix,
  "g:<itemId>:<itemLevel>" or "p:<speciesId>" for pets.

Item keys may be numeric ids ("2589"), names, or ids with suffixes such as
"2589:0" / "2589-..." (newer versions). The realm key is used as the market key
as-is (e.g. "Realm Name - Alliance"); the server normalizes it.

Prices are treated as the market (mkt) unit price.

Binary safety: CBOR parts contain arbitrary bytes, but the companion reads
SavedVariables as UTF-8 with errors="replace", which destroys those bytes. When the
text handed to AuctionatorParser.parse_text shows that loss, the parser recovers the
original bytes from its caller (the uploader keeps the raw bytes it read in a local
named "data") or by re-reading the matching Auctionator.lua from the WoW folders,
and decodes them byte-for-byte (latin-1).
"""
from __future__ import annotations

import datetime as dt
import os
import re
import struct
import sys
from pathlib import Path
from typing import Any

from .base import BaseParser, as_int, lua_list, norm_ts, register
from .lua_parser import LuaTable, parse_saved_variables

_ID_RE = re.compile(r"^(\d+)(?:[:\-].*)?$")
_GEAR_RE = re.compile(r"^(gr|g):(\d+)(?::(.*))?$")
_META_KEYS = {"serialized", "suffixes", "version", "pending"}

# 2020-01-01 00:00 UTC. Auctionator measures days from local midnight of that date,
# so day timestamps are accurate to within the client's UTC offset.
SCAN_DAY_0 = int(dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc).timestamp())


class AuctionatorParser(BaseParser):
    name = "auctionator"
    filenames = ("Auctionator.lua",)
    globals = ("AUCTIONATOR_PRICE_DATABASE",)

    def parse_file(self, path: Path) -> dict[str, Any]:
        if path.name.lower() == "goonbergterminal.lua":
            raise ValueError(f"{path.name} holds personal data and is never read")
        raw = path.read_bytes()
        snap = self.parse_text(raw.decode("latin-1"))
        snap["source"] = self.name
        return snap

    def parse_text(self, text: str) -> dict[str, Any]:
        text = _byte_safe_text(text)
        g = parse_saved_variables(text)
        db = g.get("AUCTIONATOR_PRICE_DATABASE")
        if not isinstance(db, LuaTable):
            raise ValueError("AUCTIONATOR_PRICE_DATABASE not found")
        hist_db = g.get("AUCTIONATOR_PRICING_HISTORY")
        markets: dict[str, Any] = {}
        built = None
        for market, entries in db.items():
            if not isinstance(market, str) or market.startswith("__"):
                continue
            realm = _decode_realm(entries)
            if realm is None:
                continue
            if _is_record_db(realm):
                mk, latest = _records_market(realm)
                if latest:
                    built = max(built or 0, latest)
                if mk:
                    markets[market] = mk
                continue
            items: dict[str, Any] = {}
            names: dict[str, Any] = {}
            for key, price in realm.items():
                p = as_int(price)
                if p is None or p <= 0:
                    continue
                k = str(key)
                m = _ID_RE.match(k)
                if m:
                    items[m.group(1)] = {"name": None, "min": None, "mkt": p, "qty": None, "cnt": None,
                                         "seen": None, "h": []}
                else:
                    names[k] = {"name": k, "min": None, "mkt": p, "qty": None, "cnt": None, "seen": None, "h": []}
            # history: AUCTIONATOR_PRICING_HISTORY[market][key] = { ["is"]="YYYYMMDD:price:avail;..." } or list
            mh = hist_db.get(market) if isinstance(hist_db, LuaTable) else None
            latest = 0
            if isinstance(mh, LuaTable):
                for key, rec in mh.items():
                    pts = _history_points(rec)
                    if not pts:
                        continue
                    k = str(key)
                    m = _ID_RE.match(k)
                    tgt = items.get(m.group(1)) if m else names.get(k)
                    if tgt is None:
                        last = pts[-1]
                        tgt = {"name": None if m else k, "min": None, "mkt": last[1], "qty": None, "cnt": None,
                               "seen": None, "h": []}
                        if m:
                            items[m.group(1)] = tgt
                        else:
                            names[k] = tgt
                    tgt["h"] = pts
                    tgt["seen"] = pts[-1][0]
                    latest = max(latest, pts[-1][0])
            for d in (items, names):
                for v in d.values():
                    if v["seen"] is None:
                        v["seen"] = latest or None
            if latest:
                built = max(built or 0, latest)
            if items or names:
                mk: dict[str, Any] = {"items": items}
                if names:
                    mk["names"] = names
                markets[market] = mk
        return {"source": self.name, "built": built, "markets": markets}


# ------------------------------------------------------------ binary safety
def _byte_safe_text(text: str) -> str:
    """Return text with every original byte preserved as a latin-1 character."""
    if "\ufffd" not in text:
        try:
            text.encode("latin-1")
            return text  # ASCII or already byte-preserving (latin-1) text
        except UnicodeEncodeError:
            # Valid multi-byte UTF-8 decoded losslessly: re-encode to the original bytes.
            return text.encode("utf-8").decode("latin-1")
    raw = _recover_raw_bytes(text)
    if raw is None:
        raise ValueError("Auctionator.lua contains binary CBOR data that was lost by UTF-8 decoding; "
                         "read the file as bytes and decode with latin-1")
    return raw.decode("latin-1")


def _matches(raw: bytes, text: str) -> bool:
    return raw.decode("utf-8", errors="replace") == text


def _recover_raw_bytes(text: str) -> bytes | None:
    # 1) callers (uploader.run_cycle) hold the raw file bytes in a local variable
    try:
        frame: Any = sys._getframe(1)
    except ValueError:  # pragma: no cover
        frame = None
    depth = 0
    while frame is not None and depth < 12:
        for v in list(frame.f_locals.values()):
            if isinstance(v, (bytes, bytearray)) and len(v) >= len(text) // 4:
                b = bytes(v)
                if _matches(b, text):
                    return b
        frame = frame.f_back
        depth += 1
    # 2) fall back to re-reading Auctionator.lua from the WoW folders
    for p in _candidate_files():
        try:
            b = p.read_bytes()
        except OSError:
            continue
        if _matches(b, text):
            return b
    return None


def _candidate_files() -> list[Path]:
    roots: list[Path] = []
    env = os.environ.get("FOREVER_AH_WOW_PATH")
    if env:
        roots.append(Path(env))
    home = Path.home()
    roots += [
        home / "Games" / "battlenet" / "drive_c" / "Program Files (x86)" / "World of Warcraft",
        home / ".wine" / "drive_c" / "Program Files (x86)" / "World of Warcraft",
        home / ".local" / "share" / "Steam" / "steamapps" / "compatdata",
        Path("C:/Program Files (x86)/World of Warcraft"),
        Path("/Applications/World of Warcraft"),
    ]
    out: list[Path] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for pat in ("*/WTF/Account/*/SavedVariables/Auctionator.lua",
                        "*/WTF/Account/*/*/SavedVariables/Auctionator.lua",
                        "WTF/Account/*/SavedVariables/Auctionator.lua"):
                out += list(root.glob(pat))
        except OSError:
            continue
    return out


# ------------------------------------------------------------ CBOR (RFC 8949 subset)
class CBORError(ValueError):
    pass


def cbor_loads(b: bytes) -> Any:
    v, _ = _cbor_item(b, 0)
    return v


def _cbor_arg(b: bytes, i: int, ai: int) -> tuple[int, int]:
    if ai < 24:
        return ai, i
    if ai == 24:
        return b[i], i + 1
    if ai == 25:
        return struct.unpack_from(">H", b, i)[0], i + 2
    if ai == 26:
        return struct.unpack_from(">I", b, i)[0], i + 4
    if ai == 27:
        return struct.unpack_from(">Q", b, i)[0], i + 8
    raise CBORError(f"invalid additional info {ai}")


def _cbor_item(b: bytes, i: int) -> tuple[Any, int]:
    if i >= len(b):
        raise CBORError("truncated CBOR")
    ib = b[i]
    i += 1
    mt, ai = ib >> 5, ib & 31
    if mt == 0:
        return _cbor_arg(b, i, ai)
    if mt == 1:
        n, i = _cbor_arg(b, i, ai)
        return -1 - n, i
    if mt in (2, 3):
        if ai == 31:
            chunks: list = []
            while b[i] != 0xFF:
                v, i = _cbor_item(b, i)
                chunks.append(v)
            i += 1
            return (b"".join(chunks) if mt == 2 else "".join(chunks)), i
        n, i = _cbor_arg(b, i, ai)
        s = b[i:i + n]
        if len(s) != n:
            raise CBORError("truncated CBOR string")
        i += n
        return (s if mt == 2 else s.decode("utf-8", "replace")), i
    if mt == 4:
        out: list = []
        if ai == 31:
            while b[i] != 0xFF:
                v, i = _cbor_item(b, i)
                out.append(v)
            return out, i + 1
        n, i = _cbor_arg(b, i, ai)
        for _ in range(n):
            v, i = _cbor_item(b, i)
            out.append(v)
        return out, i
    if mt == 5:
        m: dict = {}
        if ai == 31:
            while b[i] != 0xFF:
                k, i = _cbor_item(b, i)
                v, i = _cbor_item(b, i)
                m[_hashable(k)] = v
            return m, i + 1
        n, i = _cbor_arg(b, i, ai)
        for _ in range(n):
            k, i = _cbor_item(b, i)
            v, i = _cbor_item(b, i)
            m[_hashable(k)] = v
        return m, i
    if mt == 6:  # tag: ignore, return content
        _, i = _cbor_arg(b, i, ai)
        return _cbor_item(b, i)
    if mt == 7:
        if ai == 20:
            return False, i
        if ai == 21:
            return True, i
        if ai in (22, 23):
            return None, i
        if ai == 25:
            return struct.unpack_from(">e", b, i)[0], i + 2
        if ai == 26:
            return struct.unpack_from(">f", b, i)[0], i + 4
        if ai == 27:
            return struct.unpack_from(">d", b, i)[0], i + 8
    raise CBORError(f"unsupported CBOR byte 0x{ib:02x}")


def _hashable(k: Any) -> Any:
    if isinstance(k, (list, dict)):
        return repr(k)
    return k


def _to_cbor_bytes(s: Any) -> bytes | None:
    if isinstance(s, (bytes, bytearray)):
        return bytes(s)
    if isinstance(s, str):
        try:
            return s.encode("latin-1")
        except UnicodeEncodeError:
            return None
    return None


def _decode_cbor_maybe(v: Any, depth: int = 0) -> Any:
    """Decode a CBOR string; nested serialization is unwrapped."""
    raw = _to_cbor_bytes(v)
    if raw is None or depth > 4:
        return None
    try:
        d = cbor_loads(raw)
    except (CBORError, IndexError, struct.error):
        return None
    if isinstance(d, (bytes, str)):
        return _decode_cbor_maybe(d, depth + 1)
    return d


# ------------------------------------------------------------ v360 / record DBs
def _decode_realm(entries: Any) -> dict | None:
    """Return the realm's key -> record/price mapping (decoding CBOR parts)."""
    if isinstance(entries, (str, bytes)):
        d = _decode_cbor_maybe(entries)
        if isinstance(d, dict):
            parts = _parts_of(d)
            if parts is not None:
                return _decode_parts(parts)
        return d if isinstance(d, dict) else None
    if not isinstance(entries, LuaTable):
        return None
    parts = _parts_of(entries)
    if parts is not None:
        return _decode_parts(parts)
    return entries


def _parts_of(t: dict) -> list | None:
    """If t is a serialized parts container, return its parts (possibly empty)."""
    arr = []
    i = 1
    while i in t:
        arr.append(t[i])
        i += 1
    if t.get("serialized") is True or t.get(b"serialized") is True:
        return arr
    if arr and all(isinstance(k, int) for k in t.keys()) and all(isinstance(x, (str, bytes)) for x in arr):
        return arr
    return None


def _decode_parts(parts: list, depth: int = 0) -> dict:
    result: dict = {}
    if depth > 4:
        return result
    for p in parts:
        if isinstance(p, dict):
            inner = _parts_of(p)
            d = _decode_parts(inner, depth + 1) if inner is not None else p
        else:
            d = _decode_cbor_maybe(p)
            if isinstance(d, dict):
                inner = _parts_of(d)
                if inner is not None:
                    d = _decode_parts(inner, depth + 1)
        if isinstance(d, dict):
            result.update(d)
    return result


def _s(k: Any) -> str:
    if isinstance(k, bytes):
        return k.decode("utf-8", "replace")
    return str(k)


def _field(rec: dict, name: str) -> Any:
    if name in rec:
        return rec[name]
    return rec.get(name.encode("ascii"))


def _is_record_db(realm: dict) -> bool:
    seen = 0
    for k, v in realm.items():
        if _s(k) in _META_KEYS:
            continue
        if isinstance(v, (str, bytes)):
            v = _decode_cbor_maybe(v)
        if isinstance(v, dict) and _field(v, "m") is not None:
            return True
        seen += 1
        if seen >= 50:
            break
    return False


def _day_map(v: Any) -> dict[int, int]:
    out: dict[int, int] = {}
    if not isinstance(v, dict):
        return out  # empty Lua tables serialize as CBOR arrays ([])
    for dk, dv in v.items():
        try:
            day = int(_s(dk))
        except ValueError:
            continue
        val = as_int(dv)
        if val is None:
            continue
        out[day] = val
    return out


def _record_entry(rec: Any) -> dict[str, Any] | None:
    if isinstance(rec, (str, bytes)):
        rec = _decode_cbor_maybe(rec)  # per-item CBOR format
    if not isinstance(rec, dict):
        return None
    m = as_int(_field(rec, "m"))
    lo = _day_map(_field(rec, "l"))
    hi = _day_map(_field(rec, "h"))
    av = _day_map(_field(rec, "a"))
    days = sorted(set(lo) | set(hi) | set(av))
    pts: list[list] = []
    for d in days:
        low = lo.get(d)
        high = hi.get(d)
        mkt = low if low and low > 0 else high
        if mkt is None or mkt <= 0:
            if not (high and high > 0):
                continue
            mkt = high
        mn = low if low and low > 0 else mkt
        q = av.get(d)
        pts.append([SCAN_DAY_0 + d * 86400, mkt, mn, q if q and q > 0 else None, None])
    if (m is None or m <= 0) and pts:
        m = pts[-1][1]
    if m is None or m <= 0:
        return None
    seen = pts[-1][0] if pts else None
    qty = pts[-1][3] if pts else None
    return {"name": None, "min": m, "mkt": m, "qty": qty, "cnt": None, "seen": seen, "h": pts}


def _records_market(realm: dict) -> tuple[dict[str, Any] | None, int]:
    items: dict[str, Any] = {}
    names: dict[str, Any] = {}
    variants: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    latest = 0
    for key, rec in realm.items():
        k = _s(key)
        if k in _META_KEYS:
            continue
        e = _record_entry(rec)
        if e is None:
            continue
        if e["seen"]:
            latest = max(latest, e["seen"])
        gm = _GEAR_RE.match(k)
        if k.isdigit():
            items[k] = e
        elif gm:
            variants.setdefault(gm.group(2), []).append((k, e))
        elif _ID_RE.match(k):
            items[_ID_RE.match(k).group(1)] = e  # type: ignore[union-attr]
        else:
            names[k] = dict(e, name=k)
    # Gear with random suffixes ("gr:<id>:<suffix>") and item-level variants
    # ("g:<id>:<ilvl>"): the server only accepts plain numeric ids in "items", so each
    # variant is kept under "names" as "<id>:<suffix>" (a non-numeric suffix would be
    # stored as "gr:<id>:<suffix>"). When the plain item id has no entry of its own,
    # summarise it with the cheapest variant.
    for base, vs in variants.items():
        for k, e in vs:
            bits = k.split(":", 2)
            suffix = bits[2] if len(bits) >= 3 else ""
            vk = f"{base}:{suffix}" if suffix else k
            if vk == base:
                vk = k
            names[vk] = dict(e, name=vk)
        if base not in items:
            best = min(vs, key=lambda kv: kv[1]["mkt"])[1]
            agg = dict(best)
            merged: dict[int, list] = {}
            for _, e in vs:
                for row in e["h"]:
                    cur = merged.get(row[0])
                    if cur is None or row[1] < cur[1]:
                        merged[row[0]] = list(row)
            agg["h"] = [merged[t] for t in sorted(merged)]
            if agg["h"]:
                agg["seen"] = agg["h"][-1][0]
            items[base] = agg
    for d in (items, names):
        for v in d.values():
            if v["seen"] is None:
                v["seen"] = latest or None
    if not items and not names:
        return None, latest
    mk: dict[str, Any] = {"items": items}
    if names:
        mk["names"] = names
    return mk, latest


def _history_points(rec: Any) -> list[list]:
    """Decode Auctionator history. Retail format: {is = "day:price:available;..."} where day
    counts days since 2000-01-01? Newer versions store YYYYMMDD. We accept YYYYMMDD and
    unix-day counts, and list-of-rows formats."""
    pts: list[list] = []

    def day_to_ts(day: str) -> int | None:
        day = day.strip()
        try:
            if len(day) == 8 and day.isdigit():
                d = dt.datetime.strptime(day, "%Y%m%d").replace(tzinfo=dt.timezone.utc)
                return int(d.timestamp())
            if day.isdigit():
                n = int(day)
                if n > 10**8:
                    return n
                # days since epoch
                return n * 86400
        except ValueError:
            return None
        return None

    if isinstance(rec, LuaTable):
        s = rec.get("is")
        if isinstance(s, str):
            for part in s.split(";"):
                bits = part.split(":")
                if len(bits) >= 2:
                    t = day_to_ts(bits[0])
                    price = as_int(bits[1])
                    qty = as_int(bits[2]) if len(bits) > 2 else None
                    if t and price and price > 0:
                        pts.append([t, price, price, qty, None])
        else:
            for row in lua_list(rec):
                r = lua_list(row)
                if len(r) >= 2:
                    t = norm_ts(r[0])
                    price = as_int(r[1])
                    if t and price:
                        pts.append([t, price, price, as_int(r[2]) if len(r) > 2 else None, None])
    pts.sort(key=lambda x: x[0])
    return pts


register(AuctionatorParser())
