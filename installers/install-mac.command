#!/usr/bin/env bash
# Forever AH one-click installer for macOS (double-click in Finder).
# Installs the ForeverAHScanner addon into WoW Forever, creates companion.json
# on first run, then starts the companion uploader.
#
# Usage: ./installers/install-mac.command (or bash installers/install-mac.command) [options]
#   --wow PATH        WoW Forever folder (the _forever_ folder, or the WoW folder containing it)
#   --name NAME       contributor name saved in companion.json
#   --server URL      server URL saved in companion.json (default https://forever-ah.appnest.cc)
#   --token KEY       optional ingest API key saved in companion.json
#   --skip-addon      do not install the addon
#   --no-launch       install and configure only, do not start the companion
#   -y, --yes         never prompt; use detected values and defaults
#   -h, --help        show this help
# Uninstall: ./installers/uninstall-mac.command --yes --wow PATH
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
ADDON_SRC="$ROOT/addon/ForeverAHScanner"
CONFIG="$ROOT/companion.json"
DEFAULT_SERVER="https://forever-ah.appnest.cc"

WOW_ARG=""; NAME_ARG=""; SERVER_ARG=""; TOKEN_ARG=""; HAVE_TOKEN=0
SKIP_ADDON=0; NO_LAUNCH=0; ASSUME_YES=0
MENU=0
ACTION=install
[ $# -eq 0 ] && MENU=1

while [ $# -gt 0 ]; do
  case "$1" in
    --wow) WOW_ARG="${2:-}"; shift 2 ;;
    --name) NAME_ARG="${2:-}"; shift 2 ;;
    --server) SERVER_ARG="${2:-}"; shift 2 ;;
    --token) TOKEN_ARG="${2:-}"; HAVE_TOKEN=1; shift 2 ;;
    --skip-addon) SKIP_ADDON=1; shift ;;
    --no-launch) NO_LAUNCH=1; shift ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)"; exit 2 ;;
  esac
done

interactive() { return 1; }

ask() {  # ask "prompt" "default" -> REPLY_VALUE
  local prompt="$1" def="$2" ans=""
  if interactive; then
    if [ -n "$def" ]; then read -r -p "$prompt [$def]: " ans || ans=""; else read -r -p "$prompt: " ans || ans=""; fi
  fi
  REPLY_VALUE="${ans:-$def}"
}

json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\r\n'; }

if [ "$MENU" = 1 ]; then
  echo
  echo "  Forever AH"
  echo "  ----------"
  echo
  echo "  This adds the Auction House helper to your game."
  echo "  You do not need to change any settings."
  echo
  echo "    1  Install"
  echo "    2  Remove"
  echo "    3  Quit"
  echo
  read -r -p "  Type 1, 2, or 3 and press Enter: " choice || choice=""
  case "$choice" in
    1) ACTION=install ;;
    2) ACTION=remove ;;
    3) echo; echo "  Nothing was changed."; exit 0 ;;
    *) echo; echo "  Please run it again and type 1, 2, or 3."; exit 1 ;;
  esac
  echo
  if [ "$ACTION" = "install" ]; then
    echo "  Installing"
    echo "  ----------"
  else
    echo "  Removing"
    echo "  --------"
  fi
else
  echo
  echo "Forever AH installer (macOS)"
  echo "============================"
fi

# ---------------------------------------------------------------- Python
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.9 or newer is required for the companion uploader and was not found."
  echo "Install it from https://www.python.org/downloads/ or run: brew install python"
  exit 1
fi

# ---------------------------------------------------------------- WoW folder
to_forever_dir() {  # accept _forever_ itself, the WoW folder, or an AddOns folder
  local p="${1%/}"
  [ -z "$p" ] && return 1
  case "$p" in
    */_forever_) [ -d "$p" ] && { echo "$p"; return 0; } ;;
  esac
  if [ -d "$p/_forever_" ]; then echo "$p/_forever_"; return 0; fi
  if [ -d "$p/Interface" ] || [ -d "$p/WTF" ]; then echo "$p"; return 0; fi
  return 1
}

CANDIDATES=()
add_candidate() {
  local d="$1" c
  [ -d "$d" ] || return 0
  for c in "${CANDIDATES[@]:-}"; do [ "$c" = "$d" ] && return 0; done
  CANDIDATES+=("$d")
}

detect_wow() {
  local g
  local base
  # Walk the usual game folders; matches Wine, Lutris, Bottles, Steam/Proton and Battle.net installs.
  for base in "$HOME" /Applications /Users/Shared "$HOME/Games"; do
    [ -d "$base" ] || continue
    while IFS= read -r g; do
      case "$g" in *"World of Warcraft/_forever_") add_candidate "$g" ;; esac
    done < <(find "$base" -maxdepth 9 -type d -name _forever_ -path '*World of Warcraft*' 2>/dev/null | sort)
  done
}

