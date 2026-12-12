import os
import sys
from xhtml2pdf import pisa
from io import BytesIO
import json
import sqlite3
import asyncio
import re
import time
import collections
import threading
import subprocess
import shutil
import uuid
import csv
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, Depends, HTTPException, status, File, UploadFile, Form, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from typing import Literal, Optional
from passlib.context import CryptContext
from jose import jwt, JWTError, ExpiredSignatureError
from fastapi.responses import JSONResponse, FileResponse
from fastapi.concurrency import run_in_threadpool
from html import escape as html_escape
from html.parser import HTMLParser

# --- Safe HTML for page text and corrections (they come from anonymous visitors) ---
# Only plain formatting tags survive, with no attributes. Everything else is dropped,
# and the contents of scripts, styles, frames, forms and media are dropped with them.
SAFE_HTML_TAGS = {'p', 'br', 'b', 'strong', 'i', 'em', 'u', 's', 'sub', 'sup', 'ul', 'ol', 'li',
                  'blockquote', 'h1', 'h2', 'h3', 'h4', 'span', 'div'}
DROP_CONTENT_TAGS = {'script', 'style', 'iframe', 'frame', 'frameset', 'object', 'embed', 'template', 'svg',
                     'math', 'noscript', 'textarea', 'select', 'option', 'button', 'form', 'head', 'title',
                     'audio', 'video', 'canvas'}

class _SafeHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open_tags, self.skip_depth = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP_CONTENT_TAGS:
            self.skip_depth += 1
        elif self.skip_depth or tag not in SAFE_HTML_TAGS:
            return
        elif tag == 'br':
            self.out.append('<br>')
        else:
            self.out.append(f'<{tag}>')
            self.open_tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag == 'br' and not self.skip_depth:
            self.out.append('<br>')

    def handle_endtag(self, tag):
        if tag in DROP_CONTENT_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
        elif not self.skip_depth and tag in self.open_tags:
            while self.open_tags:
                closing = self.open_tags.pop()
                self.out.append(f'</{closing}>')
                if closing == tag:
                    break

    def handle_data(self, data):
        if not self.skip_depth:
            self.out.append(html_escape(data, quote=False))

def sanitize_page_html(html_text) -> str:
    parser = _SafeHTMLParser()
    parser.feed(str(html_text or ''))
    parser.close()
    while parser.open_tags:
        parser.out.append(f'</{parser.open_tags.pop()}>')
    return ''.join(parser.out)

def visible_text(clean_html: str) -> str:
    """The readable text of HTML that has already been through sanitize_page_html (tags are simple)."""
    import html as _html
    return _html.unescape(re.sub(r"<[^>]*>", " ", clean_html or ""))

# --- Pydantic Models for Downloader ---
class DownloadBookItem(BaseModel):
    title: str
    url: str
    book_id: str

class DownloadPayload(BaseModel):
    books: list[DownloadBookItem]

# --- Pydantic Models for OCR Editing ---
class WordCoordinate(BaseModel):
    word: str
    left: int
    top: int
    width: int
    height: int

class EditSuggestionPayload(BaseModel):
    book_id: str = Field(max_length=150)
    page_number: str = Field(max_length=6)
    suggested_text: str = Field(max_length=200_000)  # a page of text is a few KB; this stops huge submissions

class ResolveEditPayload(BaseModel):
    edit_id: int
    action: Literal["approve", "reject"]

class UpdateCredentialsPayload(BaseModel):
    new_username: str = Field(max_length=200)
    new_password: str = Field(default="", max_length=200)      # empty keeps the current password
    current_password: str = Field(default="", max_length=200)  # always required
    display_name: Optional[str] = Field(default=None, max_length=200)
    email: Optional[str] = Field(default=None, max_length=300)

# --- Audit log: who did what in the admin portal (one JSON object per line) ---
AUDIT_LOG_FILE = os.path.join("logs", "admin_audit.log")
_audit_lock = threading.Lock()

def audit(event: str, **details):
    record = {"time": datetime.utcnow().isoformat(timespec="seconds") + "Z", "event": event, **details}
    try:
        with _audit_lock:
            os.makedirs("logs", exist_ok=True)
            with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[Audit] Could not write the audit log: {e}")

# --- Subprocess & State Tracking ---
active_subprocesses = {}
subprocess_registry_lock = threading.Lock()
scan_lock = threading.Lock()
scan_status = {"running": False, "last_run": None, "message": "Never run"}
download_lock = threading.Lock()
download_status = {"running": False, "last_run": None, "message": "Never run", "stats": {}}

# --- Subprocess & State Tracking for PDF Ingestion ---
pdf_lock = threading.Lock()
pdf_status = {"running": False, "last_run": None, "message": "Never run"}

# --- Security & JWT Config ---
import secrets
def _load_secret_key() -> str:
    """JWT_SECRET_KEY if set; otherwise a random key kept in logs/.jwt_secret (not in git), so visitors
    stay logged in when the server restarts. Deleting that file logs everyone out."""
    if os.environ.get("JWT_SECRET_KEY"):
        return os.environ["JWT_SECRET_KEY"]
    path = os.path.join("logs", ".jwt_secret")
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
            if len(key) >= 32:
                return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        os.makedirs("logs", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(key)
        os.chmod(path, 0o600)
    except OSError as e:
        print(f"[Security] Could not save the login key ({e}); visitors will be logged out on restart.")
    return key
SECRET_KEY = _load_secret_key()
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 120
# 12 rounds; older 4-round hashes still verify and are re-hashed at the next successful login.
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=12, bcrypt__min_rounds=12)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="admin/login")

KNOWN_DEFAULT_PASSWORDS = {"admin123"}       # anyone logging in with these must set a new password first
INITIAL_PASSWORD_FILE = os.path.join("logs", "initial_admin_password.txt")
DUMMY_HASH = pwd_context.hash(secrets.token_hex(16))  # keeps unknown usernames as slow as wrong passwords

# --- Rate limits per visitor address ---
# uvicorn takes the real visitor address from the ngrok agent's X-Forwarded-For header
# (it trusts 127.0.0.1 by default), so limits apply per visitor, not to ngrok as a whole.
class RateLimiter:
    def __init__(self, limit: int, window_seconds: int):
        self.limit, self.window = limit, window_seconds
        self.hits = collections.defaultdict(collections.deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            if len(self.hits) > 50000:  # never let memory grow without bound
                self.hits.clear()
            q = self.hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"

# --- Login throttling (in memory) ---
LOGIN_LOCK_SECONDS = 15 * 60
LOGIN_LIMIT_PER_CLIENT = 5     # wrong logins from one address, whatever usernames it tries
LOGIN_LIMIT_PER_USERNAME = 20  # wrong passwords for one username from all addresses
login_failures = {}            # key -> {"count": int, "first": float, "locked_until": float}
login_failures_lock = threading.Lock()

def _login_keys(ip: str, username: str):
    # The address key ignores the username: trying other names from the same device does not
    # reset the count, and once it is locked, that device cannot log in as anyone until it ends.
    name = (username or "").strip().lower()
    return [(("client", ip), LOGIN_LIMIT_PER_CLIENT), (("user", name), LOGIN_LIMIT_PER_USERNAME)]

def _login_attempts_left(keys) -> int:
    """Wrong attempts this address may still make before it is locked."""
    key, limit = keys[0]
    with login_failures_lock:
        rec = login_failures.get(key)
        return limit - (rec["count"] if rec else 0)

def _login_seconds_locked(keys, now):
    with login_failures_lock:
        return max([int(login_failures[k]["locked_until"] - now) for k, _ in keys
                    if k in login_failures and login_failures[k]["locked_until"] > now] or [0])

def _record_login_failure(keys, now):
    with login_failures_lock:
        if len(login_failures) > 10000:  # drop stale entries so memory cannot grow without limit
            for k in [k for k, v in login_failures.items() if v["locked_until"] < now and now - v["first"] > LOGIN_LOCK_SECONDS]:
                del login_failures[k]
        for key, limit in keys:
            rec = login_failures.get(key)
            if rec is None or (now - rec["first"] > LOGIN_LOCK_SECONDS and rec["locked_until"] < now):
                rec = login_failures[key] = {"count": 0, "first": now, "locked_until": 0}
            rec["count"] += 1
            if rec["count"] >= limit:
                rec["locked_until"] = now + LOGIN_LOCK_SECONDS
                rec["count"], rec["first"] = 0, now

def _clear_login_failures(keys):
    with login_failures_lock:
        for key, _ in keys:
            login_failures.pop(key, None)

# --- Fast page lookups ---
# "archives" is an FTS5 full-text table: a plain WHERE book_id = ? AND page_number = ? reads every
# row in it. Asking the full-text index for the page first, then checking the exact values, is
# hundreds of times faster on a large collection.
def fts_phrase(text) -> str:
    return '"' + str(text).replace('"', '""') + '"'

def page_rows(cursor, book_id: str, page_number, columns: str = "word, left, top, width, height", order: str = "ORDER BY top ASC, left ASC"):
    match = f"page_number : {fts_phrase(page_number)} AND book_id : {fts_phrase(book_id)}"
    rows = []
    try:
        rows = cursor.execute(f"SELECT {columns} FROM archives WHERE archives MATCH ? AND book_id = ? AND page_number = ? {order}",
                              (match, book_id, str(page_number))).fetchall()
    except sqlite3.OperationalError:
        pass
    if not rows:  # a title made only of punctuation has no index words: fall back to the slow exact search
        rows = cursor.execute(f"SELECT {columns} FROM archives WHERE book_id = ? AND page_number = ? {order}",
                              (book_id, str(page_number))).fetchall()
    return rows

def page_exists(cursor, book_id: str, page_number) -> bool:
    """True if the page has text, or is a scanned page without any (see page_image_exists)."""
    return bool(page_rows(cursor, book_id, page_number, columns="1", order="LIMIT 1")) or page_image_exists(book_id, page_number)

def page_image_exists(book_id: str, page_number) -> bool:
    """A page can be scanned but have no text: a blank cover, a stamp or a picture gives OCR no words,
    so it has no rows in "archives". Its scan still exists and readers should be able to open it."""
    try:
        number = int(str(page_number).strip())
        return number > 0 and os.path.isfile(os.path.join(book_image_dir(book_id), f"page_{number}.jpg"))
    except (ValueError, TypeError):
        return False

# --- Approved corrections ---
# A corrected page is one row at (0, 0, 0, 0) in "archives" holding its plain text (for search),
# plus its formatted HTML in page_html (for display and the PDF download).
def is_corrected_row(left, top, width, height) -> bool:
    return int(left) == 0 and int(top) == 0 and int(width) == 0 and int(height) == 0

def corrected_html(cursor, book_id: str, page_number, stored_word: str) -> str:
    row = cursor.execute("SELECT html FROM page_html WHERE book_id = ? AND page_number = ?",
                         (book_id, str(page_number))).fetchone()
    return row[0] if row else sanitize_page_html(stored_word)  # rows approved before this change hold HTML

def migrate_corrected_pages():
    """Once per corrected page: move its HTML into page_html and leave only its text in the search table."""
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT rowid, book_id, page_number, word FROM archives "
                            "WHERE left = 0 AND top = 0 AND width = 0 AND height = 0").fetchall()
        moved = 0
        for rowid, book_id, page_number, word in rows:
            if conn.execute("SELECT 1 FROM page_html WHERE book_id = ? AND page_number = ?", (book_id, page_number)).fetchone():
                continue
            html = sanitize_page_html(word)
            conn.execute("INSERT OR REPLACE INTO page_html (book_id, page_number, html) VALUES (?, ?, ?)", (book_id, page_number, html))
            conn.execute("UPDATE archives SET word = ? WHERE rowid = ?", (visible_text(html).strip(), rowid))
            moved += 1
        conn.commit()
        if moved:
            print(f"[Startup] Moved {moved} corrected page(s) to the new format.")
    except Exception as e:
        conn.rollback()
        print(f"[Startup] Could not update corrected pages: {e}")
    finally:
        conn.close()

# --- Database Helper ---
def get_db_connection(db_path='archives.db'):
    """Open the database. WAL mode is set once at startup (init_admin_db) and is stored in the file,
    so it is not switched on again per connection: doing that on every request occasionally failed
    with "disk I/O error" right after a cancelled upload's processor was killed mid-write.
    A momentary error while SQLite recovers is retried briefly instead of failing the request."""
    for attempt in range(4):
        conn = sqlite3.connect(db_path, timeout=15, check_same_thread=False)
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError:
            conn.close()
            if attempt == 3:
                raise
            time.sleep(0.25 * (attempt + 1))

