"""Optional server-side price feeds for the WoW Forever AH ticker.

* ``blizzard_poller``   - hourly baseline from Blizzard's official Game Data API.
* ``public_bootstrap``  - opt-in read-only seed from public hourly market summaries.

Neither module is imported by ``server/app.py`` automatically; run them from the CLI
(``python -m server.feeds.blizzard_poller`` / ``python -m server.feeds.public_bootstrap``)
or call :func:`start_background_feeds` from a launcher.
"""
from __future__ import annotations

import asyncio

__all__ = ["start_background_feeds"]


def start_background_feeds() -> list[asyncio.Task]:
    """Start whichever feeds are enabled by environment variables (call inside a running loop)."""
    from . import blizzard_poller, public_bootstrap

    tasks: list[asyncio.Task] = []
    if blizzard_poller.is_enabled():
        tasks.append(asyncio.create_task(blizzard_poller.run_forever(), name="blizzard_poller"))
    else:
        blizzard_poller.log_disabled()
    if public_bootstrap.is_enabled():
        tasks.append(asyncio.create_task(public_bootstrap.run_forever(), name="public_bootstrap"))
    return tasks
