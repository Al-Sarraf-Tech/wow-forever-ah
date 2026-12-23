"""Fetch a per-install upload key and write companion.json. Never prints the key."""
from __future__ import annotations

import json
import sys
import urllib.request


def main() -> int:
    server = (sys.argv[1] if len(sys.argv) > 1 else "").strip().rstrip("/")
    name = (sys.argv[2] if len(sys.argv) > 2 else "").strip()[:64] or "scanner"
    config = sys.argv[3] if len(sys.argv) > 3 else ""
    token = (sys.argv[4] if len(sys.argv) > 4 else "").strip()
    if not server.startswith(("http://", "https://")):
        server = "https://forever-ah.appnest.cc"
    if not token:
        req = urllib.request.Request(
            server + "/api/v1/enroll",
            data=json.dumps({"name": name}).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "forever-ah-installer/1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                token = (json.loads(resp.read().decode()).get("token") or "").strip()
            if token:
                print("  Step 3 of 4   This computer is connected.")
            else:
                print("  Step 3 of 4   Not connected yet. The addon is still installed.")
        except Exception:  # noqa: BLE001
            print("  Step 3 of 4   Not connected yet. The addon is still installed.")
            token = ""
    body = {"server": server, "token": token, "contributor": name, "interval": 15, "paths": []}
    with open(config, "w", encoding="utf-8") as handle:
        json.dump(body, handle, indent=2)
        handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