def init_admin_db():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")  # once; it stays set in the database file
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS admin_users (
                id INTEGER PRIMARY KEY,
                username TEXT UNIQUE,
                hashed_password TEXT
            )
        ''')
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pending_edits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id TEXT,
                page_number TEXT,
                proposed_layout_data TEXT,
                status TEXT DEFAULT 'pending',
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # New uploads are processed into this holding table first, so searches never see a half-done
        # book and the published copy is replaced only when processing succeeds (see publish_staged_book).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS staging_rows (
                job_id TEXT, book_id TEXT, page_number TEXT, word TEXT,
                left INTEGER, top INTEGER, width INTEGER, height INTEGER
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_staging_rows_job ON staging_rows(job_id)")

        # The formatted HTML of approved corrections. The search table gets only their readable
        # text, so searching "strong" or "style" no longer matches the tag names inside them.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS page_html (
                book_id TEXT, page_number TEXT, html TEXT,
                PRIMARY KEY (book_id, page_number)
            )
        ''')

        # Per-book settings. allow_download: the admin has cleared this book for public download
        # (off until the admin allows it). version: goes up whenever the book's text changes, so a
        # saved PDF of an older version is never served.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS book_settings (
                book_id TEXT PRIMARY KEY,
                allow_download INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 0
            )
        ''')

        # Visitor accounts. They log in with email + password; username is only shown on the profile.
        # temp_password_*: a one-time password issued after the admin approves a password reset.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                username TEXT NOT NULL,
                hashed_password TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                token_version INTEGER NOT NULL DEFAULT 0,
                must_change_password INTEGER NOT NULL DEFAULT 0,
                temp_password_hash TEXT,
                temp_expires REAL
            )
        ''')
        # Password reset requests. The admin approves one after the user emails the code from the
        # account's address. Only the browser that asked (it holds the secret) can collect the
        # temporary password; the server keeps only a hash of that secret.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS password_resets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                user_id INTEGER,
                code TEXT NOT NULL,
                secret_hash TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                decided_at REAL,
                decided_by TEXT
            )
        ''')
        # Settings the admin can change in the portal (search limits for visitors without an account)
        cursor.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

        # A reader's personal library
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bookmarks (
                user_id INTEGER NOT NULL, book_id TEXT NOT NULL, page_number INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
                PRIMARY KEY (user_id, book_id, page_number)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS read_later (
                user_id INTEGER NOT NULL, book_id TEXT NOT NULL, added_at REAL NOT NULL,
                PRIMARY KEY (user_id, book_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS reading_progress (
                user_id INTEGER NOT NULL, book_id TEXT NOT NULL, page_number INTEGER NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, book_id)
            )
        ''')
        edit_columns = [r[1] for r in cursor.execute("PRAGMA table_info(pending_edits)").fetchall()]
        if "user_id" not in edit_columns:
            cursor.execute("ALTER TABLE pending_edits ADD COLUMN user_id INTEGER")

        # Existing databases get the new column; current admins are not forced to change anything
        columns = [r[1] for r in cursor.execute("PRAGMA table_info(admin_users)").fetchall()]
        if "must_change_password" not in columns:
            cursor.execute("ALTER TABLE admin_users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        if "token_version" not in columns:
            cursor.execute("ALTER TABLE admin_users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
        if "display_name" not in columns:
            cursor.execute("ALTER TABLE admin_users ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        if "email" not in columns:
            cursor.execute("ALTER TABLE admin_users ADD COLUMN email TEXT NOT NULL DEFAULT ''")

        cursor.execute("SELECT COUNT(*) FROM admin_users")
        if cursor.fetchone()[0] == 0:
            # No built-in password. Use ADMIN_INITIAL_PASSWORD if the operator set one,
            # otherwise generate a random one, show it once, and force a change at first login.
            initial = os.environ.get("ADMIN_INITIAL_PASSWORD")
            must_change = 0
            if not initial:
                initial, must_change = secrets.token_urlsafe(12), 1
                os.makedirs("logs", exist_ok=True)
                with open(INITIAL_PASSWORD_FILE, "w", encoding="utf-8") as f:
                    f.write(f"username: admin\npassword: {initial}\n(You must change it at first login. This file is deleted then.)\n")
                print(f"\n*** First admin created. Username: admin  Password: {initial}\n"
                      f"*** Also saved in {INITIAL_PASSWORD_FILE}. You must change it at first login.\n")
            cursor.execute("INSERT INTO admin_users (username, hashed_password, must_change_password) VALUES (?, ?, ?)",
                           ("admin", pwd_context.hash(initial), must_change))

        conn.commit()
    finally:
        conn.close()

# ==========================================
# WEBSOCKET MANAGER (Global Real-Time Updates)
# ==========================================
class ConnectionManager:
    MAX_TOTAL = 300        # live-update connections in all
    MAX_PER_ADDRESS = 5    # a few tabs per visitor is plenty

    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self.addresses: dict = {}

    async def connect(self, websocket: WebSocket) -> bool:
        ip = websocket.client.host if websocket.client else "unknown"
        same_address = sum(1 for a in self.addresses.values() if a == ip)
        if len(self.active_connections) >= self.MAX_TOTAL or same_address >= self.MAX_PER_ADDRESS:
            await websocket.close(code=1013)  # "try again later"
            return False
        await websocket.accept()
        self.active_connections.append(websocket)
        self.addresses[id(websocket)] = ip
        return True

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        self.addresses.pop(id(websocket), None)

    async def broadcast(self, message: dict):
        async def send(connection):
            try:
                # A slow or dead connection must not hold up everyone else
                await asyncio.wait_for(connection.send_json(message), timeout=3)
            except Exception:
                self.disconnect(connection)  # broken or stuck: forget it
        await asyncio.gather(*(send(c) for c in list(self.active_connections)))

manager = ConnectionManager()

# ==========================================
# LIFESPAN 
# ==========================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_admin_db()
    discard_leftover_staging()
    migrate_corrected_pages()
    print("Database connected. FTS5 Search Engine Active.")
    yield 
    print("Shutting down cleanly.")

# The interactive API docs (/docs, /redoc, /openapi.json) list every endpoint to anyone;
# they are off unless ENABLE_API_DOCS=1 is set while developing.
_docs_on = os.environ.get("ENABLE_API_DOCS") == "1"
app = FastAPI(lifespan=lifespan,
              docs_url="/docs" if _docs_on else None,
              redoc_url="/redoc" if _docs_on else None,
              openapi_url="/openapi.json" if _docs_on else None)

# Security headers on every response
class SecurityHeaders:
    """Plain ASGI middleware: adds protective headers without touching the response body."""
    HEADERS = [
        (b"x-content-type-options", b"nosniff"),          # never treat a file as a different type
        (b"referrer-policy", b"no-referrer"),               # do not leak page addresses to other sites
        (b"x-frame-options", b"DENY"),                      # the site cannot be framed by another page
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    ]
    def __init__(self, app):
        self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                names = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [h for h in self.HEADERS if h[0] not in names]
            await send(message)
        await self.app(scope, receive, send_with_headers)

# --- Middleware & Static Files ---
# Only these sites may call the API from a browser (it used to be every website).
# Add more with ALLOWED_ORIGINS="https://a.example,https://b.example".
ALLOWED_ORIGINS = ["https://umarhayatali.github.io", "https://national-archives-search.vercel.app",
                   "http://localhost:8000", "http://127.0.0.1:8000"] + \
                  [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,  # the GitHub Pages frontend; the ngrok address serves its own copy (same site)
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Searches-Left", "X-Search-Limit"],
    max_age=86400,  # browsers remember the cross-site permission check for a day (each check costs ~0.6 s via ngrok)
)
app.add_middleware(SecurityHeaders)

os.makedirs('Archive_Images', exist_ok=True)
os.makedirs('logs', exist_ok=True)

ARCHIVE_DIR = os.path.realpath('Archive_Images')
ALLOWED_IMAGE_TYPES = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}

def resolve_archive_file(file_path: str):
    """Return the real path of an image inside Archive_Images, or None.

    Rejects '..', absolute paths, other drives, symlinks that point outside,
    folders and non-image files, so no other file on the server can be read.
    """
    if not file_path or '\x00' in file_path:
        return None
    target = os.path.realpath(os.path.join(ARCHIVE_DIR, file_path))
    try:
        inside = os.path.commonpath([os.path.normcase(ARCHIVE_DIR), os.path.normcase(target)]) == os.path.normcase(ARCHIVE_DIR)
    except ValueError:  # different drive on Windows
        return None
    if not inside or target == ARCHIVE_DIR or not os.path.isfile(target):
        return None
    if os.path.splitext(target)[1].lower() not in ALLOWED_IMAGE_TYPES:
        return None
    return target

# --- Book titles double as folder names under Archive_Images, so they must never act as paths ---
WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
FORBIDDEN_TITLE_CHARS = set('<>:"/\\|?*')

def validate_book_title(title: str) -> str:
    """Return the trimmed title, or raise ValueError with a reason the admin can act on.
    Letters of any language, digits, spaces, apostrophes, brackets and most punctuation are allowed."""
    t = (title or "").strip()
    if not t:
        raise ValueError("Book title cannot be empty.")
    if len(t) > 150:
        raise ValueError("Book title must be 150 characters or fewer.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in t):
        raise ValueError("Book title contains invalid characters.")
    bad = sorted({ch for ch in t if ch in FORBIDDEN_TITLE_CHARS})
    if bad:
        raise ValueError("Book title cannot contain these characters: " + " ".join(bad))
    if t.endswith("."):
        raise ValueError("Book title cannot end with a full stop.")
    if t.split(".")[0].strip().upper() in WINDOWS_RESERVED_NAMES:
        raise ValueError("That title is a reserved name on Windows. Please choose another.")
    return t

def book_image_dir(title: str) -> str:
    """The folder for a book's page images. Raises ValueError unless it is a direct child of Archive_Images."""
    path = os.path.realpath(os.path.join(ARCHIVE_DIR, title))
    root = os.path.normcase(ARCHIVE_DIR)
    if os.path.normcase(os.path.dirname(path)) != root or os.path.normcase(path) == root:
        raise ValueError("Unsafe book folder.")
    return path

# --- Screen-sized copies of page images ---
# Scanned pages are about 3000x4000 px and 2-3 MB, which takes seconds per page through ngrok.
# Readers get a 1400 px wide copy (about 250 KB). It is made once and kept in Web_Cache;
# the original stays untouched for OCR and is still served with ?full=1.
WEB_CACHE_DIR = os.path.realpath('Web_Cache')
WEB_IMAGE_MAX_WIDTH = 1400
WEB_IMAGE_QUALITY = 75

def web_copy_path(original: str) -> str:
    rel = os.path.relpath(original, ARCHIVE_DIR)
    return os.path.join(WEB_CACHE_DIR, rel)

def get_web_copy(original: str):
    """Return a path to the screen-sized copy, creating it if needed; None means serve the original."""
    target = web_copy_path(original)
    try:
        if os.path.exists(target) and os.path.getmtime(target) >= os.path.getmtime(original):
            return target
        import cv2  # already installed for the OCR processor; imported here so the server starts without it
        import numpy as np
        # Read the bytes ourselves: cv2.imread cannot open paths with Urdu letters on Windows
        img = cv2.imdecode(np.fromfile(original, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        if w > WEB_IMAGE_MAX_WIDTH:
            img = cv2.resize(img, (WEB_IMAGE_MAX_WIDTH, int(h * WEB_IMAGE_MAX_WIDTH / w)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, WEB_IMAGE_QUALITY,
                                             cv2.IMWRITE_JPEG_PROGRESSIVE, 1, cv2.IMWRITE_JPEG_OPTIMIZE, 1])
        if not ok:
            return None
        if len(buf) >= os.path.getsize(original):
            return None  # already small: the original is fine
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = f"{target}.{uuid.uuid4().hex}.tmp"
        with open(tmp, "wb") as f:
            f.write(buf.tobytes())
        os.replace(tmp, target)  # atomic, so two readers asking at once never see half a file
        return target
    except Exception as e:
        print(f"[Images] Could not make a screen copy of {original}: {e}")
        return None

def clear_web_copies(book_id: str):
    """Drop a book's screen copies (after it is replaced or deleted)."""
    folder = os.path.join(WEB_CACHE_DIR, os.path.basename(book_image_dir(book_id)))
    if os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)

def prepare_web_copies(book_id: str):
    """Make every page's screen copy in the background after an upload, so first readers are fast too."""
    try:
        folder = book_image_dir(book_id)
        for name in sorted(os.listdir(folder)):
            if re.fullmatch(r"page_\d+\.jpg", name):
                get_web_copy(os.path.join(folder, name))
    except Exception as e:
        print(f"[Images] Preparing screen copies for '{book_id}' stopped: {e}")

@app.get("/images/{file_path:path}")
def serve_image(file_path: str, full: int = 0):
    target_path = resolve_archive_file(file_path)
    if target_path is None:
        raise HTTPException(status_code=404, detail="Image not found")
    if not full and target_path.lower().endswith(".jpg"):
        target_path = get_web_copy(target_path) or target_path

    # Returning it as a FileResponse forces FastAPI to attach all your CORS headers!
    # Browsers may reuse the picture for 10 minutes (pages change only when a book is re-uploaded).
    return FileResponse(target_path, media_type=ALLOWED_IMAGE_TYPES[os.path.splitext(target_path)[1].lower()],
                        headers={"Cache-Control": "public, max-age=600"})

# --- WebSocket Endpoint ---
@app.websocket("/ws/updates")
async def websocket_endpoint(websocket: WebSocket):
    if not await manager.connect(websocket):
        return
    try:
        while True:
            await websocket.receive_text() # Keeps the connection open
    except Exception:
        # Any end (normal close, a binary frame, a network error) removes the connection;
        # before, only a normal close did, so broken ones piled up.
        pass
    finally:
        manager.disconnect(websocket)

# --- Admin Auth Routes ---
@app.post("/admin/login")
def login_admin(request: Request, req: OAuth2PasswordRequestForm = Depends()):
    now = time.time()
    keys = _login_keys(request.client.host if request.client else "unknown", req.username)

    def locked_response(wait: int):
        # retry_after lets the page count down to the second; Retry-After is the standard header
        return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
            "detail": f"Too many failed attempts. Try again in {wait // 60 + 1} minutes.", "retry_after": wait})

    wait = _login_seconds_locked(keys, now)
    if wait:
        return locked_response(wait)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT hashed_password, must_change_password, token_version FROM admin_users WHERE username = ?", (req.username,))
        row = cursor.fetchone()

        valid, new_hash = pwd_context.verify_and_update(req.password, row[0] if row else DUMMY_HASH)
        if not row or not valid:
            _record_login_failure(keys, now)
            audit("login_failed", username=req.username, ip=keys[0][0][1])
            wait = _login_seconds_locked(keys, now)
            if wait:  # this attempt used up the last one
                return locked_response(wait)
            left = _login_attempts_left(keys)
            return JSONResponse(status_code=401, content={
                "detail": "Incorrect username or password.", "attempts_left": left})
        _clear_login_failures(keys)
        audit("login", username=req.username, ip=keys[0][0][1])

        must_change = bool(row[1]) or req.password in KNOWN_DEFAULT_PASSWORDS
        if new_hash or must_change != bool(row[1]):
            cursor.execute("UPDATE admin_users SET hashed_password = ?, must_change_password = ? WHERE username = ?",
                           (new_hash or row[0], int(must_change), req.username))
            conn.commit()

        expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
        # "tv" ties the token to the account's token_version: raising it (password change, sign out)
        # makes every earlier token for this account stop working at once.
        to_encode = {"sub": req.username, "typ": "admin", "exp": expire, "pwc": must_change, "tv": row[2]}
        encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

        return {"access_token": encoded_jwt, "token_type": "bearer", "must_change_password": must_change}
    finally:
        conn.close()

def _decode_admin_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"leeway": 60})
    except ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired — please log in again.")
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token.")
    if payload.get("sub") is None or payload.get("typ") == "user":   # a visitor's token never opens the admin portal
        raise HTTPException(status_code=401, detail="Invalid token.")
    # The account must still exist under this name with the same token version
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT token_version FROM admin_users WHERE username = ?", (payload["sub"],)).fetchone()
    finally:
        conn.close()
    if row is None or payload.get("tv") != row[0]:
        raise HTTPException(status_code=401, detail="Session ended — please log in again.")
    return payload

