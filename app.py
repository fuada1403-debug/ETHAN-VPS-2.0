import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import deque
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
    send_from_directory,
    session,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

try:
    import psutil
except ImportError:
    psutil = None

# =============================================================================
# CONFIGURATION
# =============================================================================
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SERVICES_DIR = BASE_DIR / "services_data"
LOGS_DIR = BASE_DIR / "service_logs"
DB_PATH = DATA_DIR / "ethan_vps.db"

for d in (DATA_DIR, SERVICES_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "ETHAN69")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
BRAND_NAME = os.environ.get("BRAND_NAME", "ETHAN HOSTING VPS")
TELEGRAM_HANDLE = os.environ.get("TELEGRAM_HANDLE", "bmethan_69")
BKASH_NUMBER = os.environ.get("BKASH_NUMBER", "01964148543")
DEFAULT_GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
DEFAULT_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
PORT = int(os.environ.get("PORT", "5000"))

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = os.environ.get("SECRET_KEY", "ethan-vps-ultra-secret-2027-" + secrets.token_hex(8))
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB upload limit
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# In-memory runtime process registry
PROCESS_LOCK = threading.RLock()
RUNNING_PROCS = {}  # service_id -> {"proc": Popen, "port": int, "started_at": float}
LOG_BUFFERS = {}    # service_id -> deque(maxlen=600)
SYSTEM_STATS = {
    "cpu_percent": 0.0,
    "ram_percent": 0.0,
    "ram_used_mb": 0.0,
    "ram_total_mb": 0.0,
    "disk_percent": 0.0,
    "cpu_guard_triggered": False,
    "last_updated": 0.0,
    "active_processes": 0,
}

