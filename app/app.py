"""Small SQLite workload for exploring container recovery and backups."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
import threading
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

DB_PATH = Path(os.environ.get("DB_PATH", "/home/appuser/app/data/workload.sqlite3"))
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "/backups"))
STARTED_AT = time.time()
MAX_BODY = 4_096
MAX_RECORD_BYTES = 2_048
MAX_RECORDS = 1_000


def connect_db(path=DB_PATH):
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def restore_latest_backup():
    if DB_PATH.exists():
        return
    candidates = sorted(BACKUP_DIR.glob("workload-*.sqlite3"), reverse=True)
    for backup_path in candidates:
        try:
            with connect_db(backup_path) as source:
                if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    continue
                DB_PATH.parent.mkdir(parents=True, exist_ok=True)
                with connect_db(DB_PATH) as target:
                    source.backup(target)
            print(f"Restored database from {backup_path.name}", flush=True)
            return
        except sqlite3.Error as exc:
            print(f"Skipping invalid backup {backup_path.name}: {exc}", flush=True)


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                value TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)


HTML = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Container Workload</title>
<style>
body{font:16px system-ui;max-width:720px;margin:40px auto;padding:0 20px;background:#0d1117;color:#c9d1d9}
textarea,button{box-sizing:border-box;width:100%;padding:12px;margin:8px 0;background:#161b22;color:inherit;border:1px solid #30363d;border-radius:6px}
button{background:#238636;cursor:pointer}li{padding:10px;border-bottom:1px solid #30363d;overflow-wrap:anywhere}
small{color:#8b949e}
</style>
<h1>Container Workload</h1>
<p>This small app writes records to a SQLite database inside its container.</p>
<form id="form"><textarea id="value" maxlength="2048" required placeholder="A record to store (up to 2 KB)"></textarea><button>Save record</button></form>
<p id="status" aria-live="polite"></p><h2>Stored records</h2><ul id="records"></ul>
<script>
async function refresh(){const r=await fetch('/api/records');const rows=await r.json();const list=document.querySelector('#records');list.replaceChildren();
for(const row of rows){const li=document.createElement('li');li.textContent=row.value+' ';const time=document.createElement('small');time.textContent=row.created_at;li.append(time);list.append(li)}}
document.querySelector('#form').addEventListener('submit',async e=>{e.preventDefault();const status=document.querySelector('#status');
const r=await fetch('/api/records',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({value:document.querySelector('#value').value})});
const result=await r.json();status.textContent=r.ok?'Saved record '+result.id:result.error; if(r.ok){document.querySelector('#value').value='';refresh()}});refresh();
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, data, content_type="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, HTML.encode(), "text/html; charset=utf-8")
        if path == "/health":
            try:
                with connect_db() as conn:
                    count = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                return self._send(200, {"status": "healthy", "records": count,
                                        "uptime_seconds": round(time.time() - STARTED_AT, 1)})
            except sqlite3.Error:
                return self._send(503, {"status": "unhealthy"})
        if path == "/internal/crash":
            self._send(200, {"status": "crashing"})
            # Exit the whole process after the response has time to leave the socket.
            threading.Timer(0.25, lambda: os._exit(1)).start()
            return
        if path == "/api/records":
            with connect_db() as conn:
                rows = conn.execute("SELECT id, value, created_at FROM records ORDER BY id DESC LIMIT 100").fetchall()
            return self._send(200, [{"id": r[0], "value": r[1], "created_at": r[2]} for r in rows])
        if path == "/internal/backup":
            # This endpoint is available only on the private Compose network;
            # Nginx blocks it from public requests.
            with tempfile.NamedTemporaryFile(suffix=".sqlite3") as snapshot:
                with connect_db() as source, sqlite3.connect(snapshot.name) as target:
                    source.backup(target)
                snapshot.seek(0)
                return self._send(200, snapshot.read(), "application/vnd.sqlite3")
        return self._send(404, {"error": "Not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path != "/api/records":
            return self._send(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._send(400, {"error": "A valid Content-Length header is required."})
        if length < 1 or length > MAX_BODY:
            return self._send(413 if length > MAX_BODY else 400,
                              {"error": "Request must be between 1 byte and 4 KB."})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._send(400, {"error": "Request body must be valid JSON."})
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, str) or not value.strip():
            return self._send(400, {"error": "Record value cannot be empty."})
        if len(value.encode("utf-8")) > MAX_RECORD_BYTES:
            return self._send(413, {"error": "Record value is limited to 2 KB."})
        with connect_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] >= MAX_RECORDS:
                return self._send(503, {"error": "The workload database is full (1,000 records)."})
            cursor = conn.execute("INSERT INTO records (value) VALUES (?)", (value,))
            record_id = cursor.lastrowid
        return self._send(201, {"id": record_id})


if __name__ == "__main__":
    restore_latest_backup()
    init_db()
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