def get_current_admin(token: str = Depends(oauth2_scheme)):
    payload = _decode_admin_token(token)
    if payload.get("pwc"):
        raise HTTPException(status_code=403, detail="Password change required before using the admin portal.")
    return payload["sub"]

def get_admin_for_password_change(token: str = Depends(oauth2_scheme)):
    """Like get_current_admin, but also accepts a token that may only be used to change the password."""
    return _decode_admin_token(token)["sub"]

def validate_new_credentials(username: str, password: str):
    if not username or len(username) > 64:
        raise HTTPException(status_code=400, detail="Username must be 1 to 64 characters.")
    if len(password) < 10:
        raise HTTPException(status_code=400, detail="Password must be at least 10 characters.")
    if len(password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password is too long (72 bytes at most).")
    if password in KNOWN_DEFAULT_PASSWORDS or password.lower() == username.lower():
        raise HTTPException(status_code=400, detail="Choose a password that is not the default or the username.")

@app.get("/admin/profile")
def get_admin_profile(current_admin: str = Depends(get_admin_for_password_change)):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT username, display_name, email, must_change_password FROM admin_users WHERE username = ?",
                           (current_admin,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=401, detail="Session ended — please log in again.")
    return {"username": row[0], "display_name": row[1], "email": row[2], "must_change_password": bool(row[3])}

@app.post("/admin/credentials/update")
def update_admin_credentials(payload: UpdateCredentialsPayload, current_admin: str = Depends(get_admin_for_password_change)):
    """Admin Profile: name, email, username and (optionally) password. The current password is always required."""
    new_username = payload.new_username.strip()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT hashed_password, must_change_password, display_name, email FROM admin_users WHERE username = ?",
                             (current_admin,)).fetchone()
        # A stolen or forgotten-open session must not be enough to take over the account
        if not row or not pwd_context.verify(payload.current_password, row[0]):
            raise HTTPException(status_code=401, detail="Current password is incorrect.")
        if row[1] and not payload.new_password:
            raise HTTPException(status_code=400, detail="Set a new password (at least 10 characters).")
        if payload.new_password:
            validate_new_credentials(new_username, payload.new_password)
        elif not new_username or len(new_username) > 64:
            raise HTTPException(status_code=400, detail="Username must be 1 to 64 characters.")
        display_name = row[2] if payload.display_name is None else " ".join(payload.display_name.split())[:80]
        email = row[3] if payload.email is None else normalize_email(payload.email)
        if email:
            validate_email(email)
        relogin = bool(payload.new_password) or new_username != current_admin
        hashed_pw = pwd_context.hash(payload.new_password) if payload.new_password else row[0]
        cursor.execute(
            "UPDATE admin_users SET username = ?, hashed_password = ?, display_name = ?, email = ?, "
            "must_change_password = CASE WHEN ? THEN 0 ELSE must_change_password END, "
            "token_version = token_version + ? WHERE username = ?",   # a new password or username signs out every session
            (new_username, hashed_pw, display_name, email, int(bool(payload.new_password)), int(relogin), current_admin)
        )
        conn.commit()
        audit("credentials_changed", username=current_admin, new_username=new_username,
              password_changed=bool(payload.new_password), email_changed=email != row[3])
        if payload.new_password and os.path.exists(INITIAL_PASSWORD_FILE):
            try: os.remove(INITIAL_PASSWORD_FILE)
            except OSError: pass
        return {"status": "success", "relogin": relogin,
                "message": "Profile updated. Please log in again." if relogin else "Profile updated."}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="Username already exists.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.post("/admin/logout")
def logout_admin(current_admin: str = Depends(get_admin_for_password_change)):
    """Ends this account's sessions on the server, not only in this browser."""
    conn = get_db_connection()
    try:
        conn.execute("UPDATE admin_users SET token_version = token_version + 1 WHERE username = ?", (current_admin,))
        conn.commit()
    finally:
        conn.close()
    audit("logout", username=current_admin)
    return {"status": "signed_out"}

# --- PDF Ingestion Routes ---
STAGING_ROOT = "tmp_payloads"
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024   # change with MAX_UPLOAD_MB

def staging_dir_for(job_id: str) -> str:
    return os.path.join(STAGING_ROOT, f"staging_{job_id}")

def _retry_os(action, *args, attempts=10, wait=0.3):
    """Windows can briefly lock a folder (an image being served, antivirus); retry before giving up."""
    for i in range(attempts):
        try:
            return action(*args)
        except OSError:
            if i == attempts - 1:
                raise
            time.sleep(wait)

def discard_staged_book(job_id: str):
    """Throw away a cancelled or failed upload. The published book is never touched."""
    try:
        conn = get_db_connection()
        try:
            conn.execute("DELETE FROM staging_rows WHERE job_id = ?", (job_id,))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[Upload] Could not clear staged rows for job {job_id}: {e}")
    folder = staging_dir_for(job_id)
    if os.path.isdir(folder):
        try:
            _retry_os(shutil.rmtree, folder)
        except OSError as e:
            print(f"[Upload] Could not remove staging folder {folder}: {e}")

def publish_staged_book(book_id: str, job_id: str):
    """Swap a fully processed upload in place of the published book (or add it if new).
    Folders are swapped first and put back if the database step fails, so a failure leaves the old book."""
    staged = staging_dir_for(job_id)
    final = book_image_dir(book_id)
    old = os.path.join(STAGING_ROOT, f"old_{job_id}")
    had_old = os.path.isdir(final)
    if had_old:
        _retry_os(os.rename, final, old)
    try:
        _retry_os(os.rename, staged, final)
    except OSError:
        if had_old:
            _retry_os(os.rename, old, final)
        raise
    try:
        conn = get_db_connection()
        try:
            with conn:  # one transaction: readers see the old book or the new one, never a mix
                conn.execute("DELETE FROM archives WHERE book_id = ?", (book_id,))
                conn.execute("DELETE FROM page_html WHERE book_id = ?", (book_id,))  # corrections belonged to the old copy
                conn.execute("INSERT INTO archives (book_id, page_number, word, left, top, width, height) "
                             "SELECT ?, page_number, word, left, top, width, height FROM staging_rows WHERE job_id = ?",
                             (book_id, job_id))
                conn.execute("DELETE FROM staging_rows WHERE job_id = ?", (job_id,))
        finally:
            conn.close()
    except Exception:
        _retry_os(os.rename, final, staged)
        if had_old:
            _retry_os(os.rename, old, final)
        raise
    if had_old:
        shutil.rmtree(old, ignore_errors=True)
    clear_web_copies(book_id)  # screen copies of the replaced pages are out of date
    book_text_changed(book_id)  # its saved PDF is out of date too
    invalidate_book_caches()

def discard_leftover_staging():
    """At startup no upload is running, so anything still staged is from a crash or restart."""
    try:
        conn = get_db_connection()
        try:
            conn.execute("DELETE FROM staging_rows")
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[Startup] Could not clear staged rows: {e}")
    if os.path.isdir(STAGING_ROOT):
        for name in os.listdir(STAGING_ROOT):
            if name.startswith("staging_"):
                shutil.rmtree(os.path.join(STAGING_ROOT, name), ignore_errors=True)
            elif name.startswith("old_"):
                print(f"[Startup] Found {os.path.join(STAGING_ROOT, name)} from an interrupted publish; check it before deleting.")

class _UploadCancelled(Exception):
    pass

