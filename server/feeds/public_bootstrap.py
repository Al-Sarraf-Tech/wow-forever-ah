"""Opt-in, read-only bootstrap from public hourly WoW Forever market summaries.

Source (verified 2026-12-23, read-only GET):
  https://data.goonberg.io/v1/markets.json
      {"format": 1, "generated": "<ISO8601 Z>", "credit": "...",
       "markets": [{"key": "us-pvp-horde", "region": "us", "ruleset": "pvp", "faction": "horde",
                    "label": "US \u00b7 PvP \u00b7 Horde", "updated": "<ISO8601 Z>"}, ...]}
  https://data.goonberg.io/v1/market/<key>.json
      {"format": 1, "key": ..., "label": ..., "updated": "<ISO8601 Z>", "index": {...},
       "backfill": null, "summary": {"listed": int, "traded": int|null},
       "items": [{"id": int, "name": str|null, "cat": str|null, "price": int, "low": int,
                  "qty": int, "usual": int, "outlier": bool, "c1": num, "c24": num,
                  "c7": num, "sold": int|null}, ...]}

Every row is tagged ``source="public_bootstrap"``. The current server only accepts the sources in
``server.app.SOURCES``; when ``public_bootstrap`` is not accepted over HTTP, rows are written straight
into the server's SQLite file with gap-fill semantics: a bootstrap row never replaces an existing
``latest`` row from any other source, while any later crowdsourced/Blizzard ingest replaces bootstrap
rows (the server upserts on ``seen >= stored seen``). With HTTP ingest, bootstrap timestamps are also
clamped to be older than any non-bootstrap row already stored for that market/item.

Older scans: the direct write also installs the SQLite trigger ``public_bootstrap_yield``. When a
non-bootstrap history row is inserted for an item whose ``latest`` row is still public_bootstrap and the
new row is older, the trigger copies it into ``latest``, so crowdsourced scans win regardless of time.

Opt-in: set ENABLE_PUBLIC_BOOTSTRAP=true for the background loop, or run manually:
  python -m server.feeds.public_bootstrap [--markets us-pvp-horde,eu-pvp-alliance] [--dry-run]
         [--db /path/ah.sqlite3] [--server http://127.0.0.1:8765] [--no-history] [--loop]
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

log = logging.getLogger("ah.feeds.public_bootstrap")

SOURCE = "public_bootstrap"
BASE_URL = os.environ.get("PUBLIC_BOOTSTRAP_BASE_URL", "https://data.goonberg.io/v1").rstrip("/")
MARKETS_URL = BASE_URL + "/markets.json"
CREDIT = "Auction data from Blizzard Entertainment's Game Data API"
USER_AGENT = "wow-forever-ah/1.0 (+public-bootstrap; read-only)"

_RULESET = {"pvp": "PvP", "normal": "Normal", "roleplay": "Roleplay", "rp": "Roleplay",
            "roleplay-pvp": "Roleplay PvP", "rp-pvp": "Roleplay PvP", "rppvp": "Roleplay PvP"}
_FACTION = {"alliance": "Alliance", "horde": "Horde", "neutral": "Neutral AH"}

status: dict[str, Any] = {"enabled": False, "last_run": None, "last_error": None, "runs": 0}


def is_enabled() -> bool:
    return (os.environ.get("ENABLE_PUBLIC_BOOTSTRAP") or "").strip().lower() in {"1", "true", "yes", "on"}


def interval() -> int:
    try:
        return max(900, int(os.environ.get("PUBLIC_BOOTSTRAP_INTERVAL_SEC") or "3600"))
    except ValueError:
        return 3600


# ------------------------------------------------------------------ fetching (GET only)
def fetch_json(url: str, timeout: float = 30) -> Any:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def fetch_markets_index() -> dict:
    return fetch_json(MARKETS_URL)


def fetch_market(key: str) -> dict:
    return fetch_json(f"{BASE_URL}/market/{key}.json")


# ------------------------------------------------------------------ parsing
def iso_to_unix(s: Any) -> Optional[int]:
    if isinstance(s, (int, float)) and s > 10**8:
        return int(s if s < 10**12 else s // 1000)
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def market_key_for(entry: dict) -> Optional[str]:
    """Map a public market entry to the server's market key convention, e.g. 'US PvP - Neutral AH'."""
    region, ruleset, faction = entry.get("region"), entry.get("ruleset"), entry.get("faction")
    if region and ruleset and faction:
        rs = _RULESET.get(str(ruleset).lower(), str(ruleset).replace("-", " ").title())
        fc = _FACTION.get(str(faction).lower(), str(faction).title())
        return f"{str(region).upper()} {rs} - {fc}"
    key = entry.get("key")
    if isinstance(key, str) and key:
        parts = key.lower().split("-")
        if len(parts) >= 3:
            region, faction = parts[0], parts[-1]
            ruleset = "-".join(parts[1:-1])
            return market_key_for({"region": region, "ruleset": ruleset, "faction": faction})
    return None


