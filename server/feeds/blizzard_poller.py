"""Hourly baseline poller for Blizzard's official Game Data API (OAuth2 client credentials).

Environment:
  BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET   required; poller stays disabled when either is empty
  BLIZZARD_REGION                               us | eu | kr | tw (default us)
  BLIZZARD_POLL_INTERVAL_SEC                    seconds between polls (default 3600, minimum 300)
  BLIZZARD_NAMESPACE                            default dynamic-classic-<region>
  BLIZZARD_LOCALE                               default en_US
  BLIZZARD_CONNECTED_REALM_ID                   optional; when set, reads /connected-realm/<id>/auctions
                                                (optionally with a per-auction ``house`` field) instead
                                                of the region-wide /auctions/commodities endpoint
  BLIZZARD_MARKET_KEY                           market key for commodities / auctions without a house
                                                (default "<REGION> PvP - Neutral AH")
  BLIZZARD_MARKET_KEY_TEMPLATE                  for auctions tagged with house 1/2/3 (Alliance/Horde/Neutral),
                                                default "<REGION> PvP - {faction}"
  BLIZZARD_MARKETS                              optional JSON mapping of house id -> market key, e.g.
                                                {"1": "US PvP - Alliance", "2": "US PvP - Horde"}
  AH_SERVER_URL                                 where to POST batches (default http://127.0.0.1:8765)
  INGEST_API_KEY                                sent as a bearer token when set

CLI:
  python -m server.feeds.blizzard_poller --once [--dry-run] [--server URL]
  python -m server.feeds.blizzard_poller            # loop forever
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

log = logging.getLogger("ah.feeds.blizzard")

SOURCE = "blizzard_api"
USER_AGENT = "wow-forever-ah/1.0 (+blizzard-poller)"
HOUSE_FACTIONS = {1: "Alliance", 2: "Horde", 3: "Neutral AH"}

status: dict[str, Any] = {"enabled": False, "last_run": None, "last_error": None, "snapshots": 0,
                         "last_items": 0}


# ------------------------------------------------------------------ config
def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def is_enabled() -> bool:
    return bool(_env("BLIZZARD_CLIENT_ID") and _env("BLIZZARD_CLIENT_SECRET"))


def log_disabled() -> None:
    log.info("Blizzard poller disabled: BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET not set")


def poll_interval() -> int:
    try:
        v = int(_env("BLIZZARD_POLL_INTERVAL_SEC") or _env("BLIZZARD_POLL_SEC") or "3600")
    except ValueError:
        v = 3600
    return max(300, v)


def server_url() -> str:
    return (_env("AH_SERVER_URL") or "http://127.0.0.1:8765").rstrip("/")


# ------------------------------------------------------------------ http (stdlib, run in a thread)
def _http_json(url: str, *, data: Optional[bytes] = None, headers: Optional[dict] = None,
               method: str = "GET", timeout: float = 60) -> Any:
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def get_token(region: str, client_id: str, client_secret: str) -> str:
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    tok = _http_json(f"https://{region}.battle.net/oauth/token", data=body, method="POST",
                     headers={"Authorization": f"Basic {basic}",
                              "Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    token = (tok or {}).get("access_token")
    if not token:
        raise RuntimeError("Blizzard OAuth response had no access_token")
    return token


def auctions_url(region: str, namespace: str, locale: str, connected_realm: str) -> str:
    if connected_realm:
        path = f"/data/wow/connected-realm/{urllib.parse.quote(connected_realm)}/auctions"
    else:
        path = "/data/wow/auctions/commodities"
    return f"https://{region}.api.blizzard.com{path}?" + urllib.parse.urlencode(
        {"namespace": namespace, "locale": locale})


def fetch_auctions() -> dict:
    """Blocking: obtain a token and download the auction snapshot."""
    region = _env("BLIZZARD_REGION", "us").lower()
    namespace = _env("BLIZZARD_NAMESPACE", f"dynamic-classic-{region}")
    locale = _env("BLIZZARD_LOCALE", "en_US")
    token = get_token(region, _env("BLIZZARD_CLIENT_ID"), _env("BLIZZARD_CLIENT_SECRET"))
    url = auctions_url(region, namespace, locale, _env("BLIZZARD_CONNECTED_REALM_ID"))
    data = _http_json(url, headers={"Authorization": f"Bearer {token}"}, timeout=120)
    if not isinstance(data, dict):
        raise RuntimeError("unexpected Blizzard auctions response")
    return data


# ------------------------------------------------------------------ normalization
def market_price_cheapest_15pct(listings: list[tuple[float, int]]) -> Optional[int]:
    """Quantity-weighted average unit price of the cheapest 15% of listed units.

    ``listings`` is [(unit_price, quantity), ...]. Matches the existing server baseline.
    """
    rows = sorted(((float(p), max(1, int(q))) for p, q in listings if p and p > 0), key=lambda x: x[0])
    if not rows:
        return None
    total_qty = sum(q for _, q in rows)
    target = max(1, round(total_qty * 0.15))
    taken = 0
    tot = 0.0
    for price, qty in rows:
        if taken >= target:
            break
        take = min(qty, target - taken)
        tot += take * price
        taken += take
    return int(round(tot / taken)) if taken else int(round(rows[0][0]))


def _market_for_house(house: Any, default_market: str, region: str) -> str:
    if house is None:
        return default_market
    try:
        h = int(house)
    except (TypeError, ValueError):
        return default_market
    raw = _env("BLIZZARD_MARKETS")
    if raw:
        try:
            m = json.loads(raw)
            if isinstance(m, dict) and str(h) in m:
                return str(m[str(h)])
        except json.JSONDecodeError:
            log.warning("BLIZZARD_MARKETS is not valid JSON; ignoring it")
    faction = HOUSE_FACTIONS.get(h)
    if not faction:
        return default_market
    template = _env("BLIZZARD_MARKET_KEY_TEMPLATE", f"{region.upper()} PvP - {{faction}}")
    return template.replace("{faction}", faction).replace("{region}", region.upper())


def normalize_auctions(data: dict, *, now: Optional[int] = None, region: Optional[str] = None,
                       market_key: Optional[str] = None) -> dict:
    """Convert a Blizzard auctions/commodities response into one ingest batch (source=blizzard_api).

    Per item: ``min`` = cheapest unit buyout, ``mkt`` = cheapest-15% weighted average,
    ``qty`` = total units listed, ``cnt`` = number of auctions.
    """
    now = int(now or time.time())
    region = (region or _env("BLIZZARD_REGION", "us")).lower()
    default_market = market_key or _env("BLIZZARD_MARKET_KEY", f"{region.upper()} PvP - Neutral AH")
    grouped: dict[str, dict[str, list[tuple[float, int]]]] = {}
    for a in (data or {}).get("auctions") or []:
        if not isinstance(a, dict):
            continue
        item = a.get("item") or {}
        iid = item.get("id") if isinstance(item, dict) else None
        try:
            iid = int(iid)
        except (TypeError, ValueError):
            continue
        if iid <= 0:
            continue
        try:
            qty = int(a.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        qty = max(1, qty)
        unit: Optional[float] = None
        if a.get("unit_price"):
            unit = float(a["unit_price"])
        elif a.get("buyout"):
            unit = float(a["buyout"]) / qty
        if unit is None or not math.isfinite(unit) or unit <= 0:
            continue  # bid-only auctions carry no buyout price
        market = _market_for_house(a.get("house"), default_market, region)
        grouped.setdefault(market, {}).setdefault(str(iid), []).append((unit, qty))

    markets: dict[str, Any] = {}
    for market, items in grouped.items():
        out: dict[str, Any] = {}
        for iid, lst in items.items():
            mkt = market_price_cheapest_15pct(lst)
            if mkt is None:
                continue
            out[iid] = {
                "name": None,
                "min": int(round(min(p for p, _ in lst))),
                "mkt": mkt,
                "qty": sum(q for _, q in lst),
                "cnt": len(lst),
                "seen": now,
                "h": [],
            }
        if out:
            markets[market] = {"items": out}
    digest = hashlib.sha256(json.dumps(
        {m: {k: [v["min"], v["mkt"], v["qty"], v["cnt"]] for k, v in sorted(d["items"].items())}
         for m, d in sorted(markets.items())}, sort_keys=True).encode()).hexdigest()[:24]
    return {"source": SOURCE, "contributor": "blizzard_api", "built": now,
            "snapshot_hash": f"blizzard_api:{now // 3600}:{digest}", "markets": markets}


# ------------------------------------------------------------------ upload
def post_batch(batch: dict, server: Optional[str] = None, token: Optional[str] = None,
               timeout: float = 60) -> dict:
    server = (server or server_url()).rstrip("/")
    token = token if token is not None else _env("INGEST_API_KEY")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return _http_json(server + "/api/v1/ingest", data=json.dumps(batch).encode(), headers=headers,
                      method="POST", timeout=timeout)


async def poll_once(*, fetcher: Optional[Callable[[], dict]] = None, server: Optional[str] = None,
                    upload: bool = True, now: Optional[int] = None) -> dict:
    """Fetch, normalize and (optionally) upload one snapshot. Returns {batch, result}."""
    data = await asyncio.to_thread(fetcher or fetch_auctions)
    batch = normalize_auctions(data, now=now)
    n_items = sum(len(m["items"]) for m in batch["markets"].values())
    result = None
    if upload and batch["markets"]:
        result = await asyncio.to_thread(post_batch, batch, server)
    status.update(last_run=int(time.time()), last_error=None, last_items=n_items)
    if result is not None:
        status["snapshots"] += 1
    return {"batch": batch, "result": result, "items": n_items}


async def run_forever(*, server: Optional[str] = None, interval: Optional[int] = None) -> None:
    """Background loop. Returns immediately (after one info line) when credentials are missing."""
    if not is_enabled():
        status["enabled"] = False
        log_disabled()
        return
    status["enabled"] = True
    iv = interval or poll_interval()
    log.info("Blizzard poller enabled: region=%s interval=%ss", _env("BLIZZARD_REGION", "us"), iv)
    while True:
        try:
            r = await poll_once(server=server)
            log.info("Blizzard poller: %d items across %d market(s) -> %s",
                     r["items"], len(r["batch"]["markets"]), r["result"])
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - never crash the host process
            status["last_error"] = str(e)[:300]
            status["last_run"] = int(time.time())
            log.warning("Blizzard poller failed: %s", str(e)[:300])
        await asyncio.sleep(iv)


# Backwards-compatible alias
blizzard_poller = run_forever


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true", help="poll one time and exit")
    ap.add_argument("--dry-run", action="store_true", help="print the normalized batch, do not upload")
    ap.add_argument("--server", default=None)
    ap.add_argument("--interval", type=int, default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not is_enabled():
        log_disabled()
        return 0
    if args.once or args.dry_run:
        try:
            r = asyncio.run(poll_once(server=args.server, upload=not args.dry_run))
        except Exception as e:  # noqa: BLE001
            print(f"Blizzard poll failed: {e}", file=sys.stderr)
            return 1
        if args.dry_run:
            print(json.dumps(r["batch"], indent=1))
        else:
            print(json.dumps({"items": r["items"], "markets": list(r["batch"]["markets"]), "result": r["result"]}))
        return 0
    try:
        asyncio.run(run_forever(server=args.server, interval=args.interval))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
