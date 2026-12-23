"""Discord webhook price alerts for the WoW Forever AH server.

MIT License.

SSRF safety: alert webhooks are *only* accepted when they are HTTPS Discord webhook URLs
matching ``WEBHOOK_RE``. Anything else (other hosts, http://, IP literals, credentials,
ports, query strings, fragments) is rejected, and outbound posts never follow redirects.

Environment:
  ALERTS_DISABLED=1        skip alert evaluation after ingests
  ALERT_SITE_URL           link included in the Discord embed (default https://forever-ah.appnest.cc)
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

log = logging.getLogger("wow_forever_ah.alerts")

WEBHOOK_RE = re.compile(r"^https://(?:ptb\.|canary\.)?(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9._-]+$")
SITE_URL = os.environ.get("ALERT_SITE_URL", "https://forever-ah.appnest.cc")
DEFAULT_COOLDOWN_SEC = 900
MIN_COOLDOWN_SEC = 60
MAX_COOLDOWN_SEC = 30 * 86400
MAX_ALERTS = int(os.environ.get("MAX_ALERTS", "500"))
POST_TIMEOUT_SEC = 10


class AlertError(ValueError):
    """Invalid alert rule. ``status_code`` is the HTTP status the API should return."""

    def __init__(self, detail: str, status_code: int = 422):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def is_valid_webhook(url: Any) -> bool:
    if not isinstance(url, str) or len(url) > 300:
        return False
    return WEBHOOK_RE.fullmatch(url) is not None


def validate_webhook(url: Any) -> str:
    if not is_valid_webhook(url):
        raise AlertError("webhook_url must be an https Discord webhook URL "
                         "(https://discord.com/api/webhooks/<id>/<token>)", 400)
    return url  # type: ignore[return-value]


def mask_webhook(url: str) -> str:
    """'https://discord.com/api/webhooks/12345/abc' -> 'https://discord.com/api/webhooks/12345/***'."""
    m = re.match(r"^(https://[^/]+/api/webhooks/\d+)/", str(url or ""))
    if not m:
        return "***"
    return m.group(1) + "/***"


def money_gsc(copper: Optional[int]) -> str:
    if copper is None:
        return "n/a"
    c = int(copper)
    g, rem = divmod(abs(c), 10000)
    s, k = divmod(rem, 100)
    parts = []
    if g:
        parts.append(f"{g}g")
    if g or s:
        parts.append(f"{s}s")
    parts.append(f"{k}c")
    return ("-" if c < 0 else "") + " ".join(parts)


def effective_price(mn: Optional[int], mkt: Optional[int]) -> Optional[int]:
    """Item price used for alerts: ``min`` buyout, or ``mkt`` when min is missing/0."""
    if mn:
        return int(mn)
    if mkt:
        return int(mkt)
    return None


def build_payload(rule: dict, price: int, market: str, item_name: Optional[str]) -> dict:
    name = item_name or rule.get("item_name") or f"Item {rule.get('item_id')}"
    return {
        "username": "Forever AH Alerts",
        "allowed_mentions": {"parse": []},
        "embeds": [{
            "title": f"\U0001F4B0 {name} is at or below your alert price",
            "url": SITE_URL,
            "color": 0xFFB000,
            "fields": [
                {"name": "Item", "value": f"{name} ({rule.get('item_id')})", "inline": True},
                {"name": "Market", "value": str(market), "inline": True},
                {"name": "Current price", "value": money_gsc(price), "inline": True},
                {"name": "Alert threshold", "value": f"\u2264 {money_gsc(rule.get('below_copper'))}", "inline": True},
            ],
            "footer": {"text": "WoW Forever AH \u00b7 " + SITE_URL},
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }],
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def post_webhook(url: str, payload: dict, timeout: float = POST_TIMEOUT_SEC) -> int:
    """POST a JSON payload to a *validated* Discord webhook. Returns the HTTP status."""
    if not is_valid_webhook(url):  # defence in depth: never send to an unvalidated URL
        raise AlertError("refusing to post to a non-Discord webhook URL", 400)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "wow-forever-ah-alerts/1.0"})
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


def _market_matches(rule_market: Optional[str], market: str) -> bool:
    if not rule_market or rule_market == "*":
        return True
    rm, mk = rule_market.strip().lower(), market.strip().lower()
    return rm == mk or mk.startswith(rm + " - ")


def _rule_matches_item(rule: dict, row: dict) -> bool:
    rid = str(rule.get("item_id") or "").strip().lower()
    key = str(row.get("item_key") or "").lower()
    if rid and (rid == key or ("name:" + rid) == key):
        return True
    rname = (rule.get("item_name") or "").strip().lower()
    name = (row.get("name") or (key[5:] if key.startswith("name:") else "")).strip().lower()
    return bool(rname and name and rname == name) or bool(rid and name and rid == name)


def evaluate_alerts(store: Any, now: Optional[int] = None,
                    poster: Optional[Callable[[str, dict], int]] = None) -> dict:
    """Check all enabled rules against current prices and fire Discord webhooks.

    A rule fires at most once per cooldown window: the trigger slot is claimed atomically in the
    DB (``claim_alert``) before posting, so concurrent ingests cannot double-fire.
    """
    now = int(now or time.time())
    poster = poster or post_webhook
    summary = {"checked": 0, "fired": 0, "failed": 0, "errors": []}
    rules = store.list_alerts(include_secret=True, enabled_only=True)
    if not rules:
        return summary
    prices = store.latest_prices()
    for rule in rules:
        summary["checked"] += 1
        best = None
        for row in prices:
            if not _market_matches(rule.get("market"), row["market"]) or not _rule_matches_item(rule, row):
                continue
            p = effective_price(row.get("min"), row.get("mkt"))
            if p is None or p > int(rule["below_copper"]):
                continue
            if best is None or p < best[0]:
                best = (p, row)
        if best is None:
            continue
        cooldown = max(MIN_COOLDOWN_SEC, int(rule.get("cooldown_sec") or DEFAULT_COOLDOWN_SEC))
        if not store.claim_alert(int(rule["id"]), now, cooldown):
            continue
        price, row = best
        name = row.get("name") or rule.get("item_name")
        try:
            status = poster(rule["webhook_url"], build_payload(rule, price, row["market"], name))
            ok = 200 <= int(status) < 300
        except Exception as e:  # noqa: BLE001
            ok, status = False, type(e).__name__
        if ok:
            summary["fired"] += 1
            log.info("alert %s fired for %s on %s", rule["id"], rule.get("item_id"), row["market"])
        else:
            summary["failed"] += 1
            summary["errors"].append({"id": rule["id"], "status": status})
            log.warning("alert %s webhook post failed: %s", rule["id"], status)  # never log URL/token
    return summary


_eval_lock = threading.Lock()


def _run_eval(store: Any) -> None:
    try:
        evaluate_alerts(store)
    except Exception as e:  # noqa: BLE001
        log.warning("alert evaluation failed: %s", e)


def schedule_evaluation(store: Any) -> Optional[threading.Thread]:
    """Run evaluate_alerts in a daemon thread (non-blocking for the ingest request)."""
    if os.environ.get("ALERTS_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
        return None

    def run():
        if _eval_lock.acquire(blocking=False):
            try:
                _run_eval(store)
            finally:
                _eval_lock.release()
            return
        # Another evaluation is in flight; wait for it, then re-check with the newest prices.
        with _eval_lock:
            _run_eval(store)

    t = threading.Thread(target=run, name="fah-alerts", daemon=True)
    t.start()
    return t


__all__ = ["WEBHOOK_RE", "AlertError", "is_valid_webhook", "validate_webhook", "mask_webhook", "money_gsc",
           "effective_price", "build_payload", "post_webhook", "evaluate_alerts", "schedule_evaluation",
           "DEFAULT_COOLDOWN_SEC", "MIN_COOLDOWN_SEC", "MAX_COOLDOWN_SEC", "MAX_ALERTS"]