def _run_pdf_processor(pdf_path: str, book_id: str, status_file: str, job_id: str):
    was_cancelled = False
    published = False
    msg = "Upload stopped unexpectedly. The published library was not changed."
    try:
        with pdf_lock:
            if pdf_status.get("cancelled"):  # cancelled before the processor even started
                raise _UploadCancelled()
        proc = subprocess.Popen(
            # "--book-id=<title>" keeps a title that starts with "-" from being read as an option.
            # The processor writes only to the staging folder and staging_rows, never to the published book.
            [sys.executable, "pdf_processor.py", "--pdf-path", pdf_path, f"--book-id={book_id}", "--status-file", status_file,
             "--job-id", job_id, "--output-dir", staging_dir_for(job_id)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",  # never fail on a byte that is not valid UTF-8
            env={**os.environ, "PYTHONIOENCODING": "utf-8"}
        )
        with subprocess_registry_lock:
            active_subprocesses["pdf_upload"] = proc
        # A cancel that arrived while the process was starting found nothing to stop; stop it now
        with pdf_lock:
            cancelled_while_starting = pdf_status.get("cancelled", False)
        if cancelled_while_starting:
            try:
                proc.terminate()
            except OSError:
                pass

        stdout_data, stderr_data = proc.communicate()
        
        with pdf_lock:
            was_cancelled = pdf_status.get("cancelled", False)
            
        if was_cancelled:
            msg = "Processing cancelled by admin. The published library was not changed."
        elif proc.returncode == 0:
            with pdf_lock:
                pdf_status["message"] = "Publishing the processed book..."
            # Keep the uploaded PDF with the book (the page images are only 115 DPI copies).
            # The /images route serves image files only, so it is not public.
            _retry_os(os.replace, pdf_path, os.path.join(staging_dir_for(job_id), "original.pdf"))
            publish_staged_book(book_id, job_id)
            published = True
            threading.Thread(target=prepare_web_copies, args=(book_id,), daemon=True).start()
            msg = f"Book '{book_id}' successfully uploaded and indexed!"
        else:
            msg = f"PDF Processing failed: {stderr_data[-300:]} The published library was not changed."

    except _UploadCancelled:
        msg = "Processing cancelled by admin. The published library was not changed."
    except Exception as e:
        msg = f"Upload could not be completed: {str(e)} The published library was not changed."
    finally:
        with subprocess_registry_lock:
            active_subprocesses.pop("pdf_upload", None)

        for tmp_file in [pdf_path, status_file]:
            if os.path.exists(tmp_file):
                try: os.remove(tmp_file)
                except OSError: pass

        if not published:
            discard_staged_book(job_id)  # cancel, failure or crash: only the staged copy is removed

        with pdf_lock:
            pdf_status["running"] = False
            pdf_status["last_run"] = datetime.utcnow().isoformat()
            pdf_status["message"] = msg
        audit("upload_finished", title=book_id, published=published, message=msg[:300])

@app.post("/admin/upload-pdf")
async def upload_pdf_book(
    book_id: str = Form(...),
    file: UploadFile = File(...),
    admin: str = Depends(get_current_admin)
):
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed.")
    try:
        book_id = validate_book_title(book_id)
        new_dir = book_image_dir(book_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # On Windows "Report" and "report" would share one image folder, so refuse a title that differs only by case
    def folder_conflict():
        conn = get_db_connection()
        try:
            for (existing,) in conn.execute("SELECT DISTINCT book_id FROM archives"):
                try:
                    if existing != book_id and os.path.normcase(book_image_dir(existing)) == os.path.normcase(new_dir):
                        return existing
                except ValueError:
                    continue
            return None
        finally:
            conn.close()
    existing = await run_in_threadpool(folder_conflict)  # worker thread: never block the event loop on the database
    if existing:
        raise HTTPException(status_code=409, detail=f"A book named '{existing}' already uses this folder. Use the same spelling or a different title.")

    with pdf_lock:
        if pdf_status.get("running"):
            return JSONResponse(status_code=409, content={"status": "already_running", "message": "A PDF is currently being processed."})
        pdf_status["running"] = True
        pdf_status["cancelled"] = False 
        pdf_status["message"] = f"Starting processing for '{book_id}'..."
        
    job_id = uuid.uuid4().hex
    temp_pdf_path = f"tmp_payloads/upload_{job_id}.pdf"
    status_file = f"tmp_payloads/pdf_status_{job_id}.json"
    try:
        os.makedirs("tmp_payloads", exist_ok=True)
        with pdf_lock:
            pdf_status["current_status_file"] = status_file
        with open(status_file, 'w', encoding='utf-8') as f:
            json.dump({"step": "Uploading file...", "progress": 0}, f)

        # Written in 1 MB pieces so a large PDF is never held in memory all at once;
        # the size limit is checked while receiving, so an oversized file is never stored whole.
        size = 0
        with open(temp_pdf_path, "wb") as buffer:
            while chunk := await file.read(1024 * 1024):
                if size == 0 and not chunk.startswith(b"%PDF-"):
                    raise HTTPException(status_code=400, detail="That file is not a PDF.")
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail=f"The PDF is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.")
                buffer.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")

        threading.Thread(target=_run_pdf_processor, args=(temp_pdf_path, book_id, status_file, job_id), daemon=True).start()
    except Exception as e:
        # Without this, any error here (disk full, folder locked, refused file) left "running" set until a restart
        for tmp_file in (temp_pdf_path, status_file):
            try: os.remove(tmp_file)
            except OSError: pass
        with pdf_lock:
            pdf_status["running"] = False
            pdf_status["message"] = f"Upload failed before processing: {e.detail if isinstance(e, HTTPException) else e}"
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail=f"Could not save the uploaded file: {e}")
    audit("upload_started", username=admin, title=book_id)
    return JSONResponse(status_code=202, content={"status": "accepted", "message": f"PDF upload started."})

@app.post("/admin/upload-pdf/cancel")
def cancel_pdf_upload(admin: str = Depends(get_current_admin)):
    with pdf_lock:
        if not pdf_status.get("running"):
            return {"status": "idle", "message": "No process is currently running."}
        pdf_status["cancelled"] = True
        pdf_status["message"] = "Cancelling. The published library will not be changed..."
        
    with subprocess_registry_lock:
        proc = active_subprocesses.get("pdf_upload")
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
                
    return {"status": "cancelled", "message": "Process terminated. Cleanup initiated."}

@app.get("/admin/upload-pdf/status")
async def get_pdf_upload_status(response: Response, admin: str = Depends(get_current_admin)):
    response.headers["Cache-Control"] = "no-store"
    current_progress = 0
    current_step = pdf_status["message"]
    
    if pdf_status.get("running") and "current_status_file" in pdf_status:
        try:
            with open(pdf_status["current_status_file"], 'r', encoding='utf-8') as f:
                live_data = json.load(f)
                current_step = live_data.get("step", current_step)
                current_progress = live_data.get("progress", 0)
        except Exception:
            pass
            
    return {
        "running": pdf_status.get("running", False),
        "message": current_step,
        "progress": current_progress
    }

class DeleteBooksPayload(BaseModel):
    books: list[str]
    password: str
def parse_ocr_to_html(page_data):
    """Python port of the frontend JS layout parser."""
    words = [w for w in page_data if str(w.get('word', '')).strip()]
    if not words: return ""

    heights = sorted([w['height'] for w in words])
    medH = heights[len(heights)//2] if heights else 15
    widths = sorted([w['width'] for w in words])
    medW = widths[len(widths)//2] if widths else medH

    words.sort(key=lambda x: (x['top'], x['left']))

    clean_words = []
    for i, w in enumerate(words):
        if re.match(r'^[0-9ivxlcdm]{1,3}[.)]?$', w['word'].strip(), re.IGNORECASE):
            nearest_gap = float('inf')
            for j, other in enumerate(words):
                if i == j: continue
                if abs(other['top'] - w['top']) > medH * 0.6: continue
                
                if other['left'] > w['left']:
                    gap = other['left'] - (w['left'] + w['width'])
                else:
                    gap = w['left'] - (other['left'] + other['width'])
                    
                if 0 <= gap < nearest_gap:
                    nearest_gap = gap
            if nearest_gap == float('inf') or nearest_gap > medW * 2.5:
                continue
        clean_words.append(w)
    if not clean_words: clean_words = words

    lines = []
    current_line = []
    anchor_top = None
    for w in clean_words:
        if anchor_top is None or abs(w['top'] - anchor_top) <= medH * 0.5:
            current_line.append(w)
            if anchor_top is None: anchor_top = w['top']
        else:
            lines.append(current_line)
            current_line = [w]
            anchor_top = w['top']
    if current_line: lines.append(current_line)

    for line in lines:
        line.sort(key=lambda x: x['left'])
    lines.sort(key=lambda x: min([w['top'] for w in x]))

    line_metrics = []
    for line in lines:
        line_metrics.append({
            'words': line,
            'top': min([w['top'] for w in line]),
            'left': min([w['left'] for w in line]),
            'right': max([w['left'] + w['width'] for w in line]),
            'wordCount': len(line)
        })

    body_lines = [l for l in line_metrics if l['wordCount'] > 2]
    ref_lines = body_lines if body_lines else line_metrics
    lefts = sorted([l['left'] for l in ref_lines])
    std_left = lefts[len(lefts)//2] if lefts else 0
    rights = sorted([l['right'] for l in ref_lines])
    std_right = rights[int(len(rights)*0.9)] if rights else 0

    paragraphs = []
    curr_para = []
    for i, line in enumerate(line_metrics):
        curr_para.extend(line['words'])
        force_break = False
        if i < len(line_metrics) - 1:
            next_line = line_metrics[i+1]
            if (next_line['top'] - line['top'] > medH * 1.5) or \
               (next_line['left'] - std_left > medH * 1.5) or \
               (std_right - line['right'] > medH * 1.5):
                force_break = True
        if i == len(line_metrics) - 1 or force_break:
            paragraphs.append(curr_para)
            curr_para = []

    html_out = ""
    for para in paragraphs:
        html_out += '<p>' + html_escape(" ".join([w['word'] for w in para])) + '</p>'
    return html_out

@app.get("/admin/books/download/{book_id}")
def download_book_pdf(book_id: str, admin: str = Depends(get_current_admin)):
    """The admin can download any book, whether or not it is open for public download."""
    path = get_book_pdf(book_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Book not found or empty.")
    return FileResponse(path, media_type="application/pdf", filename=f"{book_id}.pdf")

# The book list is read on every home page visit, and listing distinct titles scans the whole
# text table. It only changes when a book is published or deleted, so it is kept in memory.
_book_list_cache = {"books": None, "at": 0.0}
_book_list_lock = threading.Lock()
BOOK_LIST_TTL_SECONDS = 60  # safety net in case the database is changed outside the app

def invalidate_book_caches():
    with _book_list_lock:
        _book_list_cache["books"] = None

@app.get("/admin/books")
def get_all_books():
    with _book_list_lock:
        if _book_list_cache["books"] is not None and time.time() - _book_list_cache["at"] < BOOK_LIST_TTL_SECONDS:
            return {"books": list(_book_list_cache["books"])}
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT book_id FROM archives ORDER BY book_id ASC")
        books = [row[0] for row in cursor.fetchall()]
    finally:
        conn.close()
    with _book_list_lock:
        _book_list_cache.update(books=books, at=time.time())
    return {"books": books}

# =====================================================================
# VISITOR ACCOUNTS
# Visitors log in with email + password. Their tokens carry typ "user" and can never open the admin
# portal (admin tokens are checked for that), and admin tokens are not accepted here.
# =====================================================================
USER_TOKEN_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s<>]{1,64}@[^@\s<>]+\.[^@\s<>]{2,}$")
USER_LOGIN_LIMIT_PER_EMAIL = 5      # wrong passwords for one account, then 15 minutes locked
USER_LOGIN_LIMIT_PER_CLIENT = 60    # per address: high, because a whole campus can share one Wi-Fi address
RESET_VALID_HOURS = 24              # how long an approved reset's temporary password works
RESET_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O or 1/I: easy to read and type
MAX_PENDING_RESETS = 500

register_limiter = RateLimiter(30, 3600)          # new accounts per address per hour
reset_request_limiter = RateLimiter(10, 3600)
reset_status_limiter = RateLimiter(240, 3600)
user_download_limiter = RateLimiter(20, 3600)     # books per account per hour

user_scheme = OAuth2PasswordBearer(tokenUrl="api/users/login")
user_scheme_optional = OAuth2PasswordBearer(tokenUrl="api/users/login", auto_error=False)

class RegisterPayload(BaseModel):
    email: str = Field(max_length=300)
    username: str = Field(max_length=200)
    password: str = Field(max_length=200)

class UserLoginPayload(BaseModel):
    email: str = Field(max_length=300)
    password: str = Field(max_length=200)

class ProfilePayload(BaseModel):
    username: str = Field(max_length=200)
    email: str = Field(max_length=300)
    current_password: str = Field(default="", max_length=200)   # needed only to change the email

class UserPasswordPayload(BaseModel):
    current_password: str = Field(default="", max_length=200)   # not needed right after a temporary password
    new_password: str = Field(max_length=200)

class DeleteAccountPayload(BaseModel):
    password: str = Field(max_length=200)

class ResetRequestPayload(BaseModel):
    email: str = Field(max_length=300)

class ResetStatusPayload(BaseModel):
    request_id: int
    secret: str = Field(max_length=200)

class ResolveResetPayload(BaseModel):
    request_id: int
    action: Literal["approve", "reject"]
    code: str = Field(default="", max_length=50)

class AdminDeleteUserPayload(BaseModel):
    password: str = Field(max_length=200)

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()

def validate_email(email: str):
    if len(email) > 254 or not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")

def clean_username(name: str) -> str:
    name = " ".join((name or "").split())
    if not 2 <= len(name) <= 40 or any(ord(ch) < 32 for ch in name):
        raise HTTPException(status_code=400, detail="Username must be 2 to 40 characters.")
    return name

def validate_user_password(password: str, email: str = ""):
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    if len(password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password is too long (72 bytes at most).")
    if email and password.strip().lower() == email.lower():
        raise HTTPException(status_code=400, detail="Your password cannot be your email address.")

def make_user_token(user_id: int, token_version: int, must_change: bool) -> str:
    expire = datetime.utcnow() + timedelta(days=USER_TOKEN_DAYS)
    return jwt.encode({"sub": f"user:{user_id}", "typ": "user", "tv": token_version, "pwc": bool(must_change), "exp": expire},
                      SECRET_KEY, algorithm=ALGORITHM)

def _user_profile(row) -> dict:
    # row: id, email, username, created_at, must_change_password
    return {"id": row[0], "email": row[1], "username": row[2], "joined": row[3], "must_change_password": bool(row[4])}

def _decode_user_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"leeway": 60})
    except ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Your session has expired. Please log in again.")
    except JWTError:
        raise HTTPException(status_code=401, detail="Please log in again.")
    sub = str(payload.get("sub", ""))
    if payload.get("typ") != "user" or not sub.startswith("user:") or not sub[5:].isdigit():
        raise HTTPException(status_code=401, detail="Please log in again.")
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT id, email, username, created_at, must_change_password, token_version FROM users WHERE id = ?",
                           (int(sub[5:]),)).fetchone()
    finally:
        conn.close()
    if row is None or payload.get("tv") != row[5]:
        raise HTTPException(status_code=401, detail="Your session ended. Please log in again.")
    return _user_profile(row)

def get_current_user(token: str = Depends(user_scheme)) -> dict:
    user = _decode_user_token(token)
    if user["must_change_password"]:
        raise HTTPException(status_code=403, detail="Please set a new password first.")
    return user

def get_user_for_password_change(token: str = Depends(user_scheme)) -> dict:
    return _decode_user_token(token)

def get_optional_user(token: Optional[str] = Depends(user_scheme_optional)):
    if not token:
        return None
    try:
        user = _decode_user_token(token)
    except HTTPException:
        return None
    return None if user["must_change_password"] else user

def _login_response(user_row, must_change: bool, token_version: int) -> dict:
    profile = _user_profile((user_row[0], user_row[1], user_row[2], user_row[3], must_change))
    return {"access_token": make_user_token(user_row[0], token_version, must_change), "token_type": "bearer",
            "must_change_password": must_change, "user": profile}

@app.post("/api/users/register")
def register_user(payload: RegisterPayload, request: Request):
    if not register_limiter.allow(client_ip(request)):
        return JSONResponse(status_code=429, content={"detail": "Too many new accounts from this network. Please try again later."})
    email = normalize_email(payload.email)
    validate_email(email)
    username = clean_username(payload.username)
    validate_user_password(payload.password, email)
    conn = get_db_connection()
    try:
        try:
            cur = conn.execute("INSERT INTO users (email, username, hashed_password) VALUES (?, ?, ?)",
                               (email, username, pwd_context.hash(payload.password)))
            conn.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="An account with this email already exists. Log in instead, or use Forgot password.")
        row = conn.execute("SELECT id, email, username, created_at FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    audit("user_registered", user_id=row[0], email=email, ip=client_ip(request))
    return _login_response(row, False, 0)

@app.post("/api/users/login")
def login_user(payload: UserLoginPayload, request: Request):
    now = time.time()
    email = normalize_email(payload.email)
    ip = client_ip(request)
    keys = [(("uemail", email), USER_LOGIN_LIMIT_PER_EMAIL), (("uclient", ip), USER_LOGIN_LIMIT_PER_CLIENT)]

    def locked_response(wait: int):
        return JSONResponse(status_code=429, headers={"Retry-After": str(wait)}, content={
            "detail": f"Too many failed attempts. Try again in {wait // 60 + 1} minutes.", "retry_after": wait})

    wait = _login_seconds_locked(keys, now)
    if wait:
        return locked_response(wait)
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT id, email, username, created_at, hashed_password, must_change_password, token_version, "
                           "temp_password_hash, temp_expires FROM users WHERE email = ?", (email,)).fetchone()
        valid, new_hash = pwd_context.verify_and_update(payload.password, row[4] if row else DUMMY_HASH)
        used_temp = False
        if row and not valid and row[7] and (row[8] or 0) > now and pwd_context.verify(payload.password, row[7]):
            used_temp = True
        if not row or not (valid or used_temp):
            _record_login_failure(keys, now)
            audit("user_login_failed", email=email, ip=ip)
            wait = _login_seconds_locked(keys, now)
            if wait:
                return locked_response(wait)
            return JSONResponse(status_code=401, content={"detail": "Incorrect email or password.",
                                                          "attempts_left": _login_attempts_left(keys)})
        _clear_login_failures(keys)
        if used_temp:
            # One use only: the temporary password is wiped and a new password must be set now
            conn.execute("UPDATE users SET temp_password_hash = NULL, temp_expires = NULL, must_change_password = 1 WHERE id = ?", (row[0],))
            conn.execute("UPDATE password_resets SET status = 'used' WHERE user_id = ? AND status = 'approved'", (row[0],))
            must_change = True
        else:
            # Remembered the password after all: an open reset for this account is no longer needed
            conn.execute("UPDATE users SET temp_password_hash = NULL, temp_expires = NULL, hashed_password = ? WHERE id = ?",
                         (new_hash or row[4], row[0]))
            conn.execute("UPDATE password_resets SET status = 'cancelled' WHERE user_id = ? AND status IN ('pending', 'approved')", (row[0],))
            must_change = bool(row[5])
        conn.commit()
        audit("user_login", user_id=row[0], ip=ip, temporary_password=used_temp)
        return _login_response(row, must_change, row[6])
    finally:
        conn.close()

