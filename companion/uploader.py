#!/usr/bin/env python3
"""Forever AH companion uploader (stdlib only, Python 3.9+).

Watches a WoW SavedVariables directory for ForeverAHScanner.lua, GoonbergShare.lua,
Auctionator.lua and TradeSkillMaster.lua, parses new snapshots safely (no Lua
execution) and uploads them to POST /api/v1/ingest.

GoonbergTerminal.lua is never read (it contains personal data). From
TradeSkillMaster.lua only market price tables are extracted.

Settings can live in companion.json (next to the companion folder, next to
uploader.py, or in the current directory) so guildies can just double-click a
launcher. CLI flags override companion.json, which overrides environment variables.

Examples:
  python3 -m companion.uploader --once --dry-run
  python3 -m companion.uploader --server https://auction.appnest.cc --interval 15
  python3 -m companion.uploader --setup        # ask for server URL / API key, save companion.json
"""
from __future__ import annotations

import argparse
import glob
import gzip
import hashlib
import json
import os
import platform
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from companion.parsers import PRIVATE_FILES, detect, load_all  # type: ignore
else:
    from .parsers import PRIVATE_FILES, detect, load_all

VERSION = "1.1.0"
WATCH_FILES = ("ForeverAHScanner.lua", "GoonbergShare.lua", "Auctionator.lua", "TradeSkillMaster.lua")
STATE_DIR = Path(os.environ.get("FAH_STATE_DIR", Path.home() / ".forever-ah-uploader"))
CONFIG_NAME = "companion.json"
DEFAULT_SERVER = "https://auction.appnest.cc"
# One POST stays small enough for the public proxy. Larger scans are split.
UPLOAD_CHUNK_BYTES = 1024 * 1024
MAX_BACKOFF_SEC = 300.0

_QUIET = False  # status panel active -> route log lines into the panel's event list


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    if _QUIET and STATUS is not None:
        STATUS.events.append(line)
        del STATUS.events[:-8]
        return
    print(line, flush=True)


# ------------------------------------------------------------------ config
def config_candidates() -> list[Path]:
    here = Path(__file__).resolve().parent
    out = [here.parent / CONFIG_NAME, here / CONFIG_NAME, Path.cwd() / CONFIG_NAME]
    if getattr(sys, "frozen", False):  # PyInstaller binary: next to the .exe
        out.insert(0, Path(sys.executable).resolve().parent / CONFIG_NAME)
    seen: list[Path] = []
    for p in out:
        if p not in seen:
            seen.append(p)
    return seen


def default_config_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / CONFIG_NAME
    return Path(__file__).resolve().parent.parent / CONFIG_NAME


