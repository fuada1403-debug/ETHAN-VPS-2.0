# ETHAN HOSTING VPS — Ultra Admin + Gemini 3 Flash AI

Futuristic self-hosted VPS/PaaS control panel built for **ETHAN** (`@bmethan_69`), ready for **Localhost / Termux**, **Render**, and **Railway**.

## Key Features
- **Google AI Studio Gemini 3 Flash (`gemini-3.5-flash-lite`) Integration**
  - Configure `GEMINI_API_KEY` in Admin Settings or env vars (or let users supply their own key).
  - **🤖 AI Bot Builder**: Enter Bot Name, Language, **Telegram Bot Token**, **Admin Telegram ID**, **Commands list**, and paste code or describe what the bot should do — Gemini builds/fixes it, injects `BOT_TOKEN` & `ADMIN_ID` into `.env`, and **runs it live immediately**.
  - **Quick AI Coder Chat** right inside the panel (supports Bangla, Banglish, and English).
- **All-Language Support**: Python (Telegram Bots, Flask, FastAPI), JavaScript/Node.js, HTML/CSS/JS static sites, PHP, Bash, Go, Ruby, Java, C, C++, and Rust — with auto-detection and quick Shell command buttons.
- **Full Hosting Controls**: Live Console logs, Interactive Shell, File Manager (view/edit/upload/delete), Env Vars, Auto-Scanned API Endpoints (`Copy`, `cURL`, `Test`), and Live API Endpoint Tester.
- **Admin & User System**: Admin login password `ETHAN69`, User Register/Login, Server Limits (`+1`/`-1`), Redeem Codes, **bKash Subscription (`01964148543`)** order submit + Approve/Reject, EN/বাং UI toggle.
- **Crash Protection**: Auto-refreshing CPU/RAM monitor + CPU Crash Guard throttling to protect free-tier Render/Railway instances.

## Run Locally / Termux
```bash
pip install -r requirements.txt
python app.py
```
Open `http://127.0.0.1:5000` (Admin password: `ETHAN69`).

## Deploy on Render
1. Push to GitHub.
2. **New + → Blueprint** (uses `render.yaml`) and set `GEMINI_API_KEY` (optional) from Google AI Studio.

## Deploy on Railway
1. Push to GitHub.
2. Deploy from GitHub — `railway.json`, `Procfile`, and multi-language `Dockerfile` are ready.