@app.get("/api/users/me")
def get_my_profile(user: dict = Depends(get_user_for_password_change)):
    return user

@app.post("/api/users/me/profile")
def update_my_profile(payload: ProfilePayload, user: dict = Depends(get_current_user)):
    username = clean_username(payload.username)
    email = normalize_email(payload.email)
    validate_email(email)
    conn = get_db_connection()
    try:
        if email != user["email"]:
            row = conn.execute("SELECT hashed_password FROM users WHERE id = ?", (user["id"],)).fetchone()
            if not row or not pwd_context.verify(payload.current_password, row[0]):
                raise HTTPException(status_code=401, detail="Enter your current password to change your email.")
        try:
            conn.execute("UPDATE users SET username = ?, email = ? WHERE id = ?", (username, email, user["id"]))
            conn.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="Another account already uses this email.")
        row = conn.execute("SELECT id, email, username, created_at, must_change_password FROM users WHERE id = ?", (user["id"],)).fetchone()
    finally:
        conn.close()
    if email != user["email"]:
        audit("user_email_changed", user_id=user["id"], old=user["email"], new=email)
    return _user_profile(row)

@app.post("/api/users/me/password")
def change_my_password(payload: UserPasswordPayload, user: dict = Depends(get_user_for_password_change)):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT hashed_password FROM users WHERE id = ?", (user["id"],)).fetchone()
        if not user["must_change_password"] and not pwd_context.verify(payload.current_password, row[0]):
            raise HTTPException(status_code=401, detail="Current password is incorrect.")
        validate_user_password(payload.new_password, user["email"])
        conn.execute("UPDATE users SET hashed_password = ?, must_change_password = 0, temp_password_hash = NULL, "
                     "temp_expires = NULL, token_version = token_version + 1 WHERE id = ?",   # other devices are logged out
                     (pwd_context.hash(payload.new_password), user["id"]))
        conn.commit()
        row = conn.execute("SELECT id, email, username, created_at, must_change_password, token_version FROM users WHERE id = ?",
                           (user["id"],)).fetchone()
    finally:
        conn.close()
    audit("user_password_changed", user_id=user["id"])
    return {"access_token": make_user_token(row[0], row[5], False), "token_type": "bearer", "user": _user_profile(row)}

USER_DATA_TABLES = ["bookmarks", "read_later", "reading_progress"]   # personal tables keyed by user_id