def parse_markets_index(doc: Any) -> list[dict]:
    """Return [{key, market, updated, label}] from markets.json."""
    if not isinstance(doc, dict) or not isinstance(doc.get("markets"), list):
        raise ValueError("markets.json: expected an object with a 'markets' list")
    out = []
    for e in doc["markets"]:
        if not isinstance(e, dict) or not isinstance(e.get("key"), str):
            continue
        mk = market_key_for(e)
        if mk:
            out.append({"key": e["key"], "market": mk, "updated": iso_to_unix(e.get("updated")),
                        "label": e.get("label")})
    return out


def _pos_int(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        i = int(round(float(v)))
    except (TypeError, ValueError):
        return None
    return i if 0 < i <= 10**12 else None


def _nonneg_int(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        i = int(round(float(v)))
    except (TypeError, ValueError):
        return None
    return i if 0 <= i <= 10**12 else None


def parse_market(doc: Any, market: Optional[str] = None, fallback_updated: Optional[int] = None) -> tuple[str, dict]:
    """Convert one per-market JSON into (market_key, {"items": {...}}) in ingest format."""
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise ValueError("market json: expected an object with an 'items' list")
    mk = market or market_key_for(doc)
    if not mk:
        raise ValueError("market json: cannot determine market key")
    seen = iso_to_unix(doc.get("updated")) or fallback_updated or int(time.time())
    items: dict[str, dict] = {}
    for it in doc["items"]:
        if not isinstance(it, dict):
            continue
        iid = _pos_int(it.get("id"))
        price = _pos_int(it.get("price"))
        low = _pos_int(it.get("low"))
        if iid is None or (price is None and low is None):
            continue
        name = it.get("name") if isinstance(it.get("name"), str) and it.get("name").strip() else None
        items[str(iid)] = {
            "name": name,
            "mkt": price if price is not None else low,
            "min": low if low is not None else price,
            "qty": _nonneg_int(it.get("qty")),
            "cnt": None,  # the public summary does not publish an auction count
            "seen": seen,
            "h": [],
        }
    return mk, {"items": items, "updated": seen}


def build_batch(markets: dict[str, dict], built: Optional[int] = None) -> dict:
    built = built or int(time.time())
    digest = hashlib.sha256(json.dumps(
        {m: [d.get("updated"), len(d["items"])] for m, d in sorted(markets.items())}, sort_keys=True).encode()
    ).hexdigest()[:24]
    return {"source": SOURCE, "contributor": SOURCE, "built": built,
            "snapshot_hash": f"{SOURCE}:{digest}",
            "markets": {m: {"items": d["items"]} for m, d in markets.items() if d["items"]}}


def collect(keys: Optional[Iterable[str]] = None, *, index_doc: Optional[dict] = None,
            market_docs: Optional[dict[str, dict]] = None, pause: float = 0.25) -> dict:
    """Fetch (or use supplied) public JSON and return one ingest batch tagged public_bootstrap."""
    index = parse_markets_index(index_doc if index_doc is not None else fetch_markets_index())
    wanted = {k.strip().lower() for k in keys} if keys else None
    markets: dict[str, dict] = {}
    for e in index:
        if wanted is not None and e["key"].lower() not in wanted and e["market"].lower() not in wanted:
            continue
        if market_docs is not None:
            doc = market_docs.get(e["key"])
            if doc is None:
                continue
        else:
            try:
                doc = fetch_market(e["key"])
            except (urllib.error.URLError, ValueError, TimeoutError) as ex:
                log.warning("public bootstrap: could not fetch market %s: %s", e["key"], ex)
                continue
            if pause:
                time.sleep(pause)
        try:
            mk, parsed = parse_market(doc, e["market"], e["updated"])
        except ValueError as ex:
            log.warning("public bootstrap: skipping %s: %s", e["key"], ex)
            continue
        markets[mk] = parsed
    return build_batch(markets)


# ------------------------------------------------------------------ precedence-aware storage
def _server_sources() -> Optional[set]:
    try:
        from server import app as _app  # type: ignore
        return set(getattr(_app, "SOURCES", set()))
    except Exception:  # noqa: BLE001
        try:
            import app as _app  # type: ignore  # container layout
            return set(getattr(_app, "SOURCES", set()))
        except Exception:  # noqa: BLE001
            return None


def default_db_path() -> Optional[str]:
    if os.environ.get("DB_PATH"):
        return os.environ["DB_PATH"]
    p = Path(__file__).resolve().parent.parent / "data" / "ah.sqlite3"
    return str(p)


def _open_db(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    return c


PRECEDENCE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS public_bootstrap_yield
AFTER INSERT ON history
WHEN NEW.source <> 'public_bootstrap'
BEGIN
  UPDATE latest
     SET min = COALESCE(NEW.min, NEW.mkt), mkt = COALESCE(NEW.mkt, NEW.min),
         qty = NEW.qty, cnt = NEW.cnt, seen = NEW.t, source = NEW.source,
         prev_mkt = (SELECT mkt FROM latest WHERE market = NEW.market AND item_key = NEW.item_key),
         updated = CAST(strftime('%s', 'now') AS INTEGER)
   WHERE market = NEW.market AND item_key = NEW.item_key
     AND source = 'public_bootstrap' AND NEW.t < seen;
END;
"""


def store_direct(batch: dict, db_path: str, *, history: bool = True, now: Optional[int] = None) -> dict:
    """Gap-fill the server SQLite DB. Never replaces a latest row written by another source."""
    now = now or int(time.time())
    stats = {"inserted": 0, "refreshed_bootstrap": 0, "skipped_existing": 0, "history_rows": 0, "markets": 0}
    c = _open_db(db_path)
    try:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "latest" not in tables:
            raise RuntimeError(f"{db_path} has no 'latest' table; start the server once to create the schema")
        with c:
            # Lets an OLDER crowdsourced/Blizzard scan take over a bootstrap row: the server only
            # upserts latest when seen >= stored seen, but it always records history rows first.
            c.executescript(PRECEDENCE_TRIGGER)
            for market, m in batch.get("markets", {}).items():
                stats["markets"] += 1
                for key, it in m["items"].items():
                    seen = int(it["seen"])
                    mkt, mn = it.get("mkt"), it.get("min")
                    if it.get("name"):
                        c.execute("INSERT OR REPLACE INTO names(item_key, name) VALUES (?,?)", (key, it["name"]))
                    if history:
                        before = c.total_changes
                        c.execute("INSERT OR IGNORE INTO history(market,item_key,t,mkt,min,qty,cnt,source) "
                                  "VALUES (?,?,?,?,?,?,?,?)",
                                  (market, key, seen, mkt, mn, it.get("qty"), it.get("cnt"), SOURCE))
                        stats["history_rows"] += c.total_changes - before
                    cur = c.execute("SELECT source, seen FROM latest WHERE market=? AND item_key=?", (market, key)).fetchone()
                    if cur is not None and cur["source"] != SOURCE:
                        stats["skipped_existing"] += 1
                        continue
                    if cur is not None and seen < cur["seen"]:
                        stats["skipped_existing"] += 1
                        continue
                    prev = c.execute("SELECT mkt FROM history WHERE market=? AND item_key=? AND t < ? AND mkt IS NOT NULL "
                                     "ORDER BY t DESC LIMIT 1", (market, key, seen)).fetchone()
                    c.execute("INSERT OR REPLACE INTO latest(market,item_key,name,min,mkt,qty,cnt,seen,source,prev_mkt,updated) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (market, key, it.get("name"), mn, mkt, it.get("qty"), it.get("cnt"), seen, SOURCE,
                               prev["mkt"] if prev else None, now))
                    stats["refreshed_bootstrap" if cur is not None else "inserted"] += 1
    finally:
        c.close()
    return stats


def clamp_for_http(batch: dict, db_path: Optional[str]) -> dict:
    """When bootstrapping over HTTP, make bootstrap 'seen' older than existing non-bootstrap rows."""
    if not db_path or not Path(db_path).exists():
        return batch
    c = _open_db(db_path)
    try:
        for market, m in batch.get("markets", {}).items():
            for key, it in m["items"].items():
                r = c.execute("SELECT seen FROM latest WHERE market=? AND item_key=? AND source<>?",
                              (market, key, SOURCE)).fetchone()
                if r and r["seen"] is not None and it["seen"] >= r["seen"]:
                    it["seen"] = int(r["seen"]) - 1
    except sqlite3.Error:
        pass
    finally:
        c.close()
    return batch


def post_batch(batch: dict, server: str, token: Optional[str] = None, timeout: float = 60) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    token = token if token is not None else (os.environ.get("INGEST_API_KEY") or "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(server.rstrip("/") + "/api/v1/ingest", data=json.dumps(batch).encode(),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def apply_batch(batch: dict, *, db_path: Optional[str] = None, server: Optional[str] = None,
                history: bool = True) -> dict:
    """Store a bootstrap batch, preferring HTTP only if the server accepts source=public_bootstrap."""
    accepted = _server_sources()
    if server and accepted is not None and SOURCE in accepted:
        return {"mode": "http", "result": post_batch(clamp_for_http(batch, db_path), server)}
    if server and accepted is None:
        try:
            return {"mode": "http", "result": post_batch(clamp_for_http(batch, db_path), server)}
        except urllib.error.HTTPError as e:
            if e.code != 422 or not db_path:
                raise
            log.info("public bootstrap: server rejected source=%s; writing SQLite directly", SOURCE)
    if not db_path:
        raise RuntimeError("no SQLite path available for direct bootstrap write")
    return {"mode": "sqlite", "db": db_path, "result": store_direct(batch, db_path, history=history)}


def bootstrap_once(keys: Optional[Iterable[str]] = None, *, db_path: Optional[str] = None,
                   server: Optional[str] = None, dry_run: bool = False, history: bool = True,
                   **collect_kw: Any) -> dict:
    batch = collect(keys, **collect_kw)
    n = sum(len(m["items"]) for m in batch["markets"].values())
    out: dict[str, Any] = {"markets": {m: len(d["items"]) for m, d in batch["markets"].items()}, "items": n,
                           "credit": CREDIT}
    if dry_run:
        out["batch"] = batch
        return out
    out.update(apply_batch(batch, db_path=db_path or default_db_path(), server=server, history=history))
    status.update(last_run=int(time.time()), last_error=None)
    status["runs"] += 1
    return out


async def run_forever(*, db_path: Optional[str] = None, server: Optional[str] = None,
                      keys: Optional[Iterable[str]] = None) -> None:
    if not is_enabled():
        log.info("Public bootstrap disabled: set ENABLE_PUBLIC_BOOTSTRAP=true to enable")
        return
    status["enabled"] = True
    while True:
        try:
            r = await asyncio.to_thread(bootstrap_once, keys, db_path=db_path, server=server)
            log.info("public bootstrap: %d items across %d markets via %s",
                     r["items"], len(r["markets"]), r.get("mode"))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            status["last_error"] = str(e)[:300]
            log.warning("public bootstrap failed: %s", str(e)[:300])
        await asyncio.sleep(interval())


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Seed the AH DB from public hourly market summaries (read-only fetch).")
    ap.add_argument("--markets", default=os.environ.get("PUBLIC_BOOTSTRAP_MARKETS", ""),
                    help="comma-separated public keys (us-pvp-horde) or server keys; default all")
    ap.add_argument("--db", default=None, help="server SQLite path (default DB_PATH or server/data/ah.sqlite3)")
    ap.add_argument("--server", default=os.environ.get("AH_SERVER_URL") or None,
                    help="ingest URL, used only if the server accepts source=public_bootstrap")
    ap.add_argument("--dry-run", action="store_true", help="print the batch without storing")
    ap.add_argument("--no-history", action="store_true", help="do not add bootstrap points to history")
    ap.add_argument("--loop", action="store_true", help="repeat hourly (requires ENABLE_PUBLIC_BOOTSTRAP=true)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    keys = [k for k in args.markets.split(",") if k.strip()] or None
    if args.loop:
        asyncio.run(run_forever(db_path=args.db, server=args.server, keys=keys))
        return 0
    try:
        r = bootstrap_once(keys, db_path=args.db, server=args.server, dry_run=args.dry_run,
                           history=not args.no_history)
    except Exception as e:  # noqa: BLE001
        print(f"public bootstrap failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r, indent=1))
    print(f"# {CREDIT}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
