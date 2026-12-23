#!/usr/bin/env bash
# Forever AH Companion - macOS / Linux launcher (double-click or run ./start-mac-linux.sh)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE/../.." || exit 1   # package root (parent of companion/)

PY=""
RUN_MOD=1
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ] && [ -x "$HERE/forever-ah-companion" ]; then
  PY="$HERE/forever-ah-companion"; RUN_MOD=0
fi
if [ -z "$PY" ]; then
  echo
  echo "  Python 3.9 or newer was not found."
  echo "  macOS: install from https://www.python.org/downloads/ or run: brew install python"
  echo "  Linux: install the python3 package from your package manager."
  read -r -p "Press Enter to close" _ || true
  exit 1
fi

ARGS=("$@")
if [ ! -f companion.json ]; then
  echo "First run: let's set up your server."
  ARGS=(--setup "${ARGS[@]}")
fi
if [ "$RUN_MOD" = 1 ]; then
  "$PY" -m companion.uploader "${ARGS[@]}"
else
  "$PY" "${ARGS[@]}"
fi
rc=$?
echo
echo "Uploader exited with code $rc."
if [ -t 0 ]; then read -r -p "Press Enter to close" _ || true; fi
exit $rc