def _delete_user_data(conn, user_id: int):
    for table in USER_DATA_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    conn.execute("UPDATE pending_edits SET user_id = NULL WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

@app.delete("/api/users/me")
def delete_my_account(payload: DeleteAccountPayload, user: dict = Depends(get_current_user)):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT hashed_password FROM users WHERE id = ?", (user["id"],)).fetchone()
        if not row or not pwd_context.verify(payload.password, row[0]):
            raise HTTPException(status_code=401, detail="Password is incorrect.")
        with conn:
            _delete_user_data(conn, user["id"])
    finally:
        conn.close()
    audit("user_deleted_self", user_id=user["id"], email=user["email"])
    return {"status": "deleted"}

# --- Forgot password: request -> user emails the code to the admin -> admin approves -> temporary password
def _hash_secret(secret: str) -> str:
    import hashlib
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()

def _normalize_code(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", code or "").upper()

def _admin_contact_email(conn) -> str:
    row = conn.execute("SELECT email FROM admin_users WHERE email != '' ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else ""

@app.get("/api/contact")
def get_contact():
    conn = get_db_connection()
    try:
        return {"admin_email": _admin_contact_email(conn)}
    finally:
        conn.close()

@app.post("/api/users/password-reset/request")
def request_password_reset(payload: ResetRequestPayload, request: Request):
    if not reset_request_limiter.allow(client_ip(request)):
        return JSONResponse(status_code=429, content={"detail": "Too many reset requests from this network. Please try again later."})
    email = normalize_email(payload.email)
    validate_email(email)
    raw = "".join(secrets.choice(RESET_CODE_CHARS) for _ in range(8))
    code = f"{raw[:4]}-{raw[4:]}"
    secret = secrets.token_urlsafe(32)
    conn = get_db_connection()
    try:
        if conn.execute("SELECT COUNT(*) FROM password_resets WHERE status = 'pending'").fetchone()[0] >= MAX_PENDING_RESETS:
            return JSONResponse(status_code=503, content={"detail": "Too many requests are waiting for review. Please try again later."})
        user = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        with conn:
            # A newer request replaces an older one for the same email (the old code stops working)
            conn.execute("UPDATE password_resets SET status = 'replaced' WHERE email = ? AND status IN ('pending', 'approved')", (email,))
            cur = conn.execute("INSERT INTO password_resets (email, user_id, code, secret_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                               (email, user[0] if user else None, code, _hash_secret(secret), time.time()))
        # The same answer whether or not an account exists, so this cannot reveal who has one.
        # (The admin sees "no account" for such a request and rejects it.)
        audit("password_reset_requested", email=email, account_exists=bool(user), ip=client_ip(request))
        return {"request_id": cur.lastrowid, "secret": secret, "code": code, "email": email,
                "status": "pending", "admin_email": _admin_contact_email(conn)}
    finally:
        conn.close()

@app.post("/api/users/password-reset/status")
def password_reset_status(payload: ResetStatusPayload, request: Request):
    import hmac
    if not reset_status_limiter.allow(client_ip(request)):
        return JSONResponse(status_code=429, content={"detail": "Please wait a little before checking again."})
    now = time.time()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT id, email, user_id, code, status, decided_at, secret_hash FROM password_resets WHERE id = ?",
                           (payload.request_id,)).fetchone()
        if not row or not hmac.compare_digest(row[6], _hash_secret(payload.secret)):
            raise HTTPException(status_code=404, detail="This reset request was not found. Please make a new one.")
        view = {"request_id": row[0], "email": row[1], "code": row[3], "status": row[4], "admin_email": _admin_contact_email(conn)}
        if row[4] != "approved":
            return view
        expires = (row[5] or now) + RESET_VALID_HOURS * 3600
        if now > expires or row[2] is None:
            conn.execute("UPDATE password_resets SET status = 'expired' WHERE id = ?", (row[0],))
            conn.commit()
            view["status"] = "expired"
            return view
        # Shown in this browser only, and a new one each time it is fetched (the previous one stops
        # working), so a readable copy is never stored anywhere.
        temp = "-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4)) for _ in range(3))
        conn.execute("UPDATE users SET temp_password_hash = ?, temp_expires = ? WHERE id = ?", (pwd_context.hash(temp), expires, row[2]))
        conn.commit()
        view.update(temp_password=temp, expires_at=int(expires))
        return view
    finally:
        conn.close()

@app.get("/admin/password-resets")
def list_password_resets(admin: str = Depends(get_current_admin)):
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT r.id, r.email, r.created_at, u.id, u.username FROM password_resets r "
                            "LEFT JOIN users u ON u.id = r.user_id WHERE r.status = 'pending' ORDER BY r.created_at").fetchall()
    finally:
        conn.close()
    # The code is not sent: the admin types the code from the user's email and the server compares
    return {"requests": [{"request_id": r[0], "email": r[1], "requested_at": int(r[2]), "account_exists": r[3] is not None,
                          "username": r[4] or ""} for r in rows]}

@app.post("/admin/password-resets/resolve")
def resolve_password_reset(payload: ResolveResetPayload, admin: str = Depends(get_current_admin)):
    import hmac
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT r.id, r.email, r.user_id, r.code, r.status, u.email FROM password_resets r "
                           "LEFT JOIN users u ON u.id = r.user_id WHERE r.id = ?", (payload.request_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Request not found.")
        if row[4] != "pending":
            raise HTTPException(status_code=409, detail=f"This request is no longer waiting (it was {row[4]}).")
        if payload.action == "approve":
            if row[2] is None or (row[5] or "").lower() != row[1].lower():
                raise HTTPException(status_code=409, detail="No account uses this email. Reject this request.")
            if not hmac.compare_digest(_normalize_code(payload.code), _normalize_code(row[3])):
                raise HTTPException(status_code=400, detail="The code does not match this request. Check the code in the user's email.")
        status_value = "approved" if payload.action == "approve" else "rejected"
        conn.execute("UPDATE password_resets SET status = ?, decided_at = ?, decided_by = ? WHERE id = ? AND status = 'pending'",
                     (status_value, time.time(), admin, row[0]))
        conn.commit()
    finally:
        conn.close()
    audit(f"password_reset_{status_value}", username=admin, request_id=payload.request_id, email=row[1])
    return {"status": status_value}

@app.get("/admin/users")
def list_users(admin: str = Depends(get_current_admin)):
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT id, email, username, created_at FROM users ORDER BY id DESC LIMIT 2000").fetchall()
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()
    return {"total": total, "users": [{"id": r[0], "email": r[1], "username": r[2], "joined": r[3]} for r in rows]}

@app.delete("/admin/users/{user_id}")
def admin_delete_user(user_id: int, payload: AdminDeleteUserPayload, admin: str = Depends(get_current_admin)):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT hashed_password FROM admin_users WHERE username = ?", (admin,)).fetchone()
        if not row or not pwd_context.verify(payload.password, row[0]):
            raise HTTPException(status_code=401, detail="Incorrect admin password.")
        user = conn.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found.")
        with conn:
            _delete_user_data(conn, user_id)
    finally:
        conn.close()
    audit("user_deleted_by_admin", username=admin, user_id=user_id, email=user[0])
    return {"status": "deleted"}

# =====================================================================
# PERSONAL LIBRARY: bookmarks (a page, with a note), read later (a book), continue reading (last page
# opened in each book, saved automatically) and the reader's own suggested corrections.
# =====================================================================
MAX_BOOKMARKS = 2000
MAX_READ_LATER = 1000
MAX_PROGRESS_BOOKS = 500

class BookmarkPayload(BaseModel):
    book_id: str = Field(max_length=300)
    page_number: int = Field(ge=1, le=100000)
    note: str = Field(default="", max_length=500)

class BookmarkRemovePayload(BaseModel):
    book_id: str = Field(max_length=300)
    page_number: int = Field(ge=1, le=100000)

class BookPayload(BaseModel):
    book_id: str = Field(max_length=300)

class ProgressPayload(BaseModel):
    book_id: str = Field(max_length=300)
    page_number: int = Field(ge=1, le=100000)

def _require_book(book_id: str):
    if book_id not in get_all_books()["books"]:
        raise HTTPException(status_code=404, detail="That book is not in the archive.")

@app.get("/api/library")
def get_library(user: dict = Depends(get_current_user)):
    books = set(get_all_books()["books"])   # a deleted book's entries are simply not shown
    conn = get_db_connection()
    try:
        uid = user["id"]
        bookmarks = [{"book_id": r[0], "page_number": r[1], "note": r[2], "created_at": int(r[3])}
                     for r in conn.execute("SELECT book_id, page_number, note, created_at FROM bookmarks WHERE user_id = ? "
                                           "ORDER BY created_at DESC", (uid,)) if r[0] in books]
        later = [{"book_id": r[0], "added_at": int(r[1])}
                 for r in conn.execute("SELECT book_id, added_at FROM read_later WHERE user_id = ? ORDER BY added_at DESC", (uid,))
                 if r[0] in books]
        progress = [{"book_id": r[0], "page_number": r[1], "updated_at": int(r[2])}
                    for r in conn.execute("SELECT book_id, page_number, updated_at FROM reading_progress WHERE user_id = ? "
                                          "ORDER BY updated_at DESC LIMIT 30", (uid,)) if r[0] in books]
        suggestions = [{"id": r[0], "book_id": r[1], "page_number": r[2], "status": r[3], "sent_at": r[4]}
                       for r in conn.execute("SELECT id, book_id, page_number, status, timestamp FROM pending_edits WHERE user_id = ? "
                                             "ORDER BY id DESC LIMIT 200", (uid,))]
    finally:
        conn.close()
    return {"bookmarks": bookmarks, "read_later": later, "continue_reading": progress, "suggestions": suggestions}

@app.post("/api/library/bookmarks")
def add_bookmark(payload: BookmarkPayload, user: dict = Depends(get_current_user)):
    _require_book(payload.book_id)
    note = " ".join(payload.note.split())
    conn = get_db_connection()
    try:
        exists = conn.execute("SELECT 1 FROM bookmarks WHERE user_id = ? AND book_id = ? AND page_number = ?",
                              (user["id"], payload.book_id, payload.page_number)).fetchone()
        if not exists and conn.execute("SELECT COUNT(*) FROM bookmarks WHERE user_id = ?", (user["id"],)).fetchone()[0] >= MAX_BOOKMARKS:
            raise HTTPException(status_code=400, detail=f"You can keep up to {MAX_BOOKMARKS} bookmarks. Remove some first.")
        conn.execute("INSERT INTO bookmarks (user_id, book_id, page_number, note, created_at) VALUES (?, ?, ?, ?, ?) "
                     "ON CONFLICT(user_id, book_id, page_number) DO UPDATE SET note = excluded.note",
                     (user["id"], payload.book_id, payload.page_number, note, time.time()))
        conn.commit()
    finally:
        conn.close()
    return {"status": "saved", "book_id": payload.book_id, "page_number": payload.page_number, "note": note}

@app.delete("/api/library/bookmarks")
def remove_bookmark(payload: BookmarkRemovePayload, user: dict = Depends(get_current_user)):
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM bookmarks WHERE user_id = ? AND book_id = ? AND page_number = ?",
                     (user["id"], payload.book_id, payload.page_number))
        conn.commit()
    finally:
        conn.close()
    return {"status": "removed"}

@app.post("/api/library/read-later")
def add_read_later(payload: BookPayload, user: dict = Depends(get_current_user)):
    _require_book(payload.book_id)
    conn = get_db_connection()
    try:
        if conn.execute("SELECT COUNT(*) FROM read_later WHERE user_id = ?", (user["id"],)).fetchone()[0] >= MAX_READ_LATER:
            raise HTTPException(status_code=400, detail=f"Your Read Later list is full ({MAX_READ_LATER} books).")
        conn.execute("INSERT OR IGNORE INTO read_later (user_id, book_id, added_at) VALUES (?, ?, ?)", (user["id"], payload.book_id, time.time()))
        conn.commit()
    finally:
        conn.close()
    return {"status": "saved"}

@app.delete("/api/library/read-later")
def remove_read_later(payload: BookPayload, user: dict = Depends(get_current_user)):
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM read_later WHERE user_id = ? AND book_id = ?", (user["id"], payload.book_id))
        conn.commit()
    finally:
        conn.close()
    return {"status": "removed"}

@app.post("/api/library/progress")
def save_progress(payload: ProgressPayload, user: dict = Depends(get_current_user)):
    _require_book(payload.book_id)
    conn = get_db_connection()
    try:
        conn.execute("INSERT INTO reading_progress (user_id, book_id, page_number, updated_at) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(user_id, book_id) DO UPDATE SET page_number = excluded.page_number, updated_at = excluded.updated_at",
                     (user["id"], payload.book_id, payload.page_number, time.time()))
        # keep only the most recent books
        conn.execute("DELETE FROM reading_progress WHERE user_id = ? AND book_id NOT IN (SELECT book_id FROM reading_progress "
                     "WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?)", (user["id"], user["id"], MAX_PROGRESS_BOOKS))
        conn.commit()
    finally:
        conn.close()
    return {"status": "saved"}

@app.delete("/api/library/progress")
def remove_progress(payload: BookPayload, user: dict = Depends(get_current_user)):
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM reading_progress WHERE user_id = ? AND book_id = ?", (user["id"], payload.book_id))
        conn.commit()
    finally:
        conn.close()
    return {"status": "removed"}

# =====================================================================
# BOOK DOWNLOADS (digital text PDF)
# A book's PDF is built from its text (OCR text, with approved corrections) once, saved in Pdf_Cache,
# and reused until the book's text changes. Building is slow work for the server, so at most
# PDF_BUILD_SLOTS run at once and two requests for the same book share one build.
# =====================================================================
PDF_CACHE_DIR = os.path.realpath('Pdf_Cache')
PDF_BUILD_SLOTS = threading.Semaphore(2)
_pdf_build_locks = collections.defaultdict(threading.Lock)
_pdf_build_locks_guard = threading.Lock()
MAX_BOOKS_PER_DOWNLOAD = 5

def _pdf_key(book_id: str) -> str:
    import hashlib
    return hashlib.sha256(book_id.encode("utf-8")).hexdigest()[:32]  # any title is a safe file name

def _book_version(cursor, book_id: str) -> int:
    row = cursor.execute("SELECT version FROM book_settings WHERE book_id = ?", (book_id,)).fetchone()
    return row[0] if row else 0

def book_text_changed(book_id: str, conn=None):
    """Call after a book's text changes (upload, replacement, approved correction): its saved PDF is dropped."""
    own = conn is None
    conn = conn or get_db_connection()
    try:
        conn.execute("INSERT INTO book_settings (book_id, version) VALUES (?, 1) "
                     "ON CONFLICT(book_id) DO UPDATE SET version = version + 1", (book_id,))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()
    _remove_saved_pdfs(book_id)

def _remove_saved_pdfs(book_id: str, keep=None):
    key = _pdf_key(book_id)
    if not os.path.isdir(PDF_CACHE_DIR):
        return
    for name in os.listdir(PDF_CACHE_DIR):
        if name.startswith(key + "_") and name != keep:
            try:
                os.remove(os.path.join(PDF_CACHE_DIR, name))
            except OSError:
                pass

def render_book_pdf(cursor, book_id: str):
    """The book's text as PDF bytes, or None if the book has no text."""
    cursor.execute("SELECT page_number, word, left, top, width, height FROM archives WHERE book_id = ?", (book_id,))
    rows = cursor.fetchall()
    if not rows:
        return None
    pages = collections.defaultdict(list)
    for row in rows:
        p_num = int(row[0]) if str(row[0]).isdigit() else row[0]
        pages[p_num].append({"word": row[1], "left": int(float(row[2])), "top": int(float(row[3])),
                             "width": int(float(row[4])), "height": int(float(row[5]))})
    # Numbered pages first in order, then anything odd (from older data) by name, so sorting never fails
    sorted_page_keys = sorted(pages.keys(), key=lambda x: (0, int(x), "") if str(x).isdigit() else (1, 0, str(x)))
    parts = ["""<html><head><style>
        @page { size: A4; margin: 2cm; }
        body { font-family: Helvetica, sans-serif; font-size: 13pt; line-height: 1.6; color: #111; }
        p { margin-bottom: 1.2rem; text-align: justify; }
        .page-break { page-break-after: always; }
        </style></head><body>""",
        f"<h1 style='text-align:center; margin-bottom: 80px; font-size: 24pt;'>{html_escape(book_id.replace('_', ' '))}</h1>",
        "<p style='text-align:center; font-size: 10pt; color: #555;'>Digital text from the National Archives of Pakistan search engine. "
        "This text was read from the scanned pages by computer and may contain errors.</p>",
        "<div class='page-break'></div>"]
    for p_key in sorted_page_keys:
        page_data = pages[p_key]
        if len(page_data) == 1 and is_corrected_row(page_data[0]["left"], page_data[0]["top"], page_data[0]["width"], page_data[0]["height"]):
            # Safe HTML only (corrected_html cleans older rows): the PDF builder would otherwise
            # load files named in <img> tags.
            parts.append(corrected_html(cursor, book_id, p_key, page_data[0]["word"]))
        else:
            parts.append(parse_ocr_to_html(page_data))
        parts.append("<div style='margin-bottom: 1.5rem;'></div>")
    parts.append("</body></html>")
    out = BytesIO()
    if pisa.CreatePDF(BytesIO("".join(parts).encode("utf-8")), dest=out).err:
        raise RuntimeError("PDF generation failed.")
    return out.getvalue()

def get_book_pdf(book_id: str):
    """Path of the book's saved PDF, building it first if needed. None if the book does not exist."""
    with _pdf_build_locks_guard:
        lock = _pdf_build_locks[book_id]
    with lock:  # a second request for the same book waits for this build and then reuses it
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            version = _book_version(cursor, book_id)
            name = f"{_pdf_key(book_id)}_v{version}.pdf"
            path = os.path.join(PDF_CACHE_DIR, name)
            if os.path.isfile(path):
                return path
            with PDF_BUILD_SLOTS:
                data = render_book_pdf(cursor, book_id)
            if data is None:
                return None
            if _book_version(cursor, book_id) != version:
                # The text changed while building: hand this copy out once, but do not keep it
                tmp_dir = os.path.join(PDF_CACHE_DIR, "tmp"); os.makedirs(tmp_dir, exist_ok=True)
                path = os.path.join(tmp_dir, f"{uuid.uuid4().hex}.pdf")
                with open(path, "wb") as f:
                    f.write(data)
                return path
            os.makedirs(PDF_CACHE_DIR, exist_ok=True)
            tmp = f"{path}.{uuid.uuid4().hex}.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            _remove_saved_pdfs(book_id, keep=name)
            return path
        finally:
            conn.close()

def downloadable_books(cursor) -> list:
    allowed = {r[0] for r in cursor.execute("SELECT book_id FROM book_settings WHERE allow_download = 1")}
    return [b for b in get_all_books()["books"] if b in allowed]

@app.get("/api/downloads/books")
def list_downloadable_books():
    conn = get_db_connection()
    try:
        books = downloadable_books(conn.cursor())
    finally:
        conn.close()
    return {"books": books, "max_per_download": MAX_BOOKS_PER_DOWNLOAD}

@app.get("/api/downloads/book/{book_id}")
def download_public_book(book_id: str, request: Request, user: dict = Depends(get_current_user)):
    """Logged-in visitors only."""
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT allow_download FROM book_settings WHERE book_id = ?", (book_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row[0] or book_id not in get_all_books()["books"]:
        raise HTTPException(status_code=403, detail="This book is not available for download.")
    if not user_download_limiter.allow(f"user:{user['id']}") or not download_limiter.allow(client_ip(request)):
        return JSONResponse(status_code=429, content={"detail": "Download limit reached (20 books per hour). Please try again later."})
    try:
        path = get_book_pdf(book_id)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    if path is None:
        raise HTTPException(status_code=404, detail="Book not found or empty.")
    return FileResponse(path, media_type="application/pdf", filename=f"{book_id}.pdf",
                        headers={"Cache-Control": "no-store"})

class DownloadPermissionPayload(BaseModel):
    books: list[str]
    allow: bool

@app.get("/admin/books/download-permissions")
def get_download_permissions(admin: str = Depends(get_current_admin)):
    conn = get_db_connection()
    try:
        return {"allowed": downloadable_books(conn.cursor())}
    finally:
        conn.close()

@app.post("/admin/books/download-permissions")
def set_download_permissions(payload: DownloadPermissionPayload, admin: str = Depends(get_current_admin)):
    existing = set(get_all_books()["books"])
    books = [b for b in dict.fromkeys(payload.books) if b in existing]
    if not books:
        raise HTTPException(status_code=404, detail="None of those books exist.")
    conn = get_db_connection()
    try:
        with conn:
            conn.executemany("INSERT INTO book_settings (book_id, allow_download) VALUES (?, ?) "
                             "ON CONFLICT(book_id) DO UPDATE SET allow_download = excluded.allow_download",
                             [(b, int(payload.allow)) for b in books])
    finally:
        conn.close()
    audit("download_permission_changed", username=admin, titles=books, allow=payload.allow)
    return {"status": "success", "changed": books, "allow": payload.allow}

@app.delete("/admin/books")
def delete_selected_books(payload: DeleteBooksPayload, admin: str = Depends(get_current_admin)):
    import shutil
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT hashed_password FROM admin_users WHERE username = ?", (admin,))
        row = cursor.fetchone()
        if not row or not pwd_context.verify(payload.password, row[0]):
            raise HTTPException(status_code=401, detail="Incorrect admin password.")
        
        # Titles are used exactly as stored (no character stripping), so the right book is deleted
        # and a title like "Jinnah's Letters" or an Urdu title can never turn into "" (all of Archive_Images).
        deleted, not_found, folders = [], [], []
        for book_id in dict.fromkeys(payload.books):
            if cursor.execute("SELECT 1 FROM archives WHERE book_id = ? LIMIT 1", (book_id,)).fetchone() is None:
                not_found.append(book_id)
                continue
            cursor.execute("DELETE FROM archives WHERE book_id = ?", (book_id,))
            cursor.execute("DELETE FROM page_html WHERE book_id = ?", (book_id,))
            cursor.execute("DELETE FROM book_settings WHERE book_id = ?", (book_id,))  # a re-upload must be allowed again
            deleted.append(book_id)
            try:
                folders.append(book_image_dir(book_id))
            except ValueError:
                pass  # a title that cannot be a safe folder never had one
        conn.commit()

        # Keep a folder that another remaining book still uses (case-insensitive names on Windows)
        in_use = set()
        for (remaining,) in cursor.execute("SELECT DISTINCT book_id FROM archives"):
            try:
                in_use.add(os.path.normcase(book_image_dir(remaining)))
            except ValueError:
                continue
        image_errors = 0
        for folder in folders:
            if os.path.normcase(folder) in in_use or not os.path.isdir(folder):
                continue
            try:
                shutil.rmtree(folder)
                shutil.rmtree(os.path.join(WEB_CACHE_DIR, os.path.basename(folder)), ignore_errors=True)
            except OSError:
                image_errors += 1
        for book_id in deleted:
            _remove_saved_pdfs(book_id)
        invalidate_book_caches()

        message = f"Successfully deleted {len(deleted)} book(s) and their images."
        if not_found:
            message += f" Not found: {', '.join(not_found)}."
        if image_errors:
            message += f" {image_errors} image folder(s) could not be removed."
        audit("books_deleted", username=admin, titles=deleted, not_found=not_found)
        return {"status": "success", "message": message}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})
    finally:
        conn.close()

