"""Full QA suite: addon parsers -> ingest API -> ticker/markets/items -> SSE -> dashboard -> feeds.

Run:  .venv/bin/pytest -q tests/test_e2e_full.py

The public bootstrap tests use an embedded copy of the verified data.goonberg.io schema and only touch
the network when AH_TEST_LIVE_PUBLIC=1 is set.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT))

from companion.parsers import PRIVATE_FILES, detect, load_all  # noqa: E402
from server.feeds import blizzard_poller, public_bootstrap  # noqa: E402

API_KEY = "full-suite-key"
MKT = "US PvP - Horde"


# ------------------------------------------------------------------ helpers
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def request(url: str, *, data: dict | None = None, token: str | None = None, method: str | None = None,
            raw: bytes | None = None):
    body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=headers, method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            payload = r.read()
            ctype = r.headers.get("content-type", "")
            return r.status, (json.loads(payload) if "json" in ctype and payload else payload), ctype
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload), e.headers.get("content-type", "")
        except ValueError:
            return e.code, payload, e.headers.get("content-type", "")


def get(url: str):
    status, body, _ = request(url)
    assert status == 200, (url, status, body)
    return body


class Server:
    def __init__(self, api_key: str):
        self.port = free_port()
        self.tmp = tempfile.mkdtemp(prefix="ah-e2e-full-")
        self.db = os.path.join(self.tmp, "t.sqlite3")
        env = dict(os.environ, DB_PATH=self.db, TICKER_INTERVAL_SEC="5", INGEST_API_KEY=api_key,
                   BLIZZARD_CLIENT_ID="", BLIZZARD_CLIENT_SECRET="")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(self.port),
             "--log-level", "warning"], cwd=ROOT, env=env)
        self.base = f"http://127.0.0.1:{self.port}"
        for _ in range(150):
            try:
                get(self.base + "/health")
                break
            except Exception:
                time.sleep(0.2)
        else:
            self.proc.kill()
            raise RuntimeError("server did not start")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)


def batch(source: str, items: dict, *, market: str = MKT, snap: str | None = None, built: int | None = None) -> dict:
    b = {"source": source, "contributor": "suite", "built": built or int(time.time()),
         "markets": {market: {"items": items}}}
    if snap:
        b["snapshot_hash"] = snap
    return b


def item(mkt, mn=None, qty=10, cnt=2, seen=None, h=None, name=None):
    d = {"mkt": mkt, "min": mn if mn is not None else mkt, "qty": qty, "cnt": cnt,
         "seen": seen or int(time.time()), "h": h or []}
    if name:
        d["name"] = name
    return d


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def auth_server():
    s = Server(API_KEY)
    yield s
    s.stop()


@pytest.fixture(scope="module")
def open_server():
    s = Server("")
    yield s
    s.stop()


@pytest.fixture(scope="module")
def seeded(auth_server):
    """Upload the companion fixture snapshots once through the real uploader CLI."""
    sv = Path(auth_server.tmp) / "SavedVariables"
    sv.mkdir(exist_ok=True)
    for f in ("ForeverAHScanner.lua", "GoonbergShare.lua", "Auctionator.lua", "GoonbergTerminal.lua"):
        shutil.copy(FIX / f, sv / f)
    env = dict(os.environ, FAH_STATE_DIR=str(Path(auth_server.tmp) / "state"))
    r = subprocess.run([sys.executable, "-m", "companion.uploader", "--path", str(sv), "--server", auth_server.base,
                        "--once", "--token", API_KEY], cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "GoonbergTerminal" not in r.stdout
    return auth_server


# ------------------------------------------------------------------ parsers
PARSER_CASES = [
    ("forever_ah", "ForeverAHScanner.lua"),
    ("goonberg_share", "GoonbergShare.lua"),
    ("auctionator", "Auctionator.lua"),
    ("tsm", "TradeSkillMaster.lua"),
]


def _tsm_fixture() -> Path | None:
    for name in ("TradeSkillMaster.lua", "TSM.lua"):
        if (FIX / name).exists():
            return FIX / name
    return None


def _check_snapshot_shape(snap: dict, source: str):
    assert snap["source"] == source
    assert isinstance(snap["markets"], dict) and snap["markets"]
    for market, m in snap["markets"].items():
        assert isinstance(market, str) and market.strip()
        entries = list((m.get("items") or {}).items()) + list((m.get("names") or {}).items())
        assert entries, market
        for _, it in entries:
            assert isinstance(it, dict)
            assert it.get("mkt") is not None or it.get("min") is not None or it.get("h")
            for k in ("min", "mkt", "qty", "cnt"):
                assert it.get(k) is None or isinstance(it.get(k), int), (k, it)


@pytest.mark.parametrize("name,filename", PARSER_CASES)
def test_addon_parsers(name, filename):
    parsers = {p.name: p for p in load_all()}
    if name == "tsm":
        fx = _tsm_fixture()
        if "tsm" not in parsers or fx is None:
            pytest.skip("TSM parser not present yet (Track 2 not merged) or no TSM fixture")
        filename = fx.name
    else:
        assert name in parsers, f"parser {name} missing"
    path = FIX / filename
    detected = detect(path)
    assert detected is not None and detected.name == name
    snap = detected.parse_file(path)
    _check_snapshot_shape(snap, name)


def test_parser_fixture_values():
    fa = detect(FIX / "ForeverAHScanner.lua").parse_file(FIX / "ForeverAHScanner.lua")
    linen = fa["markets"][MKT]["items"]["2589"]
    assert (linen["min"], linen["mkt"], linen["qty"], linen["cnt"]) == (95, 110, 420, 31)
    gs = detect(FIX / "GoonbergShare.lua").parse_file(FIX / "GoonbergShare.lua")
    assert set(gs["markets"]) == {MKT, "US PvP - Neutral AH"}
    au = detect(FIX / "Auctionator.lua").parse_file(FIX / "Auctionator.lua")
    assert au["markets"]["ForeverRealm - Alliance"]["items"]["2772"]["mkt"] == 2300


def test_private_file_never_parsed():
    assert detect(FIX / "GoonbergTerminal.lua") is None
    assert "goonbergterminal.lua" in PRIVATE_FILES


def test_parsed_snapshots_ingest(open_server):
    for name, filename in PARSER_CASES[:3]:
        snap = detect(FIX / filename).parse_file(FIX / filename)
        status, res, _ = request(open_server.base + "/api/v1/ingest", data=snap)
        assert status == 200 and res["ok"], (name, status, res)
        assert res["items"] > 0


# ------------------------------------------------------------------ ingest
def test_ingest_valid_batch(open_server):
    now = int(time.time())
    b = batch("custom", {"900001": item(500, 450, 30, 3, now, name="Suite Ore")}, market="QA - Valid")
    status, res, _ = request(open_server.base + "/api/v1/ingest", data=b)
    assert status == 200 and res["ok"]
    assert res["markets"] == 1 and res["items"] == 1 and res["duplicate_snapshot"] is False
    tk = get(open_server.base + "/api/v1/ticker?market=" + quote("QA - Valid"))
    row = tk["items"][0]
    assert (row["item_id"], row["mkt"], row["min"], row["qty"], row["cnt"], row["name"]) == (900001, 500, 450, 30, 3, "Suite Ore")


def test_ingest_deduplication(open_server):
    now = int(time.time())
    b = batch("custom", {"900002": item(700, seen=now)}, market="QA - Dedup", snap="qa-dedup-1")
    s1, r1, _ = request(open_server.base + "/api/v1/ingest", data=b)
    s2, r2, _ = request(open_server.base + "/api/v1/ingest", data=b)
    assert s1 == 200 and r1["duplicate_snapshot"] is False
    assert s2 == 200 and r2["duplicate_snapshot"] is True
    c = sqlite3.connect(open_server.db)
    n = c.execute("SELECT COUNT(*) FROM history WHERE market='QA - Dedup' AND item_key='900002'").fetchone()[0]
    c.close()
    assert n == 1


def test_ingest_companion_rerun_skips_unchanged(seeded):
    sv = Path(seeded.tmp) / "SavedVariables"
    env = dict(os.environ, FAH_STATE_DIR=str(Path(seeded.tmp) / "state"))
    r = subprocess.run([sys.executable, "-m", "companion.uploader", "--path", str(sv), "--server", seeded.base,
                        "--once", "--token", API_KEY], cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0
    assert "uploaded" not in r.stdout


EMPTY_BATCHES = [
    {},
    {"source": "custom"},
    {"source": "custom", "markets": {}},
]


@pytest.mark.parametrize("body", EMPTY_BATCHES)
def test_ingest_empty_batch_rejected(open_server, body):
    status, res, _ = request(open_server.base + "/api/v1/ingest", data=body)
    assert status == 422, (status, res)


def test_ingest_empty_body_rejected(open_server):
    status, _, _ = request(open_server.base + "/api/v1/ingest", raw=b"", method="POST")
    assert status == 422


def test_ingest_market_with_no_items_stores_nothing(open_server):
    status, res, _ = request(open_server.base + "/api/v1/ingest",
                             data=batch("custom", {}, market="QA - NoItems"))
    assert status in (200, 422)
    if status == 200:
        assert res["items"] == 0
    names = {m["market"] for m in get(open_server.base + "/api/v1/markets")["markets"]}
    assert "QA - NoItems" not in names


def test_ingest_invalid_json_and_unknown_source(open_server):
    status, _, _ = request(open_server.base + "/api/v1/ingest", raw=b"{not json", method="POST")
    assert status == 400
    status, _, _ = request(open_server.base + "/api/v1/ingest", data=batch("not_a_source", {"1": item(1)}))
    assert status == 422


def test_ingest_auth_rejection(auth_server):
    b = batch("custom", {"900003": item(100)}, market="QA - Auth")
    s, _, _ = request(auth_server.base + "/api/v1/ingest", data=b)
    assert s == 401
    s, _, _ = request(auth_server.base + "/api/v1/ingest", data=b, token="wrong-key")
    assert s == 401
    s, res, _ = request(auth_server.base + "/api/v1/ingest", data=b, token=API_KEY)
    assert s == 200 and res["ok"]
    # X-API-Key header is also accepted
    req = urllib.request.Request(auth_server.base + "/api/v1/ingest",
                                 data=json.dumps(batch("custom", {"900004": item(100)}, market="QA - Auth")).encode(),
                                 headers={"Content-Type": "application/json", "X-API-Key": API_KEY}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
    assert get(auth_server.base + "/health")["ingest_auth"] is True


def test_ingest_open_when_no_key(open_server):
    assert get(open_server.base + "/health")["ingest_auth"] is False


# ------------------------------------------------------------------ markets / ticker / items
def test_markets(seeded):
    mk = get(seeded.base + "/api/v1/markets")
    names = {m["market"] for m in mk["markets"]}
    assert {MKT, "US PvP - Neutral AH", "ForeverRealm - Alliance"} <= names
    for m in mk["markets"]:
        assert {"market", "items", "last_seen", "sources", "active_scanners"} <= set(m)
    assert mk["active_scanners"] >= 1


def test_ticker_default_and_market_filter(seeded):
    tk = get(seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&limit=500")
    assert tk["market"] == MKT
    items = {i["item_id"]: i for i in tk["items"]}
    assert items[2589]["mkt"] == 110 and items[2589]["source"] == "forever_ah"
    assert items[2589]["delta_pct"] == 10.0
    assert 4338 in items  # GoonbergShare
    assert tk["count"] >= len(tk["items"])
    other = get(seeded.base + "/api/v1/ticker?market=" + quote("us pvp - horde"))
    assert other["market"] == MKT  # case-insensitive market match


def test_ticker_limit_and_search(seeded):
    tk = get(seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&limit=2")
    assert len(tk["items"]) <= 2
    q = get(seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&q=linen")
    assert q["items"] and all("linen" in (i["name"] or "").lower() for i in q["items"])
    qid = get(seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&q=2770")
    assert [i["item_id"] for i in qid["items"]] == [2770]


def test_ticker_sorting(seeded):
    base = seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&limit=500&sort="
    by_name = [((i["name"] or i["item_key"]).lower()) for i in get(base + "name")["items"]]
    assert by_name == sorted(by_name)
    by_price = [i["mkt"] or 0 for i in get(base + "price")["items"]]
    assert by_price == sorted(by_price, reverse=True)
    by_delta = [abs(i["delta_pct"] or 0) for i in get(base + "delta")["items"]]
    assert by_delta == sorted(by_delta, reverse=True)
    by_age = [i["age_sec"] for i in get(base + "age")["items"]]
    assert by_age == sorted(by_age)


def test_ticker_watchlist_param(seeded):
    wl = get(seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&watchlist=2589,Copper%20Ore")
    assert {i["item_id"] for i in wl["items"]} == {2589, 2770}


def test_watchlist_api_and_watch_flag(seeded):
    s, w, _ = request(seeded.base + "/api/v1/watchlist", data={"market": MKT, "items": [2589, "Copper Ore"]},
                      token=API_KEY)
    assert s == 200 and {i["item_key"] for i in w["items"]} == {"2589", "2770"}
    s, _, _ = request(seeded.base + "/api/v1/watchlist", data={"market": MKT, "items": [1]})
    assert s == 401
    got = get(seeded.base + "/api/v1/watchlist?market=" + quote(MKT))
    assert got["custom"] is True
    wtk = get(seeded.base + "/api/v1/ticker?market=" + quote(MKT) + "&watch=true")
    assert {i["item_id"] for i in wtk["items"]} == {2589, 2770}


def test_items_detail(seeded):
    det = get(seeded.base + "/api/v1/items/2589?hours=8000")
    assert det["item_key"] == "2589" and det["name"] == "Linen Cloth"
    assert MKT in det["history"] and len(det["history"][MKT]) >= 3
    assert any(x["market"] == MKT for x in det["latest"])
    ts = [h["t"] for h in det["history"][MKT]]
    assert ts == sorted(ts)
    one = get(seeded.base + "/api/v1/items/2589?market=" + quote(MKT) + "&hours=8000")
    assert set(one["history"]) == {MKT}
    s, _, _ = request(seeded.base + "/api/v1/items/999999991")
    assert s == 404


# ------------------------------------------------------------------ SSE
def test_sse_stream_format(seeded):
    req = urllib.request.Request(seeded.base + "/api/v1/ticker/stream?interval=1&market=" + quote(MKT))
    with urllib.request.urlopen(req, timeout=15) as r:
        assert r.status == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        first = r.readline().decode()
        assert first.startswith("retry: "), first
        assert r.readline() == b"\n"
        event = data = None
        deadline = time.time() + 10
        while time.time() < deadline:
            line = r.readline().decode()
            if line.startswith("event: "):
                event = line[len("event: "):].strip()
                dline = r.readline().decode()
                assert dline.startswith("data: ")
                data = json.loads(dline[len("data: "):])
                assert r.readline() == b"\n"
                break
            assert line.startswith(":") or line == "\n", line
    assert event == "ticker"
    assert data["market"] == MKT and isinstance(data["items"], list) and data["items"]
    assert {"generated", "interval", "active_scanners"} <= set(data)


# ------------------------------------------------------------------ dashboard
def test_dashboard_html(open_server):
    status, body, ctype = request(open_server.base + "/")
    assert status == 200
    assert ctype.startswith("text/html")
    assert b"<html" in body.lower() and b"FOREVER AH TERMINAL" in body


# ------------------------------------------------------------------ blizzard poller
COMMODITIES = {"auctions": [
    {"id": 1, "item": {"id": 2589}, "quantity": 10, "unit_price": 100},
    {"id": 2, "item": {"id": 2589}, "quantity": 10, "unit_price": 200},
    {"id": 3, "item": {"id": 2589}, "quantity": 80, "unit_price": 1000},
    {"id": 4, "item": {"id": 2770}, "quantity": 5, "buyout": 2500},   # stack buyout -> 500/unit
    {"id": 5, "item": {"id": 2771}, "quantity": 1, "bid": 50},          # bid only -> ignored
]}


def test_blizzard_normalize():
    now = int(time.time())
    b = blizzard_poller.normalize_auctions(COMMODITIES, now=now, region="us")
    assert b["source"] == "blizzard_api"
    items = b["markets"]["US PvP - Neutral AH"]["items"]
    linen = items["2589"]
    # 100 units total, cheapest 15% = 15 units: 10 @100 + 5 @200 -> 133.33
    assert linen["mkt"] == 133 and linen["min"] == 100 and linen["qty"] == 100 and linen["cnt"] == 3
    assert items["2770"]["min"] == 500 and items["2770"]["qty"] == 5
    assert "2771" not in items
    assert blizzard_poller.market_price_cheapest_15pct([]) is None


def test_blizzard_disabled_without_credentials(monkeypatch, caplog):
    monkeypatch.delenv("BLIZZARD_CLIENT_ID", raising=False)
    monkeypatch.delenv("BLIZZARD_CLIENT_SECRET", raising=False)
    assert blizzard_poller.is_enabled() is False
    import asyncio
    with caplog.at_level("INFO", logger="ah.feeds.blizzard"):
        asyncio.run(asyncio.wait_for(blizzard_poller.run_forever(), timeout=5))
    msgs = [r.getMessage() for r in caplog.records if "disabled" in r.getMessage()]
    assert len(msgs) == 1


def test_blizzard_poll_once_uploads(open_server):
    import asyncio
    r = asyncio.run(blizzard_poller.poll_once(fetcher=lambda: COMMODITIES, server=open_server.base))
    assert r["items"] == 2 and r["result"]["ok"]
    tk = get(open_server.base + "/api/v1/ticker?market=" + quote("US PvP - Neutral AH") + "&limit=500")
    row = {i["item_id"]: i for i in tk["items"]}[2589]
    assert row["source"] == "blizzard_api" and row["mkt"] == 133


# ------------------------------------------------------------------ public bootstrap
INDEX_DOC = {
    "format": 1, "generated": "2026-12-23T08:54:15Z",
    "credit": "Auction data from Blizzard Entertainment's Game Data API",
    "markets": [
        {"key": "us-pvp-horde", "region": "us", "ruleset": "pvp", "faction": "horde",
         "label": "US \u00b7 PvP \u00b7 Horde", "updated": "2026-12-23T08:15:57Z"},
        {"key": "us-roleplay-pvp-neutral", "region": "us", "ruleset": "roleplay-pvp", "faction": "neutral",
         "label": "US \u00b7 Roleplay PvP \u00b7 Neutral AH", "updated": "2026-12-23T08:15:45Z"},
        {"key": "eu-normal-alliance", "region": "eu", "ruleset": "normal", "faction": "alliance",
         "label": "EU \u00b7 Normal \u00b7 Alliance", "updated": "2026-12-23T08:14:29Z"},
    ],
}


def market_doc(key="us-pvp-horde", updated="2026-12-23T08:15:57Z"):
    return {
        "format": 1, "key": key, "label": "x", "updated": updated,
        "index": {"name": "Goonberg Index", "value": 15.95, "c24": -8.5, "members": 25, "series": [[1796212800, 100.0]]},
        "backfill": None, "summary": {"listed": 3434342, "traded": None},
        "items": [
            {"id": 20725, "name": None, "cat": None, "price": 402324, "low": 390100, "qty": 803, "usual": 469181,
             "outlier": False, "c1": -1.3, "c24": -14.0, "c7": -31.5, "sold": None},
            {"id": 2589, "name": None, "cat": None, "price": 120, "low": 99, "qty": 400, "usual": 110,
             "outlier": False, "c1": 0.1, "c24": 1.0, "c7": 2.0, "sold": None},
            {"id": 910001, "name": "QA Bootstrap Item", "cat": None, "price": 5000, "low": 4900, "qty": 7,
             "usual": 5000, "outlier": False, "c1": None, "c24": None, "c7": None, "sold": None},
            {"id": None, "price": 1},
        ],
    }


def test_public_bootstrap_index_parser():
    idx = public_bootstrap.parse_markets_index(INDEX_DOC)
    assert [e["market"] for e in idx] == [MKT, "US Roleplay PvP - Neutral AH", "EU Normal - Alliance"]
    assert idx[0]["updated"] == public_bootstrap.iso_to_unix("2026-12-23T08:15:57Z")
    with pytest.raises(ValueError):
        public_bootstrap.parse_markets_index({"markets": {}})


def test_public_bootstrap_market_parser_and_batch():
    docs = {"us-pvp-horde": market_doc(), "eu-normal-alliance": market_doc("eu-normal-alliance")}
    b = public_bootstrap.collect(index_doc=INDEX_DOC, market_docs=docs)
    assert b["source"] == "public_bootstrap"
    assert set(b["markets"]) == {MKT, "EU Normal - Alliance"}
    it = b["markets"][MKT]["items"]
    assert set(it) == {"20725", "2589", "910001"}
    assert it["20725"] == {"name": None, "mkt": 402324, "min": 390100, "qty": 803, "cnt": None,
                          "seen": public_bootstrap.iso_to_unix("2026-12-23T08:15:57Z"), "h": []}
    assert it["910001"]["name"] == "QA Bootstrap Item"
    only = public_bootstrap.collect(["us-pvp-horde"], index_doc=INDEX_DOC, market_docs=docs)
    assert set(only["markets"]) == {MKT}


def test_public_bootstrap_precedence(open_server):
    """Bootstrap fills gaps only; a later crowdsourced scan always replaces bootstrap rows."""
    market = "QA PvP - Horde"
    now = int(time.time())
    # existing crowdsourced row for 2589
    s, _, _ = request(open_server.base + "/api/v1/ingest",
                      data=batch("forever_ah", {"2589": item(111, 100, seen=now - 7200)}, market=market))
    assert s == 200
    b = public_bootstrap.collect(index_doc=INDEX_DOC, market_docs={"us-pvp-horde": market_doc()})
    b["markets"] = {market: b["markets"][MKT]}
    # bootstrap data is NEWER than the scan, yet must not overwrite it
    for it in b["markets"][market]["items"].values():
        it["seen"] = now - 60
    res = public_bootstrap.apply_batch(b, db_path=open_server.db)
    assert res["mode"] == "sqlite"
    assert res["result"]["skipped_existing"] >= 1 and res["result"]["inserted"] >= 2
    rows = {i["item_id"]: i for i in get(open_server.base + "/api/v1/ticker?market=" + quote(market) + "&limit=500")["items"]}
    assert rows[2589]["source"] == "forever_ah" and rows[2589]["mkt"] == 111
    assert rows[20725]["source"] == "public_bootstrap" and rows[20725]["mkt"] == 402324
    assert rows[910001]["name"] == "QA Bootstrap Item"
    # crowdsourced scan afterwards takes over, even if its timestamp is older than the bootstrap row
    s, _, _ = request(open_server.base + "/api/v1/ingest",
                      data=batch("forever_ah", {"20725": item(380000, 370000, seen=now - 30)}, market=market))
    assert s == 200
    rows = {i["item_id"]: i for i in get(open_server.base + "/api/v1/ticker?market=" + quote(market) + "&limit=500")["items"]}
    assert rows[20725]["source"] == "forever_ah" and rows[20725]["mkt"] == 380000
    # re-running bootstrap does not undo the scan
    public_bootstrap.apply_batch(b, db_path=open_server.db)
    rows = {i["item_id"]: i for i in get(open_server.base + "/api/v1/ticker?market=" + quote(market) + "&limit=500")["items"]}
    assert rows[20725]["source"] == "forever_ah"
    # an OLDER crowdsourced scan also takes over a bootstrap row (precedence trigger)
    s, _, _ = request(open_server.base + "/api/v1/ingest",
                      data=batch("goonberg_share", {"910001": item(4800, 4700, seen=now - 3 * 86400)}, market=market))
    assert s == 200
    rows = {i["item_id"]: i for i in get(open_server.base + "/api/v1/ticker?market=" + quote(market) + "&limit=500")["items"]}
    assert rows[910001]["source"] == "goonberg_share" and rows[910001]["mkt"] == 4800
    public_bootstrap.apply_batch(b, db_path=open_server.db)
    rows = {i["item_id"]: i for i in get(open_server.base + "/api/v1/ticker?market=" + quote(market) + "&limit=500")["items"]}
    assert rows[910001]["source"] == "goonberg_share" and rows[2589]["source"] == "forever_ah"


def test_public_bootstrap_source_acceptance_documented(open_server):
    from server.app import SOURCES
    if "public_bootstrap" not in SOURCES:
        s, _, _ = request(open_server.base + "/api/v1/ingest",
                          data=batch("public_bootstrap", {"1": item(1)}, market="QA - PB"))
        assert s == 422  # hence direct SQLite gap-fill is used


def test_public_bootstrap_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_PUBLIC_BOOTSTRAP", raising=False)
    assert public_bootstrap.is_enabled() is False
    monkeypatch.setenv("ENABLE_PUBLIC_BOOTSTRAP", "true")
    assert public_bootstrap.is_enabled() is True


@pytest.mark.skipif(os.environ.get("AH_TEST_LIVE_PUBLIC") != "1", reason="live network check disabled")
def test_public_bootstrap_live_schema():
    idx_doc = public_bootstrap.fetch_markets_index()
    idx = public_bootstrap.parse_markets_index(idx_doc)
    assert len(idx) >= 1
    mk, parsed = public_bootstrap.parse_market(public_bootstrap.fetch_market(idx[0]["key"]), idx[0]["market"])
    assert mk == idx[0]["market"] and parsed["items"]
