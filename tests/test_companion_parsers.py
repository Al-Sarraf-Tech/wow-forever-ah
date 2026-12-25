"""Tests for the companion SavedVariables parsers, uploader config and privacy rules.

Run:  .venv/bin/pytest -q tests/test_companion_parsers.py
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT))

from companion.parsers import PRIVATE_FILES, detect, load_all  # noqa: E402

TSM_LUA = r'''
TradeSkillMasterDB = {
	["_hash"] = 424242,
	["_currentProfile"] = {
		["Secretchar - ForeverRealm"] = "Default",
	},
	["_scopeKeys"] = {
		["char"] = {
			"Secretchar - ForeverRealm", -- [1]
		},
		["factionrealm"] = {
			"Horde - ForeverRealm", -- [1]
			"Alliance - ForeverRealm", -- [2]
		},
	},
	["p@Default@auctionFrameScale"] = 1,
	["f@Horde - ForeverRealm@internalData@csvAuctionDBScan"] = "itemString,minBuyout,marketValue,numAuctions,quantity\ni:2589,95,110,31,420\ni:2770,450,480,12,150\ni:2770:0,455,480,1,3\np:1234,5000,6000,1,1\n",
	["f@Horde - ForeverRealm@lastCompleteScan"] = 1798015662,
	["f@Alliance - ForeverRealm@internalData@csvAuctionDBScan"] = "1798015000\ni:2589,100,120,20,300\n2772,2200,2300,4,40\n",
	["r@OtherRealm@internalData@csvAuctionDBScan"] = "downloadTime,itemString,minBuyout,numAuctions,marketValueRecent\n1798015600,i:13468,440000,2,450000\n",
	["g@ @internalData@regionMarketValue"] = {
		["i:2589"] = 105,
		["i:2770"] = 470,
	},
	["f@Horde - ForeverRealm@internalData@csvSales"] = "player,itemString,stackSize,quantity,price,otherPlayer,time\nSecretchar,i:2589,20,20,2500,Buyername,1798015000\n",
	["r@ForeverRealm@csvBuys"] = "itemString,price\ni:2589,1\n",
	["c@Secretchar - ForeverRealm@internalData@csvAuctionDBScan"] = "itemString,minBuyout,marketValue\ni:99999,1,1\n",
	["c@Secretchar - ForeverRealm@goldLog"] = {
		1798015000, -- [1]
		123456789, -- [2]
	},
	["c@Secretchar - ForeverRealm@auctionPrices"] = {
		["i:2589"] = 77,
	},
}
'''

TSM_TABLE_LUA = r'''
TradeSkillMasterDB = {
	["AuctionDB"] = {
		["f@Horde - ForeverRealm@internalData@csvAuctionDBScan"] = {
			["downloadTime"] = 1798015100,
			["data"] = {
				["i:2589"] = { ["minBuyout"] = 90, ["marketValue"] = 101, ["quantity"] = 50, ["numAuctions"] = 5 },
				["i:4338"] = { ["marketValue"] = 1400 },
			},
		},
	},
}
'''


@pytest.fixture()
def tsm_file(tmp_path: Path) -> Path:
    p = tmp_path / "TradeSkillMaster.lua"
    p.write_text(TSM_LUA, encoding="utf-8")
    return p


# ---------------------------------------------------------------- registry
def test_all_four_parsers_registered():
    names = {p.name for p in load_all()}
    assert {"forever_ah", "goonberg_share", "auctionator", "tsm"} <= names


@pytest.mark.parametrize("fname,expected", [
    ("ForeverAHScanner.lua", "forever_ah"),
    ("GoonbergShare.lua", "goonberg_share"),
    ("Auctionator.lua", "auctionator"),
])
def test_detect_existing_fixtures(fname, expected):
    assert detect(FIX / fname).name == expected


def test_detect_tsm(tsm_file):
    assert detect(tsm_file).name == "tsm"


def test_goonberg_terminal_never_read():
    p = FIX / "GoonbergTerminal.lua"
    assert detect(p) is None
    assert "goonbergterminal.lua" in PRIVATE_FILES
    from companion.parsers.base import BaseParser
    with pytest.raises(ValueError):
        BaseParser().parse_file(p)


# ---------------------------------------------------------------- existing parsers
def test_forever_ah_fixture():
    snap = detect(FIX / "ForeverAHScanner.lua").parse_file(FIX / "ForeverAHScanner.lua")
    assert snap["source"] == "forever_ah" and snap["built"] == 1798015662
    items = snap["markets"]["US PvP - Horde"]["items"]
    linen = items["2589"]
    assert linen["name"] == "Linen Cloth"
    assert (linen["min"], linen["mkt"], linen["qty"], linen["cnt"]) == (95, 110, 420, 31)
    assert len(linen["h"]) == 3 and linen["h"][0] == [1798012122, 100, 90, 380, 28]
    assert items["2770"]["mkt"] == 480


def test_goonberg_share_fixture():
    snap = detect(FIX / "GoonbergShare.lua").parse_file(FIX / "GoonbergShare.lua")
    assert snap["source"] == "goonberg_share"
    assert set(snap["markets"]) == {"US PvP - Horde", "US PvP - Neutral AH"}
    mage = snap["markets"]["US PvP - Horde"]["items"]["4338"]
    assert mage["mkt"] == 1425 and mage["qty"] == 90 and len(mage["h"]) == 2
    linen = snap["markets"]["US PvP - Horde"]["items"]["2589"]
    assert linen["mkt"] == 98 and len(linen["h"]) == 2
    assert snap["markets"]["US PvP - Neutral AH"]["items"]["13468"]["mkt"] == 450000


def test_auctionator_fixture():
    snap = detect(FIX / "Auctionator.lua").parse_file(FIX / "Auctionator.lua")
    assert snap["source"] == "auctionator"
    m = snap["markets"]["ForeverRealm - Alliance"]
    assert m["items"]["2589"]["mkt"] == 120 and m["items"]["2772"]["mkt"] == 2300
    assert m["names"]["Peacebloom"]["mkt"] == 75
    assert len(m["items"]["2589"]["h"]) == 2
    assert "__dbversion" not in snap["markets"]


def test_realistic_copies_in_tmp(tmp_path):
    for fname, src in (("ForeverAHScanner.lua", "forever_ah"), ("GoonbergShare.lua", "goonberg_share"),
                       ("Auctionator.lua", "auctionator")):
        dst = tmp_path / fname
        shutil.copy(FIX / fname, dst)
        snap = detect(dst).parse_file(dst)
        assert snap["source"] == src and snap["markets"]


# ---------------------------------------------------------------- TSM
def test_tsm_csv_scan(tsm_file):
    snap = detect(tsm_file).parse_file(tsm_file)
    assert snap["source"] == "tsm"
    horde = snap["markets"]["ForeverRealm - Horde"]["items"]
    linen = horde["2589"]
    assert (linen["min"], linen["mkt"], linen["qty"], linen["cnt"]) == (95, 110, 420, 31)
    assert linen["seen"] == 1798015662  # from lastCompleteScan
    assert linen["h"] == [[1798015662, 110, 95, 420, 31]]
    assert horde["2770"]["min"] == 450 and horde["2770"]["qty"] == 150
    assert "1234" not in horde  # pet strings (p:) skipped


def test_tsm_headerless_with_timestamp_line(tsm_file):
    snap = detect(tsm_file).parse_file(tsm_file)
    ally = snap["markets"]["ForeverRealm - Alliance"]["items"]
    assert ally["2589"]["min"] == 100 and ally["2589"]["mkt"] == 120 and ally["2589"]["seen"] == 1798015000
    assert ally["2772"]["mkt"] == 2300 and ally["2772"]["cnt"] == 4


def test_tsm_realm_scope_and_column_order(tsm_file):
    snap = detect(tsm_file).parse_file(tsm_file)
    it = snap["markets"]["OtherRealm"]["items"]["13468"]
    assert it["min"] == 440000 and it["mkt"] == 450000 and it["cnt"] == 2 and it["seen"] == 1798015600


def test_tsm_region_market_value(tsm_file):
    snap = detect(tsm_file).parse_file(tsm_file)
    reg = snap["markets"]["TSM Region"]["items"]
    assert reg["2589"]["mkt"] == 105 and reg["2770"]["mkt"] == 470


def test_tsm_skips_personal_and_accounting(tsm_file):
    snap = detect(tsm_file).parse_file(tsm_file)
    blob = json.dumps(snap)
    for secret in ("Secretchar", "Buyername", "99999", "123456789", "goldLog"):
        assert secret not in blob
    all_ids = {iid for m in snap["markets"].values() for iid in m["items"]}
    assert "99999" not in all_ids  # character-scope scan ignored
    # accounting sales price (2500) must not leak in as a market price
    assert snap["markets"]["ForeverRealm - Horde"]["items"]["2589"]["mkt"] == 110
    assert set(snap["markets"]) == {"ForeverRealm - Horde", "ForeverRealm - Alliance", "OtherRealm", "TSM Region"}


def test_tsm_nested_table_format(tmp_path):
    p = tmp_path / "TradeSkillMaster.lua"
    p.write_text(TSM_TABLE_LUA, encoding="utf-8")
    snap = detect(p).parse_file(p)
    items = snap["markets"]["ForeverRealm - Horde"]["items"]
    assert items["2589"]["min"] == 90 and items["2589"]["mkt"] == 101 and items["2589"]["qty"] == 50
    assert items["2589"]["seen"] == 1798015100
    assert items["4338"]["mkt"] == 1400


def test_tsm_without_db_raises():
    from companion.parsers.tsm import TSMParser
    with pytest.raises(ValueError):
        TSMParser().parse_text("SomethingElse = {}")


def test_tsm_malformed_is_safe():
    from companion.parsers.tsm import TSMParser
    snap = TSMParser().parse_text('TradeSkillMasterDB = { ["f@Horde - X@internalData@csvAuctionDBScan"] = "garbage,,\\n,,," }')
    assert snap["markets"] == {}


# ---------------------------------------------------------------- uploader
class _Handler(BaseHTTPRequestHandler):
    received: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        _Handler.received.append((self.headers.get("Authorization"), json.loads(raw)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')


@pytest.fixture()
def ingest_server():
    _Handler.received = []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_port}", _Handler.received
    srv.shutdown()


def _run(args, cwd, env_extra=None):
    env = dict(os.environ, FAH_STATE_DIR=str(Path(cwd) / "state"))
    env.pop("FAH_SERVER", None)
    env.pop("FAH_TOKEN", None)
    env.pop("INGEST_API_KEY", None)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "companion.uploader", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def test_uploader_reads_companion_json_and_all_four_sources(tmp_path, ingest_server, tsm_file):
    url, received = ingest_server
    sv = tmp_path / "SavedVariables"
    sv.mkdir()
    for f in ("ForeverAHScanner.lua", "GoonbergShare.lua", "Auctionator.lua", "GoonbergTerminal.lua"):
        shutil.copy(FIX / f, sv / f)
    shutil.copy(tsm_file, sv / "TradeSkillMaster.lua")
    cfg = tmp_path / "companion.json"
    cfg.write_text(json.dumps({"server": url, "token": "cfgkey", "interval": 15, "paths": [str(sv)]}))

    r = _run(["--config", str(cfg), "--once", "--no-status"], tmp_path)
    assert r.returncode == 0, r.stderr
    assert "GoonbergTerminal" not in r.stdout
    sources = sorted(p["source"] for _, p in received)
    assert sources == ["auctionator", "forever_ah", "goonberg_share", "tsm"]
    assert all(auth == "Bearer cfgkey" for auth, _ in received)
    assert "Secretchar" not in json.dumps([p for _, p in received])

    # CLI overrides config
    received.clear()
    r = _run(["--config", str(cfg), "--once", "--no-status", "--force", "--token", "clikey"], tmp_path)
    assert r.returncode == 0, r.stderr
    assert received and all(auth == "Bearer clikey" for auth, _ in received)


def test_uploader_status_panel_renders(tmp_path, ingest_server):
    url, received = ingest_server
    sv = tmp_path / "SavedVariables"
    sv.mkdir()
    shutil.copy(FIX / "ForeverAHScanner.lua", sv / "ForeverAHScanner.lua")
    r = _run(["--path", str(sv), "--server", url, "--once", "--status"], tmp_path)
    assert r.returncode == 0, r.stderr
    for label in ("FOREVER AH COMPANION UPLOADER", "Server", "Connection", "Watching", "Parsers", "Last upload", "Totals"):
        assert label in r.stdout, r.stdout
    assert "tsm" in r.stdout
    assert len(received) == 1


def test_uploader_retries_with_backoff_message_on_network_error(tmp_path):
    sv = tmp_path / "SavedVariables"
    sv.mkdir()
    shutil.copy(FIX / "ForeverAHScanner.lua", sv / "ForeverAHScanner.lua")
    # nothing listens on port 9 -> connection refused
    proc = subprocess.Popen([sys.executable, "-m", "companion.uploader", "--path", str(sv), "--server",
                             "http://127.0.0.1:9", "--interval", "2", "--no-status"],
                            cwd=ROOT, env=dict(os.environ, FAH_STATE_DIR=str(tmp_path / "state")),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, _ = proc.communicate(timeout=6)
    except subprocess.TimeoutExpired:
        proc.terminate()
        out, _ = proc.communicate(timeout=10)
    assert "upload failed ForeverAHScanner.lua" in out
    assert "network error: retrying in" in out


def test_setup_writes_config(tmp_path):
    cfg = tmp_path / "companion.json"
    env = dict(os.environ, FAH_STATE_DIR=str(tmp_path / "state"))
    r = subprocess.run([sys.executable, "-m", "companion.uploader", "--setup", "--config", str(cfg), "--once", "--dry-run", "--no-status", "--path", str(tmp_path)],
                       cwd=ROOT, env=env, input="http://example.test:8765\nsecret\n",
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    data = json.loads(cfg.read_text())
    assert data["server"] == "http://example.test:8765" and data["token"] == "secret"


def test_zip_package_contents():
    import zipfile
    z = ROOT / "packages" / "forever-ah-companion.zip"
    if not z.exists():
        pytest.skip("package not built")
    names = zipfile.ZipFile(z).namelist()
    assert "forever-ah-companion/README.txt" in names
    assert "forever-ah-companion/companion/parsers/tsm.py" in names
    assert "forever-ah-companion/companion/installers/start-windows.bat" in names
    assert not any("__pycache__" in n for n in names)