# =============================================================================
# DATABASE HELPERS (WAL + TIMEOUT FOR RENDER/RAILWAY CONCURRENCY)
# =============================================================================
def get_db():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
    except Exception:
        pass
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            server_limit INTEGER NOT NULL DEFAULT 1,
            plan_name TEXT NOT NULL DEFAULT 'Free',
            plan_expires_at TEXT,
            is_banned INTEGER NOT NULL DEFAULT 0,
            telegram TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            slug TEXT UNIQUE NOT NULL,
            mode TEXT NOT NULL DEFAULT 'auto',
            framework TEXT NOT NULL DEFAULT 'python',
            port INTEGER UNIQUE NOT NULL,
            build_cmd TEXT DEFAULT '',
            start_cmd TEXT DEFAULT '',
            entry_file TEXT DEFAULT '',
            github_url TEXT DEFAULT '',
            github_branch TEXT DEFAULT 'main',
            github_pat TEXT DEFAULT '',
            env_json TEXT DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'STOPPED',
            auto_restart INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            FOREIGN KEY(owner_id) REFERENCES users(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS redeem_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            server_bonus INTEGER NOT NULL DEFAULT 1,
            duration_days INTEGER NOT NULL DEFAULT 30,
            plan_name TEXT NOT NULL DEFAULT 'Pro',
            max_uses INTEGER NOT NULL DEFAULT 1,
            used_count INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS redeem_uses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            used_at TEXT NOT NULL,
            UNIQUE(code_id, user_id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            price_bdt INTEGER NOT NULL,
            server_limit INTEGER NOT NULL,
            duration_days INTEGER NOT NULL,
            description TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS bkash_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plan_name TEXT NOT NULL,
            amount_bdt INTEGER NOT NULL,
            server_limit_grant INTEGER NOT NULL,
            duration_days INTEGER NOT NULL,
            sender_number TEXT NOT NULL,
            trx_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    now = datetime.utcnow().isoformat()

    cur.execute("SELECT id FROM users WHERE username = ?", (ADMIN_USERNAME,))
    if not cur.fetchone():
        cur.execute(
            """INSERT INTO users (username, password_hash, role, server_limit, plan_name, is_banned, telegram, created_at)
               VALUES (?, ?, 'admin', 999, 'ULTRA ADMIN', 0, ?, ?)""",
            (ADMIN_USERNAME, generate_password_hash(ADMIN_PASSWORD), TELEGRAM_HANDLE, now),
        )
    else:
        cur.execute(
            "UPDATE users SET password_hash = ?, role = 'admin', server_limit = 999 WHERE username = ?",
            (generate_password_hash(ADMIN_PASSWORD), ADMIN_USERNAME),
        )

    default_plans = [
        ("Starter", 99, 3, 30, "3 Bots / APIs / HTML Sites + Live API Tester"),
        ("Pro", 249, 8, 30, "8 Active Services + AI Bot Builder + Shell Access"),
        ("Ultra", 499, 20, 30, "20 Active Services + Priority CPU Guard + GitHub Deploy"),
        ("Lifetime VIP", 1299, 50, 3650, "50 Services + Gemini 3 Flash AI Builder Unlocked"),
    ]
    for p in default_plans:
        cur.execute(
            """INSERT OR IGNORE INTO plans (name, price_bdt, server_limit, duration_days, description)
               VALUES (?, ?, ?, ?, ?)""",
            p,
        )

    default_settings = {
        "brand_name": BRAND_NAME,
        "telegram": TELEGRAM_HANDLE,
        "bkash_number": BKASH_NUMBER,
        "cpu_limit": "92",
        "auto_refresh_sec": "3",
        "default_theme": "cyber-green",
        "allow_signup": "1",
        "gemini_api_key": DEFAULT_GEMINI_KEY,
        "gemini_model": DEFAULT_GEMINI_MODEL,
    }
    for k, v in default_settings.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    conn.commit()
    conn.close()


def get_setting(key, default=""):
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key, value):
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()


def get_all_settings(mask_secrets=True):
    conn = get_db()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    d = {r["key"]: r["value"] for r in rows}
    if mask_secrets:
        d["gemini_key_set"] = bool(d.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY"))
        d["gemini_api_key"] = ""
    return d


def get_current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    conn.close()
    if not row or row["is_banned"]:
        session.clear()
        return None
    return dict(row)


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required"}), 401
        return f(user, *args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required"}), 401
        if user["role"] != "admin":
            return jsonify({"error": "Admin access required"}), 403
        return f(user, *args, **kwargs)
    return wrapper


# =============================================================================
# GEMINI 3 FLASH API CLIENT (GOOGLE AI STUDIO REST)
# =============================================================================
def get_active_gemini_config(override_key=""):
    api_key = (override_key or "").strip() or get_setting("gemini_api_key", "").strip() or os.environ.get("GEMINI_API_KEY", "").strip()
    model = get_setting("gemini_model", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    return api_key, model


def call_gemini_flash(prompt: str, system_instruction: str = "", override_key: str = ""):
    api_key, model = get_active_gemini_config(override_key)
    if not api_key:
        return None, "Gemini API Key not set. Add GEMINI_API_KEY in Admin Settings or paste your own key."
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 8192},
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
            candidates = res.get("candidates") or []
            if not candidates:
                return None, "No response returned from Gemini API."
            parts = candidates[0].get("content", {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            return text.strip(), None
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return None, f"Gemini API HTTP {e.code}: {err_body[:300]}"
    except Exception as e:
        return None, f"Gemini API error: {e}"


def strip_code_fences(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```[a-zA-Z0-9_+-]*\s*\n(.*?)\n```\s*$", text, re.S)
    if m:
        return m.group(1).strip()
    # Extract first fenced block if prose wraps it
    m2 = re.search(r"```[a-zA-Z0-9_+-]*\s*\n(.*?)\n```", text, re.S)
    if m2:
        return m2.group(1).strip()
    return text


def build_fallback_python_bot(bot_name: str, commands_text: str):
    """Lightweight runnable fallback Telegram bot if no Gemini API key is set yet."""
    cmds = []
    for line in commands_text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" in line:
            c, d = line.split(":", 1)
        elif "-" in line:
            c, d = line.split("-", 1)
        else:
            c, d = line, f"Handled {line}"
        cname = c.strip().lstrip("/").split()[0].lower()
        cname = re.sub(r"[^a-z0-9_]", "", cname) or "help"
        cmds.append((cname, d.strip()))
    if not cmds:
        cmds = [("start", "Welcome message"), ("help", "List all commands"), ("status", "Bot status")]

    cmd_map_json = json.dumps({k: v for k, v in cmds}, ensure_ascii=False, indent=4)
    return f'''import os
import time
import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()
BOT_NAME = {json.dumps(bot_name)}
COMMANDS = {cmd_map_json}

if not BOT_TOKEN:
    print("ERROR: BOT_TOKEN missing in ENV VARS.")
    while True:
        time.sleep(30)

API = f"https://api.telegram.org/bot{{BOT_TOKEN}}"

def send(chat_id, text):
    try:
        requests.post(f"{{API}}/sendMessage", json={{"chat_id": chat_id, "text": text}}, timeout=15)
    except Exception as e:
        print("send error:", e)

def main():
    offset = 0
    print(f"{{BOT_NAME}} started polling! Commands: {{list(COMMANDS.keys())}}")
    while True:
        try:
            r = requests.get(f"{{API}}/getUpdates", params={{"offset": offset, "timeout": 25}}, timeout=35)
            data = r.json()
            if not data.get("ok"):
                print("Telegram API error:", data)
                time.sleep(5)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {{}}
                chat_id = msg.get("chat", {{}}).get("id")
                user_id = str(msg.get("from", {{}}).get("id", ""))
                text = (msg.get("text") or "").strip()
                if not chat_id or not text:
                    continue
                if text.startswith("/"):
                    cmd = text[1:].split()[0].split("@")[0].lower()
                    if cmd == "help" or cmd == "start":
                        lines = [f"🤖 {{BOT_NAME}} — Online!", ""]
                        for k, v in COMMANDS.items():
                            lines.append(f"/{{k}} — {{v}}")
                        send(chat_id, "\\n".join(lines))
                    elif cmd == "status":
                        is_adm = (ADMIN_ID and user_id == ADMIN_ID)
                        send(chat_id, f"✅ Bot Running | Admin: {{'YES' if is_adm else 'NO'}} | User ID: {{user_id}}")
                    elif cmd in COMMANDS:
                        send(chat_id, f"⚡ /{{cmd}}: {{COMMANDS[cmd]}}")
                    else:
                        send(chat_id, f"Unknown command /{{cmd}}. Try /help")
                else:
                    send(chat_id, f"Echo from {{BOT_NAME}}: {{text}}")
        except Exception as e:
            print("poll error:", e)
            time.sleep(4)

if __name__ == "__main__":
    main()
'''


# =============================================================================
# LOGGING & SERVICE HELPERS
# =============================================================================
def get_log_buffer(service_id):
    if service_id not in LOG_BUFFERS:
        LOG_BUFFERS[service_id] = deque(maxlen=600)
        log_file = LOGS_DIR / f"svc_{service_id}.log"
        if log_file.exists():
            try:
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]
                for line in lines:
                    LOG_BUFFERS[service_id].append(line)
            except Exception:
                pass
    return LOG_BUFFERS[service_id]


def append_log(service_id, text):
    buf = get_log_buffer(service_id)
    ts = datetime.now().strftime("%H:%M:%S")
    log_file = LOGS_DIR / f"svc_{service_id}.log"
    for line in str(text).splitlines():
        entry = f"[{ts}] {line}"
        buf.append(entry)
        try:
            with open(log_file, "a", encoding="utf-8", errors="replace") as fp:
                fp.write(entry + "\n")
        except Exception:
            pass


def slugify(text):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", str(text).strip().lower()).strip("-")
    return s or f"app-{secrets.token_hex(3)}"


def unique_slug(base_slug):
    slug = slugify(base_slug)
    conn = get_db()
    candidate = slug
    i = 1
    while conn.execute("SELECT id FROM services WHERE slug = ?", (candidate,)).fetchone():
        candidate = f"{slug}-{i}"
        i += 1
    conn.close()
    return candidate


def allocate_port():
    conn = get_db()
    used = {r["port"] for r in conn.execute("SELECT port FROM services").fetchall()}
    conn.close()
    port = 10001
    while port in used or port == PORT:
        port += 1
    return port


def service_workspace(slug):
    p = (SERVICES_DIR / secure_filename(slug)).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def safe_resolve(root: Path, rel_path: str) -> Path:
    root = root.resolve()
    target = (root / rel_path.lstrip("/")).resolve()
    if root not in target.parents and target != root:
        raise ValueError("Invalid path traversal attempt")
    return target


def detect_project(ws: Path):
    """Auto-detect multi-language framework, entry file, mode, build_cmd, and start_cmd."""
    files = {p.name.lower(): p for p in ws.iterdir() if p.is_file()}
    entry = ""
    framework = "python"
    mode = "auto"
    build_cmd = ""
    start_cmd = ""

    has_req = "requirements.txt" in files
    has_pkg = "package.json" in files

    py_candidates = ["app.py", "main.py", "bot.py", "server.py", "api.py", "index.py", "run.py"]
    js_candidates = ["index.js", "server.js", "app.js", "bot.js", "main.js"]

    for c in py_candidates:
        if c in files:
            entry = files[c].name
            break
    if not entry:
        py_files = sorted(ws.glob("*.py"))
        if py_files:
            entry = py_files[0].name

    if entry and entry.endswith(".py"):
        content = ""
        try:
            content = (ws / entry).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            pass
        if has_req:
            build_cmd = f"{sys.executable} -m pip install -r requirements.txt --no-cache-dir"
        if re.search(r"from\s+fastapi|import\s+fastapi|FastAPI\(", content):
            framework = "fastapi"
            mode = "web"
            m = re.search(r"(\w+)\s*=\s*FastAPI\(", content)
            app_var = m.group(1) if m else "app"
            start_cmd = f"{sys.executable} -m uvicorn {Path(entry).stem}:{app_var} --host 0.0.0.0 --port $PORT"
        elif re.search(r"from\s+flask|import\s+flask|Flask\(", content):
            framework = "flask"
            mode = "web"
            start_cmd = f"{sys.executable} -u {entry}"
        elif re.search(r"telegram|telebot|aiogram|pyrogram|telethon|ApplicationBuilder", content, re.I):
            framework = "python-bot"
            mode = "bot"
            start_cmd = f"{sys.executable} -u {entry}"
        else:
            framework = "python"
            mode = "bot"
            start_cmd = f"{sys.executable} -u {entry}"
    elif has_pkg or any(c in files for c in js_candidates):
        framework = "node"
        mode = "web"
        if has_pkg:
            build_cmd = "npm install --no-audit --no-fund"
            try:
                pkg = json.loads(files["package.json"].read_text(encoding="utf-8", errors="ignore"))
                if pkg.get("scripts", {}).get("start"):
                    start_cmd = "npm start"
            except Exception:
                pass
        if not start_cmd:
            for c in js_candidates:
                if c in files:
                    entry = files[c].name
                    start_cmd = f"node {entry}"
                    break
    elif "index.php" in files or list(ws.glob("*.php")):
        entry = files["index.php"].name if "index.php" in files else sorted(ws.glob("*.php"))[0].name
        framework = "php"
        mode = "web"
        start_cmd = "php -S 0.0.0.0:$PORT"
    elif "main.go" in files or list(ws.glob("*.go")):
        entry = files["main.go"].name if "main.go" in files else sorted(ws.glob("*.go"))[0].name
        framework = "go"
        mode = "web"
        start_cmd = f"go run {entry}"
    elif list(ws.glob("*.rb")):
        entry = sorted(ws.glob("*.rb"))[0].name
        framework = "ruby"
        mode = "bot"
        start_cmd = f"ruby {entry}"
    elif list(ws.glob("*.sh")):
        entry = sorted(ws.glob("*.sh"))[0].name
        framework = "bash"
        mode = "bot"
        start_cmd = f"bash {entry}"
    elif list(ws.glob("*.java")):
        entry = sorted(ws.glob("*.java"))[0].name
        cls = Path(entry).stem
        framework = "java"
        mode = "bot"
        build_cmd = f"javac {entry}"
        start_cmd = f"java {cls}"
    elif list(ws.glob("*.cpp")):
        entry = sorted(ws.glob("*.cpp"))[0].name
        framework = "cpp"
        mode = "bot"
        build_cmd = f"g++ {entry} -o app_bin"
        start_cmd = "./app_bin"
    elif list(ws.glob("*.c")):
        entry = sorted(ws.glob("*.c"))[0].name
        framework = "c"
        mode = "bot"
        build_cmd = f"gcc {entry} -o app_bin"
        start_cmd = "./app_bin"
    elif list(ws.glob("*.rs")):
        entry = sorted(ws.glob("*.rs"))[0].name
        framework = "rust"
        mode = "bot"
        build_cmd = f"rustc {entry} -o app_bin"
        start_cmd = "./app_bin"
    elif "index.html" in files or list(ws.glob("*.html")):
        html_file = files["index.html"].name if "index.html" in files else sorted(ws.glob("*.html"))[0].name
        entry = html_file
        framework = "static"
        mode = "static"
        start_cmd = "static-serve"

    return {
        "entry_file": entry,
        "framework": framework,
        "mode": mode,
        "build_cmd": build_cmd,
        "start_cmd": start_cmd,
    }


def scan_api_endpoints(ws: Path):
    endpoints = []
    seen = set()
    for p in ws.rglob("*"):
        if not p.is_file():
            continue
        if any(part in ("__pycache__", "node_modules", ".git", "venv") for part in p.parts):
            continue
        if p.suffix.lower() not in (".py", ".js", ".ts"):
            continue
        rel = str(p.relative_to(ws))
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        lines = text.splitlines()

        if p.suffix.lower() == ".py":
            route_re = re.compile(r"""@\s*\w+\.(route|get|post|put|delete|patch)\(\s*['"]([^'"]+)['"]([^)]*)\)""", re.I)
            for idx, line in enumerate(lines, start=1):
                m = route_re.search(line)
                if not m:
                    continue
                dec = m.group(1).upper()
                path = m.group(2)
                extra = m.group(3) or ""
                if dec == "ROUTE":
                    mm = re.search(r"methods\s*=\s*\[([^\]]+)\]", extra, re.I)
                    methods = [x.strip().strip("'\"").upper() for x in mm.group(1).split(",") if x.strip()] if mm else ["GET"]
                else:
                    methods = [dec]
                snippet = "\n".join(lines[idx - 1 : min(len(lines), idx + 15)])
                qparams = re.findall(r"""request\.args\.get\(\s*['"]([^'"]+)['"]""", snippet)
                qparams += re.findall(r"""request\.values\.get\(\s*['"]([^'"]+)['"]""", snippet)
                qparams = list(dict.fromkeys(qparams))
                sample_qs = "&".join(f"{q}=VALUE" for q in qparams)
                sample_path = f"{path}?{sample_qs}" if sample_qs else path
                for method in methods:
                    key = (method, path)
                    if key in seen:
                        continue
                    seen.add(key)
                    endpoints.append({"method": method, "path": path, "sample_path": sample_path, "params": qparams, "source": f"{rel}:{idx}"})
        else:
            js_re = re.compile(r"""\b(?:app|router)\.(get|post|put|delete|patch)\(\s*['"]([^'"]+)['"]""", re.I)
            for idx, line in enumerate(lines, start=1):
                m = js_re.search(line)
                if not m:
                    continue
                method = m.group(1).upper()
                path = m.group(2)
                key = (method, path)
                if key in seen:
                    continue
                seen.add(key)
                endpoints.append({"method": method, "path": path, "sample_path": path, "params": [], "source": f"{rel}:{idx}"})
    return endpoints


# =============================================================================
# PROCESS MANAGER
# =============================================================================
def update_service_status(service_id, status):
    conn = get_db()
    conn.execute("UPDATE services SET status = ? WHERE id = ?", (status, service_id))
    conn.commit()
    conn.close()


def get_service_row(service_id):
    conn = get_db()
    row = conn.execute(
        """SELECT s.*, u.username AS owner_username
           FROM services s JOIN users u ON s.owner_id = u.id
           WHERE s.id = ?""",
        (service_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def build_env_for_service(svc):
    env = os.environ.copy()
    env["PORT"] = str(svc["port"])
    env["PYTHONUNBUFFERED"] = "1"
    env["ETHAN_VPS_SLUG"] = svc["slug"]
    try:
        custom = json.loads(svc.get("env_json") or "{}")
        if isinstance(custom, dict):
            for k, v in custom.items():
                if k:
                    env[str(k)] = str(v)
    except Exception:
        pass
    return env


def run_build_command(service_id):
    svc = get_service_row(service_id)
    if not svc:
        return False
    ws = service_workspace(svc["slug"])
    cmd = (svc.get("build_cmd") or "").strip()
    if not cmd:
        if (ws / "requirements.txt").exists():
            cmd = f"{sys.executable} -m pip install -r requirements.txt --no-cache-dir"
        elif (ws / "package.json").exists():
            cmd = "npm install --no-audit --no-fund"
        else:
            append_log(service_id, "No build command needed.")
            return True
    append_log(service_id, f"$ {cmd}")
    env = build_env_for_service(svc)
    try:
        proc = subprocess.Popen(cmd, shell=True, cwd=str(ws), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        for line in iter(proc.stdout.readline, ""):
            if line:
                append_log(service_id, line.rstrip())
        proc.wait(timeout=300)
        ok = proc.returncode == 0
        append_log(service_id, "Build completed successfully." if ok else f"Build failed (exit {proc.returncode}).")
        return ok
    except Exception as e:
        append_log(service_id, f"Build error: {e}")
        return False


def stop_service_proc(service_id):
    with PROCESS_LOCK:
        info = RUNNING_PROCS.pop(service_id, None)
    if info and info.get("proc"):
        proc = info["proc"]
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    if os.name == "posix":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    pass
    update_service_status(service_id, "STOPPED")
    append_log(service_id, "Service stopped.")


def start_service_proc(service_id, run_build=False):
    svc = get_service_row(service_id)
    if not svc:
        return False, "Service not found"
    cpu_limit = float(get_setting("cpu_limit", "92") or 92)
    if SYSTEM_STATS["cpu_percent"] >= cpu_limit:
        append_log(service_id, f"[CPU GUARD] System CPU at {SYSTEM_STATS['cpu_percent']:.1f}% (>= {cpu_limit}%). Delaying start.")
        return False, f"CPU Guard active ({SYSTEM_STATS['cpu_percent']:.1f}%)."
    ws = service_workspace(svc["slug"])
    if svc["framework"] == "static" or svc["mode"] == "static" or svc["start_cmd"] == "static-serve":
        update_service_status(service_id, "RUNNING")
        append_log(service_id, f"Static website live at /app/{svc['slug']}/")
        return True, "Static site active"
    stop_service_proc(service_id)
    update_service_status(service_id, "STARTING")
    if run_build:
        run_build_command(service_id)
    start_cmd = (svc.get("start_cmd") or "").strip()
    if not start_cmd:
        detected = detect_project(ws)
        start_cmd = detected["start_cmd"]
        if not start_cmd:
            update_service_status(service_id, "STOPPED")
            append_log(service_id, "No start command or entry file detected.")
            return False, "No start command or entry file detected"
    if start_cmd == "static-serve":
        update_service_status(service_id, "RUNNING")
        append_log(service_id, f"Static website live at /app/{svc['slug']}/")
        return True, "Static site active"
    env = build_env_for_service(svc)
    append_log(service_id, f"Starting service on port {svc['port']}: {start_cmd}")
    try:
        kwargs = dict(shell=True, cwd=str(ws), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
        if os.name == "posix":
            kwargs["preexec_fn"] = os.setsid
        proc = subprocess.Popen(start_cmd, **kwargs)
    except Exception as e:
        update_service_status(service_id, "CRASHED")
        append_log(service_id, f"Failed to start: {e}")
        return False, str(e)
    with PROCESS_LOCK:
        RUNNING_PROCS[service_id] = {"proc": proc, "port": svc["port"], "started_at": time.time()}
    update_service_status(service_id, "RUNNING")

    def reader():
        try:
            for line in iter(proc.stdout.readline, ""):
                if line:
                    append_log(service_id, line.rstrip())
        except Exception:
            pass
        finally:
            code = proc.poll()
            with PROCESS_LOCK:
                cur = RUNNING_PROCS.get(service_id)
                if cur and cur["proc"] is proc:
                    RUNNING_PROCS.pop(service_id, None)
                    append_log(service_id, f"Process exited with code {code}")
                    update_service_status(service_id, "STOPPED" if code == 0 else "CRASHED")

    threading.Thread(target=reader, daemon=True).start()
    return True, "Started"


# =============================================================================
# BACKGROUND SYSTEM MONITOR & CPU GUARD
# =============================================================================
def read_system_metrics():
    cpu = ram_pct = ram_used = ram_total = disk_pct = 0.0
    if psutil:
        try:
            cpu = psutil.cpu_percent(interval=0.5)
            vm = psutil.virtual_memory()
            ram_pct = vm.percent
            ram_used = vm.used / (1024 * 1024)
            ram_total = vm.total / (1024 * 1024)
            disk_pct = psutil.disk_usage(str(BASE_DIR)).percent
        except Exception:
            pass
    else:
        try:
            mem = {}
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        mem[parts[0].strip()] = int(parts[1].strip().split()[0])
            total_kb = mem.get("MemTotal", 1)
            avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
            used_kb = max(0, total_kb - avail_kb)
            ram_total = total_kb / 1024.0
            ram_used = used_kb / 1024.0
            ram_pct = round((used_kb / total_kb) * 100.0, 1)
        except Exception:
            pass
    return cpu, ram_pct, ram_used, ram_total, disk_pct


def monitor_loop():
    high_cpu_streak = 0
    while True:
        try:
            cpu, ram_pct, ram_used, ram_total, disk_pct = read_system_metrics()
            cpu_limit = float(get_setting("cpu_limit", "92") or 92)
            high_cpu_streak = high_cpu_streak + 1 if cpu >= cpu_limit else 0
            with PROCESS_LOCK:
                active_count = sum(1 for v in RUNNING_PROCS.values() if v["proc"].poll() is None)
            SYSTEM_STATS.update({
                "cpu_percent": round(cpu, 1),
                "ram_percent": round(ram_pct, 1),
                "ram_used_mb": round(ram_used, 1),
                "ram_total_mb": round(ram_total, 1),
                "disk_percent": round(disk_pct, 1),
                "cpu_guard_triggered": high_cpu_streak >= 3,
                "last_updated": time.time(),
                "active_processes": active_count,
            })
        except Exception:
            pass
        time.sleep(2.5)


def serialize_service(row):
    d = dict(row)
    ws = service_workspace(d["slug"])
    endpoints = scan_api_endpoints(ws)
    d["endpoints_count"] = len(endpoints)
    d["app_url"] = f"/app/{d['slug']}/"
    d["api_prefix"] = f"/api/service/{d['slug']}"
    try:
        d["env"] = json.loads(d.get("env_json") or "{}")
    except Exception:
        d["env"] = {}
    with PROCESS_LOCK:
        info = RUNNING_PROCS.get(d["id"])
        is_alive = bool(info and info["proc"].poll() is None)
    if d["framework"] == "static" or d["mode"] == "static":
        pass
    elif is_alive and d["status"] != "RUNNING":
        d["status"] = "RUNNING"
    elif not is_alive and d["status"] == "RUNNING":
        d["status"] = "STOPPED"
    d["github_pat_set"] = bool(d.get("github_pat"))
    d["github_pat"] = ""
    return d


def serialize_user(row):
    d = dict(row)
    d.pop("password_hash", None)
    conn = get_db()
    cnt = conn.execute("SELECT COUNT(*) FROM services WHERE owner_id = ?", (d["id"],)).fetchone()[0]
    conn.close()
    d["service_count"] = cnt
    return d


# =============================================================================
# PAGE & HEALTH ROUTES
# =============================================================================
@app.route("/")
def index():
    return render_template("index.html", settings=get_all_settings(mask_secrets=True))


@app.route("/health")
def health():
    return jsonify({"status": "ok", "brand": BRAND_NAME, "gemini_model": get_setting("gemini_model", DEFAULT_GEMINI_MODEL), "stats": SYSTEM_STATS})


# =============================================================================
# AUTH ROUTES
# =============================================================================
@app.route("/api/auth/me")
def auth_me():
    user = get_current_user()
    settings = get_all_settings(mask_secrets=True)
    if not user:
        return jsonify({"authenticated": False, "settings": settings})
    return jsonify({"authenticated": True, "user": serialize_user(user), "settings": settings})


@app.route("/api/auth/admin-login", methods=["POST"])
def auth_admin_login():
    data = request.get_json(force=True, silent=True) or {}
    password = str(data.get("password", "")).strip()
    if not password:
        return jsonify({"error": "Password required"}), 400
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE username = ? AND role = 'admin'", (ADMIN_USERNAME,)).fetchone()
    conn.close()
    if not row or not (check_password_hash(row["password_hash"], password) or password == ADMIN_PASSWORD):
        return jsonify({"error": "Invalid Admin password"}), 401
    session["user_id"] = row["id"]
    session["role"] = "admin"
    return jsonify({"success": True, "user": serialize_user(row)})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(force=True, silent=True) or {}
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE lower(username) = lower(?)", (username,)).fetchone()
    conn.close()
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Invalid username or password"}), 401
    if row["is_banned"]:
        return jsonify({"error": "Account suspended. Contact @" + TELEGRAM_HANDLE}), 403
    session["user_id"] = row["id"]
    session["role"] = row["role"]
    return jsonify({"success": True, "user": serialize_user(row)})


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    if get_setting("allow_signup", "1") != "1":
        return jsonify({"error": "Registration is currently closed"}), 403
    data = request.get_json(force=True, silent=True) or {}
    username = re.sub(r"[^a-zA-Z0-9_.-]", "", str(data.get("username", "")).strip())
    password = str(data.get("password", "")).strip()
    telegram = str(data.get("telegram", "")).strip()
    if len(username) < 3 or len(username) > 24:
        return jsonify({"error": "Username must be 3-24 characters"}), 400
    if len(password) < 4:
        return jsonify({"error": "Password must be at least 4 characters"}), 400
    if username.lower() == ADMIN_USERNAME.lower():
        return jsonify({"error": "Username reserved"}), 400
    conn = get_db()
    if conn.execute("SELECT id FROM users WHERE lower(username) = lower(?)", (username,)).fetchone():
        conn.close()
        return jsonify({"error": "Username already taken"}), 409
    cur = conn.execute(
        """INSERT INTO users (username, password_hash, role, server_limit, plan_name, is_banned, telegram, created_at)
           VALUES (?, ?, 'user', 1, 'Free', 0, ?, ?)""",
        (username, generate_password_hash(password), telegram, datetime.utcnow().isoformat()),
    )
    uid = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    conn.close()
    session["user_id"] = uid
    session["role"] = "user"
    return jsonify({"success": True, "user": serialize_user(row)})


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.clear()
    return jsonify({"success": True})


# =============================================================================
# AI BOT BUILDER & GEMINI 3 FLASH ROUTES
# =============================================================================
@app.route("/api/ai/chat", methods=["POST"])
@login_required
def api_ai_chat(user):
    data = request.get_json(force=True, silent=True) or {}
    prompt = str(data.get("prompt", "")).strip()
    override_key = str(data.get("api_key", "")).strip()
    if not prompt:
        return jsonify({"error": "Prompt is required"}), 400
    sys_msg = (
        "You are ETHAN HOSTING VPS AI Assistant powered by Gemini 3 Flash. "
        "Reply clearly in the user's language (Bangla, Banglish, or English). "
        "Give ready-to-run, bug-free code in any programming language requested."
    )
    text, err = call_gemini_flash(prompt, sys_msg, override_key)
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"success": True, "reply": text, "model": get_setting("gemini_model", DEFAULT_GEMINI_MODEL)})


@app.route("/api/ai/build-bot", methods=["POST"])
@login_required
def api_ai_build_bot(user):
    data = request.get_json(force=True, silent=True) or {}
    bot_name = str(data.get("name", "")).strip() or "ETHAN_AI_BOT"
    language = str(data.get("language", "python")).strip().lower()
    bot_token = str(data.get("bot_token", "")).strip()
    admin_id = str(data.get("admin_id", "")).strip()
    commands = str(data.get("commands", "")).strip()
    raw_code_or_prompt = str(data.get("code_or_prompt", "")).strip()
    override_key = str(data.get("api_key", "")).strip()
    auto_start = bool(data.get("auto_start", True))

    # Check server limit for non-admin
    conn = get_db()
    cur_count = conn.execute("SELECT COUNT(*) FROM services WHERE owner_id = ?", (user["id"],)).fetchone()[0]
    conn.close()
    if user["role"] != "admin" and cur_count >= int(user["server_limit"]):
        return jsonify({"error": f"Server limit reached ({user['server_limit']}). Upgrade via bKash {BKASH_NUMBER} or redeem a code!"}), 403

    ext_map = {
        "python": ("bot.py", "requests\n"),
        "python-flask": ("app.py", "flask\nrequests\n"),
        "python-fastapi": ("main.py", "fastapi\nuvicorn\nrequests\n"),
        "javascript": ("index.js", ""),
        "html": ("index.html", ""),
        "php": ("index.php", ""),
        "bash": ("bot.sh", ""),
        "go": ("main.go", ""),
        "ruby": ("bot.rb", ""),
        "java": ("Main.java", ""),
        "cpp": ("main.cpp", ""),
        "c": ("main.c", ""),
        "rust": ("main.rs", ""),
    }
    filename, default_reqs = ext_map.get(language, ("bot.py", "requests\n"))

    api_key, model = get_active_gemini_config(override_key)
    ai_used = False
    ai_note = ""

    if api_key and (raw_code_or_prompt or commands):
        sys_inst = (
            f"You are an expert senior software engineer for ETHAN HOSTING VPS. "
            f"Output ONLY raw runnable source code for filename `{filename}` ({language}) with NO markdown fences and NO explanations. "
            f"Read BOT_TOKEN, ADMIN_ID, PORT, and GEMINI_API_KEY from environment variables using os.environ / process.env (never hardcode secrets). "
            f"If building a Telegram bot in Python, use lightweight `requests` long-polling (`getUpdates`) so it installs fast and never crashes on Render/Railway free tier. "
            f"Support ALL requested commands cleanly, including Bangla/English UTF-8 replies."
        )
        user_prompt = (
            f"Project/Bot Name: {bot_name}\n"
            f"Language: {language}\n"
            f"Target File: {filename}\n"
            f"Requested Commands:\n{commands or '/start, /help, /status'}\n\n"
            f"Existing Code or Instructions:\n{raw_code_or_prompt or 'Create a clean, full-featured bot implementing the commands above.'}\n"
            f"Remember: BOT_TOKEN and ADMIN_ID will be injected in .env automatically."
        )
        generated, err = call_gemini_flash(user_prompt, sys_inst, override_key)
        if generated and not err:
            code = strip_code_fences(generated)
            ai_used = True
            ai_note = f"Generated & auto-fixed with {model}"
        else:
            ai_note = f"Gemini fallback ({err})"
            code = raw_code_or_prompt if (raw_code_or_prompt and ("def " in raw_code_or_prompt or "import " in raw_code_or_prompt or "<html" in raw_code_or_prompt.lower())) else build_fallback_python_bot(bot_name, commands)
    else:
        if raw_code_or_prompt and (
            language in ("html", "php", "bash", "go", "ruby", "java", "cpp", "c", "rust", "javascript")
            or "import " in raw_code_or_prompt
            or "def " in raw_code_or_prompt
        ):
            code = raw_code_or_prompt
            ai_note = "Deployed your provided code directly (add Gemini API key for AI auto-rewrite)."
        else:
            filename = "bot.py"
            default_reqs = "requests\n"
            code = build_fallback_python_bot(bot_name, commands)
            ai_note = "Built with instant Python bot engine (add Gemini API key for Gemini 3 Flash AI generation)."

    slug = unique_slug(bot_name)
    ws = service_workspace(slug)
    (ws / filename).write_text(code, encoding="utf-8")
    if default_reqs and not (ws / "requirements.txt").exists():
        (ws / "requirements.txt").write_text(default_reqs, encoding="utf-8")
    if language == "javascript" and not (ws / "package.json").exists():
        (ws / "package.json").write_text(
            json.dumps({"name": slug, "version": "1.0.0", "main": "index.js", "scripts": {"start": "node index.js"}}, indent=2),
            encoding="utf-8",
        )

    env = {}
    if bot_token:
        env["BOT_TOKEN"] = bot_token
    if admin_id:
        env["ADMIN_ID"] = admin_id
    if api_key:
        env["GEMINI_API_KEY"] = api_key
        env["GEMINI_MODEL"] = model

    (ws / ".env").write_text("\n".join(f"{k}={v}" for k, v in env.items()) + ("\n" if env else ""), encoding="utf-8")

    detected = detect_project(ws)
    port = allocate_port()
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO services (owner_id, name, slug, mode, framework, port, build_cmd, start_cmd, entry_file,
           github_url, github_branch, github_pat, env_json, status, auto_restart, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'main', '', ?, 'STOPPED', 1, ?)""",
        (
            user["id"],
            bot_name,
            slug,
            detected["mode"],
            detected["framework"],
            port,
            detected["build_cmd"],
            detected["start_cmd"],
            detected["entry_file"],
            json.dumps(env),
            datetime.utcnow().isoformat(),
        ),
    )
    sid = cur.lastrowid
    conn.commit()
    conn.close()

    append_log(sid, f"[AI BUILDER] {ai_note}")
    append_log(sid, f"Saved {filename} ({len(code)} bytes). Commands: {commands or 'default'}")

    if auto_start:
        threading.Thread(target=start_service_proc, args=(sid, bool(detected["build_cmd"])), daemon=True).start()

    svc = get_service_row(sid)
    return jsonify({
        "success": True,
        "ai_used": ai_used,
        "note": ai_note,
        "filename": filename,
        "code_preview": code[:1200],
        "service": serialize_service(svc),
    })


# =============================================================================
# STATS, PLANS, REDEEM & BKASH
# =============================================================================
@app.route("/api/stats")
@login_required
def api_stats(user):
    conn = get_db()
    if user["role"] == "admin":
        total_services = conn.execute("SELECT COUNT(*) FROM services").fetchone()[0]
        running_services = conn.execute("SELECT COUNT(*) FROM services WHERE status = 'RUNNING'").fetchone()[0]
        total_users = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'user'").fetchone()[0]
        pending_orders = conn.execute("SELECT COUNT(*) FROM bkash_orders WHERE status = 'PENDING'").fetchone()[0]
        active_codes = conn.execute("SELECT COUNT(*) FROM redeem_codes WHERE is_active = 1").fetchone()[0]
    else:
        total_services = conn.execute("SELECT COUNT(*) FROM services WHERE owner_id = ?", (user["id"],)).fetchone()[0]
        running_services = conn.execute("SELECT COUNT(*) FROM services WHERE owner_id = ? AND status = 'RUNNING'", (user["id"],)).fetchone()[0]
        total_users = 0
        pending_orders = conn.execute("SELECT COUNT(*) FROM bkash_orders WHERE user_id = ? AND status = 'PENDING'", (user["id"],)).fetchone()[0]
        active_codes = 0
    conn.close()
    return jsonify({
        **SYSTEM_STATS,
        "total_services": total_services,
        "running_services": running_services,
        "total_users": total_users,
        "pending_orders": pending_orders,
        "active_codes": active_codes,
        "gemini_ready": bool(get_active_gemini_config()[0]),
        "gemini_model": get_setting("gemini_model", DEFAULT_GEMINI_MODEL),
        "user": serialize_user(user),
    })


@app.route("/api/plans")
def api_plans():
    conn = get_db()
    rows = conn.execute("SELECT * FROM plans ORDER BY price_bdt ASC").fetchall()
    conn.close()
    return jsonify({"plans": [dict(r) for r in rows], "bkash_number": get_setting("bkash_number", BKASH_NUMBER), "telegram": get_setting("telegram", TELEGRAM_HANDLE)})


@app.route("/api/redeem", methods=["POST"])
@login_required
def api_redeem(user):
    data = request.get_json(force=True, silent=True) or {}
    code_str = str(data.get("code", "")).strip().upper()
    if not code_str:
        return jsonify({"error": "Enter a redeem code"}), 400
    conn = get_db()
    code = conn.execute("SELECT * FROM redeem_codes WHERE upper(code) = ? AND is_active = 1", (code_str,)).fetchone()
    if not code:
        conn.close()
        return jsonify({"error": "Invalid or expired redeem code"}), 404
    if code["used_count"] >= code["max_uses"]:
        conn.close()
        return jsonify({"error": "Redeem code usage limit reached"}), 400
    if conn.execute("SELECT id FROM redeem_uses WHERE code_id = ? AND user_id = ?", (code["id"], user["id"])).fetchone():
        conn.close()
        return jsonify({"error": "You have already used this code"}), 400
    now = datetime.utcnow()
    expires = (now + timedelta(days=int(code["duration_days"]))).isoformat()
    new_limit = int(user["server_limit"]) + int(code["server_bonus"])
    conn.execute("UPDATE users SET server_limit = ?, plan_name = ?, plan_expires_at = ? WHERE id = ?", (new_limit, code["plan_name"], expires, user["id"]))
    conn.execute("UPDATE redeem_codes SET used_count = used_count + 1 WHERE id = ?", (code["id"],))
    conn.execute("INSERT INTO redeem_uses (code_id, user_id, used_at) VALUES (?, ?, ?)", (code["id"], user["id"], now.isoformat()))
    conn.commit()
    updated = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
    conn.close()
    return jsonify({"success": True, "message": f"Redeemed! +{code['server_bonus']} server limit ({code['plan_name']}).", "user": serialize_user(updated)})


@app.route("/api/bkash/orders", methods=["GET", "POST"])
@login_required
def api_bkash_orders(user):
    conn = get_db()
    if request.method == "GET":
        if user["role"] == "admin":
            rows = conn.execute("SELECT o.*, u.username FROM bkash_orders o JOIN users u ON o.user_id = u.id ORDER BY o.id DESC").fetchall()
        else:
            rows = conn.execute("SELECT o.*, u.username FROM bkash_orders o JOIN users u ON o.user_id = u.id WHERE o.user_id = ? ORDER BY o.id DESC", (user["id"],)).fetchall()
        conn.close()
        return jsonify({"orders": [dict(r) for r in rows]})
    data = request.get_json(force=True, silent=True) or {}
    sender_number = str(data.get("sender_number", "")).strip()
    trx_id = str(data.get("trx_id", "")).strip().upper()
    if not sender_number or not trx_id:
        conn.close()
        return jsonify({"error": "Sender bKash number and TrxID are required"}), 400
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (data.get("plan_id"),)).fetchone()
    if not plan:
        conn.close()
        return jsonify({"error": "Selected plan not found"}), 404
    conn.execute(
        """INSERT INTO bkash_orders (user_id, plan_name, amount_bdt, server_limit_grant, duration_days, sender_number, trx_id, status, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
        (user["id"], plan["name"], plan["price_bdt"], plan["server_limit"], plan["duration_days"], sender_number, trx_id, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "bKash payment submitted! Admin will verify shortly."})


# =============================================================================
# ADMIN ROUTES
# =============================================================================
@app.route("/api/admin/users")
@admin_required
def admin_list_users(user):
    conn = get_db()
    rows = conn.execute("SELECT * FROM users ORDER BY role DESC, id DESC").fetchall()
    conn.close()
    return jsonify({"users": [serialize_user(r) for r in rows]})


@app.route("/api/admin/users/<int:uid>", methods=["PATCH", "DELETE"])
@admin_required
def admin_modify_user(user, uid):
    conn = get_db()
    target = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not target:
        conn.close()
        return jsonify({"error": "User not found"}), 404
    if request.method == "DELETE":
        if target["role"] == "admin":
            conn.close()
            return jsonify({"error": "Cannot delete admin"}), 400
        svcs = conn.execute("SELECT id, slug FROM services WHERE owner_id = ?", (uid,)).fetchall()
        conn.close()
        for s in svcs:
            stop_service_proc(s["id"])
            shutil.rmtree(service_workspace(s["slug"]), ignore_errors=True)
        conn = get_db()
        conn.execute("DELETE FROM services WHERE owner_id = ?", (uid,))
        conn.execute("DELETE FROM users WHERE id = ?", (uid,))
        conn.commit()
        conn.close()
        return jsonify({"success": True})
    data = request.get_json(force=True, silent=True) or {}
    server_limit = max(0, int(data.get("server_limit", target["server_limit"])))
    plan_name = str(data.get("plan_name", target["plan_name"]))
    is_banned = 0 if target["role"] == "admin" else int(bool(data.get("is_banned", target["is_banned"])))
    conn.execute("UPDATE users SET server_limit = ?, plan_name = ?, is_banned = ? WHERE id = ?", (server_limit, plan_name, is_banned, uid))
    conn.commit()
    updated = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    conn.close()
    return jsonify({"success": True, "user": serialize_user(updated)})


@app.route("/api/admin/redeem-codes", methods=["GET", "POST"])
@admin_required
def admin_redeem_codes(user):
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("SELECT * FROM redeem_codes ORDER BY id DESC").fetchall()
        conn.close()
        return jsonify({"codes": [dict(r) for r in rows]})
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code", "")).strip().upper() or f"ETHAN-{secrets.token_hex(3).upper()}"
    try:
        conn.execute(
            """INSERT INTO redeem_codes (code, server_bonus, duration_days, plan_name, max_uses, used_count, is_active, created_at)
               VALUES (?, ?, ?, ?, ?, 0, 1, ?)""",
            (code, max(1, int(data.get("server_bonus", 2))), max(1, int(data.get("duration_days", 30))),
             str(data.get("plan_name", "Pro")).strip() or "Pro", max(1, int(data.get("max_uses", 1))), datetime.utcnow().isoformat()),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Code already exists"}), 409
    conn.close()
    return jsonify({"success": True, "code": code})


@app.route("/api/admin/redeem-codes/<int:cid>", methods=["DELETE"])
@admin_required
def admin_delete_redeem(user, cid):
    conn = get_db()
    conn.execute("DELETE FROM redeem_codes WHERE id = ?", (cid,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/admin/bkash/orders/<int:oid>/action", methods=["POST"])
@admin_required
def admin_bkash_action(user, oid):
    action = str((request.get_json(force=True, silent=True) or {}).get("action", "")).upper()
    if action not in ("APPROVE", "REJECT"):
        return jsonify({"error": "Invalid action"}), 400
    conn = get_db()
    order = conn.execute("SELECT * FROM bkash_orders WHERE id = ?", (oid,)).fetchone()
    if not order or order["status"] != "PENDING":
        conn.close()
        return jsonify({"error": "Order not found or already processed"}), 400
    if action == "APPROVE":
        expires = (datetime.utcnow() + timedelta(days=int(order["duration_days"]))).isoformat()
        target = conn.execute("SELECT * FROM users WHERE id = ?", (order["user_id"],)).fetchone()
        if target:
            conn.execute(
                "UPDATE users SET server_limit = ?, plan_name = ?, plan_expires_at = ? WHERE id = ?",
                (max(int(target["server_limit"]), int(order["server_limit_grant"])), order["plan_name"], expires, target["id"]),
            )
        conn.execute("UPDATE bkash_orders SET status = 'APPROVED' WHERE id = ?", (oid,))
    else:
        conn.execute("UPDATE bkash_orders SET status = 'REJECTED' WHERE id = ?", (oid,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings(user):
    if request.method == "GET":
        return jsonify({"settings": get_all_settings(mask_secrets=True)})
    data = request.get_json(force=True, silent=True) or {}
    allowed = {"brand_name", "telegram", "bkash_number", "cpu_limit", "auto_refresh_sec", "default_theme", "allow_signup", "gemini_api_key", "gemini_model"}
    for k, v in data.items():
        if k in allowed:
            if k == "gemini_api_key" and not str(v).strip():
                continue  # Don't wipe existing key if left blank
            set_setting(k, str(v).strip())
    return jsonify({"success": True, "settings": get_all_settings(mask_secrets=True)})


# =============================================================================
# SERVICE CRUD, DEPLOY & CONTROL
# =============================================================================
def can_access_service(user, svc):
    return user["role"] == "admin" or svc["owner_id"] == user["id"]


@app.route("/api/services")
@login_required
def list_services(user):
    flt = request.args.get("filter", "all")
    conn = get_db()
    if user["role"] == "admin":
        if flt == "admin":
            rows = conn.execute("SELECT s.*, u.username AS owner_username FROM services s JOIN users u ON s.owner_id = u.id WHERE u.role = 'admin' ORDER BY s.id DESC").fetchall()
        elif flt == "customers":
            rows = conn.execute("SELECT s.*, u.username AS owner_username FROM services s JOIN users u ON s.owner_id = u.id WHERE u.role != 'admin' ORDER BY s.id DESC").fetchall()
        else:
            rows = conn.execute("SELECT s.*, u.username AS owner_username FROM services s JOIN users u ON s.owner_id = u.id ORDER BY s.id DESC").fetchall()
    else:
        rows = conn.execute("SELECT s.*, u.username AS owner_username FROM services s JOIN users u ON s.owner_id = u.id WHERE s.owner_id = ? ORDER BY s.id DESC", (user["id"],)).fetchall()
    conn.close()
    return jsonify({"services": [serialize_service(r) for r in rows]})


def apply_blueprint(ws: Path, blueprint: str, name: str):
    if blueprint == "flask-api":
        (ws / "requirements.txt").write_text("flask\n", encoding="utf-8")
        (ws / "app.py").write_text(
            f'''import os\nfrom flask import Flask, jsonify, request\napp = Flask(__name__)\n\n@app.route("/")\ndef home():\n    return jsonify({{"service": "{name}", "powered_by": "ETHAN HOSTING VPS", "tg": "@{TELEGRAM_HANDLE}", "routes": ["/status", "/echo?msg=hi"]}})\n\n@app.route("/status")\ndef status():\n    return jsonify({{"ok": True, "status": "LIVE"}})\n\n@app.route("/echo")\ndef echo():\n    return jsonify({{"echo": request.args.get("msg", "ETHAN")}})\n\nif __name__ == "__main__":\n    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10001)))\n''',
            encoding="utf-8",
        )
    elif blueprint == "html-site":
        (ws / "index.html").write_text(
            f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{name}</title><style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#050812;color:#e9f2ff;font-family:system-ui}}.card{{padding:2rem;border-radius:18px;background:#0c1224;border:1px solid #00ff9c66;text-align:center}}</style></head><body><div class="card"><h1 style="color:#00ff9c">{name}</h1><p>Live on ETHAN HOSTING VPS</p><a style="color:#00d9ff" href="https://t.me/{TELEGRAM_HANDLE}">@{TELEGRAM_HANDLE}</a></div></body></html>""",
            encoding="utf-8",
        )
    elif blueprint == "tg-bot":
        (ws / "requirements.txt").write_text("requests\n", encoding="utf-8")
        (ws / "bot.py").write_text(build_fallback_python_bot(name, "/start: Welcome\n/help: Show commands\n/status: Check bot status"), encoding="utf-8")


@app.route("/api/services/deploy", methods=["POST"])
@login_required
def deploy_service(user):
    form = request.form if request.form else (request.get_json(silent=True) or {})
    name = str(form.get("name", "")).strip()
    if not name:
        return jsonify({"error": "Service name is required"}), 400
    owner_id = int(form.get("owner_id")) if (user["role"] == "admin" and form.get("owner_id")) else user["id"]
    conn = get_db()
    owner_row = conn.execute("SELECT * FROM users WHERE id = ?", (owner_id,)).fetchone()
    if not owner_row:
        conn.close()
        return jsonify({"error": "Owner not found"}), 404
    cur_count = conn.execute("SELECT COUNT(*) FROM services WHERE owner_id = ?", (owner_id,)).fetchone()[0]
    conn.close()
    if owner_row["role"] != "admin" and cur_count >= int(owner_row["server_limit"]):
        return jsonify({"error": f"Server limit reached ({owner_row['server_limit']})."}), 403
    slug = unique_slug(form.get("slug") or name)
    mode = str(form.get("mode", "auto")).strip() or "auto"
    blueprint = str(form.get("blueprint", "")).strip()
    github_url = str(form.get("github_url", "")).strip()
    github_branch = str(form.get("github_branch", "main")).strip() or "main"
    github_pat = str(form.get("github_pat", "")).strip()
    auto_build = str(form.get("auto_build", "1")).lower() in ("1", "true", "yes", "on")
    auto_start = str(form.get("auto_start", "1")).lower() in ("1", "true", "yes", "on")
    ws = service_workspace(slug)
    if blueprint:
        apply_blueprint(ws, blueprint, name)
    if github_url:
        clone_url = github_url.replace("https://", f"https://{github_pat}@", 1) if (github_pat and github_url.startswith("https://")) else github_url
        try:
            subprocess.run(["git", "clone", "--depth", "1", "-b", github_branch, clone_url, str(ws)], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        except Exception as e:
            return jsonify({"error": f"Git clone failed: {e}"}), 400
    zip_file = request.files.get("zip_file")
    if zip_file and zip_file.filename:
        tmp_zip = ws / "_upload.zip"
        zip_file.save(str(tmp_zip))
        try:
            with zipfile.ZipFile(str(tmp_zip), "r") as zf:
                for member in zf.infolist():
                    target = (ws / member.filename).resolve()
                    if ws.resolve() in target.parents or target == ws.resolve():
                        zf.extract(member, str(ws))
        except Exception as e:
            return jsonify({"error": f"Invalid ZIP: {e}"}), 400
        finally:
            if tmp_zip.exists():
                tmp_zip.unlink()
        entries = [x for x in ws.iterdir() if x.name != "__MACOSX"]
        if len(entries) == 1 and entries[0].is_dir():
            inner = entries[0]
            for item in list(inner.iterdir()):
                dest = ws / item.name
                if not dest.exists():
                    shutil.move(str(item), str(dest))
            shutil.rmtree(inner, ignore_errors=True)
    for f in request.files.getlist("files"):
        if f and f.filename:
            fn = secure_filename(f.filename)
            if fn:
                f.save(str(ws / fn))
    detected = detect_project(ws)
    framework = "static" if mode == "static" else detected["framework"]
    final_mode = detected["mode"] if mode == "auto" else mode
    build_cmd = str(form.get("build_cmd", "")).strip() or detected["build_cmd"]
    start_cmd = str(form.get("start_cmd", "")).strip() or detected["start_cmd"]
    port = allocate_port()
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO services (owner_id, name, slug, mode, framework, port, build_cmd, start_cmd, entry_file,
           github_url, github_branch, github_pat, env_json, status, auto_restart, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'STOPPED', 1, ?)""",
        (owner_id, name, slug, final_mode, framework, port, build_cmd, start_cmd, detected["entry_file"], github_url, github_branch, github_pat, datetime.utcnow().isoformat()),
    )
    sid = cur.lastrowid
    conn.commit()
    conn.close()
    append_log(sid, f"Deployed '{name}' ({framework}, port {port})")
    if auto_start:
        threading.Thread(target=start_service_proc, args=(sid, auto_build), daemon=True).start()
    return jsonify({"success": True, "service": serialize_service(get_service_row(sid))})


@app.route("/api/services/<int:sid>", methods=["GET", "DELETE"])
@login_required
def service_detail(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    if request.method == "DELETE":
        stop_service_proc(sid)
        shutil.rmtree(service_workspace(svc["slug"]), ignore_errors=True)
        lf = LOGS_DIR / f"svc_{sid}.log"
        if lf.exists():
            lf.unlink()
        conn = get_db()
        conn.execute("DELETE FROM services WHERE id = ?", (sid,))
        conn.commit()
        conn.close()
        return jsonify({"success": True})
    return jsonify({"service": serialize_service(svc)})


@app.route("/api/services/<int:sid>/action", methods=["POST"])
@login_required
def service_action(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    action = str((request.get_json(force=True, silent=True) or {}).get("action", "")).lower()
    if action == "start":
        ok, msg = start_service_proc(sid, False)
        return jsonify({"success": ok, "message": msg})
    if action == "stop":
        stop_service_proc(sid)
        return jsonify({"success": True, "message": "Stopped"})
    if action == "restart":
        stop_service_proc(sid)
        ok, msg = start_service_proc(sid, False)
        return jsonify({"success": ok, "message": msg})
    if action == "build":
        threading.Thread(target=run_build_command, args=(sid,), daemon=True).start()
        return jsonify({"success": True, "message": "Build started"})
    if action == "redeploy":
        threading.Thread(target=start_service_proc, args=(sid, True), daemon=True).start()
        return jsonify({"success": True, "message": "Redeploying..."})
    return jsonify({"error": "Unknown action"}), 400


@app.route("/api/services/<int:sid>/logs")
@login_required
def service_logs(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    return jsonify({"logs": list(get_log_buffer(sid)), "status": svc["status"]})


@app.route("/api/services/<int:sid>/shell", methods=["POST"])
@login_required
def service_shell(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    cmd = str((request.get_json(force=True, silent=True) or {}).get("command", "")).strip()
    if not cmd:
        return jsonify({"error": "Command empty"}), 400
    if user["role"] != "admin":
        blocked = ("rm -rf /", "shutdown", "reboot", "mkfs", "dd if=", "chmod 777 /", "cat /etc/shadow")
        if any(b in cmd.lower() for b in blocked):
            return jsonify({"output": "Blocked command for non-admin user.", "code": 1})
    ws = service_workspace(svc["slug"])
    try:
        res = subprocess.run(cmd, shell=True, cwd=str(ws), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30, env=build_env_for_service(svc))
        return jsonify({"output": res.stdout or "(no output)", "code": res.returncode})
    except subprocess.TimeoutExpired:
        return jsonify({"output": "Command timed out (30s limit).", "code": 124})
    except Exception as e:
        return jsonify({"output": str(e), "code": 1})


@app.route("/api/services/<int:sid>/env", methods=["GET", "POST"])
@login_required
def service_env(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    if request.method == "GET":
        try:
            env = json.loads(svc.get("env_json") or "{}")
        except Exception:
            env = {}
        return jsonify({"env": env})
    env = (request.get_json(force=True, silent=True) or {}).get("env", {})
    clean = {str(k).strip(): str(v) for k, v in env.items() if str(k).strip()} if isinstance(env, dict) else {}
    conn = get_db()
    conn.execute("UPDATE services SET env_json = ? WHERE id = ?", (json.dumps(clean), sid))
    conn.commit()
    conn.close()
    ws = service_workspace(svc["slug"])
    (ws / ".env").write_text("\n".join(f"{k}={v}" for k, v in clean.items()) + ("\n" if clean else ""), encoding="utf-8")
    return jsonify({"success": True, "env": clean})


@app.route("/api/services/<int:sid>/endpoints")
@login_required
def service_endpoints(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    ws = service_workspace(svc["slug"])
    base = request.host_url.rstrip("/")
    return jsonify({
        "framework": svc["framework"],
        "status": svc["status"],
        "port": svc["port"],
        "app_url": f"{base}/app/{svc['slug']}/",
        "api_prefix": f"{base}/api/service/{svc['slug']}",
        "endpoints": scan_api_endpoints(ws),
    })


@app.route("/api/services/<int:sid>/test-endpoint", methods=["POST"])
@login_required
def service_test_endpoint(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    data = request.get_json(force=True, silent=True) or {}
    method = str(data.get("method", "GET")).upper()
    path = str(data.get("path", "/")).strip()
    if not path.startswith("/"):
        path = "/" + path
    body_text = str(data.get("body", "")).strip()
    target_url = f"http://127.0.0.1:{svc['port']}{path}"
    headers = {"Content-Type": "application/json"} if (method in ("POST", "PUT", "PATCH") and body_text) else {}
    body_bytes = body_text.encode("utf-8") if headers else None
    req = urllib.request.Request(target_url, data=body_bytes, headers=headers, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return jsonify({"status": resp.status, "latency_ms": int((time.time() - t0) * 1000), "content_type": resp.headers.get("Content-Type", ""), "body": resp.read().decode("utf-8", errors="replace")})
    except urllib.error.HTTPError as e:
        return jsonify({"status": e.code, "latency_ms": int((time.time() - t0) * 1000), "content_type": e.headers.get("Content-Type", ""), "body": e.read().decode("utf-8", errors="replace")})
    except Exception as e:
        return jsonify({"status": 0, "latency_ms": int((time.time() - t0) * 1000), "content_type": "text/plain", "body": f"Connection error: {e}"})


@app.route("/api/services/<int:sid>/files", methods=["GET", "POST", "DELETE"])
@login_required
def service_files(user, sid):
    svc = get_service_row(sid)
    if not svc or not can_access_service(user, svc):
        return jsonify({"error": "Service not found"}), 404
    ws = service_workspace(svc["slug"])
    if request.method == "GET":
        rel = request.args.get("path", "")
        if rel:
            try:
                target = safe_resolve(ws, rel)
            except ValueError:
                return jsonify({"error": "Invalid path"}), 400
            if target.is_file():
                return jsonify({"path": rel, "content": target.read_text(encoding="utf-8", errors="replace")})
        items = []
        for p in sorted(ws.rglob("*")):
            if any(part in ("__pycache__", "node_modules", ".git") for part in p.parts):
                continue
            items.append({"path": str(p.relative_to(ws)), "is_dir": p.is_dir(), "size": p.stat().st_size if p.is_file() else 0})
        return jsonify({"files": items[:300]})
    if request.method == "POST":
        if request.files.get("file"):
            f = request.files["file"]
            fn = secure_filename(f.filename)
            if not fn:
                return jsonify({"error": "Invalid filename"}), 400
            f.save(str(ws / fn))
            return jsonify({"success": True, "path": fn})
        data = request.get_json(force=True, silent=True) or {}
        rel = str(data.get("path", "")).strip()
        if not rel:
            return jsonify({"error": "Path required"}), 400
        try:
            target = safe_resolve(ws, rel)
        except ValueError:
            return jsonify({"error": "Invalid path"}), 400
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(data.get("content", "")), encoding="utf-8")
        return jsonify({"success": True, "path": rel})
    rel = request.args.get("path", "") or (request.get_json(silent=True) or {}).get("path", "")
    if not rel:
        return jsonify({"error": "Path required"}), 400
    try:
        target = safe_resolve(ws, rel)
    except ValueError:
        return jsonify({"error": "Invalid path"}), 400
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    elif target.exists():
        target.unlink()
    return jsonify({"success": True})


# =============================================================================
# REVERSE PROXY (/app/<slug>/... & /api/service/<slug>/...)
# =============================================================================
def proxy_to_service(slug, subpath=""):
    conn = get_db()
    row = conn.execute("SELECT * FROM services WHERE slug = ?", (slug,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": f"Hosted service '{slug}' not found"}), 404
    svc = dict(row)
    ws = service_workspace(slug)
    if svc["framework"] == "static" or svc["mode"] == "static":
        rel = subpath.lstrip("/") or "index.html"
        target = ws / rel
        if not target.exists() or target.is_dir():
            rel = f"{rel}/index.html" if (ws / rel / "index.html").exists() else "index.html"
        return send_from_directory(str(ws), rel)
    qs = request.query_string.decode("utf-8", errors="ignore")
    target_url = f"http://127.0.0.1:{svc['port']}/{subpath.lstrip('/')}" + (f"?{qs}" if qs else "")
    fwd_headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length", "connection", "transfer-encoding")}
    body = request.get_data() if request.method in ("POST", "PUT", "PATCH", "DELETE") else None
    req = urllib.request.Request(target_url, data=body, headers=fwd_headers, method=request.method)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return Response(resp.read(), status=resp.status, content_type=resp.headers.get("Content-Type", "text/html; charset=utf-8"))
    except urllib.error.HTTPError as e:
        return Response(e.read(), status=e.code, content_type=e.headers.get("Content-Type", "text/plain"))
    except Exception as e:
        return jsonify({"error": "Service unavailable or stopped", "service": svc["name"], "status": svc["status"], "detail": str(e)}), 502


@app.route("/app/<slug>", defaults={"subpath": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@app.route("/app/<slug>/", defaults={"subpath": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@app.route("/app/<slug>/<path:subpath>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def hosted_app_proxy(slug, subpath):
    return proxy_to_service(slug, subpath)


@app.route("/api/service/<slug>", defaults={"subpath": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@app.route("/api/service/<slug>/", defaults={"subpath": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@app.route("/api/service/<slug>/<path:subpath>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def hosted_api_proxy(slug, subpath):
    return proxy_to_service(slug, subpath)


# =============================================================================
# BOOTSTRAP
# =============================================================================
init_db()
threading.Thread(target=monitor_loop, daemon=True).start()

if __name__ == "__main__":
    print(f"""
============================================================
  {BRAND_NAME}  |  ULTRA ADMIN + GEMINI 3 FLASH AI
  Telegram : @{TELEGRAM_HANDLE}
  bKash    : {BKASH_NUMBER}
  Admin PW : {ADMIN_PASSWORD}
  AI Model : {get_setting('gemini_model', DEFAULT_GEMINI_MODEL)}
  URL      : http://127.0.0.1:{PORT}
============================================================
""")
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
