#!/usr/bin/env bash
# Forever AH uninstaller for macOS (double-click in Finder).
# Removes the ForeverAHScanner addon, its saved prices, and companion.json.
# Does not delete WoW, the repo source, or any other addon.
#
# Usage: ./installers/uninstall-mac.command [options]
#   --wow PATH        WoW Forever folder (the _forever_ folder, or the WoW folder containing it)
#   --keep-config     leave companion.json in place
#   -y, --yes         never prompt
#   -h, --help        show this help
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
CONFIG="$ROOT/companion.json"

WOW_ARG=""
KEEP_CONFIG=0
ASSUME_YES=0

while [ $# -gt 0 ]; do
  case "$1" in
    --wow) WOW_ARG="${2:-}"; shift 2 ;;
    --keep-config) KEEP_CONFIG=1; shift ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)"; exit 2 ;;
  esac
done

interactive() { [ "$ASSUME_YES" = 0 ] && [ -t 0 ]; }

to_forever_dir() {
  local p="${1%/}"
  [ -z "$p" ] && return 1
  case "$p" in
    */_forever_) [ -d "$p" ] && { echo "$p"; return 0; } ;;
  esac
  if [ -d "$p/_forever_" ]; then echo "$p/_forever_"; return 0; fi
  if [ -d "$p/Interface" ] || [ -d "$p/WTF" ]; then echo "$p"; return 0; fi
  return 1
}

echo
echo "Forever AH uninstaller (macOS)"
echo "=============================="

for pid in $(pgrep -f '[p]ython.*companion\.uploader' 2>/dev/null || true); do
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)"
  if [ "$cwd" = "$ROOT" ]; then
    kill "$pid" 2>/dev/null || true
    echo "Stopped companion uploader (pid $pid)."
  fi
done

FOREVER=""
if [ -n "$WOW_ARG" ]; then
  FOREVER="$(to_forever_dir "$WOW_ARG")" || { echo "Not a WoW Forever folder: $WOW_ARG"; exit 1; }
elif interactive; then
  read -r -p "WoW Forever folder (leave empty to skip the addon): " ans || ans=""
  if [ -n "$ans" ]; then
    FOREVER="$(to_forever_dir "${ans/#\~/$HOME}")" || { echo "Not a WoW Forever folder: $ans"; exit 1; }
  fi
fi

removed=0
if [ -n "$FOREVER" ]; then
  DEST="$FOREVER/Interface/AddOns/ForeverAHScanner"
  if [ -d "$DEST" ]; then
    rm -rf "$DEST"
    if [ -d "$DEST" ]; then
      echo "Could not remove $DEST"
      exit 1
    fi
    echo "Removed addon: $DEST"
    removed=1
  else
    echo "Addon was not installed at $DEST"
  fi
  if [ -d "$FOREVER/WTF" ]; then
    while IFS= read -r save; do
      rm -f "$save"
      echo "Removed saved prices: $save"
      removed=1
    done < <(find "$FOREVER/WTF" -type f -name ForeverAHScanner.lua 2>/dev/null)
  fi
else
  echo "Addon not removed: no WoW Forever folder given. Pass --wow PATH."
fi

if [ "$KEEP_CONFIG" = 1 ]; then
  echo "Left $CONFIG in place (--keep-config)."
elif [ -f "$CONFIG" ]; then
  rm -f "$CONFIG"
  if [ -f "$CONFIG" ]; then
    echo "Could not remove $CONFIG"
    exit 1
  fi
  echo "Removed $CONFIG"
  removed=1
else
  echo "No companion.json at $CONFIG"
fi

if [ "$removed" = 0 ]; then
  echo "Nothing to remove."
fi
echo "Forever AH has been uninstalled from this copy."
exit 0