page_text_limiter = RateLimiter(180, 60)      # the reader also prefetches neighbouring pages
search_limiter = RateLimiter(30, 60)          # per reader or browser
search_ip_limiter = RateLimiter(600, 60)      # per address (a whole campus can share one)
suggestion_limiter = RateLimiter(10, 600)
download_limiter = RateLimiter(300, 3600)  # books per address per hour (a whole campus can share one address)
MAX_PENDING_SUGGESTIONS = 1000

# =====================================================================
# SEARCH LIMIT FOR VISITORS WITHOUT AN ACCOUNT
# Counted per browser (a signed visitor ID the page keeps), so students sharing campus Wi-Fi each have
# their own allowance. A large per-address cap only stops scripts copying the archive. Repeating the
# same search, paging through its results and reading are free. Logged-in readers are not limited.
# Counts live in memory and start again each day (and when the server restarts).
# =====================================================================
SETTING_DEFAULTS = {"guest_daily_searches": 20, "ip_daily_searches": 1000}
_settings_cache = {}
_settings_lock = threading.Lock()

def get_setting_int(key: str) -> int:
    with _settings_lock:
        if key in _settings_cache:
            return _settings_cache[key]
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    value = int(row[0]) if row and str(row[0]).isdigit() else SETTING_DEFAULTS[key]
    with _settings_lock:
        _settings_cache[key] = value
    return value

class SettingsPayload(BaseModel):
    guest_daily_searches: int = Field(ge=0, le=100000)
    ip_daily_searches: int = Field(ge=0, le=10000000)

@app.get("/admin/settings")
def get_settings(admin: str = Depends(get_current_admin)):
    return {k: get_setting_int(k) for k in SETTING_DEFAULTS}

@app.post("/admin/settings")
def save_settings(payload: SettingsPayload, admin: str = Depends(get_current_admin)):
    values = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    conn = get_db_connection()
    try:
        with conn:
            conn.executemany("INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                             [(k, str(v)) for k, v in values.items()])
    finally:
        conn.close()
    with _settings_lock:
        _settings_cache.clear()
    audit("settings_changed", username=admin, **values)
    return values

@app.get("/api/visitor")
def new_visitor_id():
    """A signed ID for this browser, so its daily searches can be counted on their own."""
    return {"visitor": jwt.encode({"typ": "visitor", "vid": uuid.uuid4().hex}, SECRET_KEY, algorithm=ALGORITHM)}

def _visitor_id(request: Request):
    token = request.headers.get("x-visitor", "")
    if not token or len(token) > 500:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_exp": False})
    except JWTError:
        return None
    return payload.get("vid") if payload.get("typ") == "visitor" else None

_guest_searches = {"day": None, "visitors": {}, "ips": collections.Counter()}
_guest_searches_lock = threading.Lock()

def guest_search_check(visitor, ip: str, key) -> tuple:
    """(allowed, searches_left or None, which_limit). A search already made today is free to repeat."""
    guest_limit, ip_limit = get_setting_int("guest_daily_searches"), get_setting_int("ip_daily_searches")
    today = datetime.now().strftime("%Y-%m-%d")   # the server's day (Pakistan time on the lab PC)
    with _guest_searches_lock:
        state = _guest_searches
        if state["day"] != today or len(state["visitors"]) > 200000:
            state.update(day=today, visitors={}, ips=collections.Counter())
        seen = state["visitors"].setdefault(visitor, set()) if visitor else None
        if seen is not None and key in seen:
            return True, (max(0, guest_limit - len(seen)) if guest_limit else None), None
        if ip_limit and state["ips"][ip] >= ip_limit:
            return False, 0, "ip"
        if seen is not None and guest_limit and len(seen) >= guest_limit:
            return False, 0, "guest"
        state["ips"][ip] += 1
        if seen is None:
            return True, None, None
        seen.add(key)
        return True, (guest_limit - len(seen) if guest_limit else None), None

@app.get("/search")
def search_archives(request: Request, response: Response, query: str = "", book_id: str = "all", page: str = "",
                    user=Depends(get_optional_user)):
    ip = client_ip(request)
    visitor = None if user else _visitor_id(request)
    # Per minute: per reader / browser (a campus shares one address), plus a high cap per address
    who = f"user:{user['id']}" if user else (f"visitor:{visitor}" if visitor else f"ip:{ip}")
    if not search_limiter.allow(who) or not search_ip_limiter.allow(ip):
        return JSONResponse(status_code=429, content={"error": "Too many searches. Please wait a minute and try again."})
    query, book_id, page = query[:300], book_id[:300], page[:20]  # nobody needs a longer query
    # Punctuation becomes a space (not deleted), so "1947-48" searches "1947 48" as the index stores it
    clean_query = " ".join(re.sub(r'[*^"()\-:{}\[\]+]+', ' ', query).split())
    clean_book = book_id.strip()
    clean_page = page.strip()

    # If absolutely nothing is provided, return empty
    if not clean_query and not clean_page:
        return []

    if not user:
        allowed, left, which = guest_search_check(visitor, ip, (clean_query.lower(), clean_book, clean_page))
        if not allowed:
            limit = get_setting_int("guest_daily_searches")
            text = (f"You have used today's {limit} free searches. Log in or create a free account to keep searching. "
                    "Reading the books you found is still open." if which == "guest" else
                    "This network has made too many searches today. Log in to keep searching.")
            return JSONResponse(status_code=429, headers={"X-Searches-Left": "0"},
                                content={"error": text, "limit": "guest_daily" if which == "guest" else "ip_daily"})
        if left is not None:
            response.headers["X-Searches-Left"] = str(left)
            response.headers["X-Search-Limit"] = str(get_setting_int("guest_daily_searches"))

    results = []
    conn = None

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # 1. Build the dynamic filters for Book and Page
        filters = []
        filter_params = []

        if clean_book != "all":
            filters.append("book_id = ?")
            filter_params.append(clean_book)

        if clean_page:
            filters.append("page_number = ?")
            filter_params.append(clean_page)

        filter_sql = (" AND " + " AND ".join(filters)) if filters else ""

        # 2. Execute Query depending on whether there's a keyword
        if clean_query:
            # --- EXACT MATCH ATTEMPT ---
            exact_fts_query = f'"{clean_query}"'
            sql_exact = f"""
                SELECT book_id, page_number, word, left, top, width, height
                FROM archives
                WHERE word MATCH ? {filter_sql}
                ORDER BY rank
                LIMIT 500
            """
            cursor.execute(sql_exact, [exact_fts_query] + filter_params)
            rows = cursor.fetchall()

            # --- FALLBACK: MULTI-WORD INTERSECT ---
            if not rows and len(clean_query.split()) > 1:
                # Each distinct word costs one index lookup, so repeated words are looked up once
                terms = list(dict.fromkeys(t.lower() for t in clean_query.split()))
                intersect_queries = [f"SELECT book_id, page_number FROM archives WHERE word MATCH ? {filter_sql}"] * len(terms)
                
                intersect_params = []
                for term in terms:
                    intersect_params.append(f'"{term}"*')
                    intersect_params.extend(filter_params)
                intersect_sql = " INTERSECT ".join(intersect_queries) + " LIMIT 50"
                cursor.execute(intersect_sql, intersect_params)
                candidate_pages = cursor.fetchall()
                
                # --- NEW: PYTHON PROXIMITY FILTER ---
                # Glues split boxes together and bans randomly scattered words!
                valid_pages = []
                # Letters of any language count (the old a-z filter emptied Urdu queries, so every page "matched")
                normalise = lambda s: " ".join(re.sub(r"[\W_]+", " ", s.lower()).split())
                clean_search = normalise(clean_query)

                for b_id, p_num in candidate_pages:
                    full_page_text = " ".join(r[0] for r in page_rows(cursor, b_id, p_num, columns="word"))
                    clean_page = normalise(full_page_text)
                    
                    # Only keep the page if the sentence actually exists intact
                    if clean_search in clean_page:
                        valid_pages.append((b_id, p_num))
                # ------------------------------------

                if valid_pages:
                    page_conditions = ["(book_id = ? AND page_number = ?)"] * len(valid_pages)
                    page_params = []
                    for b_id, p_num in valid_pages:
                        page_params.extend([b_id, p_num])
                    page_filter = " OR ".join(page_conditions)
                    or_query = " OR ".join([f'"{term}"*' for term in terms])
                    final_sql = f"""
                        SELECT book_id, page_number, word, left, top, width, height 
                        FROM archives 
                        WHERE word MATCH ? 
                        AND ({page_filter})
                        LIMIT 1000
                    """
                    cursor.execute(final_sql, [or_query] + page_params)
                    rows = cursor.fetchall()
        else:
            # --- NO KEYWORD, ONLY PAGE NUMBER (AND POSSIBLY BOOK) ---
            # The full-text index finds that page number in every book first (a plain filter reads every row)
            sql_page_only = f"""
                SELECT book_id, page_number, word, left, top, width, height
                FROM archives
                WHERE archives MATCH ? {filter_sql}
                ORDER BY book_id ASC, CAST(page_number AS INTEGER) ASC, top ASC, left ASC
                LIMIT 1500
            """
            cursor.execute(sql_page_only, [f"page_number : {fts_phrase(clean_page)}"] + filter_params)
            rows = cursor.fetchall()
            # Scanned pages with no text (blank covers, stamps, pictures) have no rows, but they are
            # still pages of the book: list them too, with no words, so "page 1" always finds page 1.
            if clean_page.isdigit() and int(clean_page) > 0:
                page_no = str(int(clean_page))
                with_text = {r[0] for r in rows}
                books = [clean_book] if clean_book != "all" else get_all_books()["books"]
                blank = [(b, page_no, "", -1, -1, -1, -1) for b in books
                         if b not in with_text and page_image_exists(b, page_no)]
                if blank:
                    rows = sorted(list(rows) + blank, key=lambda r: r[0])  # stable: each book's rows keep their order

        # 3. Format Results
        for row in rows:
            b_id, p_num, word, left, top, width, height = row
            raw_path = os.path.join(b_id, f"page_{p_num}.jpg")
            normalized_path = raw_path.replace('\\', '/')

            results.append({
                "book_id": b_id,
                "page_number": str(p_num),
                "word": word,
                "left": int(left),
                "top": int(top),
                "width": int(width),
                "height": int(height),
                "image_url": f"/images/{normalized_path}"
            })

    except Exception as e:
        # Reported as an error, not as "no results", so readers know to try again
        print(f"Search API Error: {str(e)}")
        return JSONResponse(status_code=500, content={"error": "The search could not be completed. Please try again."})
    finally:
        if conn is not None:
            conn.close()

    return results

@app.get("/api/book-pages/{book_id}")
def get_book_page_count(book_id: str, response: Response):
    """How many pages a book has (its highest page_N.jpg), so the reader can stop at the last page.
    Reads the folder only, no database, so it is cheap."""
    try:
        folder = book_image_dir(book_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Book not found")
    if not os.path.isdir(folder):
        raise HTTPException(status_code=404, detail="Book not found")
    numbers = [int(m.group(1)) for name in os.listdir(folder) if (m := re.fullmatch(r"page_(\d+)\.jpg", name))]
    if not numbers:
        raise HTTPException(status_code=404, detail="Book not found")
    response.headers["Cache-Control"] = "public, max-age=300"
    return {"pages": max(numbers)}

@app.get("/api/page/{book_id}/{page_num}")
async def get_digital_page(request: Request, response: Response, book_id: str, page_num: str):
    if not page_text_limiter.allow(client_ip(request)):
        return JSONResponse(status_code=429, content={"error": "Rate limit exceeded. Try again later."})

    page_clean = page_num.lower().replace('page_', '').replace('.jpg', '')
    try:
        page_int = int(page_clean)
        if page_int <= 0:
            return JSONResponse(status_code=400, content={"error": "Invalid page number"})
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "Invalid page number"})
    
    response.headers["Cache-Control"] = "no-store"
    
    def blocking_db_func():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            rows = page_rows(cursor, book_id, page_int)  # uses the full-text index, see page_rows()

            page_data = []
            for row in rows:
                word, left, top, width, height = row
                page_data.append({
                    "word": word, "left": int(left), "top": int(top),
                    "width": int(width), "height": int(height)
                })
            # An approved correction is stored as one HTML row at (0, 0). Clean it on the way out
            # as well, so corrections approved before this fix cannot run scripts in readers.
            if len(page_data) == 1 and is_corrected_row(page_data[0]["left"], page_data[0]["top"], page_data[0]["width"], page_data[0]["height"]):
                page_data[0]["word"] = corrected_html(cursor, book_id, page_int, page_data[0]["word"])
            return page_data
        except Exception:
            return None
        finally:
            conn.close()
            
    page_data = await asyncio.get_event_loop().run_in_executor(None, blocking_db_func)
    
    if page_data is None:
        return JSONResponse(status_code=500, content={"error": "Internal server error"})
    if len(page_data) == 0:
        if page_image_exists(book_id, page_int):
            return []  # a real page whose scan has no recognisable text; the reader says so
        return JSONResponse(status_code=404, content={"error": "Page not found"})

    return page_data

