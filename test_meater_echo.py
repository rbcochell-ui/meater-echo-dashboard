"""Self-check for meater_echo.py (stdlib only, no frameworks)."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from meater_echo import (
    MeaterCloudClient,
    c_to_f,
    compute_pace,
    format_duration,
    make_handler,
    normalize_device,
)


def run_checks() -> None:
    # 1. Temperature conversion
    assert c_to_f(0.0) == 32.0
    assert c_to_f(100.0) == 212.0
    assert c_to_f(95.0) == 203.0
    assert c_to_f(None) is None

    # 2. Duration formatting including MEATER's -1 "unknown/calculating" sentinel
    assert format_duration(-1) == "Estimating..."
    assert format_duration(None) == "Estimating..."
    assert format_duration(0) == "0m"
    assert format_duration(45) == "45s"
    assert format_duration(125) == "2m"
    assert format_duration(5420) == "1h 30m"

    # 3. Device normalization with cook=None (idle probe)
    idle = normalize_device(
        {"id": "p1", "temperature": {"internal": 22.0, "ambient": 23.0}, "cook": None}
    )
    assert idle["has_cook"] is False
    assert idle["state"] == "Idle"
    assert idle["remaining_text"] == "Estimating..."
    assert idle["internal_f"] == 71.6

    # 4. Device normalization with active cook
    active = normalize_device(
        {
            "id": "p2",
            "temperature": {"internal": 75.0, "ambient": 110.0},
            "cook": {
                "name": "Pork Butt",
                "state": "Cooking",
                "temperature": {"target": 95.0, "peak": 75.0},
                "time": {"elapsed": 3600, "remaining": 5400},
            },
        }
    )
    assert active["has_cook"] is True
    assert active["cook_name"] == "Pork Butt"
    assert active["target_f"] == 203.0
    assert active["remaining_text"] == "1h 30m"
    assert active["elapsed_text"] == "1h 00m"
    assert 0 < active["progress_pct"] < 100

    # 5. Live HTTP server test in mock mode on an ephemeral port
    client = MeaterCloudClient(email="", password="", mock=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(client, "F"))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "MEATER Kitchen Monitor" in html
            assert "Pit Guard" in html
            assert "Awake: OFF" in html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["mode"] == "mock"
            assert len(data["devices"]) == 1
            assert data["devices"][0]["cook_name"] == "Smoked Brisket Flat (Demo)"
            assert len(data["devices"][0]["history"]) >= 2
    finally:
        server.shutdown()
        server.server_close()

    # 6. History recording deduplicates same timestamp and resets on new cook_id
    hist_client = MeaterCloudClient(email="", password="", mock=False)
    d1 = normalize_device(
        {
            "id": "probe-x",
            "temperature": {"internal": 50.0, "ambient": 105.0},
            "cook": {"id": "cook-A", "name": "Ribs", "state": "Started", "temperature": {"target": 95.0, "peak": 50.0}, "time": {"elapsed": 100, "remaining": 3000}},
            "updated_at": 1000,
        }
    )
    hist_client._record_history([d1], 1000)
    hist_client._record_history([d1], 1005)  # same updated_at -> no duplicate
    assert len(d1["history"]) == 1

    d2 = normalize_device(
        {
            "id": "probe-x",
            "temperature": {"internal": 52.0, "ambient": 106.0},
            "cook": {"id": "cook-A", "name": "Ribs", "state": "Started", "temperature": {"target": 95.0, "peak": 52.0}, "time": {"elapsed": 130, "remaining": 2970}},
            "updated_at": 1030,
        }
    )
    hist_client._record_history([d2], 1030)
    assert len(d2["history"]) == 2

    d3 = normalize_device(
        {
            "id": "probe-x",
            "temperature": {"internal": 25.0, "ambient": 25.0},
            "cook": {"id": "cook-B", "name": "Steak", "state": "Started", "temperature": {"target": 54.0, "peak": 25.0}, "time": {"elapsed": 10, "remaining": 1200}},
            "updated_at": 2000,
        }
    )
    hist_client._record_history([d3], 2000)
    assert len(d3["history"]) == 1

    # 7. Pace & stall detection
    climbing = [
        {"t": 1000, "internal_c": 65.0},
        {"t": 1600, "internal_c": 67.0},
    ]
    pace_up = compute_pace(climbing, target_c=95.0)
    assert pace_up["rate_c_per_10m"] == 2.0
    assert pace_up["rate_f_per_10m"] == 3.6
    assert pace_up["is_stalling"] is False

    stalled = [
        {"t": 1000, "internal_c": 71.0},  # ~160F
        {"t": 1660, "internal_c": 71.1},  # barely moved in 11 min
    ]
    pace_stall = compute_pace(stalled, target_c=95.0)
    assert pace_stall["is_stalling"] is True

    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    run_checks()
