"""WF-70: ticker stream interval options 5s..3600s (Hourly)."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    port = _free_port()
    env = dict(os.environ, DB_PATH=str(tmp_path_factory.mktemp("db") / "t.sqlite3"), PORT=str(port),
               SSE_KEEPALIVE_SEC="5", INGEST_API_KEY="")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1",
                             "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=env)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/health", timeout=1).read()
            break
        except Exception:
            time.sleep(0.2)
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def _tickers(lines):
    return sum(1 for line in lines if line.startswith("event: ticker"))


def _read_stream(base, interval, seconds):
    # curl streams SSE reliably; urllib's buffered reader can drop lines on socket timeouts.
    p = subprocess.run(["curl", "-sN", "-D", "-", "--max-time", str(seconds), f"{base}/api/v1/ticker/stream?interval={interval}"],
                       capture_output=True, text=True)
    head, _, body = p.stdout.partition("\n\n")  # text mode normalizes CRLF
    assert " 200" in head.splitlines()[0], head
    assert "text/event-stream" in head, head
    return [line + "\n" for line in body.split("\n")]


@pytest.mark.parametrize("iv", [5, 10, 45, 60, 1800, 3600, 14400, 86400])
def test_stream_accepts_options(srv, iv):
    lines = _read_stream(srv, iv, 2)
    assert lines[0].startswith("retry: "), lines[:2]
    assert _tickers(lines) == 1


def test_hourly_no_early_push_on_ingest(srv):
    import threading
    out = {}
    th = threading.Thread(target=lambda: out.update(lines=_read_stream(srv, 3600, 12)))
    th.start()
    time.sleep(2)
    now = int(time.time())
    body = json.dumps({"source": "custom", "contributor": "wf70", "built": now,
                       "markets": {"US PvP - Horde": {"items": {"2589": {"mkt": 100, "min": 90, "qty": 5, "cnt": 1,
                                                                          "seen": now, "h": [], "name": "Linen Cloth"}}}}})
    try:
        urllib.request.urlopen(urllib.request.Request(srv + "/api/v1/ingest", data=body.encode(), method="POST",
                                                      headers={"Content-Type": "application/json"}), timeout=5).read()
    except Exception as e:
        raise AssertionError(f"ingest failed: {e}")
    th.join()
    lines = out["lines"]
    assert _tickers(lines) == 1, lines
    assert sum(1 for line in lines if line.startswith(": keepalive")) >= 1, lines


def test_dashboard_has_all_interval_options(srv):
    h = urllib.request.urlopen(srv + "/", timeout=5).read().decode()
    seg = h[h.index('id="intervalSeg"'):]
    seg = seg[:seg.index("</select>")]
    expected = ["<option value=\"5\">5s</option>","<option value=\"10\">10s</option>","<option value=\"15\">15s</option>","<option value=\"30\">30s</option>","<option value=\"45\">45s</option>","<option value=\"60\">1m</option>","<option value=\"120\">2m</option>","<option value=\"300\">5m</option>","<option value=\"600\">10m</option>","<option value=\"900\">15m</option>","<option value=\"1800\">30m</option>","<option value=\"3600\">Hourly (Standard)</option>","<option value=\"7200\">2h</option>","<option value=\"14400\">4h</option>","<option value=\"21600\">6h</option>","<option value=\"28800\">8h</option>","<option value=\"43200\">12h</option>","<option value=\"86400\">1 Day</option>"]
    import re
    assert re.findall(r'<option value="\d+">[^<]*</option>', seg) == expected
    assert "var INTERVALS = [5, 10, 15, 30, 45, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 28800, 43200, 86400];" in h
