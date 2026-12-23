#!/usr/bin/env bash
# Package the ForeverAHScanner addon into packages/ForeverAHScanner.zip
# with a top-level ForeverAHScanner/ folder, so players can unzip straight into Interface/AddOns/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/addon/ForeverAHScanner"
OUT_DIR="$ROOT/packages"
OUT="$OUT_DIR/ForeverAHScanner.zip"

if [[ ! -f "$SRC/ForeverAHScanner.toc" || ! -f "$SRC/ForeverAHScanner.lua" ]]; then
  echo "error: $SRC is missing ForeverAHScanner.toc or ForeverAHScanner.lua" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
rm -f "$OUT"

if command -v zip >/dev/null 2>&1; then
  (cd "$ROOT/addon" && zip -q -r -X "$OUT" ForeverAHScanner -x '*/.*' -x '*~')
else
  # zip(1) not installed: use Python's stdlib zipfile (same layout)
  python3 - "$ROOT/addon" "$OUT" <<'PY'
import os, sys, zipfile
base, out = sys.argv[1], sys.argv[2]
src = os.path.join(base, "ForeverAHScanner")
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fn in sorted(filenames):
            if fn.startswith(".") or fn.endswith("~"):
                continue
            full = os.path.join(dirpath, fn)
            z.write(full, os.path.relpath(full, base))
PY
fi

echo "Built $OUT"
python3 - "$OUT" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    bad = z.testzip()
    if bad:
        sys.exit(f"error: corrupt entry {bad}")
    names = z.namelist()
    for n in names:
        print("  ", n)
    tops = {n.split("/")[0] for n in names}
    if tops != {"ForeverAHScanner"}:
        sys.exit(f"error: unexpected top-level entries: {sorted(tops)}")
    for req in ("ForeverAHScanner/ForeverAHScanner.toc", "ForeverAHScanner/ForeverAHScanner.lua"):
        if req not in names:
            sys.exit(f"error: missing {req}")
print("OK: top-level folder is ForeverAHScanner/")
PY
