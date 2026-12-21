# MEATER Echo Show Dashboard

Standalone, zero-dependency Python dashboard that pulls your active cook from **MEATER Cloud** (bridged by your phone or MEATER Block) and displays a high-contrast temperature + time-remaining screen for your **Amazon Echo Show**.

## Option 1: Free Cloud URL via Render (Recommended — Works With Laptop Closed)
1. Go to [render.com](https://render.com) and sign in with GitHub.
2. Click **New + → Blueprint** (or **Web Service**) and select **`rbcochell-ui/meater-echo-dashboard`**.
3. Render automatically reads `render.yaml` and prompts you for:
   - `MEATER_EMAIL`
   - `MEATER_PASSWORD`
4. Click **Apply / Deploy**. In ~60 seconds you get a permanent HTTPS URL like `https://meater-echo-dashboard.onrender.com`.
5. On your **Echo Show**, say **"Alexa, open Silk"**, open your Render URL, bookmark it, and tap **Keep Echo Awake: ON**.

## Option 2: Run Locally on a Personal Home PC
1. Copy `.env.example` to `.env` (or `~/.meater-echo.env`) and add your MEATER Cloud email & password.
2. Double-click `start_meater.bat` (or run `python meater_echo.py`).
3. To preview without an active cook, run `python meater_echo.py --mock`.
4. Open the printed `http://<your-PC-IP>:8088` URL in Silk Browser on your Echo Show.
