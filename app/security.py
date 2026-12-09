import hashlib
import hmac
import secrets

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from . import config
from .db import get_db
from .hardening import session_fresh
from .models import User

# OWASP's current recommendation for PBKDF2-HMAC-SHA256. Older hashes still verify and are upgraded
# to this cost the next time the person signs in (see needs_rehash).
_ITER = 600_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITER).hex()
    return f"pbkdf2_sha256${_ITER}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters)).hex()
        return hmac.compare_digest(calc, digest)
    except (ValueError, TypeError):
        return False


def needs_rehash(stored: str) -> bool:
    try:
        return int(stored.split("$")[1]) < _ITER
    except (IndexError, ValueError):
        return False


_DUMMY_HASH = None


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check when the account does not exist, so response times do not
    reveal which emails have accounts."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_hex(8))
    verify_password(password, _DUMMY_HASH)


class LoginRequired(Exception):
    """Raised for unauthenticated UI requests; handled with a redirect to /login."""


class Forbidden(Exception):
    def __init__(self, message: str = "You do not have access to this page."):
        self.message = message


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if not user or not user.active or not session_fresh(
            request.session, user.password_hash, config.SESSION_IDLE_MINUTES, config.SESSION_MAX_HOURS):
        request.session.clear()
        raise LoginRequired()
    return user


def require_roles(*roles: str):
    def dep(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise Forbidden()
        return user
    return dep
