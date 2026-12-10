"""Security controls shared by the admin portal and the patient portal.

- SecurityHeadersMiddleware: CSP, clickjacking, MIME-sniffing, referrer, HSTS and no-store caching
- BodySizeLimitMiddleware: rejects oversized requests before they are read
- RateLimiter: sliding-window limits per key (client IP) for sign-ins and public endpoints
- session freshness: idle and absolute timeouts, and sessions tied to the current password
- safe_redirect: only same-site relative paths
- upload checks: allowed file types, verified by their first bytes, stored with a fixed content type
- password_problem: password policy for new passwords
"""
import hashlib
import hmac
import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config

def _livekit_connect_sources() -> str:
    url = (config.LIVEKIT_URL or "").strip()
    if not url:
        return ""
    http_equiv = url.replace("wss://", "https://", 1).replace("ws://", "http://", 1)
    return f" {url} {http_equiv}"


CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "media-src 'self' blob:; font-src 'self'; "
       f"connect-src 'self'{_livekit_connect_sources()}; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, hsts: bool = False):
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        static = scope["path"].startswith(("/static/", "/pstatic/"))

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h.setdefault("Content-Security-Policy", CSP)
                h.setdefault("X-Content-Type-Options", "nosniff")
                h.setdefault("X-Frame-Options", "DENY")
                h.setdefault("Referrer-Policy", "same-origin")
                h.setdefault("Permissions-Policy", "camera=(self), microphone=(self), geolocation=(), payment=(), usb=()")
                h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
                h.setdefault("Cross-Origin-Resource-Policy", "same-origin")
                if self.hsts:
                    h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
                if not static:
                    # Pages carry patient data: never keep them in browser or proxy caches.
                    h["Cache-Control"] = "no-store"
                    h["Pragma"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_wrapper)


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for k, v in scope["headers"]:
            if k == b"content-length":
                try:
                    too_big = int(v) > self.max_bytes
                except ValueError:
                    too_big = True
                if too_big:
                    await PlainTextResponse("Request too large.", status_code=413)(scope, receive, send)
                    return
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise RequestTooLarge()
            return message

        try:
            await self.app(scope, limited_receive, send)
        except RequestTooLarge:
            await PlainTextResponse("Request too large.", status_code=413)(scope, receive, send)


class RequestTooLarge(Exception):
    pass


class RateLimiter:
    """In-process sliding window. Each app process keeps its own counts; in a multi-server deployment put
    the same limits on the load balancer / WAF as well."""

    def __init__(self, limit: int, window_seconds: int):
        self.limit, self.window = limit, window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str) -> deque:
        q = self._hits[key]
        cutoff = time.monotonic() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._trim(key)) >= self.limit

    def hit(self, key: str) -> None:
        with self._lock:
            self._trim(key).append(time.monotonic())
            if len(self._hits) > 50_000:  # bound memory under a flood of distinct keys
                for k in [k for k, q in self._hits.items() if not q][:25_000]:
                    del self._hits[k]

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


def client_ip(request) -> str:
    # Behind a reverse proxy run uvicorn with --proxy-headers --forwarded-allow-ips=<proxy ip>, so this is
    # the real client address and not a spoofable header.
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------- account lockout
def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_locked(account) -> bool:
    return bool(account and account.locked_until and account.locked_until > _now())


def record_failure(account) -> bool:
    """Count a wrong password; returns True when this failure locks the account."""
    account.failed_logins = (account.failed_logins or 0) + 1
    if account.failed_logins >= config.LOCKOUT_THRESHOLD:
        account.failed_logins = 0
        account.locked_until = _now() + timedelta(minutes=config.LOCKOUT_MINUTES)
        return True
    return False


def record_success(account) -> None:
    account.failed_logins, account.locked_until = 0, None


# ---------------------------------------------------------------- sessions
def password_stamp(password_hash: str) -> str:
    """Opaque value tying a session to the current password: changing the password ends other sessions.
    Derived with HMAC so the signed (readable) session cookie reveals nothing about the hash."""
    return hmac.new(config.SECRET_KEY.encode(), (password_hash or "").encode(), hashlib.sha256).hexdigest()[:20]


def start_session(session: dict, key: str, value: int, password_hash: str) -> None:
    session.clear()  # new session on sign-in (no session fixation)
    now = int(time.time())
    session.update({key: value, "pw": password_stamp(password_hash), "iat": now, "seen": now})


