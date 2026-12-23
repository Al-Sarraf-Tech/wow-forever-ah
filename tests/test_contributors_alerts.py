"""WF-72: contributor leaderboard + Discord webhook price alerts."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server import alerts, app as appmod  # noqa: E402
from server.storage import SqliteStorage  # noqa: E402

KEY = "wf72-secret"
AUTH = {"Authorization": f"Bearer {KEY}"}
HOOK = "https://discord.com/api/webhooks/12345/AbCdEf_token-XYZ.123"
MARKET = "US PvP - Horde"


def snap(contributor, source="forever_ah", items=None, market=MARKET, seen=None):
    seen = seen or int(time.time())
    items = items or {"2589": {"mkt": 120, "min": 100, "qty": 5, "cnt": 2, "seen": seen, "name": "Linen Cloth"}}
    return {"source": source, "contributor": contributor, "built": seen, "markets": {market: {"items": items}}}


class FakePoster:
    def __init__(self, status=204):
        self.calls = []
        self.status = status

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        return self.status


@pytest.fixture
def env(monkeypatch):
    store = SqliteStorage(":memory:")
    monkeypatch.setattr(appmod, "store", store)
    monkeypatch.setattr(appmod.authenticator, "require", appmod.authenticator.require)
    monkeypatch.setenv("ALERTS_DISABLED", "1")  # background thread off; tests evaluate explicitly
    from server.auth import KeyRegistry
    reg = KeyRegistry()
    reg.keys[KEY] = "test"
    monkeypatch.setattr(appmod.authenticator, "registry", reg, raising=False)
    poster = FakePoster()
    monkeypatch.setattr(alerts, "post_webhook", poster)
    with TestClient(appmod.app) as c:
        yield c, store, poster
    store.close()


def ingest(c, payload):
    r = c.post("/api/v1/ingest", json=payload, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------ contributors
def test_contributor_tracking_and_ranking(env):
    c, store, _ = env
    now = int(time.time())
    two = {"2589": {"mkt": 120, "min": 100, "seen": now}, "2592": {"mkt": 300, "min": 250, "seen": now}}
    ingest(c, snap("alice", items=two))
    ingest(c, snap("bob"))
    ingest(c, snap("alice", source="auctionator", items=two, seen=now + 1))
    ingest(c, snap("carol", seen=now + 2))
    ingest(c, snap("alice", items=two, seen=now + 3))
    r = c.get("/api/v1/contributors")
    assert r.status_code == 200
    d = r.json()
    rows = d["contributors"]
    assert [x["contributor"] for x in rows] == ["alice", "bob", "carol"] or \
        [x["contributor"] for x in rows][:1] == ["alice"]
    top = rows[0]
    assert top["rank"] == 1 and top["contributor"] == "alice"
    assert top["scans_count"] == 3 and top["items_submitted"] == 6
    assert top["sources"] == ["auctionator", "forever_ah"]
    assert top["last_seen"] >= now
    assert {x["rank"] for x in rows} == {1, 2, 3}
    assert d["total_contributors"] == 3 and d["total_scans"] == 5 and d["total_items"] == 8


def test_contributor_limit_and_failed_ingest_not_counted(env):
    c, store, _ = env
    for name in ("a1", "a2", "a3"):
        ingest(c, snap(name))
    assert len(c.get("/api/v1/contributors?limit=2").json()["contributors"]) == 2
    bad = c.post("/api/v1/ingest", json={"source": "nope", "contributor": "mallory", "markets": {MARKET: {"items": {}}}}, headers=AUTH)
    assert bad.status_code == 422
    names = [x["contributor"] for x in c.get("/api/v1/contributors").json()["contributors"]]
    assert "mallory" not in names
    # batch ingest counts each snapshot
    ingest(c, [snap("a1"), snap("a1")])
    a1 = [x for x in c.get("/api/v1/contributors").json()["contributors"] if x["contributor"] == "a1"][0]
    assert a1["scans_count"] == 3


def test_contributor_backfill_from_existing_heartbeats(tmp_path):
    path = str(tmp_path / "old.sqlite3")
    s = SqliteStorage(path)
    s.ingest_batch(snap("legacy"))
    s.ingest_batch(snap("legacy"))
    s.b.execute("DELETE FROM contributor_stats")  # simulate a DB created before the leaderboard table existed
    s.close()
    s2 = SqliteStorage(path)
    rows = s2.get_contributor_leaderboard()["contributors"]
    assert rows and rows[0]["contributor"] == "legacy" and rows[0]["scans_count"] == 2
    s2.close()


# ------------------------------------------------------------ alert CRUD + SSRF + masking
def test_alerts_require_write_auth(env):
    c, _, _ = env
    assert c.get("/api/v1/alerts").status_code == 401
    assert c.post("/api/v1/alerts", json={"item_id": "2589", "below_copper": 100, "webhook_url": HOOK}).status_code == 401
    assert c.delete("/api/v1/alerts/1").status_code == 401
    assert c.get("/api/v1/alerts", headers={"X-API-Key": "wrong"}).status_code == 401


def test_alert_crud_and_masking(env):
    c, store, _ = env
    ingest(c, snap("alice"))
    r = c.post("/api/v1/alerts", headers=AUTH, json={"market": MARKET, "item_id": 2589, "below_copper": 150,
                                                   "webhook_url": HOOK})
    assert r.status_code == 201, r.text
    a = r.json()["alert"]
    assert a["item_name"] == "Linen Cloth"
    assert a["cooldown_sec"] == 900 and a["enabled"] is True and a["last_triggered"] is None
    assert a["webhook_url"] == "https://discord.com/api/webhooks/12345/***"
    assert "AbCdEf" not in r.text

    r = c.post("/api/v1/alerts", headers=AUTH, json={"item_id": "13446", "below_gold": 12.5, "webhook_url": HOOK,
                                                   "cooldown_sec": 5})
    assert r.status_code == 201, r.text
    b = r.json()["alert"]
    assert b["below_copper"] == 125000 and b["cooldown_sec"] == 60 and b["market"] == "*"

    lst = c.get("/api/v1/alerts", headers=AUTH)
    assert lst.status_code == 200
    rules = lst.json()["alerts"]
    assert len(rules) == 2 and lst.json()["count"] == 2
    assert all(x["webhook_url"].endswith("/***") for x in rules)
    assert "AbCdEf_token" not in lst.text
    # the real token is kept server-side
    assert store.list_alerts(include_secret=True)[0]["webhook_url"] == HOOK

    assert c.delete(f"/api/v1/alerts/{a['id']}", headers=AUTH).json() == {"ok": True, "deleted": a["id"]}
    assert c.delete(f"/api/v1/alerts/{a['id']}", headers=AUTH).status_code == 404
    assert [x["id"] for x in c.get("/api/v1/alerts", headers=AUTH).json()["alerts"]] == [b["id"]]


BAD_URLS = [
    "http://discord.com/api/webhooks/12345/token",
    "https://example.com/api/webhooks/12345/token",
    "https://discord.com.evil.example/api/webhooks/12345/token",
    "https://evil.example/https://discord.com/api/webhooks/12345/token",
    "https://127.0.0.1/api/webhooks/12345/token",
    "https://169.254.169.254/latest/meta-data/",
    "https://user:pw@discord.com/api/webhooks/12345/token",
    "https://discord.com:8443/api/webhooks/12345/token",
    "https://discord.com/api/webhooks/12345/token?wait=true",
    "https://discord.com/api/webhooks/12345/token#x",
    "https://discord.com/api/webhooks/abc/token",
    "https://discord.com/api/v10/channels/1/messages",
    "https://discord.com/api/webhooks/12345/token\n",
    "file:///etc/passwd",
    "",
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_webhook_ssrf_rejected(env, url):
    c, store, _ = env
    r = c.post("/api/v1/alerts", headers=AUTH, json={"item_id": "2589", "below_copper": 100, "webhook_url": url})
    assert r.status_code == 400, (url, r.status_code, r.text)
    assert store.count_alerts() == 0


@pytest.mark.parametrize("url", [
    HOOK,
    "https://ptb.discord.com/api/webhooks/1/tok",
    "https://canary.discord.com/api/webhooks/1/tok",
    "https://discordapp.com/api/webhooks/999/tok.en_-",
])
def test_webhook_discord_urls_accepted(env, url):
    c, _, _ = env
    r = c.post("/api/v1/alerts", headers=AUTH, json={"item_id": "2589", "below_copper": 100, "webhook_url": url})
    assert r.status_code == 201, r.text


def test_alert_validation(env):
    c, _, _ = env
    assert c.post("/api/v1/alerts", headers=AUTH, json={"below_copper": 100, "webhook_url": HOOK}).status_code == 422
    assert c.post("/api/v1/alerts", headers=AUTH, json={"item_id": "2589", "below_copper": 0,
                                                     "webhook_url": HOOK}).status_code == 422
    assert c.post("/api/v1/alerts", headers=AUTH, content=b"{bad", ).status_code == 400


# ------------------------------------------------------------ triggering + cooldown
def test_alert_fires_and_respects_cooldown(env):
    c, store, poster = env
    now = int(time.time())
    ingest(c, snap("alice", items={"2589": {"mkt": 500, "min": 400, "seen": now}}, seen=now))
    r = c.post("/api/v1/alerts", headers=AUTH, json={"market": MARKET, "item_id": "2589", "below_copper": 150,
                                                   "webhook_url": HOOK, "cooldown_sec": 900})
    aid = r.json()["alert"]["id"]
    assert alerts.evaluate_alerts(store, now=now, poster=poster)["fired"] == 0  # 400 > 150
    assert poster.calls == []

    ingest(c, snap("bob", items={"2589": {"mkt": 160, "min": 120, "seen": now + 1}}, seen=now + 1))
    s = alerts.evaluate_alerts(store, now=now + 2, poster=poster)
    assert s["fired"] == 1 and len(poster.calls) == 1
    url, payload = poster.calls[0]
    assert url == HOOK
    emb = payload["embeds"][0]
    assert emb["url"] == "https://forever-ah.appnest.cc"
    fields = {f["name"]: f["value"] for f in emb["fields"]}
    assert fields["Market"] == MARKET
    assert fields["Current price"] == "1s 20c"
    assert fields["Alert threshold"] == "\u2264 1s 50c"
    assert "Linen Cloth" in fields["Item"]
    rule = [x for x in c.get("/api/v1/alerts", headers=AUTH).json()["alerts"] if x["id"] == aid][0]
    assert rule["last_triggered"] == now + 2

    # still below threshold, but within cooldown -> deduplicated
    ingest(c, snap("bob", items={"2589": {"mkt": 150, "min": 110, "seen": now + 3}}, seen=now + 3))
    assert alerts.evaluate_alerts(store, now=now + 100, poster=poster)["fired"] == 0
    assert len(poster.calls) == 1
    # after cooldown -> fires again
    assert alerts.evaluate_alerts(store, now=now + 2 + 900, poster=poster)["fired"] == 1
    assert len(poster.calls) == 2


def test_alert_uses_mkt_when_min_is_zero_and_market_filter(env):
    c, store, poster = env
    now = int(time.time())
    ingest(c, snap("alice", market="US PvE - Alliance", items={"2589": {"mkt": 50, "min": 0, "seen": now}}, seen=now))
    c.post("/api/v1/alerts", headers=AUTH, json={"market": MARKET, "item_id": "2589", "below_copper": 100,
                                               "webhook_url": HOOK})
    assert alerts.evaluate_alerts(store, now=now, poster=poster)["fired"] == 0  # other market
    c.post("/api/v1/alerts", headers=AUTH, json={"item_id": "2589", "below_copper": 100, "webhook_url": HOOK})
    assert alerts.evaluate_alerts(store, now=now, poster=poster)["fired"] == 1  # all markets, min=0 -> mkt=50
    assert poster.calls[0][1]["embeds"][0]["fields"][2]["value"] == "50c"


def test_disabled_alert_does_not_fire(env):
    c, store, poster = env
    now = int(time.time())
    ingest(c, snap("alice", items={"2589": {"mkt": 50, "min": 40, "seen": now}}, seen=now))
    c.post("/api/v1/alerts", headers=AUTH, json={"item_id": "2589", "below_copper": 100, "webhook_url": HOOK,
                                               "enabled": False})
    assert alerts.evaluate_alerts(store, now=now, poster=poster)["fired"] == 0
    assert poster.calls == []


def test_ingest_schedules_background_evaluation(env, monkeypatch):
    c, store, poster = env
    monkeypatch.delenv("ALERTS_DISABLED", raising=False)
    now = int(time.time())
    store.create_alert(None, "2589", None, 100, HOOK)
    ingest(c, snap("alice", items={"2589": {"mkt": 50, "min": 40, "seen": now}}, seen=now))
    for _ in range(50):
        if poster.calls:
            break
        time.sleep(0.05)
    assert len(poster.calls) == 1


def test_money_and_mask_helpers():
    assert alerts.money_gsc(123456) == "12g 34s 56c"
    assert alerts.money_gsc(7) == "7c"
    assert alerts.mask_webhook("https://canary.discordapp.com/api/webhooks/77/secret") == \
        "https://canary.discordapp.com/api/webhooks/77/***"
    with pytest.raises(alerts.AlertError):
        alerts.post_webhook("https://example.com/x", {})


# ------------------------------------------------------------ dashboard
def test_dashboard_has_community_ui_and_keeps_intervals():
    h = (ROOT / "server" / "static" / "index.html").read_text()
    js = (ROOT / "server" / "static" / "app.js").read_text()
    css = (ROOT / "server" / "static" / "styles.css").read_text()
    for needle in ('id="alertsBtn"', 'id="alertsModal"', 'id="scannersStrip"', 'id="scannersModal"', "TOP SCANNERS"):
        assert needle in h, needle
    assert js in h and css in h  # embedded copies stay in sync
    assert "var INTERVALS = [5, 10, 15, 30, 45, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 28800, 43200, 86400];" in h
    assert h.count('<option value="86400">1 Day</option>') == 1
