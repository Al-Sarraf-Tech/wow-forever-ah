"""Auctionator v360 (dbversion 8) CBOR price database decoding, with synthetic data."""
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from companion.parsers.auctionator import SCAN_DAY_0, AuctionatorParser, cbor_loads  # noqa: E402
from companion.parsers.base import detect  # noqa: E402

FIX = ROOT / "tests" / "fixtures"


# ------------------------------------------------------------ tiny CBOR encoder
def _head(mt, n):
    if n < 24:
        return bytes([(mt << 5) | n])
    if n < 256:
        return bytes([(mt << 5) | 24, n])
    if n < 65536:
        return bytes([(mt << 5) | 25]) + struct.pack(">H", n)
    return bytes([(mt << 5) | 26]) + struct.pack(">I", n)


def enc(v):
    if isinstance(v, bool):
        return b"\xf5" if v else b"\xf4"
    if v is None:
        return b"\xf6"
    if isinstance(v, int):
        return _head(0, v) if v >= 0 else _head(1, -1 - v)
    if isinstance(v, float):
        return b"\xfb" + struct.pack(">d", v)
    if isinstance(v, bytes):
        return _head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return _head(3, len(b)) + b
    if isinstance(v, list):
        return _head(4, len(v)) + b"".join(enc(x) for x in v)
    if isinstance(v, dict):
        return _head(5, len(v)) + b"".join(enc(k) + enc(x) for k, x in v.items())
    raise TypeError(type(v))


def lua_str(b: bytes) -> str:
    """Escape bytes the way WoW writes binary strings into SavedVariables."""
    out = ['"']
    for i, c in enumerate(b):
        nxt = b[i + 1:i + 2]
        if c in (0x22, 0x5C):
            out.append("\\" + chr(c))
        elif c < 0x20 or c == 0x7F or (nxt.isdigit() and c < 0x20):
            out.append("\\%03d" % c)
        elif c < 0x20:
            out.append("\\%03d" % c)
        else:
            out.append(chr(c))
    out.append('"')
    return "".join(out)


def rec(m, low=None, h=None, a=None):
    return {b"m": m, b"l": low if low is not None else [], b"h": h or {}, b"a": a or {}}


def day(d):
    return SCAN_DAY_0 + d * 86400


RECORDS = {
    b"2589": rec(120, {b"2546": 110, b"2547": 120}, {b"2546": 130, b"2547": 125}, {b"2546": 500, b"2547": 520}),
    b"2772": rec(2300, [], {b"2547": 2400}, {b"2547": 12}),
    b"gr:15231:15": rec(5139, {b"2547": 5100}, {b"2547": 5200}, {b"2547": 3}),
    b"gr:15231:16": rec(4800, {b"2546": 4700}, {b"2546": 4900}, {b"2546": 1}),
    b"gr:99999:2": rec(777, [], {b"2545": 800}, {b"2545": 2}),  # no plain 99999 entry
    b"p:39": rec(50000),
    b"suffixes": True,
    b"version": 2,
}


def v360_file(records=RECORDS, parts=2, realm="TestRealm"):
    keys = list(records)
    chunks = [dict((k, records[k]) for k in keys[i::parts]) for i in range(parts)]
    lines = ['AUCTIONATOR_CONFIG = {', '["autoscan_2"] = true', '}',
             'AUCTIONATOR_PRICE_DATABASE = {', '["__dbversion"] = 8,', f'["{realm}"] = {{']
    for c in chunks:
        lines.append(lua_str(enc(c)) + ",")
    lines += ['["serialized"] = true,', '},', '}', '']
    return "\n".join(lines).encode("latin-1")


def parse_bytes_like_uploader(raw: bytes):
    """Mimic companion/uploader.py: parser.parse_text(data.decode("utf-8", errors="replace"))."""
    parser = AuctionatorParser()
    data = raw
    return parser.parse_text(data.decode("utf-8", errors="replace"))


def test_cbor_roundtrip_primitives():
    v = {b"a": [1, 23, 24, 255, 256, 65535, 65536, -1, -300], b"s": "txt", "n": None, "t": True, "f": 1.5}
    assert cbor_loads(enc(v)) == v


def test_detect_v360(tmp_path):
    p = tmp_path / "Auctionator.lua"
    p.write_bytes(v360_file())
    assert detect(p).name == "auctionator"


