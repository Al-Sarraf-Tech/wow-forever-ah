"""WoW Forever Auction House ingest + live ticker server (FastAPI).

MIT License. Prices-only: the server never stores character, account or gold data.

Wiring (v1.1):
  * storage  -> server/storage.py (open_storage: SQLite default, PostgreSQL via DATABASE_URL)
  * auth     -> server/auth.py (INGEST_API_KEY / INGEST_API_KEYS, rate limiting)
  * feeds    -> server/feeds.start_background_feeds() (idle unless enabled by env)
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import time
from io import BytesIO
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:  # container layout: modules live next to app.py
    sys.path.insert(0, str(HERE))
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

try:
    from server import alerts as _alerts, auth as _auth, storage as _storage
    from server.feeds import start_background_feeds
    from server.feeds import blizzard_poller as _blizzard
    from server.feeds import public_bootstrap as _bootstrap
except ImportError:  # container layout (/app/app.py, /app/auth.py, /app/feeds/)
    import auth as _auth  # type: ignore
    import alerts as _alerts  # type: ignore
    import storage as _storage  # type: ignore
    try:
        from feeds import start_background_feeds  # type: ignore
        from feeds import blizzard_poller as _blizzard  # type: ignore
        from feeds import public_bootstrap as _bootstrap  # type: ignore
    except ImportError:
        start_background_feeds = None  # type: ignore
        _blizzard = None  # type: ignore
        _bootstrap = None  # type: ignore

AuthError = _auth.AuthError
RateLimitExceeded = _auth.RateLimitExceeded
client_ip = _auth.client_ip
IngestError = _storage.IngestError

VERSION = "1.2.0"
log = logging.getLogger("wow_forever_ah")

TICKER_INTERVAL_SEC = max(5, min(60, int(os.environ.get("TICKER_INTERVAL_SEC", "10"))))
SSE_MIN_INTERVAL_SEC = 5
SSE_MAX_INTERVAL_SEC = 86400  # 1 Day
SSE_HOURLY_THRESHOLD_SEC = 3600
SSE_KEEPALIVE_SEC = max(5, min(30, int(os.environ.get("SSE_KEEPALIVE_SEC", "25"))))
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]
MAX_INGEST_BYTES = int(os.environ.get("MAX_INGEST_BYTES", str(25 * 1024 * 1024)))
MAX_GZIP_BYTES = int(os.environ.get("MAX_GZIP_BYTES", str(8 * 1024 * 1024)))

SOURCES = {"forever_ah", "goonberg_share", "auctionator", "tsm", "blizzard_api", "public_bootstrap", "custom"}
_storage.SOURCES = set(SOURCES)

DOWNLOADS = {
    "ForeverAHScanner.zip": "application/zip",
    "forever-ah-companion.zip": "application/zip",
}


def _packages_dir() -> Path:
    env = os.environ.get("PACKAGES_DIR")
    candidates = [Path(env)] if env else []
    candidates += [Path("/app/packages"), HERE.parent / "packages", HERE / "packages"]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[-2] if len(candidates) >= 2 else candidates[-1]


PACKAGES_DIR = _packages_dir()
STATIC_DIR = HERE / "static"

store = _storage.open_storage()
authenticator = _auth.get_authenticator()
limiter = _auth.get_rate_limiter()
_NAME_RE = re.compile(r"^[A-Za-z0-9_\-:.]{1,64}$")


def _load_enrolled() -> None:
    try:
        rows = store.enrolled_keys()
    except Exception as exc:  # noqa: BLE001
        log.warning("enrolled keys not loaded: %s", exc)
        return
    for row in rows:
        authenticator.registry.enrolled[row["token_hash"]] = row["label"]


_load_enrolled()


def _feed_status() -> dict:
    out: dict[str, Any] = {}
    if _blizzard is not None:
        out["blizzard_baseline"] = dict(getattr(_blizzard, "status", {}) or {})
        out["blizzard_baseline"].setdefault("enabled", _blizzard.is_enabled())
    if _bootstrap is not None:
        out["public_bootstrap"] = dict(getattr(_bootstrap, "status", {}) or {})
        out["public_bootstrap"].setdefault("enabled", _bootstrap.is_enabled())
    return out


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks: list[asyncio.Task] = []
    if start_background_feeds is not None:
        try:
            tasks = list(start_background_feeds() or [])
        except Exception as e:  # noqa: BLE001
            log.warning("background feeds failed to start: %s", e)
    app.state.feed_tasks = tasks
    yield
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await t
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


app = FastAPI(title="WoW Forever AH Ticker", version=VERSION, lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(AuthError)
async def _auth_err(request: Request, exc: AuthError):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(RateLimitExceeded)
async def _rate_err(request: Request, exc: RateLimitExceeded):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


def _ip(request: Request) -> str:
    return client_ip(request.client.host if request.client else None, request.headers)


def guard_read(request: Request) -> None:
    limiter.check(limiter.identity(_ip(request)), "read")


def guard_write(request: Request, authorization: Optional[str], x_api_key: Optional[str]):
    res = authenticator.require(authorization, x_api_key)  # raises AuthError -> 401
    limiter.check(limiter.identity(_ip(request), res), "ingest")  # raises RateLimitExceeded -> 429
    return res


def decode_ingest_body(request: Request, raw: bytes) -> bytes:
    """Accept plain JSON or gzip. Decompressed size stays inside MAX_INGEST_BYTES."""
    enc = (request.headers.get("content-encoding") or "").strip().lower()
    if enc in ("", "identity"):
        if len(raw) > MAX_INGEST_BYTES:
            raise HTTPException(status_code=413, detail="payload too large")
        return raw
    if enc != "gzip":
        raise HTTPException(status_code=415, detail="unsupported content encoding")
    if len(raw) > MAX_GZIP_BYTES:
        raise HTTPException(status_code=413, detail="compressed payload too large")
    try:
        with gzip.GzipFile(fileobj=BytesIO(raw)) as gz:
            body = gz.read(MAX_INGEST_BYTES + 1)
    except (OSError, EOFError, gzip.BadGzipFile):
        raise HTTPException(status_code=400, detail="invalid gzip body")
    if len(body) > MAX_INGEST_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")
    return body


# ---------------------------------------------------------------- health / meta
@app.get("/health")
def health():
    st = store.stats()
    auth_status = authenticator.status()
    pkgs = {name: (PACKAGES_DIR / name).is_file() for name in DOWNLOADS}
    return {
        "ok": True, "version": VERSION, "time": int(time.time()), "ticker_interval_sec": TICKER_INTERVAL_SEC,
        **st,
        "ingest_auth": auth_status["ingest_auth"],
        "auth_mode": "protected" if auth_status["ingest_auth"] else "open",
        "auth": auth_status,
        "storage": st.get("storage", getattr(store, "backend_name", "sqlite")),
        "packages": pkgs, "packages_available": all(pkgs.values()),
        "sources": sorted(SOURCES),
        **_feed_status(),
    }


# ---------------------------------------------------------------- enroll
@app.post("/api/v1/enroll")
async def enroll(request: Request):
    """Issue a per-install upload key. The installer calls this so a player never types one."""
    limiter.check(limiter.identity(_ip(request)), "enroll")
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    name = str(payload.get("name") or "scanner").strip()[:64]
    if not _NAME_RE.match(name):
        name = "scanner"
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    await asyncio.to_thread(store.add_enrolled_key, digest, name)
    authenticator.registry.enrolled[digest] = name
    return {"ok": True, "token": token, "contributor": name}


# ---------------------------------------------------------------- ingest
@app.post("/api/v1/ingest")
async def ingest(request: Request, authorization: Optional[str] = Header(None), x_api_key: Optional[str] = Header(None)):
    guard_write(request, authorization, x_api_key)
    body = decode_ingest_body(request, await request.body())
    try:
        payload = json.loads(body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid JSON")
    snaps = payload if isinstance(payload, list) else [payload]
    if not snaps:
        raise HTTPException(status_code=422, detail="empty batch")
    for s in snaps:
        if isinstance(s, dict):
            src = str(s.get("source") or "custom")
            if src not in SOURCES:
                raise HTTPException(status_code=422, detail=f"unknown source {src!r}; allowed: {sorted(SOURCES)}")
    try:
        stats = await asyncio.to_thread(store.ingest_batch, payload)
    except IngestError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        _alerts.schedule_evaluation(store)  # Discord price alerts, evaluated in a background thread
    except Exception as e:  # noqa: BLE001
        log.warning("could not schedule alert evaluation: %s", e)
    return {"ok": True, **stats}


# ---------------------------------------------------------------- reads
@app.get("/api/v1/markets")
def markets(request: Request):
    guard_read(request)
    ms = store.get_markets()
    return {"markets": ms, "active_scanners": store.active_scanners()}


@app.get("/api/v1/ticker")
def get_ticker(request: Request, market: Optional[str] = None, watchlist: Optional[str] = None,
               limit: int = Query(50, ge=1, le=5000), watch: bool = False,
               q: Optional[str] = None, sort: str = "name"):
    guard_read(request)
    return store.get_ticker(market, watchlist, query=q, limit=limit, sort=sort, watch=watch)


@app.get("/api/v1/ticker/stream")
async def stream(request: Request, market: Optional[str] = None, watchlist: Optional[str] = None,
                 limit: int = Query(50, ge=1, le=5000), interval: Optional[int] = None,
                 watch: bool = False, q: Optional[str] = None, sort: str = "name"):
    guard_read(request)
    # Allowed range 5s .. 86400s (1 Day). Dashboard options: 5, 10, 15, 30, 60, 300, 900, 3600, 21600, 43200, 86400.
    iv = TICKER_INTERVAL_SEC if interval is None else max(SSE_MIN_INTERVAL_SEC, min(SSE_MAX_INTERVAL_SEC, interval))
    # Hourly and longer (long) mode: refresh strictly on the interval; new ingests do not trigger an early push.
    push_on_ingest = iv < SSE_HOURLY_THRESHOLD_SEC

    async def gen():
        last_seq = -1
        last_sent = 0.0
        last_write = 0.0
        yield f"retry: {min(iv, 30) * 1000}\n\n"
        while True:
            if await request.is_disconnected():
                break
            now = time.monotonic()
            seq = getattr(store, "ingest_seq", 0)
            due = now - last_sent >= iv
            if last_seq < 0 or due or (push_on_ingest and seq != last_seq):
                data = await asyncio.to_thread(store.get_ticker, market, watchlist, q, limit, sort, watch)
                last_seq = seq
                last_sent = now
                last_write = time.monotonic()
                yield f"event: ticker\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
            else:
                if not push_on_ingest:
                    last_seq = seq
                # Lightweight keepalive so proxies (Cloudflare Tunnel) don't close an idle stream.
                if now - last_write >= SSE_KEEPALIVE_SEC:
                    last_write = now
                    yield ": keepalive\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/v1/movers")
def movers(request: Request, market: Optional[str] = None,
           window_hours: float = Query(24, gt=0, le=24 * 365), limit: int = Query(10, ge=1, le=500)):
    guard_read(request)
    d = store.get_movers(market, window_hours=window_hours, limit=limit)
    spreads = d.get("spreads", d.get("arbitrage", []))
    d["spreads"] = spreads
    d["arbitrage"] = d.get("arbitrage", spreads)
    d.setdefault("drops", [])
    d.setdefault("spikes", [])
    return d


@app.get("/api/v1/items/{item_id}")
def item(item_id: str, request: Request, market: Optional[str] = None, hours: int = Query(168, ge=1, le=24 * 365)):
    guard_read(request)
    d = store.get_item_history(item_id, market, hours=hours)
    if not d["latest"] and not d["history"]:
        raise HTTPException(status_code=404, detail="item not found")
    return d


@app.get("/api/v1/watchlist")
def get_watchlist(request: Request, market: Optional[str] = None):
    guard_read(request)
    return store.get_watchlist(market)


@app.post("/api/v1/watchlist")
async def set_watchlist(request: Request, authorization: Optional[str] = Header(None),
                        x_api_key: Optional[str] = Header(None)):
    guard_write(request, authorization, x_api_key)
    try:
        body = json.loads(await request.body() or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    items = body.get("items")
    if not isinstance(items, list):
        raise HTTPException(status_code=422, detail="'items' must be a list of item ids or names")
    try:
        return store.set_watchlist(body.get("market"), items, replace=bool(body.get("replace", True)))
    except IngestError as e:
        raise HTTPException(status_code=422, detail=str(e))


# ---------------------------------------------------------------- contributors (leaderboard)
@app.get("/api/v1/contributors")
def contributors(request: Request, limit: int = Query(25, ge=1, le=500)):
    """Public, read-only leaderboard of scan contributors (anonymous contributor ids only)."""
    guard_read(request)
    return store.get_contributor_leaderboard(limit)


# ---------------------------------------------------------------- Discord price alerts
def _parse_alert_body(body: Any) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    url = body.get("webhook_url")
    try:
        _alerts.validate_webhook(url)  # SSRF guard: Discord HTTPS webhooks only
    except _alerts.AlertError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    raw_id = body.get("item_id", body.get("item"))
    item_name = body.get("item_name")
    if isinstance(item_name, str):
        item_name = item_name.strip()[:120] or None
    elif item_name is not None:
        raise HTTPException(status_code=422, detail="item_name must be a string")
    if raw_id is None or str(raw_id).strip() == "":
        if not item_name:
            raise HTTPException(status_code=422, detail="item_id (or item_name) is required")
        raw_id = "name:" + item_name.lower()
    item_id = str(raw_id).strip()[:120]
    if not re.fullmatch(r"[A-Za-z0-9_:.'\-]+", item_id) and not (item_id.startswith("name:") and len(item_id) > 5 and not any(ord(ch) < 32 for ch in item_id)):
        raise HTTPException(status_code=422, detail="item_id must be a numeric item id or item name")

    def num(v: Any) -> Optional[float]:
        if v is None or isinstance(v, bool):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    below = None
    if body.get("below_copper") is not None:
        below = num(body.get("below_copper"))
    elif body.get("below_gold") is not None:
        g = num(body.get("below_gold"))
        below = None if g is None else g * 10000
    elif any(body.get(k) is not None for k in ("gold", "silver", "copper")):
        g, sv, c = (num(body.get(k)) or 0 for k in ("gold", "silver", "copper"))
        below = g * 10000 + sv * 100 + c
    if below is None or below != below or below <= 0 or below > 10**12:
        raise HTTPException(status_code=422, detail="below_copper (or below_gold) must be a positive price")
    below = int(round(below))
    cooldown = body.get("cooldown_sec", _alerts.DEFAULT_COOLDOWN_SEC)
    cd = num(cooldown)
    if cd is None:
        raise HTTPException(status_code=422, detail="cooldown_sec must be a number")
    cooldown = max(_alerts.MIN_COOLDOWN_SEC, min(_alerts.MAX_COOLDOWN_SEC, int(cd)))
    market = body.get("market")
    if market is not None and not isinstance(market, str):
        raise HTTPException(status_code=422, detail="market must be a string")
    enabled = body.get("enabled", True)
    return {"market": market, "item_id": item_id, "item_name": item_name, "below_copper": below,
            "webhook_url": url, "cooldown_sec": cooldown, "enabled": bool(enabled)}


@app.get("/api/v1/alerts")
def list_alerts(request: Request, authorization: Optional[str] = Header(None),
                x_api_key: Optional[str] = Header(None)):
    guard_write(request, authorization, x_api_key)
    rules = store.list_alerts()
    return {"alerts": rules, "count": len(rules)}


@app.post("/api/v1/alerts", status_code=201)
async def create_alert(request: Request, authorization: Optional[str] = Header(None),
                       x_api_key: Optional[str] = Header(None)):
    guard_write(request, authorization, x_api_key)
    try:
        body = json.loads(await request.body() or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid JSON")
    rule = _parse_alert_body(body)
    if store.count_alerts() >= _alerts.MAX_ALERTS:
        raise HTTPException(status_code=422, detail=f"alert limit reached ({_alerts.MAX_ALERTS})")
    created = await asyncio.to_thread(store.create_alert, rule["market"], rule["item_id"], rule["item_name"],
                                      rule["below_copper"], rule["webhook_url"], rule["cooldown_sec"], rule["enabled"])
    try:
        _alerts.schedule_evaluation(store)  # fire right away if the item is already below the threshold
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "alert": created}


@app.delete("/api/v1/alerts/{alert_id}")
def delete_alert(alert_id: int, request: Request, authorization: Optional[str] = Header(None),
                 x_api_key: Optional[str] = Header(None)):
    guard_write(request, authorization, x_api_key)
    if not store.delete_alert(alert_id):
        raise HTTPException(status_code=404, detail="alert not found")
    return {"ok": True, "deleted": alert_id}


# ---------------------------------------------------------------- static + downloads
_STATIC_TYPES = {".js": "application/javascript", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml",
                 ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json", ".woff2": "font/woff2"}


@app.api_route("/static/{filename:path}", methods=["GET", "HEAD"])
def static_file(filename: str):
    base = STATIC_DIR.resolve()
    target = (base / filename).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(target, media_type=_STATIC_TYPES.get(target.suffix.lower()),
                        headers={"Cache-Control": "no-cache"})


def _download(name: str) -> FileResponse:
    path = _packages_dir() / name
    if name not in DOWNLOADS or not path.is_file():
        raise HTTPException(status_code=404, detail=f"{name} not available")
    return FileResponse(path, media_type=DOWNLOADS[name], filename=name, headers={"Cache-Control": "no-cache"})


@app.api_route("/download/ForeverAHScanner.zip", methods=["GET", "HEAD"])
def download_addon():
    return _download("ForeverAHScanner.zip")


@app.api_route("/download/forever-ah-companion.zip", methods=["GET", "HEAD"])
def download_companion():
    return _download("forever-ah-companion.zip")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico")
def favicon():
    ico = STATIC_DIR / "favicon.ico"
    if ico.is_file():
        return FileResponse(ico)
    return Response(status_code=204)
