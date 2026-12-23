"""End-to-end tests: fixtures -> companion parsers -> uploader -> server API -> SSE.

Run:  python -m pytest -q tests
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT))

from companion.parsers import detect, PRIVATE_FILES  # noqa: E402
from companion.parsers.lua_parser import parse_saved_variables, LuaParseError, parse_lua_value  # noqa: E402


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def get(url: str):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


@pytest.fixture(scope="module")
def server():
    port = free_port()
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.sqlite3"), TICKER_INTERVAL_SEC="5", INGEST_API_KEY="testkey")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(port),
                             "--log-level", "warning"], cwd=ROOT, env=env)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            get(base + "/health")
            break
        except Exception:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("server did not start")
    yield base
    proc.terminate()
    proc.wait(10)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lua_parser_safety_and_syntax():
    d = parse_saved_variables('A = { [1] = "x", b = { true, false, nil, -2.5, 0x1F, }, [[long]], }')
    assert d["A"].to_plain() == {"1": "long", "b": [True, False, None, -2.5, 31]}
    with pytest.raises(LuaParseError):
        parse_lua_value("os.execute('rm -rf /')")


def test_detect_and_private_file():
    assert detect(FIX / "ForeverAHScanner.lua").name == "forever_ah"
    assert detect(FIX / "GoonbergShare.lua").name == "goonberg_share"
    assert detect(FIX / "Auctionator.lua").name == "auctionator"
    assert detect(FIX / "GoonbergTerminal.lua") is None
    assert "goonbergterminal.lua" in PRIVATE_FILES


def test_parsers():
    fa = detect(FIX / "ForeverAHScanner.lua").parse_file(FIX / "ForeverAHScanner.lua")
    it = fa["markets"]["US PvP - Horde"]["items"]["2589"]
    assert it["min"] == 95 and it["mkt"] == 110 and it["qty"] == 420 and it["cnt"] == 31
    assert len(it["h"]) == 3 and it["h"][0][1] == 100
    gs = detect(FIX / "GoonbergShare.lua").parse_file(FIX / "GoonbergShare.lua")
    assert set(gs["markets"]) == {"US PvP - Horde", "US PvP - Neutral AH"}
    mage = gs["markets"]["US PvP - Horde"]["items"]["4338"]
    assert mage["mkt"] == 1425 and mage["qty"] == 90 and len(mage["h"]) == 2
    assert gs["markets"]["US PvP - Neutral AH"]["items"]["13468"]["mkt"] == 450000
    au = detect(FIX / "Auctionator.lua").parse_file(FIX / "Auctionator.lua")
    m = au["markets"]["ForeverRealm - Alliance"]
    assert m["items"]["2772"]["mkt"] == 2300
    assert m["names"]["Peacebloom"]["mkt"] == 75
    assert len(m["items"]["2589"]["h"]) == 2


def run_uploader(sv: Path, server: str, *extra: str, token: str | None = "testkey"):
    env = dict(os.environ, FAH_STATE_DIR=str(sv.parent / "state"))
    cmd = [sys.executable, "-m", "companion.uploader", "--path", str(sv), "--server", server, "--once", *extra]
    if token:
        cmd += ["--token", token]
    return subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def test_e2e(server, tmp_path):
    sv = tmp_path / "SavedVariables"
    sv.mkdir()
    for f in ("ForeverAHScanner.lua", "GoonbergShare.lua", "Auctionator.lua", "GoonbergTerminal.lua"):
        shutil.copy(FIX / f, sv / f)

    dry = run_uploader(sv, server, "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "GoonbergTerminal" not in dry.stdout
    assert dry.stdout.count("[dry-run]") == 3

    bad = run_uploader(sv, server, token="wrong")
    assert "HTTP 401" in bad.stdout

    up = run_uploader(sv, server)
    assert up.returncode == 0, up.stderr
    assert up.stdout.count("uploaded") == 3, up.stdout

    again = run_uploader(sv, server)
    assert "uploaded" not in again.stdout  # deduplicated: unchanged files are skipped

    h = get(server + "/health")
    assert h["ok"] and h["markets"] >= 3

    mk = get(server + "/api/v1/markets")
    names = {m["market"] for m in mk["markets"]}
    assert {"US PvP - Horde", "US PvP - Neutral AH", "ForeverRealm - Alliance"} <= names
    assert mk["active_scanners"] >= 1

    from urllib.parse import quote
    tk = get(server + "/api/v1/ticker?market=" + quote("US PvP - Horde") + "&limit=50")
    items = {i["item_id"]: i for i in tk["items"]}
    linen = items[2589]
    assert linen["mkt"] == 110 and linen["min"] == 95 and linen["source"] == "forever_ah"
    assert linen["delta_pct"] == 10.0  # 100 -> 110
    assert items[2770]["delta_pct"] == -4.0
    assert 4338 in items  # from GoonbergShare

    wl = get(server + "/api/v1/ticker?market=" + quote("US PvP - Horde") + "&watchlist=2589,Copper%20Ore")
    assert {i["item_id"] for i in wl["items"]} == {2589, 2770}

    au = get(server + "/api/v1/ticker?market=" + quote("ForeverRealm - Alliance"))
    pb = [i for i in au["items"] if i["name"] == "Peacebloom"]
    assert pb and pb[0]["mkt"] == 75  # name-only key resolved to item id

    det = get(server + "/api/v1/items/2589?hours=8000")
    assert det["name"] == "Linen Cloth"
    assert len(det["history"]["US PvP - Horde"]) >= 3

    # SSE
    req = urllib.request.Request(server + "/api/v1/ticker/stream?interval=1&market=" + quote("US PvP - Horde"))
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        event = None
        deadline = time.time() + 8
        while time.time() < deadline:
            line = r.readline().decode()
            if line.startswith("event: ticker"):
                event = json.loads(r.readline().decode()[len("data: "):])
                break
    assert event and event["market"] == "US PvP - Horde" and event["items"]

    # watchlist API
    body = json.dumps({"market": "US PvP - Horde", "items": [2589, "Copper Ore"]}).encode()
    rq = urllib.request.Request(server + "/api/v1/watchlist", data=body, method="POST",
                                headers={"Content-Type": "application/json", "Authorization": "Bearer testkey"})
    with urllib.request.urlopen(rq) as r:
        w = json.loads(r.read())
    assert {i["item_key"] for i in w["items"]} == {"2589", "2770"}
    wtk = get(server + "/api/v1/ticker?market=" + quote("US PvP - Horde") + "&watch=true")
    assert {i["item_id"] for i in wtk["items"]} == {2589, 2770}

    # dashboard
    with urllib.request.urlopen(server + "/") as r:
        assert b"FOREVER AH TERMINAL" in r.read()
