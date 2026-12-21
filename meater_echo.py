"""
MEATER Cloud -> Amazon Echo Show Live Dashboard
Zero-dependency Python 3 stdlib server for home LAN viewing in Echo Show Silk Browser.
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


class MeaterCloudClient:
    """Minimal stdlib client for MEATER Cloud Public REST API v1 with 30s caching."""

    # ponytail: single in-memory cache + lock is plenty for a home LAN dashboard;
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
            "User-Agent": "meater-echo-dashboard/1.0",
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
                "Add your MEATER Cloud email & password to .env, save it, and tap Refresh."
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
        # Slowly tick up temperature and tick down remaining time so Echo Show preview feels alive
        temp_bump = min(18.0, elapsed * 0.04)
        remaining = max(0, 5420 - elapsed)
        raw_devices = [
            {
                "id": "demo-probe-1",
                "temperature": {
                    "internal": 73.5 + temp_bump,   # ~164°F climbing toward 203°F
                    "ambient": 108.9 + (0.4 if (elapsed // 10) % 2 == 0 else -0.3),  # ~228°F
                },
                "cook": {
                    "id": "demo-cook-1",
                    "name": "Smoked Brisket Flat (Demo)",
                    "state": "Resting" if remaining == 0 else "Cooking",
                    "temperature": {
                        "target": 95.0,  # 203°F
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
        # Pre-seed a realistic 40-minute mock curve so the chart is immediately visible in demo mode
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
                        # Token expired; re-authenticate once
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
                    detail = "MEATER Cloud login failed (401). Double-check MEATER_EMAIL and MEATER_PASSWORD in .env."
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
      --bg: #11100f;
      --surface: #1b1917;
      --surface-2: #24211e;
      --border: #322d28;
      --text: #faf7f2;
      --muted: #a8a096;
      --ember: #f97316;
      --ember-soft: rgba(249, 115, 22, 0.16);
      --ready: #22c55e;
      --ready-soft: rgba(34, 197, 94, 0.16);
      --alert: #ef4444;
      --alert-soft: rgba(239, 68, 68, 0.16);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }

    body {
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      padding: 16px 22px 18px;
      user-select: none;
    }

    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
      flex-wrap: wrap;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }

    .live-dot {
      width: 12px;
      height: 12px;
      border-radius: 50%;
      background: var(--ready);
      box-shadow: 0 0 10px var(--ready);
      flex-shrink: 0;
    }

    .live-dot.idle { background: var(--muted); box-shadow: none; }
    .live-dot.error { background: var(--alert); box-shadow: 0 0 10px var(--alert); }

    .brand-title {
      font-size: clamp(18px, 2.2vw, 26px);
      font-weight: 700;
      letter-spacing: 0.02em;
    }

    .mode-badge {
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--ember-soft);
      color: var(--ember);
      border: 1px solid rgba(249, 115, 22, 0.35);
    }

    .controls {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }

    .btn {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 8px 14px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
    }

    .btn.active {
      background: var(--ready-soft);
      color: var(--ready);
      border-color: rgba(34, 197, 94, 0.45);
    }

    main {
      flex: 1;
      display: flex;
      flex-direction: column;
      justify-content: center;
      gap: 16px;
      padding: 18px 0 8px;
    }

    .probes {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 16px;
      width: 100%;
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 20px 24px;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }

    .card-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }

    .cook-name {
      font-size: clamp(20px, 2.6vw, 32px);
      font-weight: 700;
      line-height: 1.15;
    }

    .state-pill {
      font-size: 13px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      padding: 6px 12px;
      border-radius: 999px;
      background: var(--ember-soft);
      color: var(--ember);
      white-space: nowrap;
    }

    .state-pill.ready {
      background: var(--ready-soft);
      color: var(--ready);
    }

    .hero-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 16px;
      align-items: stretch;
    }

    .metric-box {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px 20px;
      display: flex;
      flex-direction: column;
      justify-content: center;
    }

    .metric-label {
      font-size: 13px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.09em;
      color: var(--muted);
      margin-bottom: 6px;
    }

    .metric-value {
      font-size: clamp(44px, 7vw, 84px);
      font-weight: 800;
      line-height: 1;
      letter-spacing: -0.02em;
      font-variant-numeric: tabular-nums;
    }

    .metric-value.temp { color: var(--ember); }
    .metric-value.ready { color: var(--ready); }

    .metric-sub {
      margin-top: 10px;
      font-size: clamp(14px, 1.6vw, 19px);
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }

    .progress-wrap {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .progress-track {
      width: 100%;
      height: 14px;
      border-radius: 999px;
      background: var(--surface-2);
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

    .meta-row {
      display: flex;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
      font-size: clamp(14px, 1.5vw, 18px);
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }

    .meta-row strong { color: var(--text); font-weight: 700; }

    .chart-box {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px 14px 10px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .chart-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
    }

    .legend {
      display: flex;
      gap: 14px;
      align-items: center;
      font-weight: 600;
      text-transform: none;
      letter-spacing: 0;
      font-size: 13px;
    }

    .legend-item {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }

    .swatch {
      width: 12px;
      height: 3px;
      border-radius: 2px;
      display: inline-block;
    }

    .chart-svg {
      width: 100%;
      height: clamp(135px, 22vh, 210px);
      display: block;
    }

    .chart-empty {
      color: var(--muted);
      font-size: 14px;
      padding: 20px 8px;
      text-align: center;
    }

    .empty-state {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 36px 28px;
      text-align: center;
      max-width: 720px;
      margin: 0 auto;
    }

    .empty-state h2 {
      font-size: clamp(22px, 3vw, 32px);
      margin-bottom: 10px;
    }

    .empty-state p {
      color: var(--muted);
      font-size: clamp(15px, 1.8vw, 19px);
      line-height: 1.5;
    }

    .error-banner {
      background: var(--alert-soft);
      border: 1px solid rgba(239, 68, 68, 0.45);
      color: #fecaca;
      border-radius: 12px;
      padding: 14px 18px;
      font-size: 16px;
    }

    footer {
      display: flex;
      justify-content: space-between;
      align-items: center;
      color: var(--muted);
      font-size: 13px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      gap: 10px;
      flex-wrap: wrap;
    }

    @media (max-width: 640px) {
      .hero-grid { grid-template-columns: 1fr; }
      body { padding: 12px 14px; }
      .card { padding: 16px; }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div id="liveDot" class="live-dot idle"></div>
      <div class="brand-title">MEATER Kitchen Monitor</div>
      <span id="modeBadge" class="mode-badge" style="display:none;">DEMO</span>
    </div>
    <div class="controls">
      <button id="unitBtn" class="btn" type="button">°F</button>
      <button id="awakeBtn" class="btn" type="button">Keep Echo Awake: OFF</button>
      <button id="refreshBtn" class="btn" type="button">Refresh</button>
    </div>
  </header>

  <main id="content">
    <div class="empty-state">
      <h2>Connecting to MEATER Cloud...</h2>
      <p>Pulling active cook data.</p>
    </div>
  </main>

  <footer>
    <span id="updatedLabel">Waiting for first update...</span>
    <span>Auto-refreshes every 30s</span>
  </footer>

  <script>
    let unit = (localStorage.getItem("meater_unit") || "__DEFAULT_UNIT__").toUpperCase() === "C" ? "C" : "F";
    let lastData = null;
    let keepAwake = false;
    let audioCtx = null;
    let awakeOsc = null;

    const unitBtn = document.getElementById("unitBtn");
    const awakeBtn = document.getElementById("awakeBtn");
    const refreshBtn = document.getElementById("refreshBtn");
    const contentEl = document.getElementById("content");
    const liveDot = document.getElementById("liveDot");
    const modeBadge = document.getElementById("modeBadge");
    const updatedLabel = document.getElementById("updatedLabel");

    function updateUnitButton() {
      unitBtn.textContent = "°" + unit;
    }

    function fmtTemp(dev, keyBase) {
      const val = dev[keyBase + "_" + unit.toLowerCase()];
      if (val === null || val === undefined) return "--";
      return Math.round(val) + "°" + unit;
    }

    function escapeHtml(str) {
      return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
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

      const W = 720, H = 180;
      const padL = 48, padR = 16, padT = 14, padB = 26;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;

      const vals = [];
      history.forEach((p) => {
        if (p["internal_" + u] != null) vals.push(p["internal_" + u]);
        if (p["ambient_" + u] != null) vals.push(p["ambient_" + u]);
      });
      const targetVal = dev["target_" + u];
      if (targetVal != null) vals.push(targetVal);

      const rawMin = Math.min(...vals);
      const rawMax = Math.max(...vals);
      const padVal = Math.max(8, (rawMax - rawMin) * 0.12);
      const minY = Math.floor((rawMin - padVal) / 5) * 5;
      const maxY = Math.ceil((rawMax + padVal) / 5) * 5;
      const spanY = Math.max(1, maxY - minY);

      const t0 = history[0].t;
      const t1 = history[history.length - 1].t;
      const spanT = Math.max(1, t1 - t0);

      const xOf = (t) => padL + ((t - t0) / spanT) * plotW;
      const yOf = (v) => padT + (1 - (v - minY) / spanY) * plotH;

      const internalPts = history
        .filter((p) => p["internal_" + u] != null)
        .map((p) => `${xOf(p.t).toFixed(1)},${yOf(p["internal_" + u]).toFixed(1)}`);
      const ambientPts = history
        .filter((p) => p["ambient_" + u] != null)
        .map((p) => `${xOf(p.t).toFixed(1)},${yOf(p["ambient_" + u]).toFixed(1)}`);

      const firstX = internalPts.length ? internalPts[0].split(",")[0] : padL;
      const lastX = internalPts.length ? internalPts[internalPts.length - 1].split(",")[0] : padL;
      const baseY = (padT + plotH).toFixed(1);
      const areaPts = internalPts.length ? `${firstX},${baseY} ${internalPts.join(" ")} ${lastX},${baseY}` : "";

      const midYVal = Math.round((minY + maxY) / 2);
      const yTicks = [maxY, midYVal, minY];
      const gridLines = yTicks.map((yv) => {
        const py = yOf(yv).toFixed(1);
        return `
          <line x1="${padL}" y1="${py}" x2="${W - padR}" y2="${py}" stroke="#2e2a26" stroke-width="1" />
          <text x="${padL - 8}" y="${(parseFloat(py) + 4).toFixed(1)}" fill="#a8a096" font-size="11" text-anchor="end">${yv}°</text>`;
      }).join("");

      let targetLine = "";
      if (targetVal != null) {
        const ty = yOf(targetVal).toFixed(1);
        targetLine = `
          <line x1="${padL}" y1="${ty}" x2="${W - padR}" y2="${ty}" stroke="#22c55e" stroke-width="1.5" stroke-dasharray="6 5" />
          <text x="${W - padR - 4}" y="${Math.max(12, parseFloat(ty) - 5).toFixed(1)}" fill="#22c55e" font-size="11" font-weight="700" text-anchor="end">Target ${Math.round(targetVal)}${suffix}</text>`;
      }

      const startLabel = new Date(t0 * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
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
          <svg class="chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
            <defs>
              <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="#f97316" stop-opacity="0.32" />
                <stop offset="100%" stop-color="#f97316" stop-opacity="0.0" />
              </linearGradient>
            </defs>
            ${gridLines}
            ${targetLine}
            ${areaPts ? `<polygon points="${areaPts}" fill="url(#${gradId})" />` : ""}
            ${ambientPts.length > 1 ? `<polyline points="${ambientPts.join(" ")}" fill="none" stroke="#eab308" stroke-width="2" stroke-dasharray="4 3" opacity="0.85" />` : ""}
            ${internalPts.length > 1 ? `<polyline points="${internalPts.join(" ")}" fill="none" stroke="#f97316" stroke-width="3.2" stroke-linejoin="round" stroke-linecap="round" />` : ""}
            <text x="${padL}" y="${H - 6}" fill="#a8a096" font-size="11" text-anchor="start">${escapeHtml(startLabel)}</text>
            <text x="${W - padR}" y="${H - 6}" fill="#a8a096" font-size="11" text-anchor="end">${escapeHtml(endLabel)}</text>
          </svg>
        </div>`;
    }

    function render(data) {
      lastData = data;
      modeBadge.style.display = data.mode === "mock" ? "inline-block" : "none";

      if (data.fetched_at) {
        const dt = new Date(data.fetched_at * 1000);
        updatedLabel.textContent = "Last updated: " + dt.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
      }

      if (!data.ok && data.error) {
        liveDot.className = "live-dot error";
        contentEl.innerHTML = `<div class="error-banner">${escapeHtml(data.error)}</div>`;
        return;
      }

      const devices = data.devices || [];
      if (devices.length === 0) {
        liveDot.className = "live-dot idle";
        contentEl.innerHTML = `
          <div class="empty-state">
            <h2>No Active Cook Right Now</h2>
            <p>Start a cook in the MEATER app on your phone (with MEATER Cloud enabled) and this screen will light up automatically within 30 seconds.</p>
          </div>`;
        return;
      }

      liveDot.className = "live-dot";
      const cards = devices.map((dev) => {
        const isReady = dev.remaining_s === 0 || /rest|finish|ready|remove/i.test(dev.state || "");
        const pct = dev.progress_pct !== null && dev.progress_pct !== undefined ? dev.progress_pct : 0;
        const targetText = dev.target_f !== null ? fmtTemp(dev, "target") : "--";
        const peakText = dev.peak_f !== null ? fmtTemp(dev, "peak") : "--";
        const ambientText = dev.ambient_f !== null ? fmtTemp(dev, "ambient") : "--";
        const remainingDisplay = dev.remaining_s === 0 ? "READY" : escapeHtml(dev.remaining_text);

        return `
          <section class="card">
            <div class="card-top">
              <div class="cook-name">${escapeHtml(dev.cook_name)}</div>
              <div class="state-pill ${isReady ? "ready" : ""}">${escapeHtml(dev.state)}</div>
            </div>

            <div class="hero-grid">
              <div class="metric-box">
                <div class="metric-label">Internal Temp</div>
                <div class="metric-value ${isReady ? "ready" : "temp"}">${fmtTemp(dev, "internal")}</div>
                <div class="metric-sub">Target <strong>${targetText}</strong> &nbsp;·&nbsp; Peak ${peakText}</div>
              </div>

              <div class="metric-box">
                <div class="metric-label">Time Remaining</div>
                <div class="metric-value ${isReady ? "ready" : ""}">${remainingDisplay}</div>
                <div class="metric-sub">Elapsed <strong>${escapeHtml(dev.elapsed_text)}</strong></div>
              </div>
            </div>

            <div class="progress-wrap">
              <div class="progress-track">
                <div class="progress-fill ${isReady ? "ready" : ""}" style="width: ${pct}%;"></div>
              </div>
              <div class="meta-row">
                <span>Ambient: <strong>${ambientText}</strong></span>
                <span>Progress: <strong>${pct}%</strong></span>
              </div>
            </div>

            ${renderChart(dev)}
          </section>`;
      }).join("");

      contentEl.innerHTML = `<div class="probes">${cards}</div>`;
    }

    async function poll(force = false) {
      try {
        const url = force ? "/api/status?force=1" : "/api/status";
        const res = await fetch(url, { cache: "no-store" });
        const data = await res.json();
        render(data);
      } catch (err) {
        liveDot.className = "live-dot error";
        contentEl.innerHTML = `<div class="error-banner">Lost connection to local MEATER server. Make sure your PC is awake and start_meater.bat is running.</div>`;
      }
    }

    // Silent Web Audio keep-alive so Echo Show's Silk Browser does not return to the clock after ~10 min
    function toggleKeepAwake() {
      keepAwake = !keepAwake;
      if (keepAwake) {
        try {
          const AudioCtx = window.AudioContext || window.webkitAudioContext;
          audioCtx = new AudioCtx();
          const gain = audioCtx.createGain();
          gain.gain.value = 0.0001; // Inaudible, keeps Silk media session alive
          awakeOsc = audioCtx.createOscillator();
          awakeOsc.frequency.value = 20;
          awakeOsc.connect(gain);
          gain.connect(audioCtx.destination);
          awakeOsc.start();
        } catch (e) {
          // Fallback: still keep flag on for Wake Lock if supported
        }
        if (navigator.wakeLock && navigator.wakeLock.request) {
          navigator.wakeLock.request("screen").catch(() => {});
        }
        awakeBtn.textContent = "Keep Echo Awake: ON";
        awakeBtn.classList.add("active");
      } else {
        try { if (awakeOsc) awakeOsc.stop(); } catch (e) {}
        try { if (audioCtx) audioCtx.close(); } catch (e) {}
        awakeOsc = null;
        audioCtx = null;
        awakeBtn.textContent = "Keep Echo Awake: OFF";
        awakeBtn.classList.remove("active");
      }
    }

    unitBtn.addEventListener("click", () => {
      unit = unit === "F" ? "C" : "F";
      localStorage.setItem("meater_unit", unit);
      updateUnitButton();
      if (lastData) render(lastData);
    });

    awakeBtn.addEventListener("click", toggleKeepAwake);
    refreshBtn.addEventListener("click", () => poll(true));

    updateUnitButton();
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
            # Keep terminal output clean for normal home use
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
    print('  bookmark it, and tap "Keep Echo Awake: ON".')
    print("  Press Ctrl+C to stop.")
    print("=" * 60)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down MEATER dashboard.")
        server.server_close()


if __name__ == "__main__":
    main()
