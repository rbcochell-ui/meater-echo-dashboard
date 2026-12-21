"""
MEATER Cloud -> Amazon Echo Show Live Dashboard
Zero-dependency Python 3 stdlib server for home LAN or cloud viewing in Echo Show Silk Browser.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

API_BASE = "https://public-api.cloud.meater.com/v1"
CACHE_TTL_SECONDS = 30  # MEATER recommends max 2 requests per 60s
HTTP_TIMEOUT_SECONDS = 15
MAX_HISTORY_POINTS = 1500  # ~12.5 hours at 30s intervals


def resolve_env_paths(base_dir: Path) -> list[Path]:
    """Check user-profile config first (keeps credentials out of C:\\Nova), then local .env."""
    return [Path.home() / ".meater-echo.env", base_dir / ".env"]


def load_dotenv(env_path: Path, override: bool = False) -> None:
    """Load KEY=VALUE pairs from a local .env file."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and (override or key not in os.environ):
            os.environ[key] = value


def c_to_f(celsius: float | None) -> float | None:
    if celsius is None:
        return None
    return round((celsius * 9.0 / 5.0) + 32.0, 1)


def format_duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "Estimating..."
    if seconds == 0:
        return "0m"
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m"
    return f"{secs}s"


def normalize_device(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a MEATER Cloud v1 device payload into a clean UI-ready dict."""
    temps = raw.get("temperature") or {}
    cook = raw.get("cook")
    internal_c = temps.get("internal")
    ambient_c = temps.get("ambient")

    if isinstance(cook, dict):
        cook_temps = cook.get("temperature") or {}
        cook_time = cook.get("time") or {}
        target_c = cook_temps.get("target")
        peak_c = cook_temps.get("peak")
        elapsed_s = cook_time.get("elapsed")
        remaining_s = cook_time.get("remaining")
        cook_id = str(cook.get("id") or "")
        cook_name = cook.get("name") or "Active Cook"
        cook_state = cook.get("state") or "Cooking"
    else:
        target_c = None
        peak_c = None
        elapsed_s = None
        remaining_s = None
        cook_id = ""
        cook_name = "Probe Connected (No Active Cook)"
        cook_state = "Idle"

    progress_pct = None
    if internal_c is not None and target_c is not None and target_c > 0:
        # Approximate visual progress from room temp (~20C / 68F) to target
        baseline_c = 20.0
        span = max(target_c - baseline_c, 1.0)
        progress_pct = max(0, min(100, round(((internal_c - baseline_c) / span) * 100)))

    return {
        "id": str(raw.get("id") or "probe"),
        "cook_id": cook_id,
        "cook_name": cook_name,
        "state": cook_state,
        "has_cook": isinstance(cook, dict),
        "internal_c": round(internal_c, 1) if internal_c is not None else None,
        "internal_f": c_to_f(internal_c),
        "ambient_c": round(ambient_c, 1) if ambient_c is not None else None,
        "ambient_f": c_to_f(ambient_c),
        "target_c": round(target_c, 1) if target_c is not None else None,
        "target_f": c_to_f(target_c),
        "peak_c": round(peak_c, 1) if peak_c is not None else None,
        "peak_f": c_to_f(peak_c),
        "elapsed_s": elapsed_s,
        "elapsed_text": format_duration(elapsed_s) if elapsed_s is not None else "--",
        "remaining_s": remaining_s,
        "remaining_text": format_duration(remaining_s),
        "progress_pct": progress_pct,
        "updated_at": raw.get("updated_at"),
    }


def get_lan_ip() -> str:
    """Best-effort local LAN IP for displaying the Echo Show URL."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def compute_pace(series: list[dict[str, Any]], target_c: float | None) -> dict[str, Any]:
    """Compute recent climb rate (per 10 min) and detect classic BBQ stall."""
    if len(series) < 2:
        return {"rate_c_per_10m": None, "rate_f_per_10m": None, "is_stalling": False}

    latest = series[-1]
    latest_t = latest["t"]
    latest_ic = latest.get("internal_c")
    if latest_ic is None:
        return {"rate_c_per_10m": None, "rate_f_per_10m": None, "is_stalling": False}

    # Find a point roughly 10-15 minutes earlier (fallback to earliest point if >= 3 min span)
    target_lookback = latest_t - 600
    ref = None
    for pt in series:
        if pt.get("internal_c") is None:
            continue
        if pt["t"] <= target_lookback:
            ref = pt
        else:
            break
    if ref is None:
        ref = next((pt for pt in series if pt.get("internal_c") is not None), None)
    if ref is None or (latest_t - ref["t"]) < 180:
        return {"rate_c_per_10m": None, "rate_f_per_10m": None, "is_stalling": False}

    dt_min = (latest_t - ref["t"]) / 60.0
    delta_c = latest_ic - ref["internal_c"]
    rate_c_10m = round((delta_c / dt_min) * 10.0, 2)
    rate_f_10m = round(rate_c_10m * 9.0 / 5.0, 1)

    # Classic BBQ stall: >= 145F (62.8C), at least 10 min of history, climbing <= 0.4F/10m, not yet at target
    near_target = target_c is not None and latest_ic >= (target_c - 1.7)
    is_stalling = (
        (latest_t - ref["t"]) >= 600
        and latest_ic >= 62.8
        and rate_f_10m <= 0.4
        and not near_target
    )
    return {
        "rate_c_per_10m": rate_c_10m,
        "rate_f_per_10m": rate_f_10m,
        "is_stalling": is_stalling,
    }


class MeaterCloudClient:
    """Minimal stdlib client for MEATER Cloud Public REST API v1 with 30s caching."""

    # ponytail: single in-memory cache + lock is plenty for a personal dashboard;
    # upgrade only if hosting multi-tenant users.
    def __init__(
        self,
        email: str,
        password: str,
        mock: bool = False,
        env_paths: list[Path] | None = None,
    ) -> None:
        self.email = email
        self.password = password
        self.mock = mock
        self._env_paths = env_paths or []
        self._token: str | None = None
        self._lock = threading.Lock()
        self._cache_payload: dict[str, Any] | None = None
        self._cache_ts: float = 0.0
        self._mock_start = time.time()
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._history_cook_id: dict[str, str] = {}

    def _record_history(self, devices: list[dict[str, Any]], now_ts: int) -> None:
        """Append live temperature points per probe, resetting when a new cook starts."""
        for dev in devices:
            dev_id = dev["id"]
            cook_id = dev.get("cook_id") or ""
            if self._history_cook_id.get(dev_id) != cook_id:
                self._history[dev_id] = []
                self._history_cook_id[dev_id] = cook_id

            series = self._history.setdefault(dev_id, [])
            sample_ts = int(dev.get("updated_at") or now_ts)
            if dev.get("internal_c") is not None:
                if not series or series[-1]["t"] != sample_ts:
                    series.append(
                        {
                            "t": sample_ts,
                            "internal_c": dev["internal_c"],
                            "internal_f": dev["internal_f"],
                            "ambient_c": dev["ambient_c"],
                            "ambient_f": dev["ambient_f"],
                            "target_c": dev["target_c"],
                            "target_f": dev["target_f"],
                        }
                    )
                    if len(series) > MAX_HISTORY_POINTS:
                        del series[:-MAX_HISTORY_POINTS]
            dev["history"] = list(series)
            dev.update(compute_pace(series, dev.get("target_c")))

    def _reload_credentials_if_needed(self) -> None:
        for path in self._env_paths:
            if path.is_file():
                load_dotenv(path, override=True)
        new_email = os.environ.get("MEATER_EMAIL", "")
        new_password = os.environ.get("MEATER_PASSWORD", "")
        if (new_email, new_password) != (self.email, self.password):
            self.email = new_email
            self.password = new_password
            self._token = None

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "meater-echo-dashboard/1.1",
        }
        data_bytes = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data_bytes = json.dumps(body).encode("utf-8")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(
            f"{API_BASE}{path}",
            data=data_bytes,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _login(self) -> str:
        self._reload_credentials_if_needed()
        if (
            not self.email
            or not self.password
            or self.email == "you@example.com"
            or self.password == "your_meater_cloud_password"
        ):
            raise ValueError(
                "Add your MEATER Cloud email & password to environment variables (or .env), save, and tap Refresh."
            )
        resp = self._http_json(
            "POST",
            "/login",
            body={"email": self.email, "password": self.password},
        )
        token = (resp.get("data") or {}).get("token")
        if not token:
            raise RuntimeError("MEATER Cloud login succeeded but returned no JWT token.")
        self._token = token
        return token

    def _mock_devices(self) -> list[dict[str, Any]]:
        elapsed = int(time.time() - self._mock_start)
        temp_bump = min(18.0, elapsed * 0.04)
        remaining = max(0, 5420 - elapsed)
        raw_devices = [
            {
                "id": "demo-probe-1",
                "temperature": {
                    "internal": 73.5 + temp_bump,
                    "ambient": 108.9 + (0.4 if (elapsed // 10) % 2 == 0 else -0.3),
                },
                "cook": {
                    "id": "demo-cook-1",
                    "name": "Smoked Brisket Flat (Demo)",
                    "state": "Resting" if remaining == 0 else "Cooking",
                    "temperature": {
                        "target": 95.0,
                        "peak": 73.5 + temp_bump,
                    },
                    "time": {
                        "elapsed": 11880 + elapsed,
                        "remaining": remaining,
                    },
                },
                "updated_at": int(time.time()),
            }
        ]
        devices = [normalize_device(d) for d in raw_devices]
        now_int = int(time.time())
        mock_history = []
        for step in range(20, 0, -1):
            t = now_int - step * 120
            ic = round(58.0 + (20 - step) * 0.78 + temp_bump, 1)
            ac = round(107.5 + ((step % 3) - 1) * 1.1, 1)
            mock_history.append(
                {
                    "t": t,
                    "internal_c": ic,
                    "internal_f": c_to_f(ic),
                    "ambient_c": ac,
                    "ambient_f": c_to_f(ac),
                    "target_c": 95.0,
                    "target_f": c_to_f(95.0),
                }
            )
        devices[0]["history"] = mock_history
        devices[0].update(compute_pace(mock_history, devices[0].get("target_c")))
        return devices

    def get_status(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            if self.mock:
                return {
                    "ok": True,
                    "mode": "mock",
                    "fetched_at": int(now),
                    "devices": self._mock_devices(),
                    "error": None,
                }

            if (
                not force
                and self._cache_payload is not None
                and (now - self._cache_ts) < CACHE_TTL_SECONDS
            ):
                return self._cache_payload

            try:
                if not self._token:
                    self._login()
                try:
                    resp = self._http_json("GET", "/devices", token=self._token)
                except urllib.error.HTTPError as exc:
                    if exc.code == 401:
                        self._login()
                        resp = self._http_json("GET", "/devices", token=self._token)
                    else:
                        raise

                raw_devices = (resp.get("data") or {}).get("devices") or []
                normalized = [normalize_device(d) for d in raw_devices]
                self._record_history(normalized, int(now))
                payload = {
                    "ok": True,
                    "mode": "live",
                    "fetched_at": int(now),
                    "devices": normalized,
                    "error": None,
                }
            except urllib.error.HTTPError as exc:
                detail = f"MEATER Cloud HTTP {exc.code}"
                if exc.code == 401:
                    detail = "MEATER Cloud login failed (401). Double-check MEATER_EMAIL and MEATER_PASSWORD."
                elif exc.code == 429:
                    detail = "MEATER Cloud rate limit hit (429). Waiting 30s before next poll."
                payload = {
                    "ok": False,
                    "mode": "live",
                    "fetched_at": int(now),
                    "devices": [],
                    "error": detail,
                }
            except Exception as exc:  # noqa: BLE001
                payload = {
                    "ok": False,
                    "mode": "live",
                    "fetched_at": int(now),
                    "devices": [],
                    "error": str(exc),
                }

            self._cache_payload = payload
            self._cache_ts = now
            return payload


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
  <title>MEATER Kitchen Display</title>
  <style>
    :root {
      --bg: #0f0e0d;
      --surface: #1a1816;
      --surface-2: #23201d;
      --border: #332e29;
      --text: #faf7f2;
      --muted: #a8a096;
      --ember: #f97316;
      --ember-soft: rgba(249, 115, 22, 0.16);
      --gold: #eab308;
      --gold-soft: rgba(234, 179, 8, 0.16);
      --ready: #22c55e;
      --ready-soft: rgba(34, 197, 94, 0.16);
      --alert: #ef4444;
      --alert-soft: rgba(239, 68, 68, 0.20);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }

    html, body {
      height: 100%;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      user-select: none;
    }

    body {
      display: flex;
      flex-direction: column;
      padding: 10px 16px 10px;
      gap: 10px;
      overflow: hidden;
    }

    /* Top Control Strip */
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border);
      flex-shrink: 0;
      flex-wrap: wrap;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }

    .live-dot {
      width: 11px;
      height: 11px;
      border-radius: 50%;
      background: var(--ready);
      box-shadow: 0 0 10px var(--ready);
      flex-shrink: 0;
    }

    .live-dot.idle { background: var(--muted); box-shadow: none; }
    .live-dot.error { background: var(--alert); box-shadow: 0 0 10px var(--alert); }

    .brand-title {
      font-size: clamp(16px, 2vw, 22px);
      font-weight: 800;
      letter-spacing: 0.01em;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .pill {
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      padding: 4px 10px;
      border-radius: 999px;
      white-space: nowrap;
    }

    .pill.ember { background: var(--ember-soft); color: var(--ember); border: 1px solid rgba(249, 115, 22, 0.35); }
    .pill.gold  { background: var(--gold-soft);  color: var(--gold);  border: 1px solid rgba(234, 179, 8, 0.45); }
    .pill.ready { background: var(--ready-soft); color: var(--ready); border: 1px solid rgba(34, 197, 94, 0.45); }
    .pill.alert { background: var(--alert-soft); color: #fca5a5;      border: 1px solid rgba(239, 68, 68, 0.55); }

    .controls {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
    }

    .btn {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 6px 11px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
    }

    .btn.active {
      background: var(--ready-soft);
      color: var(--ready);
      border-color: rgba(34, 197, 94, 0.45);
    }

    .btn.warn {
      background: var(--alert-soft);
      color: #fecaca;
      border-color: rgba(239, 68, 68, 0.55);
    }

    /* Main Workspace (fills remaining Echo Show screen with zero scroll) */
    main {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .probes {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    .probes.multi {
      overflow-y: auto;
      padding-right: 2px;
    }

    .card {
      flex: 1;
      min-height: 0;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 12px 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .alert-strip {
      background: var(--alert-soft);
      border: 1px solid rgba(239, 68, 68, 0.55);
      color: #fecaca;
      border-radius: 10px;
      padding: 8px 12px;
      font-size: 14px;
      font-weight: 700;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-shrink: 0;
    }

    .alert-strip.gold {
      background: var(--gold-soft);
      border-color: rgba(234, 179, 8, 0.5);
      color: #fef08a;
    }

    .alert-strip.ready {
      background: var(--ready-soft);
      border-color: rgba(34, 197, 94, 0.55);
      color: #bbf7d0;
    }

    /* 3-Tile Hero Strip */
    .hero-grid {
      display: grid;
      grid-template-columns: 1.15fr 1.15fr 0.9fr;
      gap: 10px;
      flex-shrink: 0;
    }

    .tile {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 13px;
      padding: 12px 15px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 6px;
    }

    .tile.alarm {
      border-color: rgba(239, 68, 68, 0.85);
      background: linear-gradient(180deg, rgba(239, 68, 68, 0.16), var(--surface-2));
      animation: pulseBorder 1.8s ease-in-out infinite;
    }

    @keyframes pulseBorder {
      0%, 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.35); }
      50% { box-shadow: 0 0 0 4px rgba(239, 68, 68, 0.15); }
    }

    .tile-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
    }

    .tile-label {
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.09em;
      color: var(--muted);
    }

    .big-num {
      font-size: clamp(34px, 5.4vw, 68px);
      font-weight: 800;
      line-height: 1;
      letter-spacing: -0.025em;
      font-variant-numeric: tabular-nums;
    }

    .big-num.ember { color: var(--ember); }
    .big-num.ready { color: var(--ready); }
    .big-num.gold  { color: var(--gold); }
    .big-num.alert { color: #f87171; }

    .tile-sub {
      font-size: clamp(12px, 1.35vw, 16px);
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    .tile-sub strong { color: var(--text); font-weight: 700; }
    .eta-clock { color: var(--gold); font-weight: 800; }

    .progress-track {
      width: 100%;
      height: 8px;
      border-radius: 999px;
      background: #141210;
      border: 1px solid var(--border);
      overflow: hidden;
    }

    .progress-fill {
      height: 100%;
      border-radius: 999px;
      background: linear-gradient(90deg, #ea580c, #f97316, #fb923c);
      transition: width 0.5s ease;
    }

    .progress-fill.ready {
      background: linear-gradient(90deg, #16a34a, #22c55e);
    }

    .pit-split {
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      height: 100%;
      gap: 8px;
    }

    .pit-row {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px;
    }

    .pit-temp {
      font-size: clamp(26px, 3.6vw, 44px);
      font-weight: 800;
      line-height: 1;
      color: var(--gold);
      font-variant-numeric: tabular-nums;
    }

    .pit-temp.alert { color: #f87171; }

    .pace-line {
      border-top: 1px solid var(--border);
      padding-top: 7px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      font-size: clamp(12px, 1.3vw, 15px);
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }

    .pace-val { font-weight: 800; color: var(--text); }
    .pace-val.stall { color: var(--gold); }

    /* Graph Area (automatically flexes to fill the rest of the Echo Show screen) */
    .chart-box {
      flex: 1;
      min-height: 155px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 13px;
      padding: 10px 14px 8px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .chart-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
      flex-shrink: 0;
    }

    .legend {
      display: flex;
      gap: 14px;
      align-items: center;
      font-weight: 700;
      text-transform: none;
      letter-spacing: 0;
      font-size: 12px;
      color: var(--text);
    }

    .legend-item { display: inline-flex; align-items: center; gap: 6px; }
    .swatch { width: 12px; height: 3px; border-radius: 2px; display: inline-block; }

    .chart-body {
      flex: 1;
      min-height: 105px;
      display: grid;
      grid-template-columns: 44px 1fr;
      grid-template-rows: 1fr 18px;
      gap: 4px 8px;
    }

    .chart-y-axis {
      grid-column: 1;
      grid-row: 1;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      align-items: flex-end;
      font-size: 12px;
      font-weight: 700;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      line-height: 1;
      padding: 2px 0;
    }

    .chart-plot-wrap {
      grid-column: 2;
      grid-row: 1;
      position: relative;
      width: 100%;
      height: 100%;
      min-height: 100px;
      border-left: 1px solid var(--border);
      border-bottom: 1px solid var(--border);
    }

    .chart-svg {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      display: block;
    }

    .chart-target-tag {
      position: absolute;
      right: 6px;
      transform: translateY(-50%);
      background: rgba(15, 14, 13, 0.88);
      border: 1px solid rgba(34, 197, 94, 0.5);
      color: var(--ready);
      font-size: 11px;
      font-weight: 800;
      padding: 2px 7px;
      border-radius: 999px;
      pointer-events: none;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }

    .chart-dot {
      position: absolute;
      width: 9px;
      height: 9px;
      border-radius: 50%;
      transform: translate(-50%, -50%);
      pointer-events: none;
    }

    .chart-dot.internal {
      background: var(--ember);
      box-shadow: 0 0 0 3px rgba(249, 115, 22, 0.28);
    }

    .chart-dot.ambient {
      background: var(--gold);
      width: 7px;
      height: 7px;
    }

    .chart-x-axis {
      grid-column: 2;
      grid-row: 2;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 12px;
      font-weight: 600;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }

    .chart-empty {
      flex: 1;
      display: flex;
      align-items: center;
      justify-content: center;
      color: var(--muted);
      font-size: 14px;
      text-align: center;
    }

    .empty-state {
      margin: auto;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px 24px;
      text-align: center;
      max-width: 640px;
    }

    .empty-state h2 { font-size: clamp(20px, 2.8vw, 30px); margin-bottom: 8px; }
    .empty-state p { color: var(--muted); font-size: clamp(14px, 1.6vw, 18px); line-height: 1.5; }

    .error-banner {
      background: var(--alert-soft);
      border: 1px solid rgba(239, 68, 68, 0.5);
      color: #fecaca;
      border-radius: 12px;
      padding: 14px 18px;
      font-size: 15px;
    }

    footer {
      display: flex;
      justify-content: space-between;
      align-items: center;
      color: var(--muted);
      font-size: 12px;
      flex-shrink: 0;
      gap: 8px;
    }

    /* Pit Guard & Chime Settings Drawer */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.72);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 50;
      padding: 14px;
    }

    .modal-backdrop.open { display: flex; }

    .modal {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 18px 20px;
      width: 100%;
      max-width: 480px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .modal-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }

    .modal-head h3 { font-size: 18px; font-weight: 800; }

    .preset-row {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }

    .stepper-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }

    .stepper {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 8px;
    }

    .stepper-controls {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .step-btn {
      width: 38px;
      height: 36px;
      border-radius: 9px;
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--border);
      font-size: 18px;
      font-weight: 800;
      cursor: pointer;
    }

    .step-val {
      font-size: 22px;
      font-weight: 800;
      font-variant-numeric: tabular-nums;
      min-width: 68px;
      text-align: center;
    }

    .modal-actions {
      display: flex;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }

    @media (max-width: 720px), (max-height: 520px) {
      body { overflow: auto; height: auto; min-height: 100vh; }
      .chart-box { min-height: 185px; }
    }

    @media (max-width: 720px) {
      .hero-grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div id="liveDot" class="live-dot idle"></div>
      <div id="cookTitle" class="brand-title">MEATER Kitchen Monitor</div>
      <span id="statePill" class="pill ember" style="display:none;">COOKING</span>
      <span id="modeBadge" class="pill gold" style="display:none;">DEMO</span>
    </div>
    <div class="controls">
      <button id="unitBtn" class="btn" type="button">°F</button>
      <button id="guardBtn" class="btn" type="button">Pit Guard: OFF</button>
      <button id="chimeBtn" class="btn active" type="button">Chimes: ON</button>
      <button id="awakeBtn" class="btn" type="button">Awake: OFF</button>
      <button id="refreshBtn" class="btn" type="button">Refresh</button>
    </div>
  </header>

  <main id="content">
    <div class="empty-state">
      <h2>Connecting to MEATER Cloud…</h2>
      <p>Pulling live probe data.</p>
    </div>
  </main>

  <footer>
    <span id="updatedLabel">Waiting for first update…</span>
    <span id="footerRight">Auto-refreshes every 30s</span>
  </footer>

  <!-- Pit Guard & Chimes Drawer -->
  <div id="guardModal" class="modal-backdrop">
    <div class="modal">
      <div class="modal-head">
        <h3>Pit Guard &amp; Kitchen Chimes</h3>
        <button id="closeModalBtn" class="btn" type="button">Done</button>
      </div>

      <div class="modal-actions">
        <button id="toggleGuardInsideBtn" class="btn" type="button">Pit Guard: OFF</button>
        <button id="testChimeBtn" class="btn" type="button">Test Chime</button>
      </div>

      <div class="preset-row">
        <button class="btn preset-btn" data-min="200" data-max="250" type="button">Low &amp; Slow<br>200–250°F</button>
        <button class="btn preset-btn" data-min="250" data-max="325" type="button">Hot &amp; Fast<br>250–325°F</button>
        <button class="btn preset-btn" data-min="350" data-max="450" type="button">Grill<br>350–450°F</button>
      </div>

      <div class="stepper-grid">
        <div class="stepper">
          <span class="tile-label">Min Pit Temp (°F)</span>
          <div class="stepper-controls">
            <button id="minDown" class="step-btn" type="button">−</button>
            <span id="minValLabel" class="step-val">200°F</span>
            <button id="minUp" class="step-btn" type="button">+</button>
          </div>
        </div>
        <div class="stepper">
          <span class="tile-label">Max Pit Temp (°F)</span>
          <div class="stepper-controls">
            <button id="maxDown" class="step-btn" type="button">−</button>
            <span id="maxValLabel" class="step-val">250°F</span>
            <button id="maxUp" class="step-btn" type="button">+</button>
          </div>
        </div>
      </div>

      <div style="font-size:12px; color:var(--muted); line-height:1.4;">
        Chimes alert you on this Echo Show when meat is within <strong>5°F of target</strong>, when it hits <strong>Pull Now / Ready</strong>, or when Pit Guard spots a fire dip or flare-up.
      </div>
    </div>
  </div>

  <script>
    let unit = (localStorage.getItem("meater_unit") || "__DEFAULT_UNIT__").toUpperCase() === "C" ? "C" : "F";
    let guardEnabled = localStorage.getItem("meater_guard_on") === "1";
    let guardMinF = parseInt(localStorage.getItem("meater_guard_min_f") || "200", 10);
    let guardMaxF = parseInt(localStorage.getItem("meater_guard_max_f") || "250", 10);
    let chimesEnabled = localStorage.getItem("meater_chimes_on") !== "0";

    let lastData = null;
    let keepAwake = false;
    let audioCtx = null;
    let awakeOsc = null;

    // Alert deduplication so chimes never spam
    const alertedNear = new Set();
    const alertedReady = new Set();
    let lastPitChimeTs = 0;

    const unitBtn = document.getElementById("unitBtn");
    const guardBtn = document.getElementById("guardBtn");
    const chimeBtn = document.getElementById("chimeBtn");
    const awakeBtn = document.getElementById("awakeBtn");
    const refreshBtn = document.getElementById("refreshBtn");
    const contentEl = document.getElementById("content");
    const liveDot = document.getElementById("liveDot");
    const cookTitleEl = document.getElementById("cookTitle");
    const statePillEl = document.getElementById("statePill");
    const modeBadge = document.getElementById("modeBadge");
    const updatedLabel = document.getElementById("updatedLabel");

    const guardModal = document.getElementById("guardModal");
    const toggleGuardInsideBtn = document.getElementById("toggleGuardInsideBtn");
    const minValLabel = document.getElementById("minValLabel");
    const maxValLabel = document.getElementById("maxValLabel");

    function ensureAudioCtx() {
      if (!audioCtx) {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx) audioCtx = new AudioCtx();
      }
      if (audioCtx && audioCtx.state === "suspended") {
        audioCtx.resume().catch(() => {});
      }
      return audioCtx;
    }

    function playToneSequence(notes) {
      if (!chimesEnabled) return;
      const ctx = ensureAudioCtx();
      if (!ctx) return;
      const now = ctx.currentTime;
      notes.forEach(([freq, startOffset, dur]) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, now + startOffset);
        gain.gain.setValueAtTime(0.001, now + startOffset);
        gain.gain.exponentialRampToValueAtTime(0.18, now + startOffset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + startOffset + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + startOffset);
        osc.stop(now + startOffset + dur + 0.02);
      });
    }

    function chimeNear()  { playToneSequence([[587.33, 0, 0.22], [880.0, 0.24, 0.35]]); }
    function chimeReady() { playToneSequence([[523.25, 0, 0.18], [659.25, 0.20, 0.18], [783.99, 0.40, 0.45]]); }
    function chimePit()   { playToneSequence([[440.0, 0, 0.22], [349.23, 0.26, 0.32]]); }

    function syncControlLabels() {
      unitBtn.textContent = "°" + unit;
      chimeBtn.textContent = "Chimes: " + (chimesEnabled ? "ON" : "OFF");
      chimeBtn.classList.toggle("active", chimesEnabled);
      guardBtn.textContent = guardEnabled ? `Pit: ${guardMinF}–${guardMaxF}°F` : "Pit Guard: OFF";
      guardBtn.classList.toggle("active", guardEnabled);
      toggleGuardInsideBtn.textContent = "Pit Guard: " + (guardEnabled ? "ON" : "OFF");
      toggleGuardInsideBtn.classList.toggle("active", guardEnabled);
      minValLabel.textContent = guardMinF + "°F";
      maxValLabel.textContent = guardMaxF + "°F";
    }

    function saveGuardSettings() {
      localStorage.setItem("meater_guard_on", guardEnabled ? "1" : "0");
      localStorage.setItem("meater_guard_min_f", String(guardMinF));
      localStorage.setItem("meater_guard_max_f", String(guardMaxF));
      syncControlLabels();
      if (lastData) render(lastData);
    }

    function fmtTemp(dev, keyBase) {
      const val = dev[keyBase + "_" + unit.toLowerCase()];
      if (val === null || val === undefined) return "--";
      return Math.round(val) + "°" + unit;
    }

    function fToDisplayUnit(fVal) {
      return unit === "C" ? (fVal - 32) * 5 / 9 : fVal;
    }

    function formatDoneClock(remainingS) {
      if (remainingS === null || remainingS === undefined || remainingS < 0) return "";
      if (remainingS === 0) return "Ready now";
      const done = new Date(Date.now() + remainingS * 1000);
      return "Done ~" + done.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    }

    function escapeHtml(str) {
      return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function evaluateAlerts(devices) {
      let anyPitAlarm = false;
      devices.forEach((dev) => {
        const cookKey = dev.id + ":" + (dev.cook_id || dev.cook_name);
        const isReady = dev.remaining_s === 0 || /rest|finish|ready|remove/i.test(dev.state || "") ||
          (dev.internal_f !== null && dev.target_f !== null && dev.internal_f >= dev.target_f);
        const isNear = !isReady && dev.internal_f !== null && dev.target_f !== null &&
          (dev.target_f - dev.internal_f) <= 5.0;

        if (isReady && !alertedReady.has(cookKey)) {
          alertedReady.add(cookKey);
          chimeReady();
        } else if (isNear && !alertedNear.has(cookKey)) {
          alertedNear.add(cookKey);
          chimeNear();
        }

        if (guardEnabled && dev.ambient_f !== null) {
          if (dev.ambient_f < guardMinF || dev.ambient_f > guardMaxF) {
            anyPitAlarm = true;
          }
        }
      });

      guardBtn.classList.toggle("warn", anyPitAlarm);
      if (anyPitAlarm && (Date.now() - lastPitChimeTs) > 120000) {
        lastPitChimeTs = Date.now();
        chimePit();
      }
    }

    function renderChart(dev) {
      const history = dev.history || [];
      const u = unit.toLowerCase();
      const suffix = "°" + unit;

      if (history.length < 2) {
        return `
          <div class="chart-box">
            <div class="chart-header"><span>Temperature Curve</span></div>
            <div class="chart-empty">Building live graph… next point arrives in 30s.</div>
          </div>`;
      }

      const W = 1000, H = 300;
      const vals = [];
      history.forEach((p) => {
        if (p["internal_" + u] != null) vals.push(p["internal_" + u]);
        if (p["ambient_" + u] != null) vals.push(p["ambient_" + u]);
      });
      const targetVal = dev["target_" + u];
      if (targetVal != null) vals.push(targetVal);

      const gMin = guardEnabled ? fToDisplayUnit(guardMinF) : null;
      const gMax = guardEnabled ? fToDisplayUnit(guardMaxF) : null;
      if (gMin != null) vals.push(gMin);
      if (gMax != null) vals.push(gMax);

      // Clean rounded 10-degree axis bounds so ticks are always neat numbers
      const rawMin = Math.min(...vals);
      const rawMax = Math.max(...vals);
      const padVal = Math.max(10, (rawMax - rawMin) * 0.14);
      const minY = Math.floor((rawMin - padVal) / 10) * 10;
      const maxY = Math.ceil((rawMax + padVal) / 10) * 10;
      const spanY = Math.max(10, maxY - minY);

      const t0 = history[0].t;
      const t1 = history[history.length - 1].t;
      const spanT = Math.max(1, t1 - t0);

      const xOf = (t) => ((t - t0) / spanT) * W;
      const yOf = (v) => (1 - (v - minY) / spanY) * H;
      const yPct = (v) => Math.max(4, Math.min(96, (1 - (v - minY) / spanY) * 100));

      const internalList = history.filter((p) => p["internal_" + u] != null);
      const ambientList = history.filter((p) => p["ambient_" + u] != null);

      const internalPts = internalList.map((p) => `${xOf(p.t).toFixed(1)},${yOf(p["internal_" + u]).toFixed(1)}`);
      const ambientPts = ambientList.map((p) => `${xOf(p.t).toFixed(1)},${yOf(p["ambient_" + u]).toFixed(1)}`);

      const firstX = internalPts.length ? internalPts[0].split(",")[0] : "0";
      const lastX = internalPts.length ? internalPts[internalPts.length - 1].split(",")[0] : "0";
      const areaPts = internalPts.length ? `${firstX},${H} ${internalPts.join(" ")} ${lastX},${H}` : "";

      // 4 clean horizontal gridlines (top, 2/3, 1/3, bottom)
      const yTicks = [
        maxY,
        Math.round(minY + (spanY * 2) / 3),
        Math.round(minY + spanY / 3),
        minY,
      ];
      const gridLines = [0, 33.33, 66.67, 100].map((pct) => {
        const py = ((pct / 100) * H).toFixed(1);
        return `<line x1="0" y1="${py}" x2="${W}" y2="${py}" stroke="#2f2a25" stroke-width="1" vector-effect="non-scaling-stroke" />`;
      }).join("");

      let guardBand = "";
      if (guardEnabled && gMin != null && gMax != null) {
        const yHi = yOf(gMax).toFixed(1);
        const yLo = yOf(gMin).toFixed(1);
        const bandH = Math.max(1, parseFloat(yLo) - parseFloat(yHi)).toFixed(1);
        guardBand = `
          <rect x="0" y="${yHi}" width="${W}" height="${bandH}" fill="rgba(234, 179, 8, 0.07)" />
          <line x1="0" y1="${yHi}" x2="${W}" y2="${yHi}" stroke="rgba(239, 68, 68, 0.5)" stroke-width="1.2" stroke-dasharray="4 4" vector-effect="non-scaling-stroke" />
          <line x1="0" y1="${yLo}" x2="${W}" y2="${yLo}" stroke="rgba(239, 68, 68, 0.5)" stroke-width="1.2" stroke-dasharray="4 4" vector-effect="non-scaling-stroke" />`;
      }

      let targetLineSvg = "";
      let targetTagHtml = "";
      if (targetVal != null) {
        const ty = yOf(targetVal).toFixed(1);
        targetLineSvg = `<line x1="0" y1="${ty}" x2="${W}" y2="${ty}" stroke="#22c55e" stroke-width="1.8" stroke-dasharray="6 5" vector-effect="non-scaling-stroke" />`;
        targetTagHtml = `<div class="chart-target-tag" style="top:${yPct(targetVal).toFixed(1)}%;">Target ${Math.round(targetVal)}${suffix}</div>`;
      }

      const lastInternalDot = internalList.length
        ? `<div class="chart-dot internal" style="left:100%; top:${yPct(internalList[internalList.length - 1]["internal_" + u]).toFixed(1)}%;"></div>`
        : "";
      const lastAmbientDot = ambientList.length
        ? `<div class="chart-dot ambient" style="left:100%; top:${yPct(ambientList[ambientList.length - 1]["ambient_" + u]).toFixed(1)}%;"></div>`
        : "";

      const startLabel = new Date(t0 * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      const midLabel = new Date(((t0 + t1) / 2) * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      const endLabel = new Date(t1 * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      const gradId = "emberGrad_" + escapeHtml(dev.id).replace(/[^a-zA-Z0-9]/g, "");

      return `
        <div class="chart-box">
          <div class="chart-header">
            <span>Temperature Curve</span>
            <div class="legend">
              <span class="legend-item"><span class="swatch" style="background:#f97316;"></span>Internal</span>
              <span class="legend-item"><span class="swatch" style="background:#eab308;"></span>Ambient</span>
              <span class="legend-item"><span class="swatch" style="background:#22c55e;"></span>Target</span>
            </div>
          </div>
          <div class="chart-body">
            <div class="chart-y-axis">
              ${yTicks.map((yv) => `<span>${yv}°</span>`).join("")}
            </div>
            <div class="chart-plot-wrap">
              <svg class="chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
                <defs>
                  <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#f97316" stop-opacity="0.30" />
                    <stop offset="100%" stop-color="#f97316" stop-opacity="0.0" />
                  </linearGradient>
                </defs>
                ${gridLines}
                ${guardBand}
                ${targetLineSvg}
                ${areaPts ? `<polygon points="${areaPts}" fill="url(#${gradId})" />` : ""}
                ${ambientPts.length > 1 ? `<polyline points="${ambientPts.join(" ")}" fill="none" stroke="#eab308" stroke-width="2" stroke-dasharray="5 4" opacity="0.9" vector-effect="non-scaling-stroke" />` : ""}
                ${internalPts.length > 1 ? `<polyline points="${internalPts.join(" ")}" fill="none" stroke="#f97316" stroke-width="3.2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" />` : ""}
              </svg>
              ${targetTagHtml}
              ${lastAmbientDot}
              ${lastInternalDot}
            </div>
            <div class="chart-x-axis">
              <span>${escapeHtml(startLabel)}</span>
              <span>${escapeHtml(midLabel)}</span>
              <span>${escapeHtml(endLabel)}</span>
            </div>
          </div>
        </div>`;
    }

    function render(data) {
      lastData = data;
      modeBadge.style.display = data.mode === "mock" ? "inline-block" : "none";

      if (data.fetched_at) {
        const dt = new Date(data.fetched_at * 1000);
        updatedLabel.textContent = "Updated " + dt.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
      }

      if (!data.ok && data.error) {
        liveDot.className = "live-dot error";
        cookTitleEl.textContent = "MEATER Kitchen Monitor";
        statePillEl.style.display = "none";
        contentEl.innerHTML = `<div class="error-banner">${escapeHtml(data.error)}</div>`;
        return;
      }

      const devices = data.devices || [];
      if (devices.length === 0) {
        liveDot.className = "live-dot idle";
        cookTitleEl.textContent = "MEATER Kitchen Monitor";
        statePillEl.style.display = "none";
        contentEl.innerHTML = `
          <div class="empty-state">
            <h2>No Active Cook Right Now</h2>
            <p>Start a cook in the MEATER app on your phone (with MEATER Cloud enabled) and this screen will light up automatically within 30 seconds.</p>
          </div>`;
        return;
      }

      liveDot.className = "live-dot";
      evaluateAlerts(devices);

      // Put primary cook name right in the slim header when 1 probe is active (saves vertical space on Echo Show!)
      if (devices.length === 1) {
        const d0 = devices[0];
        cookTitleEl.textContent = d0.cook_name;
        statePillEl.style.display = "inline-block";
        const isReady0 = d0.remaining_s === 0 || /rest|finish|ready|remove/i.test(d0.state || "") ||
          (d0.internal_f !== null && d0.target_f !== null && d0.internal_f >= d0.target_f);
        statePillEl.textContent = isReady0 ? "PULL NOW" : (d0.is_stalling ? "STALLING" : d0.state);
        statePillEl.className = "pill " + (isReady0 ? "ready" : (d0.is_stalling ? "gold" : "ember"));
      } else {
        cookTitleEl.textContent = `MEATER (${devices.length} Probes)`;
        statePillEl.style.display = "none";
      }

      const cards = devices.map((dev) => {
        const isReady = dev.remaining_s === 0 || /rest|finish|ready|remove/i.test(dev.state || "") ||
          (dev.internal_f !== null && dev.target_f !== null && dev.internal_f >= dev.target_f);
        const isNear = !isReady && dev.internal_f !== null && dev.target_f !== null &&
          (dev.target_f - dev.internal_f) <= 5.0;
        const pct = dev.progress_pct !== null && dev.progress_pct !== undefined ? dev.progress_pct : 0;

        const targetText = dev.target_f !== null ? fmtTemp(dev, "target") : "--";
        const peakText = dev.peak_f !== null ? fmtTemp(dev, "peak") : "--";
        const ambientText = dev.ambient_f !== null ? fmtTemp(dev, "ambient") : "--";
        const remainingDisplay = isReady ? "READY" : escapeHtml(dev.remaining_text);
        const doneClock = formatDoneClock(dev.remaining_s);

        let pitStatus = "";
        let pitAlarm = false;
        if (guardEnabled && dev.ambient_f !== null) {
          if (dev.ambient_f < guardMinF) {
            pitAlarm = true;
            pitStatus = `LOW FIRE (< ${guardMinF}°F)`;
          } else if (dev.ambient_f > guardMaxF) {
            pitAlarm = true;
            pitStatus = `HOT PIT (> ${guardMaxF}°F)`;
          } else {
            pitStatus = "IN RANGE";
          }
        }

        const rateVal = unit === "C" ? dev.rate_c_per_10m : dev.rate_f_per_10m;
        let paceText = "Tracking…";
        if (rateVal !== null && rateVal !== undefined) {
          const sign = rateVal >= 0 ? "+" : "";
          paceText = `${sign}${rateVal}°${unit} / 10m`;
        }

        let bannerHtml = "";
        if (pitAlarm) {
          bannerHtml = `<div class="alert-strip"><span>Pit Guard Alert: ${escapeHtml(pitStatus)} — Ambient is ${ambientText}</span></div>`;
        } else if (isReady) {
          bannerHtml = `<div class="alert-strip ready"><span>Target Reached — Time to Pull &amp; Rest!</span></div>`;
        } else if (isNear) {
          const diff = unit === "C" ? (dev.target_c - dev.internal_c).toFixed(1) : (dev.target_f - dev.internal_f).toFixed(1);
          bannerHtml = `<div class="alert-strip gold"><span>Almost Ready — ${diff}°${unit} from target (grab foil / board)</span></div>`;
        }

        const probeSubHeader = devices.length > 1
          ? `<div class="tile-head" style="margin-bottom:-2px;"><strong style="font-size:17px;">${escapeHtml(dev.cook_name)}</strong><span class="pill ${isReady ? "ready" : "ember"}">${escapeHtml(dev.state)}</span></div>`
          : "";

        return `
          <section class="card">
            ${probeSubHeader}
            ${bannerHtml}

            <div class="hero-grid">
              <!-- Tile 1: Internal Temp + Progress -->
              <div class="tile">
                <div class="tile-head">
                  <span class="tile-label">Internal Temp</span>
                  <span class="tile-label" style="color:var(--text);">${pct}%</span>
                </div>
                <div class="big-num ${isReady ? "ready" : "ember"}">${fmtTemp(dev, "internal")}</div>
                <div class="progress-track">
                  <div class="progress-fill ${isReady ? "ready" : ""}" style="width:${pct}%;"></div>
                </div>
                <div class="tile-sub">
                  <span>Target <strong>${targetText}</strong></span>
                  <span>Peak ${peakText}</span>
                </div>
              </div>

              <!-- Tile 2: Time Remaining + Clock ETA -->
              <div class="tile">
                <div class="tile-head">
                  <span class="tile-label">Time Remaining</span>
                  ${doneClock ? `<span class="eta-clock">${escapeHtml(doneClock)}</span>` : ""}
                </div>
                <div class="big-num ${isReady ? "ready" : ""}">${remainingDisplay}</div>
                <div class="tile-sub">
                  <span>Elapsed <strong>${escapeHtml(dev.elapsed_text)}</strong></span>
                </div>
              </div>

              <!-- Tile 3: Pit Ambient + Climb Rate / Stall -->
              <div class="tile ${pitAlarm ? "alarm" : ""}">
                <div class="pit-split">
                  <div>
                    <div class="tile-head">
                      <span class="tile-label">Pit Ambient</span>
                      ${pitAlarm ? `<span class="pill alert">${escapeHtml(pitStatus)}</span>` : (pitStatus ? `<span class="pill ready">OK</span>` : "")}
                    </div>
                    <div class="pit-row" style="margin-top:6px;">
                      <div class="pit-temp ${pitAlarm ? "alert" : ""}">${ambientText}</div>
                    </div>
                  </div>
                  <div class="pace-line">
                    <span>Pace</span>
                    ${dev.is_stalling
                      ? `<span class="pill gold">STALLING (${escapeHtml(paceText)})</span>`
                      : `<span class="pace-val">${escapeHtml(paceText)}</span>`}
                  </div>
                </div>
              </div>
            </div>

            ${renderChart(dev)}
          </section>`;
      }).join("");

      contentEl.innerHTML = `<div class="probes ${devices.length > 1 ? "multi" : ""}">${cards}</div>`;
    }

    async function poll(force = false) {
      try {
        const url = force ? "/api/status?force=1" : "/api/status";
        const res = await fetch(url, { cache: "no-store" });
        const data = await res.json();
        render(data);
      } catch (err) {
        liveDot.className = "live-dot error";
        contentEl.innerHTML = `<div class="error-banner">Connection interrupted—retrying automatically in 30s.</div>`;
      }
    }

    function toggleKeepAwake() {
      keepAwake = !keepAwake;
      if (keepAwake) {
        try {
          const ctx = ensureAudioCtx();
          if (ctx) {
            const gain = ctx.createGain();
            gain.gain.value = 0.0001;
            awakeOsc = ctx.createOscillator();
            awakeOsc.frequency.value = 20;
            awakeOsc.connect(gain);
            gain.connect(ctx.destination);
            awakeOsc.start();
          }
        } catch (e) {}
        if (navigator.wakeLock && navigator.wakeLock.request) {
          navigator.wakeLock.request("screen").catch(() => {});
        }
        awakeBtn.textContent = "Awake: ON";
        awakeBtn.classList.add("active");
      } else {
        try { if (awakeOsc) awakeOsc.stop(); } catch (e) {}
        awakeOsc = null;
        awakeBtn.textContent = "Awake: OFF";
        awakeBtn.classList.remove("active");
      }
    }

    unitBtn.addEventListener("click", () => {
      unit = unit === "F" ? "C" : "F";
      localStorage.setItem("meater_unit", unit);
      syncControlLabels();
      if (lastData) render(lastData);
    });

    chimeBtn.addEventListener("click", () => {
      chimesEnabled = !chimesEnabled;
      localStorage.setItem("meater_chimes_on", chimesEnabled ? "1" : "0");
      ensureAudioCtx();
      syncControlLabels();
      if (chimesEnabled) chimeNear();
    });

    guardBtn.addEventListener("click", () => {
      ensureAudioCtx();
      syncControlLabels();
      guardModal.classList.add("open");
    });

    document.getElementById("closeModalBtn").addEventListener("click", () => {
      guardModal.classList.remove("open");
    });

    guardModal.addEventListener("click", (e) => {
      if (e.target === guardModal) guardModal.classList.remove("open");
    });

    toggleGuardInsideBtn.addEventListener("click", () => {
      guardEnabled = !guardEnabled;
      saveGuardSettings();
    });

    document.getElementById("testChimeBtn").addEventListener("click", () => {
      const prev = chimesEnabled;
      chimesEnabled = true;
      chimeReady();
      chimesEnabled = prev;
    });

    document.querySelectorAll(".preset-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        guardMinF = parseInt(btn.dataset.min, 10);
        guardMaxF = parseInt(btn.dataset.max, 10);
        guardEnabled = true;
        saveGuardSettings();
      });
    });

    document.getElementById("minDown").addEventListener("click", () => { guardMinF = Math.max(100, guardMinF - 5); saveGuardSettings(); });
    document.getElementById("minUp").addEventListener("click",   () => { guardMinF = Math.min(guardMaxF - 10, guardMinF + 5); saveGuardSettings(); });
    document.getElementById("maxDown").addEventListener("click", () => { guardMaxF = Math.max(guardMinF + 10, guardMaxF - 5); saveGuardSettings(); });
    document.getElementById("maxUp").addEventListener("click",   () => { guardMaxF = Math.min(600, guardMaxF + 5); saveGuardSettings(); });

    awakeBtn.addEventListener("click", toggleKeepAwake);
    refreshBtn.addEventListener("click", () => poll(true));

    syncControlLabels();
    poll();
    setInterval(() => poll(false), 30000);
  </script>
</body>
</html>
"""


def make_handler(client: MeaterCloudClient, default_unit: str):
    rendered_html = DASHBOARD_HTML.replace("__DEFAULT_UNIT__", default_unit).encode("utf-8")

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/" or self.path.startswith("/?"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(rendered_html)))
                self.end_headers()
                self.wfile.write(rendered_html)
                return

            if self.path.startswith("/api/status"):
                force = "force=1" in self.path
                payload = json.dumps(client.get_status(force=force)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            self.send_response(404)
            self.end_headers()

    return DashboardHandler


def main() -> None:
    base_dir = Path(__file__).resolve().parent
    env_paths = resolve_env_paths(base_dir)
    for p in env_paths:
        load_dotenv(p)

    parser = argparse.ArgumentParser(description="MEATER Cloud -> Echo Show Live Dashboard")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8088")))
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--unit", choices=["F", "C"], default=os.environ.get("UNIT", "F").upper())
    parser.add_argument("--mock", action="store_true", help="Run with simulated brisket data for testing")
    args = parser.parse_args()

    email = os.environ.get("MEATER_EMAIL", "")
    password = os.environ.get("MEATER_PASSWORD", "")

    client = MeaterCloudClient(
        email=email,
        password=password,
        mock=args.mock,
        env_paths=env_paths,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(client, args.unit))

    lan_ip = get_lan_ip()
    mode_label = "DEMO / MOCK MODE" if args.mock else "LIVE MEATER CLOUD"
    print("=" * 60)
    print(f"  MEATER Echo Show Dashboard ({mode_label})")
    print("=" * 60)
    print(f"  On this PC:        http://localhost:{args.port}")
    print(f"  On your Echo Show: http://{lan_ip}:{args.port}")
    print()
    print('  Echo Show tip: Say "Alexa, open Silk" -> open the URL above,')
    print('  bookmark it, and tap "Awake: ON".')
    print("  Press Ctrl+C to stop.")
    print("=" * 60)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down MEATER dashboard.")
        server.server_close()


if __name__ == "__main__":
    main()