def find_config(explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    env = os.environ.get("FAH_CONFIG")
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    for p in config_candidates():
        if p.is_file():
            return p
    return None


def load_config(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"warning: could not read {path}: {e}", file=sys.stderr)
        return {}


def save_config(path: Path, cfg: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)  # may hold an API key
    except OSError:
        pass


def interactive_setup(path: Path, cfg: dict) -> dict:
    print("=" * 64)
    print("  FOREVER AH COMPANION - first-time setup")
    print("=" * 64)
    cur_server = cfg.get("server") or DEFAULT_SERVER
    while True:
        s = input(f"Server URL [{cur_server}]: ").strip() or cur_server
        if s.startswith(("http://", "https://")):
            break
        print("  Please enter a full URL starting with http:// or https://")
    key = input("API key (optional, press Enter to skip)" + (" [keep current]" if cfg.get("token") else "") + ": ").strip()
    cfg = dict(cfg)
    cfg["server"] = s.rstrip("/")
    if key:
        cfg["token"] = key
    cfg.setdefault("interval", 15)
    cfg.setdefault("paths", [])
    save_config(path, cfg)
    print(f"Saved {path}")
    return cfg


# ------------------------------------------------------------------ discovery
def candidate_roots() -> list[Path]:
    home = Path.home()
    sysname = platform.system()
    pats: list[str] = []
    wow_variants = ["_forever_", "_classic_era_", "_classic_", "_anniversary_", "_retail_"]
    if sysname == "Windows":
        bases = [os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"),
                 os.environ.get("ProgramFiles", "C:/Program Files"), "C:/", "D:/", "E:/"]
        for b in bases:
            for v in wow_variants:
                pats.append(os.path.join(b, "World of Warcraft", v, "WTF", "Account", "*", "SavedVariables"))
                pats.append(os.path.join(b, "Games", "World of Warcraft", v, "WTF", "Account", "*", "SavedVariables"))
                pats.append(os.path.join(b, "Battle.net", "World of Warcraft", v, "WTF", "Account", "*", "SavedVariables"))
    elif sysname == "Darwin":
        for v in wow_variants:
            pats.append(str(Path("/Applications/World of Warcraft") / v / "WTF" / "Account" / "*" / "SavedVariables"))
    # Linux (native, Lutris, Bottles, Steam Proton, generic wine prefixes)
    for v in wow_variants:
        pats += [
            f"/mnt/*/Games/*/drive_c/Program Files (x86)/World of Warcraft/{v}/WTF/Account/*/SavedVariables",
            f"/mnt/*/*/Games/*/drive_c/Program Files (x86)/World of Warcraft/{v}/WTF/Account/*/SavedVariables",
            str(home / "Games" / "*" / "drive_c" / "Program Files (x86)" / "World of Warcraft" / v / "WTF" / "Account" / "*" / "SavedVariables"),
            str(home / ".wine" / "drive_c" / "Program Files (x86)" / "World of Warcraft" / v / "WTF" / "Account" / "*" / "SavedVariables"),
            str(home / ".local/share/Steam/steamapps/compatdata/*/pfx/drive_c/Program Files (x86)/World of Warcraft" / v / "WTF/Account/*/SavedVariables"),
            str(home / ".steam/steam/steamapps/compatdata/*/pfx/drive_c/Program Files (x86)/World of Warcraft" / v / "WTF/Account/*/SavedVariables"),
            str(home / ".var/app/com.usebottles.bottles/data/bottles/bottles/*/drive_c/Program Files (x86)/World of Warcraft" / v / "WTF/Account/*/SavedVariables"),
        ]
    found: list[Path] = []
    for p in pats:
        for hit in glob.glob(p):
            hp = Path(hit)
            if hp.is_dir() and hp not in found:
                # prefer _forever_ first
                found.append(hp)
    found.sort(key=lambda p: (0 if "_forever_" in str(p) else 1, str(p)))
    return found


def find_files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_file():
            if p.name.lower() not in PRIVATE_FILES:
                out.append(p)
            continue
        dirs = [p]
        # allow pointing at the WoW root or WTF folder
        for sub in p.glob("**/SavedVariables"):
            if sub.is_dir():
                dirs.append(sub)
        for d in dirs:
            for name in WATCH_FILES:
                f = d / name
                if f.is_file() and f.name.lower() not in PRIVATE_FILES and f not in out:
                    out.append(f)
    return out


def contributor_id() -> str:
    """Random anonymous id (not derived from account, character or machine names)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / "contributor_id"
    if f.exists():
        v = f.read_text().strip()
        if v:
            return v
    v = uuid.uuid4().hex
    f.write_text(v)
    return v


def load_state() -> dict:
    f = STATE_DIR / "state.json"
    try:
        return json.loads(f.read_text())
    except Exception:
        return {}


def save_state(st: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "state.json").write_text(json.dumps(st, indent=1))


def stable_read(path: Path, tries: int = 5) -> bytes | None:
    """Read only when the file is not being written (size+mtime stable)."""
    for _ in range(tries):
        try:
            s1 = path.stat()
            data = path.read_bytes()
            s2 = path.stat()
        except OSError:
            return None
        if s1.st_size == s2.st_size and s1.st_mtime == s2.st_mtime and len(data) == s2.st_size:
            return data
        time.sleep(0.5)
    return None


def _json_size(obj) -> int:
    return len(json.dumps(obj, separators=(",", ":")).encode())


def _trim_history(item: dict, budget: int) -> dict:
    """Keep the newest history points if one item would not fit in a chunk."""
    item = dict(item)
    hist = item.get("h")
    if not isinstance(hist, list):
        return item
    hist = list(hist)
    while len(hist) > 1 and _json_size(item) > budget:
        hist = hist[1:]
        item["h"] = hist
    return item


def chunk_payload(payload: dict, file_hash: str, max_bytes: int = UPLOAD_CHUNK_BYTES) -> list[dict]:
    """Split a snapshot into pieces the public site can accept. One small snapshot is unchanged."""
    if _json_size(payload) <= max_bytes:
        return [payload]
    rows: list[tuple[str, str, str, dict]] = []
    markets = payload.get("markets") or {}
    if isinstance(markets, dict):
        for market, body in markets.items():
            if not isinstance(body, dict):
                continue
            for kind in ("items", "names"):
                entries = body.get(kind) or {}
                if not isinstance(entries, dict):
                    continue
                for key, item in entries.items():
                    if isinstance(item, dict):
                        rows.append((str(market), kind, str(key), _trim_history(item, max(4096, max_bytes // 2))))
    if not rows:
        return [payload]
    buckets: list[list[tuple[str, str, str, dict]]] = []
    cur: list[tuple[str, str, str, dict]] = []
    cur_size = 0
    for market, kind, key, item in rows:
        size = _json_size({market: {kind: {key: item}}}) + 48
        if cur and cur_size + size > max_bytes:
            buckets.append(cur)
            cur = []
            cur_size = 0
        cur.append((market, kind, key, item))
        cur_size += size
    if cur:
        buckets.append(cur)
    count = len(buckets)
    out: list[dict] = []
    for index, bucket in enumerate(buckets):
        built: dict = {}
        for market, kind, key, item in bucket:
            built.setdefault(market, {}).setdefault(kind, {})[key] = item
        snap_hash = file_hash if count == 1 else hashlib.sha256(f"{file_hash}:{index}:{count}".encode()).hexdigest()
        piece = {
            "source": payload.get("source"),
            "contributor": payload.get("contributor"),
            "built": payload.get("built"),
            "snapshot_hash": snap_hash,
            "markets": built,
        }
        if count > 1:
            piece["chunk"] = {"index": index, "count": count, "of": file_hash[:128]}
        out.append(piece)
    return out


def _send(server: str, data: bytes, token: str | None, timeout: float, encoding: str | None) -> dict:
    url = server.rstrip("/") + "/api/v1/ingest"
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", f"forever-ah-uploader/{VERSION}")
    if encoding:
        req.add_header("Content-Encoding", encoding)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def post(server: str, payload: dict, token: str | None, timeout: float = 30) -> dict:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    gz = gzip.compress(raw, compresslevel=6)
    try:
        return _send(server, gz, token, timeout, "gzip")
    except urllib.error.HTTPError as e:
        # An older server that does not gunzip answers 400 or 415. Send plain JSON once.
        if e.code in (400, 415):
            return _send(server, raw, token, timeout, None)
        raise


def check_health(server: str, timeout: float = 5) -> tuple[bool, str]:
    try:
        req = urllib.request.Request(server.rstrip("/") + "/health", headers={"User-Agent": f"forever-ah-uploader/{VERSION}"})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = int((time.time() - t0) * 1000)
            try:
                body = json.loads(resp.read().decode() or "{}")
            except Exception:
                body = {}
            ok = resp.status == 200 and (body.get("ok", True) is not False)
            return ok, f"HTTP {resp.status}, {ms} ms"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:80]


def count_items(snap: dict) -> int:
    n = 0
    for m in snap.get("markets", {}).values():
        n += len(m.get("items", {})) + len(m.get("names", {}))
    return n


# ------------------------------------------------------------------ status panel
class Status:
    def __init__(self, args, paths: list[Path], config_path: Path | None):
        self.args = args
        self.paths = paths
        self.config_path = config_path
        self.started = time.time()
        self.snapshots = 0
        self.items = 0
        self.failures = 0
        self.last_upload: float | None = None
        self.last_upload_desc = ""
        self.health: tuple[bool, str] | None = None
        self.health_checked = 0.0
        self.backoff = 0.0
        self.next_check = 0.0
        self.files: list[Path] = []
        self.events: list[str] = []
        self.per_file: dict[str, str] = {}
        self.color = sys.stdout.isatty() and not os.environ.get("NO_COLOR") and platform.system() != "Windows" or (
            sys.stdout.isatty() and platform.system() == "Windows" and _enable_windows_ansi())

    def c(self, text: str, code: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def render(self) -> None:
        if time.time() - self.health_checked > 30 and not self.args.dry_run:
            self.health = check_health(self.args.server)
            self.health_checked = time.time()
        W = 78
        bar = "=" * W
        lines = [bar, self.c("  FOREVER AH COMPANION UPLOADER".ljust(W - 12) + f"v{VERSION}  ", "1;33"), bar]
        lines.append(f"  Server        : {self.args.server}" + ("   (DRY RUN - nothing is uploaded)" if self.args.dry_run else ""))
        if self.args.dry_run:
            hs = self.c("DRY RUN", "33")
        elif self.health is None:
            hs = "checking..."
        elif self.health[0]:
            hs = self.c("ONLINE", "1;32") + f"  ({self.health[1]})"
        else:
            hs = self.c("OFFLINE", "1;31") + f"  ({self.health[1]})"
        lines.append(f"  Connection    : {hs}" + (f"   API key: {'set' if self.args.token else 'none'}" ))
        lines.append(f"  Config        : {self.config_path if self.config_path else '(none - using defaults / CLI flags)'}")
        lines.append(f"  Check every   : {self.args.interval:g}s" +
                     (f"   {self.c('RETRY BACKOFF', '1;31')}: waiting {self.backoff:g}s after {self.failures} network error(s)"
                      if self.backoff else ""))
        lines.append("  Watching      :")
        for p in self.paths[:6]:
            tag = " [_forever_]" if "_forever_" in str(p) else ""
            lines.append(f"      - {p}{tag}")
        if len(self.paths) > 6:
            lines.append(f"      ... and {len(self.paths) - 6} more")
        parsers = ", ".join(p.name for p in load_all())
        lines.append(f"  Parsers       : {parsers}")
        lines.append("  Files found   :")
        if self.files:
            for f in self.files:
                parser = detect(f)
                pname = parser.name if parser else "?"
                try:
                    mt = time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime))
                except OSError:
                    mt = "?"
                lines.append(f"      - {f.name:<24} [{pname}]  modified {mt}  {self.per_file.get(str(f), '')}")
        else:
            lines.append("      (none yet - open the Auction House in game, then /reload or log out)")
        lines.append(bar)
        lu = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.last_upload)) if self.last_upload else "never"
        lines.append(f"  Last upload   : {lu}  {self.last_upload_desc}")
        lines.append(f"  Totals        : {self.snapshots} snapshot(s) uploaded, {self.items} item price rows sent (this session)")
        nc = max(0, int(self.next_check - time.time()))
        lines.append(f"  Uptime        : {int(time.time() - self.started)}s    next check in {nc}s    (Ctrl+C to stop)")
        if self.events:
            lines.append(bar)
            lines.append("  Recent events :")
            for e in self.events[-6:]:
                lines.append("    " + e[:W - 6])
        lines.append(bar)
        out = "\x1b[H\x1b[J" if self.color or sys.stdout.isatty() else ""
        sys.stdout.write(out + "\n".join(lines) + "\n")
        sys.stdout.flush()


STATUS: Status | None = None


def _enable_windows_ansi() -> bool:
    try:
        import ctypes
        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k.SetConsoleMode(h, mode.value | 0x0004))
    except Exception:
        return False


# ------------------------------------------------------------------ main loop
def run_cycle(files: list[Path], args, state: dict, cid: str) -> tuple[int, bool]:
    """Returns (snapshots handled, network_error_occurred)."""
    uploaded = 0
    net_error = False
    for f in files:
        if f.name.lower() in PRIVATE_FILES:
            continue
        parser = detect(f)
        if parser is None:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        key = str(f.resolve())
        prev = state.get(key, {})
        sig = f"{st.st_mtime_ns}:{st.st_size}"
        if prev.get("sig") == sig and not args.force:
            if STATUS:
                STATUS.per_file.setdefault(str(f), "(unchanged)")
            continue
        data = stable_read(f)
        if data is None:
            log(f"skip (still being written): {f.name}")
            continue
        digest = hashlib.sha256(data).hexdigest()
        if prev.get("sha") == digest and not args.force:
            state[key] = {"sig": sig, "sha": digest}
            continue
        try:
            snap = parser.parse_text(data.decode("utf-8", errors="replace"))
        except Exception as e:  # malformed / partial file
            log(f"parse error in {f.name}: {e}")
            if STATUS:
                STATUS.per_file[str(f)] = "PARSE ERROR"
            continue
        snap["source"] = parser.name
        n = count_items(snap)
        if n == 0:
            log(f"{f.name}: no price data yet")
            if STATUS:
                STATUS.per_file[str(f)] = "(no price data)"
            state[key] = {"sig": sig, "sha": digest}
            continue
        payload = {
            "source": parser.name,
            "contributor": cid,
            "built": snap.get("built"),
            "snapshot_hash": digest,
            "markets": snap["markets"],
        }
        parts = chunk_payload(payload, digest)
        markets = ", ".join(snap["markets"].keys())
        piece_note = f" in {len(parts)} parts" if len(parts) > 1 else ""
        if args.dry_run:
            log(f"[dry-run] {f.name} ({parser.name}): {n} items across [{markets}]{piece_note} -> not uploaded")
            if args.verbose:
                print(json.dumps(parts[0], indent=1)[:4000])
            if STATUS:
                STATUS.per_file[str(f)] = f"[dry-run] {n} items"
            uploaded += 1
            continue
        try:
            res = None
            for part in parts:
                res = post(args.server, part, args.token)
            log(f"uploaded {f.name} ({parser.name}): {n} items [{markets}]{piece_note} -> {res}")
            state[key] = {"sig": sig, "sha": digest}
            uploaded += 1
            if STATUS:
                STATUS.snapshots += 1
                STATUS.items += n
                STATUS.last_upload = time.time()
                STATUS.last_upload_desc = f"{f.name}: {n} items"
                STATUS.per_file[str(f)] = f"uploaded {n} items"
        except urllib.error.HTTPError as e:
            log(f"upload failed {f.name}: HTTP {e.code} {e.read()[:300]!r}")
            if STATUS:
                STATUS.per_file[str(f)] = f"FAILED HTTP {e.code}"
            if e.code >= 500 or e.code == 429:
                net_error = True
        except Exception as e:
            log(f"upload failed {f.name}: {e}")
            if STATUS:
                STATUS.per_file[str(f)] = "FAILED (network)"
            net_error = True
    return uploaded, net_error


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="WoW Forever AH SavedVariables companion uploader")
    ap.add_argument("--path", action="append", default=[],
                    help="SavedVariables folder (or WoW folder, or a specific .lua file). Repeatable. Auto-detected if omitted.")
    ap.add_argument("--server", default=None, help=f"server base URL (default {DEFAULT_SERVER})")
    ap.add_argument("--token", default=None, help="ingest API key (or env FAH_TOKEN / INGEST_API_KEY)")
    ap.add_argument("--interval", type=float, default=None, help="seconds between folder checks (default 15)")
    ap.add_argument("--once", action="store_true", help="check once and exit")
    ap.add_argument("--dry-run", action="store_true", help="parse and report, do not upload")
    ap.add_argument("--force", action="store_true", help="re-upload even if unchanged")
    ap.add_argument("--list-paths", action="store_true", help="print detected SavedVariables folders and exit")
    ap.add_argument("--config", default=None, help=f"path to {CONFIG_NAME} (auto-detected if omitted)")
    ap.add_argument("--setup", action="store_true", help=f"prompt for server URL and API key, save {CONFIG_NAME}, then run")
    ap.add_argument("--status", dest="status", action="store_true", default=None, help="force the live status panel")
    ap.add_argument("--no-status", dest="status", action="store_false", help="plain log output (default when not a terminal)")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap


def main(argv=None) -> int:
    global _QUIET, STATUS
    args = build_parser().parse_args(argv)

    if args.list_paths:
        for p in candidate_roots():
            print(p)
        return 0

    cfg_path = find_config(args.config)
    cfg = load_config(cfg_path)
    if args.setup:
        cfg_path = cfg_path or (Path(args.config).expanduser() if args.config else default_config_path())
        cfg = interactive_setup(cfg_path, cfg)

    args.server = (args.server or cfg.get("server") or os.environ.get("FAH_SERVER") or DEFAULT_SERVER).rstrip("/")
    args.token = (args.token or cfg.get("token") or cfg.get("api_key") or os.environ.get("FAH_TOKEN")
                  or os.environ.get("INGEST_API_KEY") or None)
    if args.interval is None:
        try:
            args.interval = float(cfg.get("interval", 15.0))
        except (TypeError, ValueError):
            args.interval = 15.0
    cfg_paths = cfg.get("paths") or []
    if isinstance(cfg_paths, str):
        cfg_paths = [cfg_paths]

    paths = [Path(p).expanduser() for p in (args.path or cfg_paths)] or candidate_roots()
    if not paths:
        log("No SavedVariables folder found. Pass --path <WoW>/_forever_/WTF/Account/<account>/SavedVariables "
            f"or add it to \"paths\" in {CONFIG_NAME}.")
        return 2

    use_status = args.status
    if use_status is None:
        use_status = sys.stdout.isatty() and not args.once and not args.verbose
    if use_status:
        STATUS = Status(args, paths, cfg_path)
        _QUIET = True
    else:
        for p in paths:
            log(f"watching: {p}")
        log(f"server: {args.server}{' (dry-run)' if args.dry_run else ''}")

    cid = contributor_id()
    state = load_state()
    backoff = 0.0
    failures = 0
    try:
        while True:
            files = find_files(paths)
            if args.verbose:
                log(f"found files: {[f.name for f in files]}")
            if STATUS:
                STATUS.files = files
            _, net_error = run_cycle(files, args, state, cid)
            if not args.dry_run:
                save_state(state)
            if net_error:
                failures += 1
                backoff = min(MAX_BACKOFF_SEC, max(args.interval, 5.0) * (2 ** (failures - 1)))
            else:
                failures = 0
                backoff = 0.0
            if args.once:
                if STATUS:
                    STATUS.render()
                return 0
            wait = backoff or max(2.0, args.interval)
            if STATUS:
                STATUS.backoff = backoff
                STATUS.failures = failures
                STATUS.next_check = time.time() + wait
                STATUS.render()
                end = time.time() + wait
                while time.time() < end:  # refresh the panel countdown
                    time.sleep(min(1.0, max(0.05, end - time.time())))
                    STATUS.render()
            else:
                if backoff:
                    log(f"network error: retrying in {backoff:g}s (attempt {failures})")
                time.sleep(wait)
    except KeyboardInterrupt:
        _QUIET = False
        log("stopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

