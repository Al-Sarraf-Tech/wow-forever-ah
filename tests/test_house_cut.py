"""Auction house cut and chunked ingest."""
from __future__ import annotations

import gzip
import json

from server.storage import after_house_cut, house_cut_percent
from companion.uploader import chunk_payload


def test_house_cut_is_five_percent_on_every_faction_ruleset():
    for ruleset in ("Normal", "PvP", "Roleplay", "Roleplay PvP"):
        for house in ("Alliance", "Horde"):
            market = f"US {ruleset} - {house}"
            assert house_cut_percent(market) == 5
            assert after_house_cut(10000, market) == 9500


def test_neutral_cut_is_fifteen_percent_on_every_ruleset():
    for ruleset in ("Normal", "PvP", "Roleplay", "Roleplay PvP"):
        market = f"US {ruleset} - Neutral AH"
        assert house_cut_percent(market) == 15
        assert after_house_cut(10000, market) == 8500


def test_chunk_payload_keeps_a_small_snapshot_whole():
    payload = {
        "source": "custom",
        "contributor": "suite",
        "built": 1,
        "snapshot_hash": "abc",
        "markets": {"US PvP - Horde": {"items": {"1": {"mkt": 10}}}},
    }
    parts = chunk_payload(payload, "abc")
    assert parts == [payload]


def test_chunk_payload_splits_and_counts_one_scan():
    items = {str(i): {"mkt": i, "h": [[1, i, i, 1, 1]] * 30} for i in range(400)}
    payload = {
        "source": "auctionator",
        "contributor": "suite",
        "built": 1,
        "snapshot_hash": "filehash",
        "markets": {"US Normal - Alliance": {"items": items}},
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    assert len(raw) > 64 * 1024
    parts = chunk_payload(payload, "filehash", max_bytes=64 * 1024)
    assert len(parts) > 1
    assert parts[-1]["chunk"]["index"] == len(parts) - 1
    assert parts[-1]["chunk"]["count"] == len(parts)
    assert all(len(gzip.compress(json.dumps(p).encode())) < len(raw) for p in parts)