def test_v360_parse_file(tmp_path):
    p = tmp_path / "Auctionator.lua"
    p.write_bytes(v360_file())
    snap = detect(p).parse_file(p)
    assert snap["source"] == "auctionator"
    assert list(snap["markets"]) == ["TestRealm"]
    m = snap["markets"]["TestRealm"]
    linen = m["items"]["2589"]
    assert linen["mkt"] == 120 and linen["min"] == 120
    assert linen["h"] == [[day(2546), 110, 110, 500, None], [day(2547), 120, 120, 520, None]]
    assert linen["seen"] == day(2547) and linen["qty"] == 520
    copper = m["items"]["2772"]
    assert copper["mkt"] == 2300
    # l empty -> falls back to h for the day's price
    assert copper["h"] == [[day(2547), 2400, 2400, 12, None]]
    # suffix variants kept separately
    assert m["names"]["15231:15"]["mkt"] == 5139
    assert m["names"]["15231:16"]["mkt"] == 4800
    # base without a plain entry is summarised by its cheapest variant
    assert m["items"]["99999"]["mkt"] == 777
    assert m["names"]["99999:2"]["mkt"] == 777
    # pet key
    assert m["names"]["p:39"]["mkt"] == 50000
    # metadata is not an item
    assert "suffixes" not in m["items"] and "version" not in m["items"]
    assert snap["built"] == day(2547)


def test_v360_uploader_path_recovers_binary(tmp_path):
    raw = v360_file()
    assert "\ufffd" in raw.decode("utf-8", errors="replace")  # lossy decode really happens
    snap = parse_bytes_like_uploader(raw)
    direct = AuctionatorParser().parse_text(raw.decode("latin-1"))
    assert snap == direct
    assert snap["markets"]["TestRealm"]["items"]["2589"]["mkt"] == 120


def test_v360_lossless_utf8_text():
    raw = v360_file()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        pytest.skip("sample is not valid utf-8")
    assert AuctionatorParser().parse_text(text)["markets"]


def test_v360_single_part_and_string_realm():
    raw = v360_file(parts=1)
    snap = AuctionatorParser().parse_text(raw.decode("latin-1"))
    assert snap["markets"]["TestRealm"]["items"]["2589"]["mkt"] == 120
    # dbversion 7 style: the whole realm is one CBOR string
    blob = enc({k: v for k, v in RECORDS.items()})
    text = 'AUCTIONATOR_PRICE_DATABASE = {\n["__dbversion"] = 7,\n["TestRealm"] = ' + lua_str(blob) + ',\n}\n'
    snap = AuctionatorParser().parse_text(text.encode("latin-1").decode("latin-1"))
    assert snap["markets"]["TestRealm"]["items"]["2772"]["mkt"] == 2300


def test_deserialized_record_db():
    text = '''AUCTIONATOR_PRICE_DATABASE = {
["__dbversion"] = 8,
["TestRealm"] = {
["2589"] = { ["m"] = 120, ["l"] = { ["2547"] = 115 }, ["h"] = { ["2547"] = 125 }, ["a"] = { ["2547"] = 9 } },
["suffixes"] = true,
["version"] = 2,
},
}
'''
    m = AuctionatorParser().parse_text(text)["markets"]["TestRealm"]
    assert m["items"]["2589"]["mkt"] == 120
    assert m["items"]["2589"]["h"] == [[day(2547), 115, 115, 9, None]]


def test_per_item_cbor_strings():
    inner = lua_str(enc(rec(321, {b"2547": 300}, {b"2547": 350}, {b"2547": 4})))
    text = ('AUCTIONATOR_PRICE_DATABASE = {\n["__dbversion"] = 8,\n["TestRealm"] = {\n["2589"] = '
            + inner + ',\n},\n}\n')
    m = AuctionatorParser().parse_text(text.encode("latin-1").decode("latin-1"))["markets"]["TestRealm"]
    assert m["items"]["2589"]["mkt"] == 321


def test_legacy_fixture_still_works():
    snap = detect(FIX / "Auctionator.lua").parse_file(FIX / "Auctionator.lua")
    m = snap["markets"]["ForeverRealm - Alliance"]
    assert m["items"]["2589"]["mkt"] == 120 and m["items"]["2772"]["mkt"] == 2300
    assert m["names"]["Peacebloom"]["mkt"] == 75
    assert len(m["items"]["2589"]["h"]) == 2


def test_corrupt_part_is_skipped():
    raw = v360_file().replace(b'["serialized"] = true', b'["serialized"] = true')
    text = raw.decode("latin-1")
    # inject a garbage part
    text = text.replace('["serialized"] = true', '"\\001\\002garbage",\n["serialized"] = true')
    snap = AuctionatorParser().parse_text(text)
    assert snap["markets"]["TestRealm"]["items"]["2589"]["mkt"] == 120
