"""Pure-Python LiveKit JWT access token minter (uses PyJWT HS256, zero native wheels).

Tokens are short-lived (15 minutes by default), strictly scoped to one room,
and never enable server-side recording by default.
"""
from __future__ import annotations

import time
import uuid
from typing import Any

import jwt

from . import config


def generate_room_name(case_ref: str) -> str:
    safe_ref = "".join(ch for ch in (case_ref or "case") if ch.isalnum() or ch == "-")[:28]
    return f"wcg-{safe_ref}-{uuid.uuid4().hex[:10]}".lower()


def create_livekit_token(
    *,
    room_name: str,
    identity: str,
    display_name: str,
    role: str,
    ttl_seconds: int = 900,
) -> dict[str, Any]:
    now = int(time.time())
    payload = {
        "iss": config.LIVEKIT_API_KEY,
        "sub": identity,
        "name": display_name[:120],
        "metadata": f'{{"role":"{role}"}}',
        "iat": now,
        "nbf": now - 5,
        "exp": now + ttl_seconds,
        "video": {
            "roomJoin": True,
            "room": room_name,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True,
            "roomRecord": False,
        },
    }
    token = jwt.encode(payload, config.LIVEKIT_API_SECRET, algorithm="HS256")
    return {
        "token": token,
        "livekit_url": config.LIVEKIT_URL,
        "room_name": room_name,
        "identity": identity,
        "expires_in": ttl_seconds,
    }

