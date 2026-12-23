# Forever AH: rules for agents

This repo is the WoW Forever Auction House addon, the desktop companion, and the
price server. Players are not technical. Installers must stay a plain menu.

## What a player does

Double-click the installer. The screen says Forever AH and offers three choices:

1. Install
2. Remove
3. Quit

Install finds the game, copies ForeverAHScanner, asks the server for an upload
key, and starts the companion. The player never types a key, a server URL, or a
contributor name. After that they open the Auction House in game. The scan
starts on its own. They type `/reload` once when it finishes.

Remove runs the matching uninstaller. It deletes the addon, its saved prices,
and `companion.json`. It does not delete WoW.

## Hard rules

1. Never print, commit, or paste an upload key, `companion.json`, or `.env`.
   The key is issued by `POST /api/v1/enroll` and stored only as a hash.
2. Never put a key in git. Both GitHub remotes are public:
   `jalsarraf0/wow-forever-ah` and `Al-Sarraf-Tech/wow-forever-ah`.
3. Installer text stays in plain language. No "token", "ingest", "API key",
   or "companion.json" on the screen a player sees.
4. The enroll request must send `User-Agent: forever-ah-installer/1`.
   Cloudflare rejects the default Python user agent.
5. Do not restart the owner's real WoW client. Test installs belong in the
   throwaway VMs `fah-linux-test` and `fah-windows-test` on the NVMe array.
6. Docker for this server stays in the git checkout on Amarillo. Do not put
   its data on the OS disk.

## Layout

| Path | What it is |
|---|---|
| `addon/ForeverAHScanner` | In-game scanner. Opening the Auction House starts a full scan. |
| `companion/` | Python uploader. Reads SavedVariables and posts prices. |
| `companion-rs/` | Same uploader as one binary. |
| `installers/install-*.sh` `*.bat` `*.command` | The menu the player runs. |
| `installers/uninstall-*` | Remove. |
| `installers/enroll.py` | Asks the server for a key. Shared by all three installers. |
| `server/` | FastAPI site at https://auction.appnest.cc |

The only public name is https://auction.appnest.cc. The board people see
is the PVP terminal at `/docker/auctionhouse`. Uploads on that same name are
proxied to this server. Do not publish `forever-ah` or `auctionhouse` again.

## Checks

From the repo root:

```bash
python3 -m pytest -q -p no:cacheprovider tests/
ruff check server companion tests
bash -n installers/install-linux.sh installers/install-mac.command installers/uninstall-linux.sh
```

A new enroll key is proven when a bad ingest with that key returns 422, and
the same ingest with no key returns 401. Do not print the key.

## Commits

Conventional messages. No AI co-author trailer. Push `main` to both `origin`
and `org`.