def session_fresh(session: dict, password_hash: str, idle_minutes: int, max_hours: int) -> bool:
    """False when the session is idle too long, too old, or from before a password change."""
    now = int(time.time())
    iat, seen = session.get("iat"), session.get("seen")
    if not iat or not seen:
        return False
    if now - seen > idle_minutes * 60 or now - iat > max_hours * 3600:
        return False
    if not hmac.compare_digest(str(session.get("pw", "")), password_stamp(password_hash)):
        return False
    if now - seen >= 30:  # refresh the activity time (not on every request, to limit cookie churn)
        session["seen"] = now
    return True


def safe_redirect(target: str | None, default: str = "/") -> str:
    """Allow only same-site relative paths (blocks //evil.com, /\\evil.com and scheme URLs)."""
    t = (target or "").strip()
    if not t.startswith("/") or t.startswith("//") or "\\" in t or any(ord(ch) < 32 for ch in t):
        return default
    return t


# ---------------------------------------------------------------- uploads
# Medical records and travel documents. Types are checked by extension *and* by the file's first bytes,
# and files are stored and served with the content type below, never the one the browser claimed.
UPLOAD_TYPES = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "heic": "image/heic", "heif": "image/heif", "webp": "image/webp", "tif": "image/tiff", "tiff": "image/tiff",
    "bmp": "image/bmp",
    "dcm": "application/dicom",
    "doc": "application/msword", "xls": "application/vnd.ms-excel",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "odt": "application/vnd.oasis.opendocument.text",
    "rtf": "application/rtf", "txt": "text/plain", "csv": "text/csv",
    "zip": "application/zip",
}
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SIGNATURES = {
    "pdf": (b"%PDF",), "jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",), "png": (b"\x89PNG",),
    "gif": (b"GIF87a", b"GIF89a"), "bmp": (b"BM",), "tif": (b"II*\x00", b"MM\x00*"), "tiff": (b"II*\x00", b"MM\x00*"),
    "doc": (_OLE,), "xls": (_OLE,), "docx": (b"PK\x03\x04",), "xlsx": (b"PK\x03\x04",), "odt": (b"PK\x03\x04",),
    "zip": (b"PK\x03\x04",), "rtf": (b"{\\rtf",),
}
_TEXT_TYPES = {"txt", "csv"}
_ACTIVE_MARKERS = re.compile(rb"<\s*(script|html|iframe|svg|object|embed)\b", re.I)


def check_upload(filename: str, content: bytes) -> str | None:
    """Return the safe content type for an allowed file, or None when the file is refused."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in UPLOAD_TYPES:
        return None
    head = content[:4096]
    if ext in _SIGNATURES and not head.startswith(_SIGNATURES[ext]):
        return None
    if ext == "webp" and not (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return None
    if ext in ("heic", "heif") and head[4:8] != b"ftyp":
        return None
    if ext == "dcm" and head[128:132] != b"DICM":
        return None
    if ext in _TEXT_TYPES and (b"\x00" in head or _ACTIVE_MARKERS.search(head)):
        return None
    return UPLOAD_TYPES[ext]


ALLOWED_UPLOAD_LABEL = "PDF, images (JPG, PNG, HEIC, TIFF...), DICOM, Word/Excel, text or ZIP"


# ---------------------------------------------------------------- passwords
COMMON_PASSWORDS = {
    "password", "password1", "password123", "passw0rd", "12345678", "123456789", "1234567890", "qwerty123",
    "qwertyuiop", "iloveyou", "letmein1", "welcome1", "welcome123", "admin123", "administrator", "abc12345",
    "11111111", "00000000", "changeme", "changeme123", "trustno1", "football", "baseball", "sunshine",
    "princess", "superman", "michael1", "portal@2026", "password@123", "p@ssw0rd", "p@ssword1",
}


def password_problem(password: str, min_length: int, email: str = "", name: str = "") -> str | None:
    """None when the new password is acceptable, else a message for the user."""
    if len(password) < min_length:
        return f"Use at least {min_length} characters for the password."
    if len(password) > 256:
        return "Use at most 256 characters for the password."
    low = password.lower()
    base = re.sub(r"[\d\W_]+$", "", low)  # "Password123!" -> "password"
    if low in COMMON_PASSWORDS or base in COMMON_PASSWORDS or base in ("qwerty", "admin", "welcome", "letmein",
                                                                       "wcg", "wecureglobal", "portal")             or len(set(low)) < 4:
        return "This password is too common or too simple. Choose a less predictable one."
    local = email.split("@")[0].lower() if email else ""
    if (local and len(local) >= 4 and local in low) or (name and name.strip().lower() == low):
        return "The password must not contain your email name or be your name."
    return None
