#!/usr/bin/env bash
# Run the full wow-forever-ah CI suite locally (same checks as .github/workflows/ci.yml).
#
#   ./scripts/ci-local.sh                                   # on a machine with the tools installed
#   docker compose -f docker-compose.ci.yml run --rm ci     # inside the all-in-one CI image
#
# Steps: ruff, pytest, dashboard JS, shellcheck, rust, packaging.
# Fails fast: the first failing step stops the run with a non-zero exit code.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

step=0
total=6
header() {
  step=$((step + 1))
  printf '\n=== [%d/%d] %s ===\n' "$step" "$total" "$1"
}
skip() { printf 'SKIP: %s\n' "$1"; }
need() {
  if ! command -v "$1" >/dev/null 2>&1; then
    printf 'ERROR: required tool not found: %s\n' "$1" >&2
    exit 1
  fi
}

# Prefer the repo virtualenv when it exists and has pytest; otherwise use python3 (CI image, runners).
if [[ -z "${PYTHON:-}" && -x "$ROOT/.venv/bin/python" ]] \
   && "$ROOT/.venv/bin/python" -c "import pytest" 2>/dev/null; then
  PYTHON="$ROOT/.venv/bin/python"
fi
PYTHON="${PYTHON:-python3}"

header "Ruff (ruff check server companion tests)"
if command -v ruff >/dev/null 2>&1; then
  ruff check server companion tests
else
  if ! "$PYTHON" -c "import ruff" >/dev/null 2>&1; then
    echo "ERROR: ruff is not installed" >&2
    exit 1
  fi
  "$PYTHON" -m ruff check server companion tests
fi

header "Python tests (pytest -q tests/)"
"$PYTHON" -c "import pytest" 2>/dev/null || { echo "ERROR: pytest is not installed for $PYTHON" >&2; exit 1; }
echo "Using $PYTHON"
"$PYTHON" -m pytest -q -p no:cacheprovider tests/

header "Dashboard JS syntax (node --check server/static/app.js)"
need node
if [[ -f server/static/app.js ]]; then
  node --check server/static/app.js
  echo "OK: server/static/app.js parses"
else
  echo "ERROR: server/static/app.js not found" >&2
  exit 1
fi

header "Shell script linting (shellcheck)"
need shellcheck
sh_files=()
for f in scripts/*.sh installers/*.sh installers/*.command companion/installers/*.sh; do
  [[ -f "$f" ]] && sh_files+=("$f")
done
if (( ${#sh_files[@]} )); then
  shellcheck "${sh_files[@]}"
  printf 'OK: shellcheck clean (%s)\n' "${sh_files[*]}"
else
  skip "no shell scripts found"
fi

header "Rust companion (companion-rs/)"
if [[ -f companion-rs/Cargo.toml ]]; then
  need cargo
  (
    cd companion-rs
    echo "--- cargo fmt --check"
    cargo fmt --check
    echo "--- cargo clippy --all-targets -- -D warnings"
    cargo clippy --all-targets -- -D warnings
    echo "--- cargo test"
    cargo test
  )
else
  skip "companion-rs/Cargo.toml not present"
fi

header "Packaging dry-run (addon + Python companion zips)"
need unzip
tmp_out="$(mktemp -d)"
trap 'rm -rf "$tmp_out"' EXIT
# Build from a temporary copy so the dry-run never overwrites packages/ in the working tree.
cp -a addon companion scripts "$tmp_out/"
mkdir -p "$tmp_out/packages"
bash "$tmp_out/scripts/package_addon.sh" >/dev/null
OUT_DIR="$tmp_out/packages" bash "$tmp_out/scripts/package_companion.sh" >/dev/null
"$PYTHON" - "$tmp_out/packages/ForeverAHScanner.zip" "$tmp_out/packages/forever-ah-companion.zip" <<'PY'
import sys, zipfile
for path in sys.argv[1:]:
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            sys.exit(f"ERROR: corrupt entry {bad} in {path}")
        names = z.namelist()
        if not names:
            sys.exit(f"ERROR: {path} is empty")
    print(f"OK: {path.rsplit('/', 1)[-1]} built ({len(names)} entries)")
PY
if ! unzip -l "$tmp_out/packages/ForeverAHScanner.zip" | grep -q "ForeverAHScanner/ForeverAHScanner.toc"; then
  echo "ERROR: ForeverAHScanner.zip is missing ForeverAHScanner/ForeverAHScanner.toc" >&2
  exit 1
fi

printf '\n=== All CI checks passed ===\n'
