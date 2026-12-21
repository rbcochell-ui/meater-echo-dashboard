"""Self-check for meater_echo.py (stdlib only, no frameworks)."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from meater_echo import (
    MeaterCloudClient,
    c_to_f,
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
            assert "Keep Echo Awake" in html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["mode"] == "mock"
            assert len(data["devices"]) == 1
            assert data["devices"][0]["cook_name"] == "Smoked Brisket Flat (Demo)"
    finally:
        server.shutdown()
        server.server_close()

    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    run_checks()