FOREVER=""
if [ -n "$WOW_ARG" ]; then
  FOREVER="$(to_forever_dir "$WOW_ARG")" || { echo "Not a WoW Forever folder: $WOW_ARG"; exit 1; }
elif [ "$SKIP_ADDON" = 0 ]; then
  detect_wow
  n=${#CANDIDATES[@]}
  if [ "$n" = 1 ]; then
    FOREVER="${CANDIDATES[0]}"
    if interactive; then
      echo "Found WoW Forever at: $FOREVER"
      ask "Use this folder? (y/n)" "y"
      case "$REPLY_VALUE" in [nN]*) FOREVER="" ;; esac
    fi
  elif [ "$n" -gt 1 ]; then
    echo "Found several WoW Forever folders:"
    i=1; for c in "${CANDIDATES[@]}"; do echo "  $i) $c"; i=$((i+1)); done
    if interactive; then
      ask "Pick a number" "1"
      idx="$REPLY_VALUE"
      case "$idx" in ''|*[!0-9]*) idx=1 ;; esac
      [ "$idx" -ge 1 ] && [ "$idx" -le "$n" ] || idx=1
      FOREVER="${CANDIDATES[$((idx-1))]}"
    else
      FOREVER="${CANDIDATES[0]}"
      echo "Using the first one: $FOREVER (use --wow PATH to choose another)"
    fi
  fi
  while [ -z "$FOREVER" ] && interactive; do
    echo
    echo "Could not find WoW Forever automatically."
    echo "Enter the path to your _forever_ folder, for example:"
    echo "  /Applications/World of Warcraft/_forever_"
    ask "WoW Forever folder (leave empty to skip the addon)" ""
    [ -z "$REPLY_VALUE" ] && break
    FOREVER="$(to_forever_dir "${REPLY_VALUE/#\~/$HOME}")" || { echo "That folder does not look like WoW Forever."; FOREVER=""; }
  done
fi

if [ "$ACTION" = "remove" ]; then
  if [ -n "$FOREVER" ]; then
    exec bash "$HERE/uninstall-mac.command" --yes --wow "$FOREVER"
  fi
  exec bash "$HERE/uninstall-mac.command" --yes
fi

# ---------------------------------------------------------------- addon
if [ "$SKIP_ADDON" = 1 ]; then
  echo "Skipping addon install (--skip-addon)."
elif [ -z "$FOREVER" ]; then
  echo "Addon not installed: no WoW Forever folder selected. Copy addon/ForeverAHScanner into"
  echo "<WoW>/_forever_/Interface/AddOns/ yourself, or rerun with --wow PATH."
elif [ ! -d "$ADDON_SRC" ]; then
  echo "Addon source not found at $ADDON_SRC"; exit 1
else
  DEST="$FOREVER/Interface/AddOns"
  mkdir -p "$DEST"
  rm -rf "$DEST/ForeverAHScanner"
  cp -R "$ADDON_SRC" "$DEST/ForeverAHScanner"
  echo "  Step 2 of 4   Added the Auction House helper."
fi

# ---------------------------------------------------------------- config
if [ -f "$CONFIG" ]; then
  echo "Keeping existing $CONFIG"
else
  NAME="$NAME_ARG"
  if [ -z "$NAME" ]; then NAME="$(scutil --get ComputerName 2>/dev/null || hostname -s 2>/dev/null || echo scanner)"; fi
  SERVER="${SERVER_ARG:-$DEFAULT_SERVER}"
  SERVER="${SERVER%/}"
  case "$SERVER" in http://*|https://*) ;; *) SERVER="$DEFAULT_SERVER" ;; esac
  TOKEN="$TOKEN_ARG"
  umask 077
  "$PY" "$HERE/enroll.py" "$SERVER" "$NAME" "$CONFIG" "$TOKEN"
  chmod 600 "$CONFIG" 2>/dev/null || true
fi

# ---------------------------------------------------------------- launch
echo
echo "  Step 4 of 4   Finished."
echo
echo "  Open the game and open the Auction House."
echo "  The scan starts on its own."
echo "  When it finishes, type /reload once."
if [ "$MENU" = 1 ] && [ "$NO_LAUNCH" = 0 ]; then
  echo
  read -r -p "  Press Enter to close. " _ || true
fi
if [ "$NO_LAUNCH" = 1 ]; then
  echo "Companion not started (--no-launch). Start it later with: $PY -m companion.uploader"
  exit 0
fi
echo
echo "Starting the companion uploader. Leave this window open while you play. Ctrl+C stops it."
cd "$ROOT" || exit 1
exec "$PY" -m companion.uploader

