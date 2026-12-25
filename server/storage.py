"""Storage layer for the WoW Forever AH server: SQLite (default, WAL) or PostgreSQL.

MIT License. Prices-only: never stores character, account or gold data.

The schema matches ``server/app.py`` (history, latest, names, contributors, snapshots,
watchlist, meta), so an existing ``ah.sqlite3`` keeps working.

Selection:
  DATABASE_URL=postgresql://user:pass@host:5432/db   -> PostgreSQL (needs ``psycopg[binary]``)
  DATABASE_URL=sqlite:////data/ah.sqlite3            -> SQLite at that path
  otherwise DB_PATH (default ./data/ah.sqlite3)      -> SQLite
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union
from urllib.parse import unquote, urlparse

try:  # optional driver
    import psycopg
    from psycopg.rows import dict_row
except Exception:  # noqa: BLE001
    psycopg = None
    dict_row = None

SOURCES = {"forever_ah", "goonberg_share", "auctionator", "tsm", "blizzard_api", "public_bootstrap", "custom"}
_ID_RE = re.compile(r"^\d{1,9}$")

DEFAULT_WATCH = {
    "2589": "Linen Cloth", "2592": "Wool Cloth", "4306": "Silk Cloth", "4338": "Mageweave Cloth",
    "14047": "Runecloth", "2770": "Copper Ore", "2771": "Tin Ore", "2772": "Iron Ore",
    "3858": "Mithril Ore", "10620": "Thorium Ore", "2840": "Copper Bar", "3576": "Tin Bar",
    "3575": "Iron Bar", "3860": "Mithril Bar", "12359": "Thorium Bar", "2447": "Peacebloom",
    "765": "Silverleaf", "2450": "Briarthorn", "2453": "Bruiseweed", "3820": "Stranglekelp",
    "3356": "Kingsblood", "3357": "Liferoot", "8838": "Sungrass", "13464": "Golden Sansam",
    "13463": "Dreamfoil", "13465": "Mountain Silversage", "13466": "Plaguebloom",
    "13468": "Black Lotus", "8831": "Purple Lotus", "4625": "Firebloom", "8846": "Gromsblood",
    "10940": "Strange Dust", "11083": "Soul Dust", "11137": "Vision Dust", "11176": "Dream Dust",
    "16204": "Illusion Dust", "10938": "Lesser Magic Essence", "10939": "Greater Magic Essence",
    "10998": "Lesser Astral Essence", "11082": "Greater Astral Essence", "11134": "Lesser Mystic Essence",
    "11135": "Greater Mystic Essence", "11174": "Lesser Nether Essence", "11175": "Greater Nether Essence",
    "16202": "Lesser Eternal Essence", "16203": "Greater Eternal Essence", "12808": "Essence of Undeath",
    "7080": "Essence of Water", "7078": "Essence of Fire", "7076": "Essence of Earth",
    "7068": "Elemental Fire", "7067": "Elemental Earth", "7070": "Elemental Water",
    "2318": "Light Leather", "2319": "Medium Leather", "4234": "Heavy Leather", "4304": "Thick Leather",
    "8170": "Rugged Leather", "15407": "Cured Rugged Hide", "17012": "Core Leather",
    "13446": "Major Healing Potion", "13444": "Major Mana Potion", "1710": "Greater Healing Potion",
    "3827": "Mana Potion", "13510": "Flask of the Titans", "13511": "Flask of Distilled Wisdom",
    "13512": "Flask of Supreme Power", "13506": "Flask of Petrification",
}


class IngestError(ValueError):
    pass


class StorageError(RuntimeError):
    pass


def norm_market(m: str) -> str:
    return re.sub(r"\s+", " ", str(m)).strip()[:80]


def as_int(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        i = int(round(float(v)))
    except (TypeError, ValueError):
        return None
    if i < 0 or i > 10**12:
        return None
    return i


def norm_ts(v: Any) -> Optional[int]:
    i = as_int(v)
    if not i:
        return None
    if i > 10**12:
        i //= 1000
    if i < 10**8 or i > time.time() + 86400 * 2:
        return None
    return i


def item_key_for(k: Any, name: Optional[str] = None) -> Optional[str]:
    s = str(k).strip()
    if _ID_RE.match(s):
        return s
    if s.startswith("name:"):
        return s[:120].lower()
    if name:
        return "name:" + name.strip().lower()[:110]
    return None


def display_name(item_key: str, *candidates: Optional[str]) -> Optional[str]:
    for c in candidates:
        if c:
            return c
    return item_key[5:].title() if item_key.startswith("name:") else None


def public_id(item_key: str) -> Optional[int]:
    return int(item_key) if _ID_RE.match(item_key) else None


def split_market(market: str) -> tuple[str, str]:
    """'US PvP - Horde' -> ('US PvP', 'Horde'). Markets without ' - ' get faction ''."""
    if " - " in market:
        base, faction = market.rsplit(" - ", 1)
        return base.strip(), faction.strip()
    return market, ""


def house_cut_percent(market: str) -> int:
    """Auction house cut. Neutral is 15%. Every faction house is 5%, on every ruleset."""
    return 15 if "neutral" in str(market).lower() else 5


def after_house_cut(copper: int, market: str) -> int:
    """Copper the seller keeps. The cut is taken as a whole number of copper."""
    copper = int(copper)
    return copper - (copper * house_cut_percent(market)) // 100


# ---------------------------------------------------------------- schema
_TABLES = [
    """CREATE TABLE IF NOT EXISTS history (
  market TEXT NOT NULL, item_key TEXT NOT NULL, t {INT} NOT NULL, mkt {INT}, min {INT}, qty {INT}, cnt {INT},
  source TEXT NOT NULL, PRIMARY KEY (market, item_key, t, source))""",
    "CREATE INDEX IF NOT EXISTS history_item ON history(item_key, t)",
    "CREATE INDEX IF NOT EXISTS history_market_t ON history(market, t)",
    """CREATE TABLE IF NOT EXISTS latest (
  market TEXT NOT NULL, item_key TEXT NOT NULL, name TEXT, min {INT}, mkt {INT}, qty {INT}, cnt {INT},
  seen {INT} NOT NULL, source TEXT NOT NULL, prev_mkt {INT}, updated {INT} NOT NULL,
  PRIMARY KEY (market, item_key))""",
    "CREATE TABLE IF NOT EXISTS names (item_key TEXT PRIMARY KEY, name TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS contributors (
  contributor TEXT NOT NULL, market TEXT NOT NULL, source TEXT, last_seen {INT} NOT NULL,
  uploads {INT} NOT NULL DEFAULT 0, PRIMARY KEY (contributor, market))""",
    "CREATE TABLE IF NOT EXISTS snapshots (snapshot_hash TEXT PRIMARY KEY, source TEXT, received {INT} NOT NULL)",
    """CREATE TABLE IF NOT EXISTS watchlist (
  market TEXT NOT NULL, item_key TEXT NOT NULL, name TEXT, PRIMARY KEY (market, item_key))""",
    "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)",
    """CREATE TABLE IF NOT EXISTS enrolled_keys (
  token_hash TEXT PRIMARY KEY, label TEXT NOT NULL, created {INT} NOT NULL)""",
    # per-contributor scan totals (leaderboard), maintained on every successful ingest
    """CREATE TABLE IF NOT EXISTS contributor_stats (
  contributor TEXT PRIMARY KEY, scans_count {INT} NOT NULL DEFAULT 0, items_submitted {INT} NOT NULL DEFAULT 0,
  first_seen {INT} NOT NULL, last_seen {INT} NOT NULL, sources TEXT)""",
    "CREATE INDEX IF NOT EXISTS contributor_stats_rank ON contributor_stats(scans_count, items_submitted)",
    # Discord webhook price alert rules (webhook_url is secret: never returned unmasked)
    """CREATE TABLE IF NOT EXISTS alerts (
  id {PK}, market TEXT, item_id TEXT NOT NULL, item_name TEXT, below_copper {INT} NOT NULL,
  webhook_url TEXT NOT NULL, cooldown_sec {INT} NOT NULL DEFAULT 900, last_triggered {INT},
  enabled {INT} NOT NULL DEFAULT 1, created_at {INT} NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS alerts_item ON alerts(item_id)",
]


class _Backend(ABC):
    dialect = ""
    int_type = "INTEGER"

    @abstractmethod
    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any: ...
    @abstractmethod
    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> int: ...
    @abstractmethod
    def close(self) -> None: ...

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Sequence[Any] = ()) -> Optional[dict]:
        r = self.execute(sql, params).fetchone()
        return dict(r) if r is not None else None

    def insert_ignore(self, table: str, cols: Sequence[str], conflict: str) -> str:
        ph = ",".join("?" * len(cols))
        head = "INSERT OR IGNORE" if self.dialect == "sqlite" else "INSERT"
        tail = "" if self.dialect == "sqlite" else f" ON CONFLICT ({conflict}) DO NOTHING"
        return f"{head} INTO {table}({','.join(cols)}) VALUES ({ph}){tail}"

    def upsert(self, table: str, cols: Sequence[str], conflict: Sequence[str], updates: Sequence[str]) -> str:
        ph = ",".join("?" * len(cols))
        sets = ",".join(f"{c}=excluded.{c}" for c in updates)
        return (f"INSERT INTO {table}({','.join(cols)}) VALUES ({ph}) "
                f"ON CONFLICT ({','.join(conflict)}) DO UPDATE SET {sets}")


class _SQLiteBackend(_Backend):
    dialect = "sqlite"

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.wlock = threading.RLock()  # serialises explicit transactions on the shared connection
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")

    def execute(self, sql, params=()):
        with self.wlock:
            return self.conn.execute(sql, tuple(params))

    def executemany(self, sql, rows):
        self.wlock.acquire()
        try:
            return self._executemany(sql, rows)
        finally:
            self.wlock.release()

    def _executemany(self, sql, rows):
        before = self.conn.total_changes
        self.conn.executemany(sql, [tuple(r) for r in rows])
        return self.conn.total_changes - before

    def close(self):
        self.conn.close()


class _PostgresBackend(_Backend):
    dialect = "postgres"
    int_type = "BIGINT"
    wlock = threading.RLock()

    def __init__(self, url: str):
        if psycopg is None:
            raise StorageError("DATABASE_URL points to PostgreSQL but psycopg is not installed "
                               "(pip install 'psycopg[binary]')")
        self.url = url
        self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)

    @staticmethod
    def q(sql: str) -> str:
        return sql.replace("%", "%%").replace("?", "%s")

    def _ensure(self):
        if self.conn.closed or self.conn.broken:
            self.conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row)

    def execute(self, sql, params=()):
        self._ensure()
        cur = self.conn.cursor()
        cur.execute(self.q(sql), tuple(params))
        return cur

    def executemany(self, sql, rows):
        self._ensure()
        cur = self.conn.cursor()
        n = 0
        for r in rows:
            cur.execute(self.q(sql), tuple(r))
            n += max(cur.rowcount, 0)
        return n

    def close(self):
        self.conn.close()


# ---------------------------------------------------------------- repository
class AHStorage(ABC):
    """Repository interface implemented by SqliteStorage and PostgresStorage."""

    backend_name = "abstract"

    @abstractmethod
    def ingest_batch(self, payload: Union[dict, list], now: Optional[int] = None,
                     contributor: Optional[str] = None) -> dict: ...
    @abstractmethod
    def get_markets(self) -> list[dict]: ...
    @abstractmethod
    def get_ticker(self, market: Optional[str] = None, watchlist: Union[str, list, None] = None,
                   query: Optional[str] = None, limit: int = 50, sort: str = "name",
                   watch: bool = False) -> dict: ...
    @abstractmethod
    def get_movers(self, market: Optional[str] = None, window_hours: float = 24, limit: int = 20) -> dict: ...
    @abstractmethod
    def get_item_history(self, item_id: str, market: Optional[str] = None, limit: int = 500,
                         hours: Optional[float] = None) -> dict: ...
    @abstractmethod
    def get_watchlist(self, market: Optional[str] = None) -> dict: ...
    @abstractmethod
    def set_watchlist(self, market: Optional[str], items: list, replace: bool = True) -> dict: ...
    @abstractmethod
    def close(self) -> None: ...


class SQLStorage(AHStorage):
    def __init__(self, backend: _Backend, *, active_window_sec: Optional[int] = None,
                 history_keep_days: Optional[int] = None, ticker_interval_sec: Optional[int] = None):
        self.b = backend
        self.backend_name = backend.dialect
        self.lock = threading.RLock()
        self.active_window_sec = active_window_sec or int(os.environ.get("ACTIVE_WINDOW_SEC", "1800"))
        self.history_keep_days = history_keep_days or int(os.environ.get("HISTORY_KEEP_DAYS", "90"))
        self.ticker_interval_sec = ticker_interval_sec or max(5, min(60, int(os.environ.get("TICKER_INTERVAL_SEC", "10"))))
        self.ingest_seq = 0
        self.init_schema()

    # ---- setup
    def init_schema(self) -> None:
        with self.lock:
            pk = "INTEGER PRIMARY KEY AUTOINCREMENT" if self.b.dialect == "sqlite" else "BIGSERIAL PRIMARY KEY"
            for stmt in _TABLES:
                self.b.execute(stmt.replace("{INT}", self.b.int_type).replace("{PK}", pk))
            self._backfill_contributor_stats()
            sql = self.b.insert_ignore("names", ["item_key", "name"], "item_key")
            for k, v in DEFAULT_WATCH.items():
                self.b.execute(sql, (k, v))

    def close(self) -> None:
        with self.lock:
            self.b.close()

    def add_enrolled_key(self, token_hash: str, label: str, now: Optional[int] = None) -> None:
        now = int(now if now is not None else time.time())
        with self.lock:
            self.b.execute(
                "INSERT INTO enrolled_keys(token_hash, label, created) VALUES (?,?,?) "
                "ON CONFLICT(token_hash) DO NOTHING",
                (token_hash, label[:64], now),
            )

    def enrolled_keys(self) -> list[dict]:
        with self.lock:
            return self.b.all("SELECT token_hash, label, created FROM enrolled_keys")

    # ---- ingest
    def ingest_batch(self, payload: Union[dict, list], now: Optional[int] = None,
                     contributor: Optional[str] = None) -> dict:
        """Store one normalized snapshot or a list of snapshots.

        Deduplication: a repeated ``snapshot_hash`` is flagged (``duplicate_snapshot``) and, as in
        app.py, still refreshes contributor heartbeats; history rows are de-duplicated on
        (market, item_key, t, source). ``contributor`` overrides the payload's contributor (e.g. the
        authenticated key label). A list returns aggregate stats plus per-snapshot ``results``.
        """
        now = int(now or time.time())
        snaps = payload if isinstance(payload, list) else [payload]
        if not snaps:
            raise IngestError("empty batch")
        for s in snaps:
            self._validate(s)
        total = {"markets": 0, "items": 0, "history_rows": 0, "updated_latest": 0,
                 "duplicate_snapshots": 0, "snapshots": len(snaps)}
        results: list[dict] = []
        contributors: set[str] = set()
        with self.lock:
            self.b.execute("BEGIN")
            try:
                for s in snaps:
                    st, who = self._ingest_one(s, now, contributor)
                    results.append(st)
                    contributors.add(who)
                    for k in ("markets", "items", "history_rows", "updated_latest"):
                        total[k] += st[k]
                    total["duplicate_snapshots"] += int(st["duplicate_snapshot"])
                self.b.execute("DELETE FROM history WHERE t < ?", (now - self.history_keep_days * 86400,))
                self.b.execute("DELETE FROM snapshots WHERE received < ?", (now - 7 * 86400,))
                self.b.execute("COMMIT")
            except Exception:
                self.b.execute("ROLLBACK")
                raise
        self.ingest_seq += 1
        if len(snaps) == 1:
            return {**results[0], "snapshots": 1, "contributors": sorted(contributors)}
        total["duplicate_snapshot"] = total["duplicate_snapshots"] == len(snaps)
        total["contributors"] = sorted(contributors)
        total["results"] = results
        return total

    @staticmethod
    def _validate(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise IngestError("body must be a JSON object or a list of objects")
        source = str(payload.get("source") or "custom")
        if source not in SOURCES:
            raise IngestError(f"unknown source {source!r}; allowed: {sorted(SOURCES)}")
        markets = payload.get("markets")
        if not isinstance(markets, dict) or not markets:
            raise IngestError("'markets' must be a non-empty object")
        SQLStorage._chunk_spec(payload)

    @staticmethod
    def _chunk_spec(payload: dict) -> Optional[tuple[int, int]]:
        """Optional split of one scan. ``None`` means a single upload."""
        chunk = payload.get("chunk")
        if chunk is None:
            return None
        if not isinstance(chunk, dict):
            raise IngestError("invalid chunk")
        index, count = chunk.get("index"), chunk.get("count")
        if type(index) is not int or type(count) is not int:
            raise IngestError("invalid chunk")
        if count < 1 or count > 5000 or index < 0 or index >= count:
            raise IngestError("invalid chunk")
        of = chunk.get("of")
        if of is not None and (not isinstance(of, str) or not of or len(of) > 128):
            raise IngestError("invalid chunk")
        return index, count

    def _ingest_one(self, payload: dict, now: int, contributor_override: Optional[str]) -> tuple[dict, str]:
        b = self.b
        source = str(payload.get("source") or "custom")
        contributor = str(contributor_override or payload.get("contributor") or "anonymous")[:64]
        if not re.match(r"^[A-Za-z0-9_\-:.]{1,64}$", contributor):
            contributor = "anonymous"
        snap_hash = payload.get("snapshot_hash")
        stats = {"markets": 0, "items": 0, "history_rows": 0, "updated_latest": 0, "duplicate_snapshot": False}
        if isinstance(snap_hash, str) and snap_hash:
            if b.one("SELECT 1 AS x FROM snapshots WHERE snapshot_hash=?", (snap_hash[:128],)):
                stats["duplicate_snapshot"] = True
        name_index = {r["name"].lower(): r["item_key"] for r in b.all("SELECT item_key, name FROM names")}
        hist_sql = b.insert_ignore("history", ["market", "item_key", "t", "mkt", "min", "qty", "cnt", "source"],
                                   "market, item_key, t, source")

        for market_raw, m in payload["markets"].items():
            market = norm_market(market_raw)
            if not market or not isinstance(m, dict):
                continue
            stats["markets"] += 1
            entries: list[tuple[str, dict]] = []
            items = m.get("items") or {}
            if isinstance(items, dict):
                for k, it in items.items():
                    key = item_key_for(k)
                    if key and isinstance(it, dict):
                        entries.append((key, it))
            names = m.get("names") or {}
            if isinstance(names, dict):
                for nm, it in names.items():
                    if not isinstance(it, dict):
                        continue
                    key = name_index.get(str(nm).strip().lower()) or ("name:" + str(nm).strip().lower()[:110])
                    entries.append((key, it))
            existing_latest = {
                r["item_key"]: r
                for r in b.all(
                    "SELECT item_key, seen, mkt, prev_mkt FROM latest WHERE market=?",
                    (market,),
                )
            }
            for key, it in entries:
                seen = norm_ts(it.get("seen"))
                hist_in = it.get("h") or it.get("history") or []
                hist: list[tuple] = []
                if isinstance(hist_in, list):
                    for row in hist_in[-500:]:
                        if not isinstance(row, (list, tuple)) or len(row) < 2:
                            continue
                        t = norm_ts(row[0])
                        if t is None:
                            continue
                        vals = [as_int(x) for x in list(row[1:5])] + [None] * 4
                        mkt, mn, qty, cnt = vals[0], vals[1], vals[2], vals[3]
                        if mkt is None and mn is None:
                            continue
                        hist.append((market, key, t, mkt, mn, qty, cnt, source))
                if hist:
                    stats["history_rows"] += b.executemany(hist_sql, hist)
                mkt = as_int(it.get("mkt"))
                mn = as_int(it.get("min"))
                if mkt is None:
                    mkt = mn
                if mn is None:
                    mn = mkt
                if mkt is None and hist:
                    last = max(hist, key=lambda r: r[2])
                    mkt = last[3] if last[3] is not None else last[4]
                    mn = last[4] if last[4] is not None else mkt
                if mkt is None:
                    continue
                if seen is None:
                    seen = max((r[2] for r in hist), default=None) or norm_ts(payload.get("built")) or now
                if not hist:
                    b.execute(hist_sql, (market, key, seen, mkt, mn, as_int(it.get("qty")), as_int(it.get("cnt")), source))
                name = it.get("name") if isinstance(it.get("name"), str) else None
                if name and not key.startswith("name:"):
                    b.execute(b.upsert("names", ["item_key", "name"], ["item_key"], ["name"]), (key, name[:120]))
                    name_index[name.lower()] = key
                stats["items"] += 1
                cur = existing_latest.get(key)
                if cur is None or seen >= cur["seen"]:
                    prev_mkt = None
                    if cur is not None:
                        prev_mkt = cur["mkt"] if seen > cur["seen"] else None
                    if prev_mkt is None:
                        older = [r for r in hist if r[2] < seen and r[3] is not None]
                        if older:
                            prev_mkt = max(older, key=lambda r: r[2])[3]
                        elif cur is None:
                            prev_mkt = None
                        else:
                            p = b.one("SELECT mkt FROM history WHERE market=? AND item_key=? AND t < ? AND mkt IS NOT NULL "
                                      "ORDER BY t DESC LIMIT 1", (market, key, seen))
                            prev_mkt = p["mkt"] if p else (cur["mkt"] if cur["seen"] != seen else None)
                            if prev_mkt is None:
                                prev_mkt = cur["prev_mkt"]
                    b.execute(b.upsert("latest",
                                       ["market", "item_key", "name", "min", "mkt", "qty", "cnt", "seen", "source",
                                        "prev_mkt", "updated"],
                                       ["market", "item_key"],
                                       ["name", "min", "mkt", "qty", "cnt", "seen", "source", "prev_mkt", "updated"]),
                              (market, key, name, mn, mkt, as_int(it.get("qty")), as_int(it.get("cnt")), seen,
                               source, prev_mkt, now))
                    existing_latest[key] = {"item_key": key, "seen": seen, "mkt": mkt, "prev_mkt": prev_mkt}
                    stats["updated_latest"] += 1
            # contributor heartbeat (tracked even for duplicate snapshots)
            b.execute(
                "INSERT INTO contributors(contributor, market, source, last_seen, uploads) VALUES (?,?,?,?,1) "
                "ON CONFLICT(contributor, market) DO UPDATE SET last_seen=excluded.last_seen, "
                "source=excluded.source, uploads=contributors.uploads+1",
                (contributor, market, source, now))
        # One logical scan may arrive as several chunks. Every chunk adds its items.
        # Only the last chunk counts as a scan, so a split upload is still one scan.
        spec = self._chunk_spec(payload)
        scans = max(1, stats["markets"])
        if spec is not None and spec[1] > 1 and spec[0] != spec[1] - 1:
            scans = 0
        self._record_contributor(contributor, scans, stats["items"], source, now)
        if isinstance(snap_hash, str) and snap_hash:
            b.execute(b.insert_ignore("snapshots", ["snapshot_hash", "source", "received"], "snapshot_hash"),
                      (snap_hash[:128], source, now))
        return stats, contributor

    # ---- reads
    def active_scanners(self, market: Optional[str] = None, now: Optional[int] = None) -> int:
        now = now or int(time.time())
        if market:
            r = self.b.one("SELECT COUNT(DISTINCT contributor) AS n FROM contributors WHERE market=? AND last_seen>=?",
                           (market, now - self.active_window_sec))
        else:
            r = self.b.one("SELECT COUNT(DISTINCT contributor) AS n FROM contributors WHERE last_seen>=?",
                           (now - self.active_window_sec,))
        return int(r["n"] or 0)

    def get_contributors(self, market: Optional[str] = None) -> list[dict]:
        """Heartbeat view: last upload time and upload count per contributor/market."""
        if market:
            rows = self.b.all("SELECT * FROM contributors WHERE market=? ORDER BY last_seen DESC", (market,))
        else:
            rows = self.b.all("SELECT * FROM contributors ORDER BY last_seen DESC")
        now = int(time.time())
        for r in rows:
            r["age_sec"] = max(0, now - r["last_seen"])
            r["active"] = r["age_sec"] <= self.active_window_sec
        return rows

    def get_markets(self) -> list[dict]:
        now = int(time.time())
        out = []
        with self.lock:
            rows = self.b.all("SELECT market, COUNT(*) AS items, MAX(seen) AS last_seen FROM latest "
                              "GROUP BY market ORDER BY market")
            for r in rows:
                srcs = [x["source"] for x in self.b.all(
                    "SELECT DISTINCT source FROM latest WHERE market=? ORDER BY source", (r["market"],))]
                out.append({"market": r["market"], "items": r["items"], "last_seen": r["last_seen"],
                            "age_sec": max(0, now - r["last_seen"]) if r["last_seen"] else None,
                            "sources": srcs, "active_scanners": self.active_scanners(r["market"], now)})
        return out

    def pick_market(self, market: Optional[str]) -> Optional[str]:
        ms = self.get_markets()
        if not ms:
            return market
        if market:
            for m in ms:
                if m["market"].lower() == norm_market(market).lower():
                    return m["market"]
            return norm_market(market)
        return max(ms, key=lambda m: (m["last_seen"] or 0))["market"]

    def _name_index(self) -> dict[str, str]:
        return {r["name"].lower(): r["item_key"] for r in self.b.all("SELECT item_key, name FROM names")}

    def _resolve_tokens(self, tokens: Iterable[Any], name_index: dict[str, str]) -> list[str]:
        keys = []
        for tok in tokens:
            if isinstance(tok, dict):
                tok = tok.get("item_id") or tok.get("item_key") or tok.get("name") or ""
            tok = str(tok).strip()
            if not tok:
                continue
            keys.append(tok if _ID_RE.match(tok) else
                        (tok.lower() if tok.startswith("name:") else name_index.get(tok.lower(), "name:" + tok.lower())))
        return keys

    def get_ticker(self, market: Optional[str] = None, watchlist: Union[str, list, None] = None,
                   query: Optional[str] = None, limit: int = 50, sort: str = "name",
                   watch: bool = False) -> dict:
        now = int(time.time())
        limit = max(1, min(int(limit or 50), 5000))
        with self.lock:
            mk = self.pick_market(market)
            keys: Optional[list[str]] = None
            if watchlist:
                toks = watchlist.split(",") if isinstance(watchlist, str) else list(watchlist)
                keys = self._resolve_tokens(toks, self._name_index())
            elif watch:
                keys = [w["item_key"] for w in self._watchlist_items(mk)[0]]
            base = {"market": mk, "generated": now, "interval": self.ticker_interval_sec}
            scanners = self.active_scanners(mk, now)
            if keys is not None and not keys:
                return {**base, "count": 0, "items": [], "active_scanners": 0, "latest_scan_age_sec": None}
            sql = ("SELECT l.*, n.name AS known_name FROM latest l LEFT JOIN names n ON n.item_key = l.item_key "
                   "WHERE l.market=? AND l.mkt IS NOT NULL")
            params: list[Any] = [mk]
            if keys is not None:
                sql += f" AND l.item_key IN ({','.join('?' * len(keys))})"
                params += keys
            if query:
                sql += " AND (LOWER(COALESCE(l.name, n.name, '')) LIKE ? OR l.item_key = ?)"
                params += [f"%{str(query).lower()}%", str(query)]
            rows = self.b.all(sql, params)
        items = []
        for r in rows:
            prev = r["prev_mkt"]
            delta = round((r["mkt"] - prev) / prev * 100.0, 2) if prev and r["mkt"] is not None and prev > 0 else None
            items.append({
                "item_id": public_id(r["item_key"]), "item_key": r["item_key"],
                "name": display_name(r["item_key"], r["name"], r["known_name"]),
                "min": r["min"], "mkt": r["mkt"], "qty": r["qty"], "cnt": r["cnt"],
                "prev_mkt": prev, "delta_pct": delta,
                "seen": r["seen"], "age_sec": max(0, now - r["seen"]), "source": r["source"],
            })
        if sort == "delta":
            items.sort(key=lambda x: abs(x["delta_pct"] or 0), reverse=True)
        elif sort == "age":
            items.sort(key=lambda x: x["age_sec"])
        elif sort == "price":
            items.sort(key=lambda x: x["mkt"] or 0, reverse=True)
        else:
            items.sort(key=lambda x: (x["name"] or x["item_key"]).lower())
        total = len(items)
        items = items[:limit]
        newest = max((i["seen"] for i in items), default=None)
        return {**base, "count": total, "latest_scan_age_sec": (now - newest) if newest else None,
                "active_scanners": scanners, "items": items}

    def get_movers(self, market: Optional[str] = None, window_hours: float = 24, limit: int = 20) -> dict:
        """Biggest % drops/spikes over the window, plus faction vs Neutral AH arbitrage spreads.

        Change = latest mkt vs the most recent history price at or before (now - window); if no older
        point exists, the earliest point inside the window is the baseline.
        Arbitrage compares each faction market (Horde/Alliance) with the 'Neutral AH' of the same
        region+ruleset prefix (e.g. 'US PvP'). If ``market`` is given, movers are limited to it and
        arbitrage to its region+ruleset group.
        """
        now = int(time.time())
        window_hours = max(0.01, float(window_hours or 24))
        limit = max(1, min(int(limit or 20), 500))
        start = now - int(window_hours * 3600)
        with self.lock:
            mk = self.pick_market(market) if market else None
            markets = [m["market"] for m in self.get_markets()]
            scope = [mk] if mk else markets
            names = {r["item_key"]: r["name"] for r in self.b.all("SELECT item_key, name FROM names")}
            movers = []
            for m in scope:
                rows = self.b.all(
                    "SELECT l.market, l.item_key, l.name, l.mkt, l.seen, n.name AS known_name FROM latest l "
                    "LEFT JOIN names n ON n.item_key=l.item_key WHERE l.market=?", (m,))
                for r in rows:
                    if not r["mkt"]:
                        continue
                    base = self.b.one("SELECT t, mkt FROM history WHERE market=? AND item_key=? AND t<=? "
                                      "AND mkt IS NOT NULL ORDER BY t DESC LIMIT 1", (r["market"], r["item_key"], start))
                    if base is None:
                        base = self.b.one("SELECT t, mkt FROM history WHERE market=? AND item_key=? AND t>? "
                                          "AND mkt IS NOT NULL ORDER BY t ASC LIMIT 1", (r["market"], r["item_key"], start))
                    if base is None or not base["mkt"] or base["t"] >= r["seen"]:
                        continue
                    pct = round((r["mkt"] - base["mkt"]) / base["mkt"] * 100.0, 2)
                    if pct == 0:
                        continue
                    movers.append({"market": r["market"], "item_id": public_id(r["item_key"]), "item_key": r["item_key"],
                                   "name": display_name(r["item_key"], r["name"], r["known_name"]),
                                   "from_mkt": base["mkt"], "from_t": base["t"], "mkt": r["mkt"], "seen": r["seen"],
                                   "change_pct": pct, "change_copper": r["mkt"] - base["mkt"]})
            arb_markets = markets
            if mk:
                prefix = split_market(mk)[0].lower()
                arb_markets = [m for m in markets if split_market(m)[0].lower() == prefix]
            by_market = {m: {r["item_key"]: r for r in self.b.all(
                "SELECT item_key, name, mkt, min, seen FROM latest WHERE market=?", (m,))} for m in arb_markets}
        drops = sorted([x for x in movers if x["change_pct"] < 0], key=lambda x: x["change_pct"])[:limit]
        spikes = sorted([x for x in movers if x["change_pct"] > 0], key=lambda x: -x["change_pct"])[:limit]

        groups: dict[str, dict[str, str]] = {}
        for m in arb_markets:
            base_name, faction = split_market(m)
            groups.setdefault(base_name, {})[faction.lower()] = m
        spreads = []
        for base_name, fac in groups.items():
            neutral = next((full for f, full in fac.items() if f.startswith("neutral")), None)
            if not neutral:
                continue
            for f, full in fac.items():
                if full == neutral:
                    continue
                for key, fr in by_market.get(full, {}).items():
                    nr = by_market.get(neutral, {}).get(key)
                    if not nr or not fr["mkt"] or not nr["mkt"]:
                        continue
                    faction_net = after_house_cut(fr["mkt"], full)
                    neutral_net = after_house_cut(nr["mkt"], neutral)
                    if faction_net == neutral_net:
                        continue
                    cheaper, dearer = (full, neutral) if faction_net < neutral_net else (neutral, full)
                    low, high = min(faction_net, neutral_net), max(faction_net, neutral_net)
                    spreads.append({
                        "group": base_name, "item_id": public_id(key), "item_key": key,
                        "name": display_name(key, fr["name"] or nr["name"], names.get(key)),
                        "faction_market": full, "faction_mkt": fr["mkt"], "faction_net": faction_net,
                        "neutral_market": neutral, "neutral_mkt": nr["mkt"], "neutral_net": neutral_net,
                        "spread_copper": high - low, "spread_pct": round((high - low) / low * 100.0, 2),
                        "buy_on": cheaper, "sell_on": dearer,
                    })
        spreads.sort(key=lambda x: -x["spread_pct"])
        return {"market": mk, "window_hours": window_hours, "generated": now,
                "drops": drops, "spikes": spikes, "arbitrage": spreads[:limit]}

    def get_item_history(self, item_id: str, market: Optional[str] = None, limit: int = 500,
                         hours: Optional[float] = None) -> dict:
        """History points (oldest->newest, last ``limit`` per market) and latest rows for one item."""
        item_id = str(item_id).strip()
        key = item_id if (_ID_RE.match(item_id) or item_id.startswith("name:")) else "name:" + item_id.lower()
        limit = max(1, min(int(limit or 500), 20000))
        now = int(time.time())
        with self.lock:
            mk = self.pick_market(market) if market else None
            sql = "SELECT market, t, mkt, min, qty, cnt, source FROM history WHERE item_key=?"
            params: list[Any] = [key]
            if mk:
                sql += " AND market=?"
                params.append(mk)
            if hours:
                sql += " AND t>=?"
                params.append(now - int(float(hours) * 3600))
            sql += " ORDER BY t"
            hist: dict[str, list] = {}
            for r in self.b.all(sql, params):
                hist.setdefault(r["market"], []).append({"t": r["t"], "mkt": r["mkt"], "min": r["min"], "qty": r["qty"],
                                                         "cnt": r["cnt"], "source": r["source"]})
            hist = {m: pts[-limit:] for m, pts in hist.items()}
            q2 = ("SELECT l.*, n.name AS known_name FROM latest l LEFT JOIN names n ON n.item_key=l.item_key "
                  "WHERE l.item_key=?")
            p2: list[Any] = [key]
            if mk:
                q2 += " AND l.market=?"
                p2.append(mk)
            latest, name = [], None
            for r in self.b.all(q2, p2):
                name = name or r["name"] or r["known_name"]
                prev = r["prev_mkt"]
                latest.append({"market": r["market"], "min": r["min"], "mkt": r["mkt"], "qty": r["qty"], "cnt": r["cnt"],
                               "seen": r["seen"], "age_sec": max(0, now - r["seen"]), "source": r["source"],
                               "delta_pct": round((r["mkt"] - prev) / prev * 100, 2) if prev else None})
            if not name:
                n = self.b.one("SELECT name FROM names WHERE item_key=?", (key,))
                name = n["name"] if n else None
        return {"item_key": key, "item_id": public_id(key), "name": display_name(key, name),
                "latest": latest, "history": hist}

    # ---- watchlist
    def _watchlist_items(self, market: Optional[str]) -> tuple[list[dict], bool]:
        rows = self.b.all("SELECT item_key, name FROM watchlist WHERE market=? ORDER BY item_key", (market or "*",))
        if rows:
            return [{"item_key": r["item_key"], "name": r["name"]} for r in rows], True
        return [{"item_key": k, "name": v} for k, v in DEFAULT_WATCH.items()], False

    def get_watchlist(self, market: Optional[str] = None) -> dict:
        with self.lock:
            mk = self.pick_market(market)
            items, custom = self._watchlist_items(mk)
        return {"market": mk, "custom": custom, "items": items}

    def set_watchlist(self, market: Optional[str], items: list, replace: bool = True) -> dict:
        if not isinstance(items, list):
            raise IngestError("'items' must be a list of item ids or names")
        with self.lock:
            mk = norm_market(market) if market else (self.pick_market(None) or "*")
            name_index = self._name_index()
            names = {r["item_key"]: r["name"] for r in self.b.all("SELECT item_key, name FROM names")}
            self.b.execute("BEGIN")
            try:
                if replace:
                    self.b.execute("DELETE FROM watchlist WHERE market=?", (mk,))
                for it in items:
                    if isinstance(it, dict):
                        key = str(it.get("item_id") or it.get("item_key") or "")
                        nm = it.get("name")
                    else:
                        key, nm = str(it).strip(), None
                    if not _ID_RE.match(key):
                        nm = nm or key
                        key = (key.lower() if key.startswith("name:")
                               else name_index.get(key.lower(), "name:" + key.lower())) if key else ""
                    if not key or key == "name:":
                        continue
                    nm = nm or names.get(key)
                    self.b.execute(self.b.upsert("watchlist", ["market", "item_key", "name"], ["market", "item_key"],
                                                 ["name"]), (mk, key, nm))
                self.b.execute("COMMIT")
            except Exception:
                self.b.execute("ROLLBACK")
                raise
            wl, custom = self._watchlist_items(mk)
        return {"market": mk, "custom": custom, "items": wl}

    # ---- contributor leaderboard
    def _record_contributor(self, contributor: str, scans: int, items: int, source: str, now: int) -> None:
        b = self.b
        row = b.one("SELECT sources FROM contributor_stats WHERE contributor=?", (contributor,))
        srcs = set()
        if row and row["sources"]:
            srcs = {x for x in str(row["sources"]).split(",") if x}
        if source:
            srcs.add(str(source)[:32])
        src_s = ",".join(sorted(srcs))[:500]
        if row is None:
            b.execute("INSERT INTO contributor_stats(contributor, scans_count, items_submitted, first_seen, last_seen, sources) "
                      "VALUES (?,?,?,?,?,?) ON CONFLICT(contributor) DO NOTHING",
                      (contributor, scans, items, now, now, src_s))
            return
        b.execute("UPDATE contributor_stats SET scans_count=scans_count+?, items_submitted=items_submitted+?, "
                  "last_seen=CASE WHEN last_seen < ? THEN ? ELSE last_seen END, sources=? WHERE contributor=?",
                  (scans, items, now, now, src_s, contributor))

    def _backfill_contributor_stats(self) -> None:
        """Seed leaderboard totals from the existing per-market heartbeat table (older databases)."""
        if self.b.one("SELECT 1 AS x FROM contributor_stats LIMIT 1"):
            return
        rows = self.b.all("SELECT contributor, SUM(uploads) AS scans, MIN(last_seen) AS first_seen, "
                          "MAX(last_seen) AS last_seen FROM contributors GROUP BY contributor")
        for r in rows:
            srcs = sorted({x["source"] for x in self.b.all(
                "SELECT DISTINCT source FROM contributors WHERE contributor=?", (r["contributor"],)) if x["source"]})
            self.b.execute(self.b.insert_ignore(
                "contributor_stats", ["contributor", "scans_count", "items_submitted", "first_seen", "last_seen", "sources"],
                "contributor"), (r["contributor"], int(r["scans"] or 0), 0, r["first_seen"], r["last_seen"], ",".join(srcs)))

    def get_contributor_leaderboard(self, limit: int = 25) -> dict:
        limit = max(1, min(int(limit or 25), 500))
        now = int(time.time())
        with self.lock:
            total = self.b.one("SELECT COUNT(*) AS n, COALESCE(SUM(scans_count),0) AS scans, "
                               "COALESCE(SUM(items_submitted),0) AS items FROM contributor_stats")
            rows = self.b.all("SELECT contributor, scans_count, items_submitted, first_seen, last_seen, sources "
                              "FROM contributor_stats ORDER BY scans_count DESC, items_submitted DESC, "
                              "last_seen DESC, contributor ASC LIMIT ?", (limit,))
            active = self.active_scanners(None, now)
        out = []
        for i, r in enumerate(rows, 1):
            age = max(0, now - int(r["last_seen"]))
            out.append({"rank": i, "contributor": r["contributor"], "scans_count": int(r["scans_count"] or 0),
                        "items_submitted": int(r["items_submitted"] or 0), "last_seen": r["last_seen"],
                        "age_sec": age, "active": age <= self.active_window_sec, "first_seen": r["first_seen"],
                        "sources": [x for x in str(r["sources"] or "").split(",") if x]})
        return {"contributors": out, "count": len(out), "total_contributors": int(total["n"] or 0),
                "total_scans": int(total["scans"] or 0), "total_items": int(total["items"] or 0),
                "active_scanners": active, "active_window_sec": self.active_window_sec}

    # ---- Discord price alerts
    @staticmethod
    def _alert_public(r: dict) -> dict:
        from urllib.parse import urlsplit
        url = str(r.get("webhook_url") or "")
        parts = urlsplit(url)
        seg = [x for x in parts.path.split("/") if x]
        wid = seg[2] if len(seg) >= 3 else ""
        masked = f"https://{parts.netloc}/api/webhooks/{wid}/***" if parts.netloc and wid else "***"
        return {"id": int(r["id"]), "market": r["market"] or "*", "item_id": r["item_id"], "item_name": r["item_name"],
                "below_copper": int(r["below_copper"]), "webhook_url": masked,
                "cooldown_sec": int(r["cooldown_sec"]), "last_triggered": r["last_triggered"],
                "enabled": bool(r["enabled"]), "created_at": r["created_at"]}

    def list_alerts(self, include_secret: bool = False, enabled_only: bool = False) -> list[dict]:
        with self.lock:
            rows = self.b.all("SELECT * FROM alerts" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY id")
        if include_secret:
            return [dict(r, enabled=bool(r["enabled"])) for r in rows]
        return [self._alert_public(r) for r in rows]

    def count_alerts(self) -> int:
        with self.lock:
            return int(self.b.one("SELECT COUNT(*) AS n FROM alerts")["n"] or 0)

    def create_alert(self, market: Optional[str], item_id: str, item_name: Optional[str], below_copper: int,
                     webhook_url: str, cooldown_sec: int = 900, enabled: bool = True,
                     now: Optional[int] = None) -> dict:
        now = int(now or time.time())
        mk = norm_market(market) if market else None
        if mk in ("", "*"):
            mk = None
        with self.lock:
            if not item_name and _ID_RE.match(str(item_id)):
                n = self.b.one("SELECT name FROM names WHERE item_key=?", (str(item_id),))
                item_name = n["name"] if n else None
            self.b.execute("INSERT INTO alerts(market, item_id, item_name, below_copper, webhook_url, cooldown_sec, "
                           "last_triggered, enabled, created_at) VALUES (?,?,?,?,?,?,NULL,?,?)",
                           (mk, str(item_id), item_name, int(below_copper), webhook_url, int(cooldown_sec),
                            1 if enabled else 0, now))
            r = self.b.one("SELECT * FROM alerts ORDER BY id DESC LIMIT 1")
        return self._alert_public(r)

    def delete_alert(self, alert_id: int) -> bool:
        with self.lock:
            if not self.b.one("SELECT 1 AS x FROM alerts WHERE id=?", (int(alert_id),)):
                return False
            self.b.execute("DELETE FROM alerts WHERE id=?", (int(alert_id),))
        return True

    def claim_alert(self, alert_id: int, now: int, cooldown_sec: int) -> bool:
        """Atomically mark a rule as triggered if its cooldown has elapsed. True if claimed."""
        with self.lock:
            cur = self.b.execute("UPDATE alerts SET last_triggered=? WHERE id=? AND enabled=1 AND "
                                 "(last_triggered IS NULL OR last_triggered <= ?)",
                                 (int(now), int(alert_id), int(now) - int(cooldown_sec)))
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def latest_prices(self) -> list[dict]:
        with self.lock:
            return self.b.all("SELECT l.market, l.item_key, COALESCE(l.name, n.name) AS name, l.min, l.mkt, l.seen "
                              "FROM latest l LEFT JOIN names n ON n.item_key = l.item_key")

    # ---- maintenance / health
    def stats(self) -> dict:
        with self.lock:
            return {"storage": self.backend_name,
                    "latest_rows": self.b.one("SELECT COUNT(*) AS n FROM latest")["n"],
                    "history_rows": self.b.one("SELECT COUNT(*) AS n FROM history")["n"],
                    "markets": len(self.get_markets()), "active_scanners": self.active_scanners()}


class SqliteStorage(SQLStorage):
    backend_name = "sqlite"

    def __init__(self, path: str = ":memory:", **kw: Any):
        super().__init__(_SQLiteBackend(path), **kw)
        self.path = path


class PostgresStorage(SQLStorage):
    backend_name = "postgres"

    def __init__(self, url: str, **kw: Any):
        super().__init__(_PostgresBackend(url), **kw)


def open_storage(database_url: Optional[str] = None, db_path: Optional[str] = None, **kw: Any) -> AHStorage:
    """Open SQLite by default; PostgreSQL when DATABASE_URL is postgres:// or postgresql://."""
    url = database_url if database_url is not None else os.environ.get("DATABASE_URL", "")
    url = (url or "").strip()
    if url.startswith(("postgresql://", "postgres://")):
        return PostgresStorage(url, **kw)
    if url.startswith("sqlite:"):
        path = unquote(urlparse(url).path)
        if url.startswith("sqlite:///") and not url.startswith("sqlite:////"):
            path = path.lstrip("/")  # relative path
        if path in ("", "/:memory:", ":memory:"):
            path = ":memory:"
        return SqliteStorage(path, **kw)
    if url:
        raise StorageError(f"unsupported DATABASE_URL scheme: {url.split(':', 1)[0]}")
    path = db_path or os.environ.get("DB_PATH") or str(Path(__file__).resolve().parent / "data" / "ah.sqlite3")
    return SqliteStorage(path, **kw)


__all__ = ["AHStorage", "SQLStorage", "SqliteStorage", "PostgresStorage", "open_storage",
           "IngestError", "StorageError", "DEFAULT_WATCH", "SOURCES", "norm_market", "split_market"]
