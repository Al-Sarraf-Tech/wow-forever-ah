# WoW Forever AH

[![CI](https://github.com/jalsarraf0/wow-forever-ah/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jalsarraf0/wow-forever-ah/actions/workflows/ci.yml)
[![Security](https://github.com/jalsarraf0/wow-forever-ah/actions/workflows/security.yml/badge.svg?branch=main)](https://github.com/jalsarraf0/wow-forever-ah/actions/workflows/security.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A live Auction House price ticker for WoW Forever, fed by players' own scans. It includes the `ForeverAHScanner` addon, a desktop companion that uploads prices, and a server with a dashboard.

- Live dashboard: https://auction.appnest.cc
- Downloads: [ForeverAHScanner.zip](https://auction.appnest.cc/download/ForeverAHScanner.zip) and [forever-ah-companion.zip](https://auction.appnest.cc/download/forever-ah-companion.zip)

## How it works

1. You scan the Auction House in game, with `ForeverAHScanner` or with Auctionator, TSM or Goonberg.
2. WoW writes the scan to a SavedVariables file when you `/reload`, log out or quit.
3. The companion watches that folder and uploads only the price data to the server.
4. The dashboard shows the combined prices. You choose how often it refreshes: 5s, 10s, 15s, 30s, 45s, 1m, 2m, 5m, 10m, 15m, 30m, Hourly (Standard), 2h, 4h, 6h, 8h, 12h or 1 Day.

The dashboard also has a contributor leaderboard and Discord price alerts. An alert posts to a Discord webhook when an item's lowest buyout drops to or below your price.

## What to install

| You want to... | Install | Needs Python? |
|---|---|---|
| Run the simplest companion | **Rust companion**: one `forever-ah-companion` binary from the [Releases](https://github.com/jalsarraf0/wow-forever-ah/releases) page, or built with `cargo` | No |
| Read every line of the companion before running it | **Python companion** ([forever-ah-companion.zip](https://auction.appnest.cc/download/forever-ah-companion.zip)): plain Python, standard library only | Yes, Python 3.9+ |
| Keep using Auctionator, TSM or Goonberg | Either companion. Both read `Auctionator.lua`, `TradeSkillMaster.lua` and `GoonbergShare.lua`; no addon switch needed | Depends on companion |
| Get the fastest targeted scans | The `ForeverAHScanner` addon ([ForeverAHScanner.zip](https://auction.appnest.cc/download/ForeverAHScanner.zip)) plus either companion. It adds `/fah watch` watchlist scans and guild price sync | Depends on companion |

The Rust and Python companions produce the same uploads from the same files.

Supported SavedVariables files:

| File | Addon |
|---|---|
| `ForeverAHScanner.lua` | ForeverAHScanner (this repo) |
| `Auctionator.lua` | Auctionator |
| `TradeSkillMaster.lua` | TradeSkillMaster |
| `GoonbergShare.lua` | Goonberg (`/goon share` export) |

## Get the files

```
git clone https://github.com/jalsarraf0/wow-forever-ah.git
cd wow-forever-ah
```

Or use GitHub's "Download ZIP" and unzip it. The installers below are a small menu: Install, Remove, or Quit. Install finds the game, copies the addon, connects this computer, and starts the companion. The player does not type a key or a server address. Leave the companion window open while you play.

## Install on Windows

1. Get the code (above). Optional: install [Python 3.9+](https://www.python.org/downloads/) and tick "Add python.exe to PATH".
2. Double-click `installers\install-windows.bat`.
3. If Windows SmartScreen shows "Windows protected your PC", click **More info**, then **Run anyway**. Only do this for files you downloaded from this repository.

The installer looks for WoW Forever in:
- `C:\Program Files (x86)\World of Warcraft\_forever_`
- `C:\Program Files\World of Warcraft\_forever_`
- `C:\World of Warcraft\_forever_`, `D:\World of Warcraft\_forever_`, `D:\Games\World of Warcraft\_forever_`, `E:\World of Warcraft\_forever_`, `E:\Games\World of Warcraft\_forever_`

If it doesn't find your install, it asks for the path.

Manual install:
1. Copy `addon\ForeverAHScanner` into `C:\Program Files (x86)\World of Warcraft\_forever_\Interface\AddOns\`.
2. Python companion: open Command Prompt in the repo folder and run `py -3 -m companion.uploader`.
3. Rust companion: download `forever-ah-companion-windows-x64.zip` from Releases, unzip it, and double-click `forever-ah-companion.exe`.

SavedVariables end up in `...\World of Warcraft\_forever_\WTF\Account\<ACCOUNT>\SavedVariables\`.

## Install on macOS

1. Get the code (above). Optional: install Python from python.org or run `brew install python`.
2. Double-click `installers/install-mac.command` in Finder.
3. If Gatekeeper blocks it ("cannot be opened because it is from an unidentified developer"), right-click the file, choose **Open**, then **Open** again. Or run `bash installers/install-mac.command` in Terminal.

The installer looks for WoW Forever in:
- `/Applications/World of Warcraft/_forever_`
- `~/Applications/World of Warcraft/_forever_`

Manual install:
1. Copy `addon/ForeverAHScanner` into `/Applications/World of Warcraft/_forever_/Interface/AddOns/`.
2. Python companion: in Terminal, `cd` to the repo folder and run `python3 -m companion.uploader`.
3. Rust companion: download `forever-ah-companion-macos-arm64.tar.gz` (Apple Silicon) or `forever-ah-companion-macos-x64.tar.gz` (Intel), extract it, then run `chmod +x forever-ah-companion && ./forever-ah-companion`. If Gatekeeper blocks the binary, run `xattr -d com.apple.quarantine forever-ah-companion` first.

SavedVariables end up in `/Applications/World of Warcraft/_forever_/WTF/Account/<ACCOUNT>/SavedVariables/`.

## Install on Linux

1. Get the code (above). Optional: install `python3` with your package manager.
2. Run `./installers/install-linux.sh` (or `bash installers/install-linux.sh`).

The installer searches your home folder for `World of Warcraft/_forever_`, which covers the usual Wine, Lutris, Bottles, Steam/Proton and Battle.net locations:

| Setup | WoW Forever folder |
|---|---|
| Lutris | `~/Games/battlenet/drive_c/Program Files (x86)/World of Warcraft/_forever_` |
| Wine | `~/.wine/drive_c/Program Files (x86)/World of Warcraft/_forever_` |
| Steam / Proton | `~/.local/share/Steam/steamapps/compatdata/<id>/pfx/drive_c/Program Files (x86)/World of Warcraft/_forever_` |
| Bottles (Flatpak) | `~/.var/app/com.usebottles.bottles/data/bottles/bottles/<bottle>/drive_c/Program Files (x86)/World of Warcraft/_forever_` |

If your WoW is on another drive, pass it directly: `./installers/install-linux.sh --wow "/path/to/World of Warcraft/_forever_"`

Manual install:
1. Copy `addon/ForeverAHScanner` into your `_forever_/Interface/AddOns/` folder (see the table above).
2. Python companion: run `python3 -m companion.uploader` from the repo folder.
3. Rust companion: download `forever-ah-companion-linux-x64.tar.gz`, extract it, and run `chmod +x forever-ah-companion && ./forever-ah-companion`.

SavedVariables end up in `<WoW Forever folder>/WTF/Account/<ACCOUNT>/SavedVariables/`.

### Build the Rust companion yourself

```
cd companion-rs
cargo build --release
./target/release/forever-ah-companion --help
```

### Installer options

All three installers accept the same options: `--wow PATH`, `--name NAME`, `--server URL`, `--token KEY`, `--skip-addon`, `--no-launch` and `--yes` (never prompt).

### After installing

1. Start WoW Forever and make sure ForeverAHScanner (or your AH addon) is enabled in the AddOns list on the character screen.
2. Open the Auction House and type `/fah scan` (Auctionator/TSM: run their normal full scan).
3. Type `/reload`. WoW only writes SavedVariables on `/reload`, logout or quit, so the companion can't see a scan until then.

## Quick troubleshooting

- **Companion says it found no files or no new data:** type `/reload` in game (or log out). Run `--list-paths` to see which SavedVariables folders the companion checks, and point it at yours with `--path` (Python) or `--saved-vars` (Rust) if it isn't listed.
- **Addon missing in game:** confirm the folder is named exactly `ForeverAHScanner` inside `_forever_/Interface/AddOns/`, and enable it (plus "Load out of date AddOns" if shown) on the character screen.
- **Uploads rejected (401/403):** the server requires an API key. Re-run the installer or `--setup` (Python) / `--init` (Rust) and enter the key you were given.

## ForeverAHScanner commands

| Command | What it does |
|---|---|
| `/fah scan` | Full Auction House scan. Blizzard allows one full scan every 15 minutes. |
| `/fah watch` | Scan only the items on your watchlist. |
| `/fah add <item>` / `/fah remove <item>` | Add or remove a watchlist item (name or id). |
| `/fah list` | Show the watchlist. |
| `/fah preset` | Add the WoW Forever Phase 1 raid watchlist. |
| `/fah status` | Show market, cooldown and data status. |
| `/fah clear` | Delete saved price data. |
| `/fah auto on\|off` | Full scan automatically when the AH opens (default on). |
| `/fah auto watch on\|off` | Watchlist scan automatically when the AH opens. |
| `/fah neutral [on\|off\|auto]` | Override Neutral AH mode, or return to auto-detect (default). Booty Bay, Gadgetzan and Everlook are detected from the 25% deposit rate. |
| `/fah tooltip [on\|off]` | Show scanned prices on item tooltips (default on). |
| `/fah ruleset <name>` | Override the ruleset in the market key (for example `PvP`). |
| `/fah sync on\|off` | Share prices with guildmates over the guild addon channel. |

`/foreverah` works the same as `/fah`.

Market keys look like `<region> <ruleset> - <faction>`, for example `US PvP - Horde` or `US PvP - Neutral AH`.

## Companion options

```
python3 -m companion.uploader --list-paths      # show detected SavedVariables folders
python3 -m companion.uploader --once --dry-run  # parse and show what would be uploaded
python3 -m companion.uploader --status
python3 -m companion.uploader --setup           # change server URL / API key

./forever-ah-companion --help                   # Rust companion options
./forever-ah-companion --once --dry-run
```

Command-line flags override `companion.json`. You can also set `FAH_SERVER`, `FAH_TOKEN` or `INGEST_API_KEY`.

## Privacy and security

```
  Player's computer                                   |  Server
                                                      |
  +------------------+   writes on /reload, logout    |
  | WoW client       | ----------------------------+  |
  | + AH addon       |                             v  |
  +------------------+                  +------------------------+
                                        | SavedVariables/*.lua   |
                                        +-----------+------------+
                                                    | read-only
                                                    v
                                        +------------------------+
                                        | Companion              |
                                        | prices-only parser     |
                                        | (Lua is never executed)|
                                        +-----------+------------+
                                                    | HTTPS POST /api/v1/ingest
  ==================================================|==========================  trust boundary
                                                    v
                                        +------------------------+
                                        | API: key check, size   |
                                        | and rate limits        |
                                        +-----------+------------+
                                                    v
                                        +------------------------+
                                        | Database (SQLite /     |
                                        | Postgres)              |
                                        +-----------+------------+
                                                    v
                                        +------------------------+
                                        | Dashboard + read-only  |
                                        | SSE price stream       |
                                        +------------------------+
```

The addon and companion only handle public Auction House prices: item ids, prices, quantities and scan times.

- The addon saves only prices, your watchlist and settings to `ForeverAHScannerDB` ([addon/ForeverAHScanner/ForeverAHScanner.lua](addon/ForeverAHScanner/ForeverAHScanner.lua)). It does not save character names, gold, bags, mail or chat.
- Guild sync sends price snapshots to guildmates. Sender names are only held in memory to skip your own messages, and are never saved.
- The companion reads only these four files: `ForeverAHScanner.lua`, `Auctionator.lua`, `TradeSkillMaster.lua` and `GoonbergShare.lua` ([companion/uploader.py](companion/uploader.py)).
- `GoonbergTerminal.lua` contains personal data and is never opened ([companion/parsers/base.py](companion/parsers/base.py), `PRIVATE_FILES`).
- From `TradeSkillMaster.lua` it reads only AuctionDB market price tables. It skips character-scope data, accounting (sales, purchases, income, expenses), gold, mail and bags ([companion/parsers/tsm.py](companion/parsers/tsm.py)).
- SavedVariables files are parsed as text. No Lua code is executed ([companion/parsers/lua_parser.py](companion/parsers/lua_parser.py)).
- Each companion identifies itself with a random id, not your account, character or computer name.
- `companion.json` can hold an API key. It is created readable only by your user on macOS and Linux, and it is git-ignored.

### Audit map for security reviewers

| Area | File(s) |
|---|---|
| Python SavedVariables parsers (safe Lua-table parser, per-addon price extraction) | [`companion/parsers/`](companion/parsers/) |
| Rust parsers and Lua parser | [`companion-rs/src/parsers.rs`](companion-rs/src/parsers.rs), [`companion-rs/src/lua.rs`](companion-rs/src/lua.rs) |
| File discovery, upload, config | [`companion/uploader.py`](companion/uploader.py), [`companion-rs/src/uploader.rs`](companion-rs/src/uploader.rs) |
| API key checks | [`server/auth.py`](server/auth.py) |
| Discord webhook validation and delivery | [`server/alerts.py`](server/alerts.py) |
| HTTP routes, ingest limits | [`server/app.py`](server/app.py) |
| Production container | [`server/Dockerfile`](server/Dockerfile) |
| CI, security scans, releases | [`.github/workflows/`](.github/workflows/) |

### What this project never does

- Never reads WoW process memory, and never injects DLLs or hooks the game. The only input is SavedVariables files on disk.
- Never runs `eval`/`exec` or any interpreter on Lua files. Both companions use a safe recursive-descent parser for Lua table literals; function calls are rejected.
- Never opens `GoonbergTerminal.lua`.
- Compares API keys in constant time (`hmac.compare_digest`).
- Accepts alert webhooks only from a strict Discord-only HTTPS allowlist, never follows redirects on webhook posts, and masks webhook tokens in API responses.
- Runs the production container as a non-root user (`uid 10001`).
- Gives GitHub Actions workflows least privilege (`contents: read`; only the release publishing job gets `contents: write`), and never runs the self-hosted runner on untrusted fork pull requests.
- Runs `gitleaks`, `bandit`, `pip-audit` and `cargo-audit` on every push to `main` and weekly, gets dependency updates from Dependabot, and publishes `SHA256SUMS.txt` with every release.

Full details: [SECURITY.md](SECURITY.md).

## Self-hosting

```
cp .env.example .env      # optional: set INGEST_API_KEY so only approved uploaders can post
docker compose up -d --build
curl http://localhost:8765/health
```

To offer the download buttons, build the packages with `scripts/package_addon.sh` and `scripts/package_companion.sh`.

The defaults are in [.env.example](.env.example). The main settings are `AH_PORT`, `AH_BIND`, `INGEST_API_KEY` / `INGEST_API_KEYS`, `TICKER_INTERVAL_SEC`, `DATABASE_URL` (optional Postgres) and `BLIZZARD_CLIENT_ID` / `BLIZZARD_CLIENT_SECRET` (optional hourly baseline).

Kubernetes manifests are in [`k8s/`](k8s/).

## API

| Endpoint | Description |
|---|---|
| `GET /health` | Server status |
| `GET /api/v1/markets` | Known markets |
| `GET /api/v1/ticker?market=&watchlist=&q=&limit=&sort=` | Current prices |
| `GET /api/v1/ticker/stream?interval=` | Live updates (Server-Sent Events). `interval` is in seconds, 5 to 86400 |
| `GET /api/v1/movers` | Biggest price changes |
| `GET /api/v1/items/{id}` | Price history for one item |
| `GET /api/v1/contributors` | Contributor leaderboard |
| `GET\|POST /api/v1/watchlist` | Read or update the shared watchlist (POST needs the ingest key) |
| `POST /api/v1/ingest` | Upload price snapshots (needs the ingest key if one is set) |
| `GET\|POST /api/v1/alerts`, `DELETE /api/v1/alerts/{id}` | Discord price alerts (needs the ingest key) |

## Tests

```
python -m pytest -q tests
cd companion-rs && cargo test
```

## The board

Open https://auction.appnest.cc. The market list has every ruleset: Normal, PvP, Roleplay and Roleplay PvP, each with Alliance, Horde and the neutral house.

**You keep** is the price after the auction house cut. Alliance and Horde take 5%. The neutral house takes 15%. The cut is the same on every ruleset. Spreads compare what a seller keeps, not the raw listing.

## Support

The project is free. If it helps you, a tip is welcome and never required.

Mail gold in game to **Aludra Vashai** on PvP.

These are the receive addresses on the author's Ledger:

| Coin | Address |
|---|---|
| Bitcoin | `bc1qzg99rp7pz9t38z82e8xzwf0762l25uwffw7478` |
| Ethereum, Base, Polygon, Arbitrum, BSC, Avalanche, Cronos | `0xdc0c587e811330C11e3E80caaB1961FA85Cadd81` |
| Litecoin | `ltc1q5mme730eyw9lrsjfclwafmvz76tv0n3vn5h6xn` |
| Dogecoin | `DHyYBJGpKVp7Frjw1FeCahSaCZ2coEmtG9` |
| Bitcoin Cash | `qr0uvrcu68a42d8egmd86kgrzwqw56a92ulru43ver` |
| Solana | `HrCsFqbJddT3Wo5tz8h68d6Y8WQpNppMLGZFizLxxRrt` |
| XRP | `rUyRSXTFNfC8mHtxNMA2MRy7MPWHf5gSWm` |
| Tron | `TDEB8UneK7TYhopQz7aiaR9Ey13fzSYjiC` |
| Stellar | `GDQBKTQTXPIXFQM37ZZY2Z3COMTWPOLC5C7OBRA7WT5SRMMJQBWTFLTG` |
| Algorand | `IUZJ6VN4EC4KDTQYYKXDIZPCWE3SBC3CWNW2HDL6PKQQQ2EGUSWFD2GXKU` |

You can also sponsor the project on [GitHub Sponsors](https://github.com/sponsors/jalsarraf0).

## License

[MIT](LICENSE).

World of Warcraft is a trademark of Blizzard Entertainment, Inc. This project is not affiliated with or endorsed by Blizzard Entertainment. It is a non-commercial community project.
