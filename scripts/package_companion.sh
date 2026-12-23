#!/usr/bin/env bash
# Build a clean, shareable Forever AH Companion zip.
# Output: <repo>/packages/forever-ah-companion.zip  (override with OUT_DIR=/path)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
OUT_DIR="${OUT_DIR:-$ROOT/packages}"
NAME="forever-ah-companion"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/$NAME/companion" "$OUT_DIR"

# companion package (no caches, no local config/state)
( cd "$ROOT" && find companion -type f \
    ! -path '*/__pycache__/*' ! -name '*.pyc' ! -name 'companion.json' \
    ! -name '*.log' ! -name '.DS_Store' -print0 \
  | while IFS= read -r -d '' f; do
      mkdir -p "$STAGE/$NAME/$(dirname "$f")"
      cp -p "$f" "$STAGE/$NAME/$f"
    done )
chmod +x "$STAGE/$NAME/companion/installers/start-mac-linux.sh" 2>/dev/null || true

cat > "$STAGE/$NAME/companion.json.example" <<'EOF'
{
  "server": "https://forever-ah.appnest.cc",
  "token": "",
  "interval": 15,
  "paths": []
}
EOF

cat > "$STAGE/$NAME/README.txt" <<'EOF'
FOREVER AH COMPANION UPLOADER
============================

What it does
  Watches your World of Warcraft SavedVariables folder and uploads Auction House
  PRICE data to the Forever AH ticker server. It only sends prices: item ids,
  prices, quantities and scan times. It never reads GoonbergTerminal.lua
  (personal data), and from TradeSkillMaster.lua it only reads market price
  tables (never accounting, gold, character or mail data).

Supported addon files (any combination):
  ForeverAHScanner.lua   Forever AH Scanner
  GoonbergShare.lua      Goonberg "/goon share" export (prices only)
  Auctionator.lua        Auctionator price database
  TradeSkillMaster.lua   TradeSkillMaster AuctionDB scan cache

Requirements
  Python 3.9 or newer (https://www.python.org/downloads/). Nothing else to install.
  (Optional standalone .exe builds are described in companion/installers/README-PACKAGING.md.)

Quick start
  Windows : double-click  companion\installers\start-windows.bat
            (or right-click start-windows.ps1 > Run with PowerShell)
  macOS   : double-click  companion/installers/start-mac-linux.sh
  Linux   : ./companion/installers/start-mac-linux.sh

  The FIRST time, it asks once for:
    Server URL  - e.g. https://forever-ah.appnest.cc
    API key     - optional, press Enter to skip unless you were given one
  It saves these to companion.json next to this README, so next time you just
  double-click. To change them, edit companion.json or delete it to be asked again.

  Then play normally. WoW writes SavedVariables on /reload, logout or when you
  quit, and the uploader picks up new scans automatically.

Manual use (terminal), from this folder
  python3 -m companion.uploader --list-paths
  python3 -m companion.uploader --once --dry-run
  python3 -m companion.uploader --status
  python3 -m companion.uploader --setup
  python3 -m companion.uploader --path "<...>/_forever_/WTF/Account/<account>/SavedVariables"

companion.json keys
  server    server base URL
  token     optional ingest API key
  interval  seconds between folder checks (default 15)
  paths     list of SavedVariables folders; empty = auto-detect
EOF

rm -f "$OUT_DIR/$NAME.zip"
( cd "$STAGE" && python3 - "$OUT_DIR/$NAME.zip" "$NAME" <<'EOF'
import os, sys, zipfile
out, name = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for d, dirs, files in os.walk(name):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(d, f)
            zi = zipfile.ZipInfo.from_file(p)
            zi.create_system = 3  # Unix, so permission bits are honoured
            mode = 0o755 if (f.endswith(".sh") or f.endswith(".py") and os.access(p, os.X_OK)) else 0o644
            zi.external_attr = (0o100000 | mode) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            with open(p, "rb") as fh:
                z.writestr(zi, fh.read())
EOF
)
echo "Built $OUT_DIR/$NAME.zip"
python3 -m zipfile -l "$OUT_DIR/$NAME.zip"