# ==========================================
# MAKER-CHECKER MODERATION ENDPOINTS
# ==========================================
@app.post("/api/edits/suggest")
async def submit_edit_suggestion(payload: EditSuggestionPayload, request: Request, user=Depends(get_optional_user)):
    # Anyone can suggest, so limit how fast one visitor can fill the review queue
    if not suggestion_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="You have sent many corrections in a short time. Please wait a few minutes.")
    page_number = payload.page_number.strip()
    if not page_number.isdigit() or int(page_number) < 1:
        raise HTTPException(status_code=400, detail="Page number must be a whole number from 1.")
    page_number = str(int(page_number))  # "007" -> "7", the form pages are stored in
    clean_text = sanitize_page_html(payload.suggested_text)
    if not visible_text(clean_text).strip():
        raise HTTPException(status_code=400, detail="The correction is empty.")

    def store():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            # Only pages that exist can be corrected; otherwise approving would create a fake book
            if not page_exists(cursor, payload.book_id, page_number):
                raise HTTPException(status_code=404, detail="That book page does not exist.")
            # Many visitors together still cannot grow the queue without limit
            if cursor.execute("SELECT COUNT(*) FROM pending_edits WHERE status = 'pending'").fetchone()[0] >= MAX_PENDING_SUGGESTIONS:
                raise HTTPException(status_code=503, detail="The review queue is full. Please try again later.")
            cursor.execute(
                "INSERT INTO pending_edits (book_id, page_number, proposed_layout_data, status, user_id) VALUES (?, ?, ?, 'pending', ?)",
                (payload.book_id, page_number, clean_text, user["id"] if user else None)
            )
            conn.commit()
        finally:
            conn.close()

    try:
        # In a worker thread: a busy database (up to 15 s) must not freeze every other request
        await run_in_threadpool(store)
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

    # NEW: Broadcast to all connected Admins that a new edit is in the queue!
    await manager.broadcast({
        "event": "NEW_EDIT_SUGGESTED"
    })
    return {"status": "success", "message": "Edit submitted for review."}

@app.get("/admin/edits/pending")
def get_pending_edits(admin: str = Depends(get_current_admin)):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, book_id, page_number, timestamp, proposed_layout_data FROM pending_edits WHERE status = 'pending' ORDER BY timestamp ASC")
        rows = cursor.fetchall()
        
        edits = []
        for row in rows:
            edits.append({
                "id": row[0], "book_id": row[1], "page_number": row[2],
                "timestamp": row[3], "suggested_text": sanitize_page_html(row[4])
            })
        return edits
    finally:
        conn.close()

@app.post("/admin/edits/resolve")
async def resolve_edit(payload: ResolveEditPayload, admin: str = Depends(get_current_admin)):
    def decide():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            row = cursor.execute("SELECT book_id, page_number, proposed_layout_data, status FROM pending_edits WHERE id = ?",
                                 (payload.edit_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Suggestion not found.")
            book_id, page_number, raw_html, current_status = row
            if current_status != "pending":
                raise HTTPException(status_code=409, detail=f"This suggestion was already {current_status}.")

            if payload.action == "reject":
                cursor.execute("UPDATE pending_edits SET status = 'rejected' WHERE id = ? AND status = 'pending'", (payload.edit_id,))
                if cursor.rowcount != 1:  # another admin decided it a moment ago
                    raise HTTPException(status_code=409, detail="This suggestion was already decided.")
                conn.commit()
                audit("suggestion_rejected", username=admin, edit_id=payload.edit_id, title=book_id, page=page_number)
                return {"status": "rejected"}, None

            # approve
            if not page_exists(cursor, book_id, page_number):
                raise HTTPException(status_code=409, detail="That page no longer exists (the book was deleted or replaced). Reject this suggestion instead.")
            cursor.execute("UPDATE pending_edits SET status = 'approved' WHERE id = ? AND status = 'pending'", (payload.edit_id,))
            if cursor.rowcount != 1:
                raise HTTPException(status_code=409, detail="This suggestion was already decided.")
            old_rows = page_rows(cursor, book_id, page_number, columns="rowid", order="")
            cursor.executemany("DELETE FROM archives WHERE rowid = ?", old_rows)
            clean_html = sanitize_page_html(raw_html)
            # Readable text goes into the search table, the formatted HTML into page_html
            cursor.execute(
                "INSERT INTO archives (book_id, page_number, word, left, top, width, height) VALUES (?, ?, ?, 0, 0, 0, 0)",
                (book_id, page_number, visible_text(clean_html).strip())
            )
            cursor.execute("INSERT OR REPLACE INTO page_html (book_id, page_number, html) VALUES (?, ?, ?)",
                           (book_id, page_number, clean_html))
            # Other pending suggestions for this page were written against the old text. Approving one of
            # them later would silently undo this approval, so they are retired from the queue.
            cursor.execute("UPDATE pending_edits SET status = 'superseded' WHERE book_id = ? AND page_number = ? AND status = 'pending'",
                           (book_id, page_number))
            superseded = cursor.rowcount
            conn.execute("INSERT INTO book_settings (book_id, version) VALUES (?, 1) "
                         "ON CONFLICT(book_id) DO UPDATE SET version = version + 1", (book_id,))
            conn.commit()
            _remove_saved_pdfs(book_id)  # the saved PDF has the old text of this page
            audit("suggestion_approved", username=admin, edit_id=payload.edit_id, title=book_id, page=page_number, superseded=superseded)
            return {"status": "approved", "superseded": superseded}, (book_id, page_number)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    try:
        # In a worker thread: a busy database (up to 15 s) must not freeze every other request
        result, approved_page = await run_in_threadpool(decide)
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

    if approved_page:
        # BROADCAST TO ALL GLOBAL USERS IN REAL-TIME
        await manager.broadcast({
            "event": "EDIT_APPROVED",
            "book_id": approved_page[0],
            "page_number": approved_page[1]
        })
    return result
# Refuse an oversized upload from its announced size, before the server stores any of it
@app.middleware("http")
async def refuse_oversized_uploads(request: Request, call_next):
    if request.url.path == "/admin/upload-pdf" and request.method == "POST":
        try:
            announced = int(request.headers.get("content-length", "0"))
        except ValueError:
            announced = 0
        if announced > MAX_UPLOAD_BYTES + 1024 * 1024:  # room for the form fields around the file
            return JSONResponse(status_code=413, content={"detail": f"The PDF is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit."})
    return await call_next(request)

# --- PRODUCTION CACHE CONTROL ROUTE ---
# --- SECURE FRONTEND ROUTES ---
@app.get("/")
async def serve_index(request: Request):
    response = FileResponse("index.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    # Content-Security-Policy: even if text slipped past the HTML cleaner, the browser would refuse to run
    # any script except app.js from this server. Inline styles stay allowed (the page uses many).
    host = request.headers.get("host", "")
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "img-src 'self' blob: data:; "
        f"connect-src 'self' https://dispense-footman-imprudent.ngrok-free.dev wss://dispense-footman-imprudent.ngrok-free.dev wss://{host} ws://{host}; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    )
    return response

@app.get("/styles.css")
async def serve_css():
    return FileResponse("styles.css")

@app.get("/app.js")
async def serve_js():
    return FileResponse("app.js")
if __name__ == "__main__":
    import uvicorn
    # 1. Listens on this PC only (127.0.0.1): ngrok runs on the same PC, so the site is still public
    #    through the tunnel, but other machines on the network cannot reach the server directly.
    #    Set BIND_HOST=0.0.0.0 to listen on every network interface again.
    # 2. workers=1: upload status and login limits are kept in memory, so there must be one process.
    # 3. Visitor addresses come from the ngrok agent's X-Forwarded-For (trusted from 127.0.0.1 only).
    # 4. Live-update messages from browsers are tiny; anything over 64 KB is refused.
    uvicorn.run("main:app", host=os.environ.get("BIND_HOST", "127.0.0.1"), port=8000, workers=1,
                forwarded_allow_ips="127.0.0.1", ws_max_size=64 * 1024)